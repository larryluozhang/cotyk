"""E2.5 Retry/Cancel 测试：返工闭环/失败分类/上限/cancel 协议与隔离。

运行：cd task-ledger && python3 tests/test_retry_e2_5.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.retry import RetryManager  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBridge:
    def __init__(self):
        self.sessions = {}
        self.by_did = {}
        self.prompts = []
        self.aborted = []
        self.n = 0
        self.safety_out = ""       # ssh 安全检查结果注入
        self.ssh_fail = False

    def create_worktree_session(self, repo, dispatch_id):
        self.n += 1
        sid = f"s{self.n}"
        self.sessions[sid] = {"busy": False, "did": dispatch_id,
                              "ws": {"ws_id": f"ws{self.n}", "path": f"/wt{self.n}",
                                     "branch": f"b{self.n}"}}
        self.by_did[dispatch_id] = sid
        return sid

    def get_worktree(self, sid):
        return dict(self.sessions[sid]["ws"])

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append((sid, text))
        self.sessions[sid]["busy"] = True

    def sessions(self):
        return [{"id": k, "busy": v["busy"], "dispatch_id": v["did"]}
                for k, v in self.sessions.items()]

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        return {"busy": self.sessions.get(sid, {}).get("busy", False),
                "updated_at": ""}

    def busy(self, sid):
        return self.sessions.get(sid, {}).get("busy", False)

    def abort(self, sid):
        self.aborted.append(sid)
        self.sessions[sid]["busy"] = False

    def delete_session(self, sid):
        pass

    def last_text(self, sid, n=30):
        return ""


def fresh(contract_extra=None):
    tmp = Path(tempfile.mkdtemp(prefix="retry-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = FakeBridge()
    notes = []

    def ssh(host, cmd):
        if fb.ssh_fail:
            raise ConnectionError("ssh down")
        if "git status" in cmd:
            return 0, fb.safety_out
        return 0, ""

    r = RetryManager(L, {"h": fb}, notify=lambda t: notes.append(t), ssh=ssh)
    return tmp, L, fb, r, notes


def mk_task(L, extra=None):
    c = {"repo": "/r", "prompt": "干活", "host": "h", "target_branch": "main"}
    c.update(extra or {})
    t = L.create_task("T", json.dumps(c))
    return t


def test_rework_flow():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        aid1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " status='completed', version=3 WHERE attempt_id=?", (aid1,))
        L.transition_task(t, "reviewing", actor_type="d")
        # G2 驳回证据
        L.record_validation(attempt_id=aid1, gate="G2", status="failed",
                            subject_sha="sha1", evaluator_type="agent",
                            evaluator_id="codex", idempotency_key="k1",
                            evidence={"output_tail": "VERDICT: FAIL\n缺错误处理"})
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        r.tick()   # changes_requested→dispatched（返工路径）
        assert L.get_task(t)["status"] == "dispatched"
        fb2 = r.rework_prompt_extra(t)
        assert "缺错误处理" in fb2, "返工意见必须可注入 prompt"
        ok("1 changes_requested→dispatched 返工 + 评审意见注入 prompt")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_rework_cap():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L, {"max_reworks": 1})
        a1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        a2 = L.create_attempt(t, dispatch_id=f"{t}:a2",
                              supersedes_attempt_id=a1)
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        r.tick()
        task = L.get_task(t)
        assert task["status"] == "blocked"
        assert task["blocked_reason"] == "reworks_exhausted"
        assert notes and "返工达上限" in notes[0]
        ok("2 自动返工封顶：超限→blocked(reworks_exhausted)+通知人工")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_attempts_cap():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L, {"max_attempts": 2})
        L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.create_attempt(t, dispatch_id=f"{t}:a2")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "failed", actor_type="dispatcher")
        r.tick()
        assert L.get_task(t)["status"] == "blocked"
        assert L.get_task(t)["blocked_reason"] == "attempts_exhausted"
        ok("3 attempt 总数封顶：超限 blocked(attempts_exhausted)")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_running_task():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w', status='running', version=2"
                       " WHERE attempt_id=?", (aid,))
        fb.sessions["s1"] = {"busy": True, "did": f"{t}:a1",
                             "ws": {"ws_id": "w", "path": "/wt", "branch": "b"}}
        fb.safety_out = "clean"
        result = r.cancel_task(t, reason="plan_changed", actor="human")
        att = L.get_attempt(aid)
        assert fb.aborted == ["s1"], "协议中断必须调用"
        assert att["status"] == "cancelled"
        assert result == "cancelled"
        snap = L.conn.execute("SELECT 1 FROM artifacts WHERE attempt_id=?"
                              " AND kind='cancel_safety_snapshot'",
                              (aid,)).fetchone()
        assert snap, "取消后必须有安全检查快照留证"
        ok("4 cancel 协议：abort→前台确认→安全检查→cancelled+快照")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_quarantine():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w', status='running', version=2"
                       " WHERE attempt_id=?", (aid,))
        fb.sessions["s1"] = {"busy": True, "did": f"{t}:a1",
                             "ws": {"ws_id": "w", "path": "/wt", "branch": "b"}}
        fb.safety_out = "?? index.lock\nMID-MERGE"   # 双重异常
        st = r.cancel_attempt(aid, reason="user_request")
        assert st == "cancelled_with_recovery_required"
        assert L.get_attempt(aid)["status"] == "cancelled_with_recovery_required"
        assert notes and "已隔离" in notes[0]
        ok("5 安全异常→cancelled_with_recovery_required+quarantine 通知")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_pending_direct():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        L.transition_task(t, "pending", actor_type="planner")
        assert r.cancel_task(t, reason="user_request") == "cancelled"
        assert L.get_task(t)["status"] == "cancelled"
        ok("6 未派出任务 cancel=直接 cancelled（不走协议）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_rework_flow()
    test_rework_cap()
    test_attempts_cap()
    test_cancel_running_task()
    test_cancel_quarantine()
    test_cancel_pending_direct()
    print(f"\nE2.5 retry/cancel 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
