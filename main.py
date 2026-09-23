"""
BTC amount scanner, backed entirely by Google BigQuery's public
bigquery-public-data.crypto_bitcoin dataset.

This used to be a hybrid of BigQuery (for older history) and a REST scanner
against mempool.space (for anything too recent for BigQuery's ETL to have
ingested yet). That split turned out to be unnecessary: checked live,
BigQuery's data is essentially real-time (block timestamps within seconds
of "now"), so there's no meaningful lag left to fall back to a second
backend for.

The importable entry point is find_matches(start_ts, end_ts, amount_btc,
tolerance_btc) -> list[dict]. The __main__ block below re-implements the
original standalone behavior (START/END/START_BLOCK/END_BLOCK/... variables)
on top of it, for manual testing.

Requires: pip install google-cloud-bigquery python-dotenv tzdata
Auth: GOOGLE_APPLICATION_CREDENTIALS (path to a service account key with
BigQuery access — query/job-user role is enough, the dataset itself is
public) is read from a local .env file, not hardcoded here. On a host where
you can't upload a key file, GOOGLE_CREDENTIALS_JSON (the key's full JSON
contents as one env var) works instead — see get_bigquery_client().
"""

import json
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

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
# ---------------------------------------------------------------------

# Same widening constants as the original script — when the timezone of a
# reported time is unknown, we widen the window to cover every UTC offset
# it could plausibly have been in, rather than guessing wrong and missing it.
MAX_UTC_OFFSET_HOURS = 6
MIN_UTC_OFFSET_HOURS = -7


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
# BigQuery (bigquery-public-data.crypto_bitcoin) — the only backend now.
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


def get_block_timestamp(height):
    """Look up one block's timestamp by height — used to resolve
    START_BLOCK/END_BLOCK in __main__ below."""
    client = get_bigquery_client()
    query = "SELECT `timestamp` FROM `bigquery-public-data.crypto_bitcoin.blocks` WHERE number = @height"
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("height", "INT64", height)]
    )
    row = next(iter(client.query(query, job_config=job_config).result()))
    return int(row["timestamp"].timestamp())


def search_bigquery(start_ts, end_ts, target_sats, tol_sats, on_job_started=None):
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
    query_job = client.query(query, job_config=job_config)
    if on_job_started:
        # Hands the caller the live job *before* we block on .result(), so
        # e.g. a Telegram /stop handler running on a different thread can
        # call query_job.cancel() to actually abort an in-flight search,
        # not just stop asking the user more questions.
        on_job_started(query_job)
    try:
        result = query_job.result()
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
            }
        )
    return matches


# =====================================================================
# The function the Telegram bot (or manual testing below) actually calls.
# =====================================================================
def find_matches(start_ts, end_ts, amount_btc, tolerance_btc, on_job_started=None):
    """Search for vouts matching amount_btc (+/- tolerance_btc) between two
    unix timestamps. Returns a list of match dicts (see search_bigquery
    above for the shape). on_job_started, if given, is called with the
    BigQuery QueryJob right after it starts, so a caller can cancel it."""
    if start_ts > end_ts:
        start_ts, end_ts = end_ts, start_ts

    target_sats = round(amount_btc * 1e8)
    tol_sats = round(tolerance_btc * 1e8)

    matches = search_bigquery(start_ts, end_ts, target_sats, tol_sats, on_job_started=on_job_started)

    for m in matches:
        m["value_btc"] = m["value_sats"] / 1e8

    matches.sort(key=lambda m: m["block_time"])
    return matches


# =====================================================================
# Standalone manual test — mirrors btc_scanner.py's behavior using the
# top-of-file variables, but goes through find_matches() above.
# =====================================================================
if __name__ == "__main__":
    if START_BLOCK is None and START is None:
        raise ValueError("Set either START or START_BLOCK")
    if END_BLOCK is None and END is None:
        raise ValueError("Set either END or END_BLOCK")

    window_start_ts = get_block_timestamp(START_BLOCK) if START_BLOCK is not None else resolve_start_ts(START, TIMEZONE, KNOW_TIMEZONE)
    window_end_ts = get_block_timestamp(END_BLOCK) if END_BLOCK is not None else resolve_end_ts(END, TIMEZONE, KNOW_TIMEZONE)

    print(
        f"Scanning window {datetime.fromtimestamp(window_start_ts, tz=timezone.utc).isoformat()} "
        f"to {datetime.fromtimestamp(window_end_ts, tz=timezone.utc).isoformat()} (UTC)..."
    )

    all_matches = find_matches(window_start_ts, window_end_ts, AMOUNT_BTC, TOLERANCE_BTC)

    for m in all_matches:
        block_time_str = datetime.fromtimestamp(m["block_time"], tz=timezone.utc).isoformat()
        print(f"MATCH  {m['txid']}  {m['value_btc']} BTC  -> {m['address']} at block {m['height']}  ({block_time_str})")
