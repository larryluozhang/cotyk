import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher, BridgeClient  # noqa
from ledger.merge_gate import FeishuBot  # noqa

TID = "1eb260baf63140daa79743254ec622f3"
CFG = json.loads(Path.home().joinpath(".openclaw/openclaw.json").read_text())
ACC = CFG["channels"]["feishu"]["accounts"]["main"]
GROUP = "oc_2687f017a18055686774726c3288f911"

L = Ledger("data/task-ledger.db")
token = open("data/bridge-mac.token").read().strip()
mac = BridgeClient("http://100.73.220.23:9100", token, host_id="mac")
mac_codex = BridgeClient("http://100.73.220.23:9101", token, host_id="mac")
d = Dispatcher(L, {"mac": mac, "mac:codex": mac_codex},
               notify=lambda t: print("NOTIFY:", t, flush=True))


def ssh(host, cmd):
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                       capture_output=True, text=True, timeout=600)
    return p.returncode, (p.stdout + p.stderr)[-4000:]


d.retry.ssh = ssh
d.gates.ssh = ssh
d.attach_feishu(FeishuBot(ACC["appId"], ACC["appSecret"], GROUP), ssh=ssh)

for i in range(90):
    try:
        d.tick()
    except Exception as e:
        print("tick error:", e, flush=True)
    t = L.get_task(TID)
    vals = [(r[0], r[1]) for r in L.conn.execute(
        "SELECT gate, status FROM validations WHERE attempt_id=? ORDER BY created_at",
        (L.latest_attempt(TID)["attempt_id"],))]
    print("[%d] task=%s gates=%s" % (i, t["status"], vals[-3:]), flush=True)
    if t["status"] == "merged":
        print("E2E-FINAL-DONE", flush=True)
        break
    time.sleep(20)
