"""
Hybrid BTC amount scanner.

Same idea as btc_scanner.py (find blocks by time window, scan every vout for
an amount within tolerance) but split across two backends:

  - bigquery-public-data.crypto_bitcoin (Google's public BigQuery dataset) for
    anything older than BigQuery's own ETL freshness cutoff. Its ingestion
    pipeline lags behind the live chain, so it is NOT used for recent blocks.
  - mempool.space REST API (the original approach) for anything newer than
    that cutoff, backed by a local SQLite cache so re-running the scanner
    doesn't re-fetch blocks it has already pulled down.

The importable entry point is find_matches(start_ts, end_ts, amount_btc,
tolerance_btc) -> list[dict]. The __main__ block below re-implements the
original standalone behavior (START/END/START_BLOCK/END_BLOCK/... variables)
on top of it, for manual testing.

Requires: pip install requests google-cloud-bigquery python-dotenv
Auth: GOOGLE_APPLICATION_CREDENTIALS (path to a service account key with
BigQuery access — query/job-user role is enough, the dataset itself is
public) is read from a local .env file, not hardcoded here.
"""

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

# .env stores the credentials path relative to this file (e.g.
# "keys/xxx.json") so it works regardless of the script's cwd — resolve it
# to an absolute path before google-cloud-bigquery reads it.
_creds_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
if _creds_path and not os.path.isabs(_creds_path):
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), _creds_path)

from google.api_core.exceptions import GoogleAPICallError
from google.cloud import bigquery
from google.oauth2 import service_account

# =====================================================================
# ---- edit these for a standalone run (python main.py) ----
# When main.py is imported (e.g. by a Telegram bot), none of this is
# touched - call find_matches(...) directly instead.
# =====================================================================
START = "2025-01-10 02:40:00"   # local time, in TIMEZONE below — ignored if START_BLOCK is set
END   = "2026-02-16 14:50:00"   # local time, in TIMEZONE below — ignored if END_BLOCK is set
START_BLOCK = None  # block height — more accurate than START, use if known
END_BLOCK   = None  # block height — more accurate than END, use if known
TIMEZONE = "CET"  # "UTC", "CET" , "EST", "GMT", full list: https://en.wikipedia.org/wiki/List_of_tz_database_time_zones
KNOW_TIMEZONE = False  # False = TIMEZONE above is ignored, START/END are widened to cover every real-world UTC offset
AMOUNT_BTC = 0.06865752
TOLERANCE_BTC = 0.00000001  # +/- this many BTC
THREADS = 3  # concurrent page requests per block — crank this up to stress-test the rate limit

CACHE_DB_PATH = "rest_cache.sqlite3"  # local cache for REST-scanned block outputs (BigQuery needs no cache - it's already a persistent indexed store)
# ---------------------------------------------------------------------

MEMPOOL_API = "https://mempool.space/api"

# Same widening constants as the original script — when the timezone of a
# reported time is unknown, we widen the window to cover every UTC offset
# it could plausibly have been in, rather than guessing wrong and missing it.
MAX_UTC_OFFSET_HOURS = 6
MIN_UTC_OFFSET_HOURS = -7


# =====================================================================
# REST client (mempool.space) with 429 backoff — unchanged from
# btc_scanner.py.
# =====================================================================
_backoff_lock = threading.Lock()
_backoff_seconds = 2


def api_get(path):
    global _backoff_seconds
    while True:
        resp = requests.get(f"{MEMPOOL_API}{path}")
        if resp.status_code == 429:
            with _backoff_lock:
                wait = _backoff_seconds
                _backoff_seconds = min(_backoff_seconds * 2, 60)
            print(f"  rate limited, waiting {wait}s... ({path})")
            time.sleep(wait)
            continue
        with _backoff_lock:
            _backoff_seconds = 2
        resp.raise_for_status()
        return resp


# =====================================================================
# Block height <-> timestamp helpers (binary search) — unchanged logic
# from btc_scanner.py.
# =====================================================================
def block_timestamp(height):
    h = api_get(f"/block-height/{height}").text
    return api_get(f"/block/{h}").json()["timestamp"]


