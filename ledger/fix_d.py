import subprocess
import sys

sys.path.insert(0, ".")
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher, BridgeClient  # noqa

L = Ledger("data/task-ledger.db")
token = open("data/bridge-mac.token").read().strip()
mac = BridgeClient("http://100.73.220.23:9100", token, host_id="mac")
d = Dispatcher(L, {"mac": mac})


def ssh(host, cmd):
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                       capture_output=True, text=True, timeout=120)
    return p.returncode, (p.stdout + p.stderr)[-4000:]


d.retry.ssh = ssh
tid = L.conn.execute(
    "SELECT task_id FROM tasks WHERE title LIKE 'E2-D%'").fetchone()[0]
att = L.latest_attempt(tid)
print("attempt:", att["attempt_id"][:8], att["status"])
# 1) 协议取消当前 attempt（abort+安全检查+cancelled）
st = d.cancel_attempt(att["attempt_id"], reason="mode_degraded_manual",
                      actor="human")
print("attempt →", st)
# 2) 任务转 failed（retryable）→ 调度器下 tick 自动返工（新会话放权）
if L.get_task(tid)["status"] == "running":
    L.transition_task(tid, "failed", actor_type="human",
                      payload={"reason": "attempt_cancelled_mode_degraded"})
print("task →", L.get_task(tid)["status"])
