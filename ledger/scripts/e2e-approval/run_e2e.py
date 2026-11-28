"""E2E-APPR-1：app 待处理页就地批准 → 自动合并 全链路验证。

不依赖真实主机/飞书/生产库：
- 临时 sqlite 库（/tmp 下，跑完即弃）
- 本地 bare origin + 本地克隆模拟中心仓
- 假 ssh = 本地 subprocess（同一台机器，命令语义与远端一致）
- 假 bridge 提供 get_worktree（分支/worktree 解析）

链路：POST /api/v1/approve（HTTP 实证）→ merge_gate.tick
→ G1.5 → candidate 推送 → S0 → merge → push → merged。
"""
from __future__ import annotations
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ledger import Ledger  # noqa: E402
from ledger.merge_gate import MergeGate, _hash  # noqa: E402
from ledger.change_risk import ensure_pipeline_schema  # noqa: E402

TMP = Path("/tmp/ledger-e2e-approval")
LOG: list[tuple[str, str]] = []


def log(step: str, detail: str) -> None:
    LOG.append((step, detail))
    print(f"[{step}] {detail}", flush=True)


def sh(cmd: str, cwd: str | None = None) -> tuple[int, str]:
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                       cwd=cwd, timeout=120)
    return p.returncode, (p.stdout + p.stderr)[-4000:]


def fake_ssh(host, cmd):
    return sh(cmd)


class FakeBridge:
    def get_worktree(self, session_key):
        return {"branch": WORKER_BRANCH, "path": REPO}


# ---------- 环境 ----------
if TMP.exists():
    sh(f"rm -rf {TMP}")
TMP.mkdir(parents=True)
ORIGIN = str(TMP / "origin.git")
REPO = str(TMP / "repo")
DB = str(TMP / "ledger.db")
WORKER_BRANCH = "bridge/e2e-appr-1"
TOKEN = secrets.token_hex(16)

rc, out = sh(f"git init --bare {ORIGIN} && git init {REPO} && cd {REPO}"
             f" && git remote add origin {ORIGIN}"
             " && git config user.email e2e@test && git config user.name e2e"
             " && echo base > base.txt && git add . && git commit -m base"
             " && git branch -M main && git push -u origin main")
assert rc == 0, out
rc, out = sh("git checkout -b " + WORKER_BRANCH, cwd=REPO)
assert rc == 0, out
sh("echo done > final.txt && git add . && git commit -m 'feat: e2e deliver'"
   " && git push -u origin " + WORKER_BRANCH, cwd=REPO)
_, HEAD_SHA = sh("git rev-parse HEAD", cwd=REPO)
HEAD_SHA = HEAD_SHA.strip().splitlines()[-1]
sh("git checkout main", cwd=REPO)   # 主克隆停在目标分支（生产拓扑）
WT = str(TMP / "wt")                # worker worktree（独立于主克隆，同真实拓扑）
sh(f"git worktree add {WT} " + WORKER_BRANCH, cwd=REPO)


class FakeBridge:
    def get_worktree(self, session_key):
        return {"branch": WORKER_BRANCH, "path": WT}
log("ENV", f"repo={REPO} origin={ORIGIN} head={HEAD_SHA[:12]} branch={WORKER_BRANCH}")

# ---------- 账本种子 ----------
L = Ledger(DB)
ensure_pipeline_schema(L.conn)
contract = {
    "repo": REPO, "host": "local", "prompt": "e2e",
    "target_branch": "main", "allowed_paths": ["./"],
    "g0_command": "test -f final.txt",
    "gates": ["G0"], "deadline_minutes": 30,
}
tid = L.create_task("E2E-APPR-1 就地批准验证", json.dumps(contract))
L.transition_task(tid, "pending", actor_type="e2e")
aid = L.create_attempt(tid, dispatch_id=f"{tid}:e2e")
for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
    L.transition_task(tid, st, actor_type="e2e")
L.conn.execute("UPDATE attempts SET session_key='s1', host_id='local',"
               " status='completed' WHERE attempt_id=?", (aid,))
