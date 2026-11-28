import subprocess
import sys

sys.path.insert(0, ".")
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher, BridgeClient  # noqa

L = Ledger("data/task-ledger.db")
token = open("data/bridge-mac.token").read().strip()
mac = BridgeClient("http://100.73.220.23:9100", token, host_id="mac")
d = Dispatcher(L, {"mac": mac})
d.retry.ssh = lambda h, c: (subprocess.run(
    ["ssh", h, c], capture_output=True, text=True).returncode, "")
for tid in ["60b19b27013441fe9271b5da7ed4974f",
            "87213a02467a458798339246b0f191f5"]:
    t = L.get_task(tid)
    if t and t["status"] not in ("merged", "cancelled"):
        print(tid[:8], "→", d.cancel_task(tid, reason="e2e_cleanup", actor="human"))
