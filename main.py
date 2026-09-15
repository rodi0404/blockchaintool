import time
import requests
from datetime import datetime, timezone

API = "https://mempool.space/api"


def api_get(path):
    while True:
        resp = requests.get(f"{API}{path}")
        if resp.status_code == 429:
            print(f"  rate limited, waiting 2s... ({path})")
            time.sleep(2)
            continue
        resp.raise_for_status()
        return resp

# ---- edit these ----
START = "2026-09-15 03:50:00"   # UTC — ignored if START_BLOCK is set
END   = "2026-09-15 04:00:00"   # UTC — ignored if END_BLOCK is set
START_BLOCK = None  # block height — more accurate than START, use if known
END_BLOCK   = None  # block height — more accurate than END, use if known
AMOUNT_BTC = 0.00006356 
TOLERANCE_BTC = 0.0000001  # +/- this many BTC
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

if START_BLOCK is None or END_BLOCK is None:
    tip_height = int(api_get("/blocks/tip/height").text)

    if START_BLOCK is None:
        start_ts = int(datetime.strptime(START, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        start_height = find_first_height_at_or_after(start_ts, tip_height)
    if END_BLOCK is None:
        end_ts = int(datetime.strptime(END, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        end_height = find_last_height_at_or_before(end_ts, tip_height)

if start_height > end_height:
    print(f"No block was mined between {START} and {END} — widening to the nearest block on each side ({end_height} to {start_height}).")
    start_height, end_height = end_height, start_height

print(f"Scanning blocks {start_height} to {end_height}...")
 
for height in range(start_height, end_height + 1):
    block_hash = api_get(f"/block-height/{height}").text
    tx_count = api_get(f"/block/{block_hash}").json()["tx_count"]
    print(f"block {height}: {tx_count} txs")

    txs = []
    start_index = 0
    while start_index < tx_count:
        page = api_get(f"/block/{block_hash}/txs/{start_index}").json()
        txs.extend(page)
        start_index += len(page)
        print(f"  fetched {start_index}/{tx_count}")

    for tx in txs:
        for vout in tx.get("vout", []):
            value = vout.get("value", 0)
            if abs(value - target_sats) <= tol_sats:
                print(f"MATCH  {tx['txid']}  {value / 1e8} BTC  -> {vout.get('scriptpubkey_address')} at block {height}")
 