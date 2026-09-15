import requests

testid = "71f836870c98500577af3a63599b2fe80f39118fab95a22416a1243336f5ee67"
r = requests.get(f"https://blockstream.info/api/tx/{testid}")
r.raise_for_status()
tx = r.json()


print(tx["txid"], "confirmed:", tx["status"]["confirmed"],  tx["status"]["block_time"])
for vout in tx["vout"]:
    print(vout["value"]/100000000, "BTC ->", vout.get("scriptpubkey_address"))