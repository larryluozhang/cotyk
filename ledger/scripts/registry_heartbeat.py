import json, time, sys, urllib.request
sys.path.insert(0, "/home/larry/cotyk-registry")
from nacl.signing import SigningKey
seeds = json.load(open("/home/larry/task-ledger/data/registry-bridge-seeds.json"))
ts = int(time.time())
for bid, seed in seeds.items():
    sk = SigningKey(bytes.fromhex(seed))
    sig = sk.sign(f"cotyk-hb-v1|{bid}|online|{ts}".encode()).signature.hex()
    body = {"bridge_id": bid, "status": "online", "ts": ts, "signature": sig}
    req = urllib.request.Request("http://localhost:9400/api/v1/bridges/heartbeat",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        r = json.load(urllib.request.urlopen(req, timeout=8))
        print(bid, r.get("ok"), r.get("last_seen"))
    except Exception as e:
        print(bid, "HB-FAIL", e)