os.environ["LEDGER_DB"] = DB
from ledger.api import _ensure_approval_token_column  # noqa: E402
_ensure_approval_token_column()
mr_id = "mr" + secrets.token_hex(14) + "0"
L.conn.execute(
    "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
    " head_sha, target_branch, target_base_sha, contract_hash, status,"
    " approval_token, created_at, updated_at)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
    (mr_id, tid, aid, HEAD_SHA, "main", HEAD_SHA, "sha256:e2e", "open",
     TOKEN, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
L.conn.commit()
short = mr_id[:8]
log("SEED", f"task={tid} attempt={aid} mr={mr_id} token={TOKEN}")

# ---------- API：approve HTTP 实证 ----------
env = dict(os.environ, LEDGER_DB=DB, LEDGER_API_PORT="8811")
api = subprocess.Popen(
    [sys.executable, str(ROOT / "ledger" / "api.py")], env=env,
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
base_url = "http://127.0.0.1:8811"


def http(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(
        base_url + path, method=method,
        data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


for _ in range(50):
    try:
        http("GET", "/api/v1/inbox")
        break
    except Exception:
        time.sleep(0.3)

st, inbox = http("GET", "/api/v1/inbox")
items = [i for i in inbox.get("items", []) if i.get("kind") == "merge_approval"
         and short in json.dumps(i)]
log("INBOX", f"GET /api/v1/inbox -> {st}, pending MR in inbox: {bool(items)}")
log("INBOX_DETAIL", json.dumps(items[0], ensure_ascii=False) if items else "N/A")

st_bad, r_bad = http("POST", "/api/v1/approve",
                     {"mr_prefix": short, "token": "wrong-token"})
log("APPROVE_BAD_TOKEN", f"-> HTTP {st_bad} {json.dumps(r_bad, ensure_ascii=False)}")

st_ok, r_ok = http("POST", "/api/v1/approve",
                   {"mr_prefix": short, "token": TOKEN})
log("APPROVE", f"POST /api/v1/approve -> HTTP {st_ok} {json.dumps(r_ok)}")

row = L.conn.execute("SELECT status, approved_by, approved_at FROM"
                     " merge_requests WHERE merge_request_id=?", (mr_id,)).fetchone()
log("APPROVED_STATE", f"MR status={row['status']} approved_by={row['approved_by']}"
                      f" approved_at={row['approved_at']}")
api.terminate()

# ---------- merge_gate tick：G1.5 → candidate → S0 → merged ----------
gate = MergeGate(L, bot=None, notify=lambda t: log("GATE", t),
                 ssh=fake_ssh, bridges={"local": FakeBridge()})
gate.tick()

row = L.conn.execute("SELECT * FROM merge_requests WHERE merge_request_id=?",
                     (mr_id,)).fetchone()
log("MR_FINAL", f"status={row['status']} g15={row['g15_status']}"
                f" tier={row['risk_tier']} candidate_ref={row['candidate_ref']}")

for d in L.conn.execute("SELECT decision, tier, created_at, evidence FROM"
                        " merge_decisions WHERE merge_request_id=?"
                        " ORDER BY created_at", (mr_id,)).fetchall():
    log("DECISION", f"{d['decision']} tier={d['tier']} at={d['created_at']}"
                    f" evidence={d['evidence'][:200]}")

task = L.get_task(tid)
log("TASK_FINAL", f"task status={task['status']}")

rc, out = sh("git log --oneline -3 origin/main", cwd=REPO)
log("ORIGIN_MAIN", f"rc={rc}\n{out.strip()}")
rc_a, _ = sh(f"git merge-base --is-ancestor {HEAD_SHA} origin/main", cwd=REPO)
log("ANCESTOR_CHECK", f"head in origin/main: rc={rc_a} -> {'PASS' if rc_a == 0 else 'FAIL'}")

ok = (row["status"] == "merged" and task["status"] == "merged"
      and rc_a == 0)
log("E2E_RESULT", "FULL-CHAIN-PASS" if ok else "CHAIN-BROKEN")
Path(TMP / "evidence.json").write_text(json.dumps(
    [{"step": s, "detail": d} for s, d in LOG], ensure_ascii=False, indent=2))
sys.exit(0 if ok else 1)
