import threading
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

API = "https://mempool.space/api"

_backoff_lock = threading.Lock()
_backoff_seconds = 2


def api_get(path):
    global _backoff_seconds
    while True:
        resp = requests.get(f"{API}{path}")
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

# ---- edit these ----
START = "2026-01-11 09:40:00"   # local time, in TIMEZONE below — ignored if START_BLOCK is set
END   = "2026-01-11 10:00:00"   # local time, in TIMEZONE below — ignored if END_BLOCK is set
START_BLOCK = None  # block height — more accurate than START, use if known
END_BLOCK   = None  # block height — more accurate than END, use if known
TIMEZONE = "CET" # "UTC", "CET" , "EST", "GMT", full list: https://en.wikipedia.org/wiki/List_of_tz_database_time_zones
KNOW_TIMEZONE = False  # False = TIMEZONE above is ignored, START/END are widened to cover every real-world UTC offset (-12 to +14)
AMOUNT_BTC = 0.29973021
TOLERANCE_BTC = 0.0000001  # +/- this many BTC
THREADS = 3  # concurrent page requests per block — crank this up to stress-test the rate limit
# ---------------------

if START_BLOCK is None and START is None:
    raise ValueError("Set either START or START_BLOCK")
if END_BLOCK is None and END is None:
    raise ValueError("Set either END or END_BLOCK")

target_sats = AMOUNT_BTC * 1e8
tol_sats = TOLERANCE_BTC * 1e8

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


if START_BLOCK is not None:
    start_height = START_BLOCK
if END_BLOCK is not None:
    end_height = END_BLOCK

# Setting it to 5 because its taking way too long 
MAX_UTC_OFFSET_HOURS = 6
MIN_UTC_OFFSET_HOURS = -7

if START_BLOCK is None or END_BLOCK is None:
    tip_height = int(api_get("/blocks/tip/height").text)
    tz = ZoneInfo(TIMEZONE) if KNOW_TIMEZONE else ZoneInfo("UTC")

    if START_BLOCK is None:
        start_ts = int(datetime.strptime(START, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
        if not KNOW_TIMEZONE:
            start_ts -= MAX_UTC_OFFSET_HOURS * 3600
        start_height = find_first_height_at_or_after(start_ts, tip_height)
    if END_BLOCK is None:
        end_ts = int(datetime.strptime(END, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
        if not KNOW_TIMEZONE:
            end_ts -= MIN_UTC_OFFSET_HOURS * 3600
        end_height = find_last_height_at_or_before(end_ts, tip_height)

if start_height > end_height:
    print(f"No block was mined between {START} and {END} — widening to the nearest block on each side ({end_height} to {start_height}).")
    start_height, end_height = end_height, start_height

print(f"Scanning blocks {start_height} to {end_height}...")
 
for height in range(start_height, end_height + 1):
    block_hash = api_get(f"/block-height/{height}").text
    tx_count = api_get(f"/block/{block_hash}").json()["tx_count"]
    print(f"block {height}: {tx_count} txs")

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

    for tx in txs:
        for vout in tx.get("vout", []):
            value = vout.get("value", 0)
            if abs(value - target_sats) <= tol_sats:
                print(f"MATCH  {tx['txid']}  {value / 1e8} BTC  -> {vout.get('scriptpubkey_address')} at block {height}")
 