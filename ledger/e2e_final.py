import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher, BridgeClient  # noqa
from ledger.merge_gate import FeishuBot  # noqa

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

# 1) dogfood：真实 cancel 协议取消旧 e2e 任务
old = L.get_task("62a9cf691d844be88d97c8f6913b742b")
if old and old["status"] not in ("merged", "cancelled"):
    print("cancel old:", d.cancel_task("62a9cf691d844be88d97c8f6913b742b",
                                       reason="superseded_by_final_e2e",
                                       actor="human"), flush=True)

# 2) 终验任务：交付必须提交（真实可合并）
tid = L.create_task("E2E-final", json.dumps({
    "repo": "/tmp/ledger-e2e",
    "prompt": "在当前目录创建文件 final.txt，内容写 done。然后执行 git add . && git commit -m feat。只做这些。",
    "backend": "claude", "host": "mac",
    "gates": ["G0", "G1", "G2"],
    "g0_command": "test -f final.txt && git log -1 --format=%s | grep -q feat",
    "allowed_paths": ["./"],
    "judge_backend": "codex", "judge_host": "mac",
    "deadline_minutes": 30, "max_silent_minutes": 15}))
L.transition_task(tid, "pending", actor_type="planner")
print("final task:", tid, flush=True)

for i in range(60):
    d.tick()
    t = L.get_task(tid)
    vals = [(r[0], r[1]) for r in L.conn.execute(
        "SELECT gate, status FROM validations WHERE attempt_id=? ORDER BY created_at",
        (L.latest_attempt(tid)["attempt_id"],))]
    print("[%d] task=%s gates=%s" % (i, t["status"], vals[-3:]), flush=True)
    if t["status"] == "merged":
        print("E2E-FINAL-DONE", flush=True)
        break
    time.sleep(20)