def find_first_height_at_or_after(target_ts, tip_height):
    # binary search: lowest height whose block timestamp >= target_ts
    lo, hi = 0, tip_height
    while lo < hi:
        mid = (lo + hi) // 2
        if block_timestamp(mid) < target_ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def find_last_height_at_or_before(target_ts, tip_height):
    # binary search: highest height whose block timestamp <= target_ts
    lo, hi = 0, tip_height
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if block_timestamp(mid) <= target_ts:
            lo = mid
        else:
            hi = mid - 1
    return lo


def resolve_start_ts(start_str, timezone_name, know_timezone):
    """Parse a "YYYY-MM-DD HH:MM:SS" local time into a unix timestamp,
    widening backwards across every plausible UTC offset if the timezone
    isn't known. Shared by __main__ below and telegram_bot.py so the
    widening logic only lives in one place."""
    tz = ZoneInfo(timezone_name) if know_timezone else ZoneInfo("UTC")
    ts = int(datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
    if not know_timezone:
        ts -= MAX_UTC_OFFSET_HOURS * 3600
    return ts


def resolve_end_ts(end_str, timezone_name, know_timezone):
    """Same as resolve_start_ts, but widens forwards for the end of the window."""
    tz = ZoneInfo(timezone_name) if know_timezone else ZoneInfo("UTC")
    ts = int(datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
    if not know_timezone:
        ts -= MIN_UTC_OFFSET_HOURS * 3600
    return ts


# =====================================================================
# SQLite cache for REST-scanned block outputs.
#
# We cache every output of a block (not just ones matching the current
# target amount) because the same cached block is reusable across searches
# for different amounts/tolerances — the Telegram bot will call this
# repeatedly with different AMOUNT_BTC values, and re-hitting mempool.space
# for a block we've already fully downloaded would be wasted API calls.
# =====================================================================
def get_cache_conn():
    conn = sqlite3.connect(CACHE_DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cached_blocks (
            height INTEGER PRIMARY KEY,
            block_hash TEXT NOT NULL,
            block_time INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cached_outputs (
            height INTEGER NOT NULL,
            txid TEXT NOT NULL,
            vout_index INTEGER NOT NULL,
            value_sats INTEGER NOT NULL,
            address TEXT,
            block_time INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cached_outputs_height ON cached_outputs(height)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cached_outputs_value ON cached_outputs(value_sats)")
    conn.commit()
    return conn


def is_block_cached(conn, height):
    row = conn.execute("SELECT 1 FROM cached_blocks WHERE height = ?", (height,)).fetchone()
    return row is not None


def cache_block_outputs(conn, height, block_hash, block_time, outputs):
    conn.execute(
        "INSERT OR REPLACE INTO cached_blocks (height, block_hash, block_time) VALUES (?, ?, ?)",
        (height, block_hash, block_time),
    )
    conn.executemany(
        "INSERT INTO cached_outputs (height, txid, vout_index, value_sats, address, block_time) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (height, o["txid"], o["vout_index"], o["value_sats"], o["address"], block_time)
            for o in outputs
        ],
    )
    conn.commit()


def matches_from_cache(conn, height, target_sats, tol_sats):
    rows = conn.execute(
        "SELECT txid, vout_index, value_sats, address, block_time FROM cached_outputs "
        "WHERE height = ? AND value_sats BETWEEN ? AND ?",
        (height, target_sats - tol_sats, target_sats + tol_sats),
    ).fetchall()
    return [
        {
            "txid": r[0],
            "vout_index": r[1],
            "value_sats": r[2],
            "address": r[3],
            "height": height,
            "block_time": r[4],
            "source": "rest",
        }
        for r in rows
    ]


# =====================================================================
# REST scanning (mempool.space), cache-aware. Same paginate-with-threads
# approach as btc_scanner.py, just factored into functions and routed
# through the cache above.
# =====================================================================
def fetch_block_txs(block_hash, tx_count):
    indices = list(range(0, tx_count, 25))
    pages = {}
    with ThreadPoolExecutor(max_workers=THREADS) as executor:
        futures = {executor.submit(api_get, f"/block/{block_hash}/txs/{i}"): i for i in indices}
        for future in as_completed(futures):
            i = futures[future]
            pages[i] = future.result().json()
            print(f"  fetched {len(pages) * 25}/{tx_count}")

    txs = []
    for i in indices:
        txs.extend(pages[i])
    return txs


def scan_block_rest(conn, height, target_sats, tol_sats):
    if is_block_cached(conn, height):
        return matches_from_cache(conn, height, target_sats, tol_sats)

    block_hash = api_get(f"/block-height/{height}").text
    block = api_get(f"/block/{block_hash}").json()
    tx_count = block["tx_count"]
    block_time = block["timestamp"]
    print(f"[REST] block {height}: {tx_count} txs")

    txs = fetch_block_txs(block_hash, tx_count)

    outputs = []
    for tx in txs:
        for vout_index, vout in enumerate(tx.get("vout", [])):
            outputs.append(
                {
                    "txid": tx["txid"],
                    "vout_index": vout_index,
                    "value_sats": vout.get("value", 0),
                    "address": vout.get("scriptpubkey_address"),
                }
            )

    # Cache everything now, before filtering, so a later search for a
    # different amount can be served entirely from SQLite.
    cache_block_outputs(conn, height, block_hash, block_time, outputs)

    return [
        {**o, "height": height, "block_time": block_time, "source": "rest"}
        for o in outputs
        if abs(o["value_sats"] - target_sats) <= tol_sats
    ]


def search_rest_by_height_range(start_height, end_height, target_sats, tol_sats, conn=None):
    own_conn = conn is None
    if own_conn:
        conn = get_cache_conn()
    try:
        print(f"[REST] scanning blocks {start_height} to {end_height}...")
        matches = []
        for height in range(start_height, end_height + 1):
            matches.extend(scan_block_rest(conn, height, target_sats, tol_sats))
        return matches
    finally:
        if own_conn:
            conn.close()


def search_rest(start_ts, end_ts, target_sats, tol_sats, conn=None):
    tip_height = int(api_get("/blocks/tip/height").text)
    start_height = find_first_height_at_or_after(start_ts, tip_height)
    end_height = find_last_height_at_or_before(end_ts, tip_height)
    if start_height > end_height:
        start_height, end_height = end_height, start_height
    return search_rest_by_height_range(start_height, end_height, target_sats, tol_sats, conn)


# =====================================================================
# BigQuery (bigquery-public-data.crypto_bitcoin) — for anything older
# than BigQuery's own ETL freshness cutoff.
# =====================================================================
_bq_client = None

# `outputs` turns out to be scanned in full-ish regardless of how narrow the
# WHERE clause is (confirmed with dry-run queries: an 11-year window scanned
# ~500GB vs ~0.2GB for 1 hour — filtering helps, but not proportionally).
# A normal request-sized window costs well under 1GB, so this cap is a
# safety net against a mistaken/huge window (or abuse) blowing through
# BigQuery's free tier or running up a bill — it makes the query fail fast
# with a clear error instead of silently scanning hundreds of GB.
MAX_BIGQUERY_BYTES_BILLED = 5 * 10**9  # 5 GB per query


class SearchWindowTooLargeError(Exception):
    """Raised when a BigQuery search would scan more than MAX_BIGQUERY_BYTES_BILLED."""


def get_bigquery_client():
    global _bq_client
    if _bq_client is None:
        # No interactive login — this is meant to run unattended behind the
        # Telegram bot. On a host where you can't upload a key file, the
        # whole service-account JSON can be passed as one env var instead;
        # locally, GOOGLE_APPLICATION_CREDENTIALS (a file path) is used.
        creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
        if creds_json:
            info = json.loads(creds_json)
            credentials = service_account.Credentials.from_service_account_info(info)
            _bq_client = bigquery.Client(credentials=credentials, project=info["project_id"])
        else:
            _bq_client = bigquery.Client()
    return _bq_client


def get_bigquery_freshness_ts():
    """Live check of how far BigQuery's ETL has caught up to the real chain.

    We never hardcode an assumed lag (it varies) — we ask BigQuery directly
    for the newest block it actually has, every time this runs.
    """
    client = get_bigquery_client()
    # NOTE: `blocks` (and `outputs` below) are exposed as plain VIEWs with no
    # partition column (confirmed live via client.get_table(...).schema /
    # .time_partitioning) — the column is called `timestamp`, not
    # `block_timestamp`. Backticked because TIMESTAMP-ish names can confuse
    # the parser otherwise.
    query = "SELECT MAX(`timestamp`) AS max_ts FROM `bigquery-public-data.crypto_bitcoin.blocks`"
    row = next(iter(client.query(query).result()))
    return int(row["max_ts"].timestamp())


def search_bigquery(start_ts, end_ts, target_sats, tol_sats):
    client = get_bigquery_client()
    start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
    end_dt = datetime.fromtimestamp(end_ts, tz=timezone.utc)

    # `outputs` has no partition column to filter on (it's a view, not a
    # partitioned table — checked live via get_table(), no
    # time_partitioning and no block_timestamp_month field in its schema),
    # so block_timestamp + value are the only filters available to keep
    # this query cheap.
    query = """
        SELECT
            transaction_hash,
            `index` AS vout_index,
            value AS value_sats,
            (SELECT addr FROM UNNEST(addresses) AS addr LIMIT 1) AS address,
            block_number AS height,
            block_timestamp
        FROM `bigquery-public-data.crypto_bitcoin.outputs`
        WHERE block_timestamp BETWEEN @start_ts AND @end_ts
          AND value BETWEEN @min_value AND @max_value
        ORDER BY block_timestamp
    """
    # Parameterized query — never string-format user-controlled values
    # (amount/tolerance/time window) into SQL. `value` is NUMERIC in this
    # table's schema (not INT64), so the bounds are passed as NUMERIC too.
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BIGQUERY_BYTES_BILLED,
        query_parameters=[
            bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", start_dt),
            bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", end_dt),
            bigquery.ScalarQueryParameter("min_value", "NUMERIC", target_sats - tol_sats),
            bigquery.ScalarQueryParameter("max_value", "NUMERIC", target_sats + tol_sats),
        ]
    )

    print(f"[BigQuery] scanning {start_dt.isoformat()} to {end_dt.isoformat()}...")
    try:
        result = client.query(query, job_config=job_config).result()
    except GoogleAPICallError as e:
        # BigQuery reports this as reason="bytesBilledLimitExceeded" in the
        # error payload (confirmed live — the exception *class* it comes
        # wrapped in isn't a stable signal, it was InternalServerError in
        # testing, not the Forbidden/BadRequest you might expect).
        reasons = {err.get("reason") for err in (getattr(e, "errors", None) or [])}
        if "bytesBilledLimitExceeded" not in reasons:
            raise
        raise SearchWindowTooLargeError(
            f"That time window is too large to search (would scan more than "
            f"{MAX_BIGQUERY_BYTES_BILLED / 1e9:.0f}GB). Narrow the start/end times and try again."
        ) from e

    matches = []
    for row in result:
        matches.append(
            {
                "txid": row["transaction_hash"],
                "vout_index": row["vout_index"],
                "value_sats": int(row["value_sats"]),  # NUMERIC comes back as Decimal
                "address": row["address"],
                "height": row["height"],
                "block_time": int(row["block_timestamp"].timestamp()),
                "source": "bigquery",
            }
        )
    return matches


# =====================================================================
# Hybrid routing — the function the Telegram bot (or manual testing
# below) actually calls.
# =====================================================================
def find_matches(start_ts, end_ts, amount_btc, tolerance_btc):
    """Search for vouts matching amount_btc (+/- tolerance_btc) between two
    unix timestamps, routing older history to BigQuery and recent blocks to
    the REST scanner. Returns a list of match dicts (see the two search_*
    functions above for the shared shape)."""
    if start_ts > end_ts:
        start_ts, end_ts = end_ts, start_ts

    target_sats = round(amount_btc * 1e8)
    tol_sats = round(tolerance_btc * 1e8)

    cutoff_ts = get_bigquery_freshness_ts()

    conn = get_cache_conn()
    try:
        if end_ts <= cutoff_ts:
            # Whole window is old enough that BigQuery has already ingested it.
            matches = search_bigquery(start_ts, end_ts, target_sats, tol_sats)
        elif start_ts > cutoff_ts:
            # Whole window is newer than BigQuery's ETL has caught up to.
            matches = search_rest(start_ts, end_ts, target_sats, tol_sats, conn)
        else:
            # Window straddles the freshness cutoff. BigQuery can only see
            # the part before the cutoff, so the tail after it has to come
            # from the live REST scanner or those blocks would silently be
            # missing from the results — this matters a lot here because the
            # unknown-timezone widening (see MIN/MAX_UTC_OFFSET_HOURS) can
            # produce windows spanning many hours that cross this boundary.
            matches = search_bigquery(start_ts, cutoff_ts, target_sats, tol_sats)
            matches += search_rest(cutoff_ts, end_ts, target_sats, tol_sats, conn)
    finally:
        conn.close()

    for m in matches:
        m["value_btc"] = m["value_sats"] / 1e8

    matches.sort(key=lambda m: m["block_time"])
    return matches


# =====================================================================
# Standalone manual test — mirrors btc_scanner.py's behavior using the
# top-of-file variables, but goes through the hybrid find_matches() above.
# =====================================================================
if __name__ == "__main__":
    if START_BLOCK is None and START is None:
        raise ValueError("Set either START or START_BLOCK")
    if END_BLOCK is None and END is None:
        raise ValueError("Set either END or END_BLOCK")

    if START_BLOCK is not None:
        start_height = START_BLOCK
    if END_BLOCK is not None:
        end_height = END_BLOCK

    if START_BLOCK is None or END_BLOCK is None:
        tip_height = int(api_get("/blocks/tip/height").text)

        if START_BLOCK is None:
            start_ts = resolve_start_ts(START, TIMEZONE, KNOW_TIMEZONE)
            start_height = find_first_height_at_or_after(start_ts, tip_height)
        if END_BLOCK is None:
            end_ts = resolve_end_ts(END, TIMEZONE, KNOW_TIMEZONE)
            end_height = find_last_height_at_or_before(end_ts, tip_height)

    if start_height > end_height:
        print(f"No block was mined between {START} and {END} — widening to the nearest block on each side ({end_height} to {start_height}).")
        start_height, end_height = end_height, start_height

    # Resolve the (possibly explicit-block-height) window to real
    # timestamps so it can go through the same hybrid routing as everything
    # else — this is what lets START_BLOCK/END_BLOCK transparently benefit
    # from BigQuery when those heights happen to be old enough.
    window_start_ts = block_timestamp(start_height)
    window_end_ts = block_timestamp(end_height)

    print(
        f"Scanning window {datetime.fromtimestamp(window_start_ts, tz=timezone.utc).isoformat()} "
        f"to {datetime.fromtimestamp(window_end_ts, tz=timezone.utc).isoformat()} (UTC), "
        f"blocks {start_height} to {end_height}..."
    )

    all_matches = find_matches(window_start_ts, window_end_ts, AMOUNT_BTC, TOLERANCE_BTC)

    for m in all_matches:
        block_time_str = datetime.fromtimestamp(m["block_time"], tz=timezone.utc).isoformat()
        print(
            f"MATCH  {m['txid']}  {m['value_btc']} BTC  -> {m['address']} "
            f"at block {m['height']}  ({block_time_str})  [{m['source']}]"
        )
