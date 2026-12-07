"""E2.4 GateRunner 测试：门禁编排/SHA 绑定/error≠failed/G2 异源裁决/聚合。

运行：cd task-ledger && python3 tests/test_gates_e2_4.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.gates import GateRunner  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeJudgeBridge:
    """评判 bridge：send_prompt 后 busy→闲，last_text 返回预设裁决。"""

    def __init__(self, verdict_text):
        self.verdict_text = verdict_text
        self.busy_map = {}
        self.created = 0

    def create_plain_session(self, cwd):
        self.created += 1
        return f"j{self.created}"

    def _create_session(self, request):
        # session_allocator._create_session 契约：返回 session_id（falsy→
        # CREATE_RESPONSE_UNKNOWN）。FakeJudgeBridge 无真会话，返回桩 id。
        self.created += 1
        return f"j{self.created}"

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.busy_map[sid] = True

    def busy(self, sid):
        return self.busy_map.get(sid, False)

    def finish(self, sid):
        self.busy_map[sid] = False

    def last_text(self, sid, n=30):
        return self.verdict_text

    def delete_session(self, sid):
        pass

    def get_worktree(self, sid):
        return {"path": "/wt", "base": "shaX"}


def fresh(ssh, contract_extra=None, judge=None):
    tmp = Path(tempfile.mkdtemp(prefix="gates-test-"))
    L = Ledger(tmp / "ledger.db")
    notes = []
    bridges = {"h": FakeJudgeBridge("x")}  # 占位，评判键另挂
    if judge:
        bridges["mac:codex"] = judge
    g = GateRunner(L, bridges, notify=lambda t: notes.append(t), ssh_runner=ssh)
    # session_allocator 调度器租约：transition_task_guarded 要求 fencing_token
    # 已获取且租约有效，否则 SchedulerFenced（2026-12-01 基线红）。
    g.session_allocator.guard_scheduler()
    return tmp, L, g, notes


def mk_reviewing(L, contract):
    t = L.create_task("T", json.dumps(contract))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed', version=3, workspace_id='ws1'"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="dispatcher")
    return t, aid


BASE = {"repo": "/r", "prompt": "干活", "host": "h", "target_branch": "main"}


def test_all_pass_to_awaiting_merge():
    def ssh(host, cmd):
        if "diff --name-only" in cmd:            # 先判 diff（命令里也含 rev-parse）
            return 0, "src/main.py\n"
        if "rev-parse main" in cmd:
            return 0, "shaBASE\n"
        if "rev-parse HEAD" in cmd:
            return 0, "shaHEAD\n"
        return 0, "ok"
    tmp, L, g, notes = fresh(ssh)
    try:
        c = dict(BASE, gates=["G0", "G1"], g0_command="make test",
                 allowed_paths=["src/"])
        t, aid = mk_reviewing(L, c)
        g.tick()
        task = L.get_task(t)
        assert task["status"] == "awaiting_merge", task["status"]
        mr = L.conn.execute("SELECT * FROM merge_requests WHERE task_id=?",
                            (t,)).fetchone()
        assert mr["head_sha"] == "shaHEAD" and mr["target_base_sha"] == "shaBASE"
        assert mr["contract_hash"].startswith("sha256:")
        ok("1 全过：awaiting_merge + merge_request 绑 head/base sha")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_failed_to_changes_requested():
    def ssh(host, cmd):
        if "rev-parse" in cmd:
            return 0, "shaHEAD\n"
        return 1, "test exploded"   # G0 命令失败
    tmp, L, g, notes = fresh(ssh)
    try:
        c = dict(BASE, gates=["G0"], g0_command="make test")
        t, aid = mk_reviewing(L, c)
        g.tick()
        assert L.get_task(t)["status"] == "changes_requested"
        row = L.conn.execute("SELECT status FROM validations WHERE gate='G0'"
                             ).fetchone()
        assert row["status"] == "failed"
        ok("2 G0 failed→changes_requested 返工（runner 正常、对象没过）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_error_not_failed():
    def ssh(host, cmd):
        raise ConnectionError("ssh 挂了")   # runner 自身故障 → error
    tmp, L, g, notes = fresh(ssh)
    try:
        c = dict(BASE, gates=["G0"], g0_command="make test")
        t, aid = mk_reviewing(L, c)
        g.tick()
        assert L.get_task(t)["status"] == "reviewing", "error 不得当返工"
        row = L.conn.execute("SELECT status FROM validations").fetchone()
        assert row["status"] == "error"
        ok("3 runner 故障→error 留 reviewing（重跑验收而非重跑 agent）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_sha_binding_invalidates_on_new_commit():
    calls = {"n": 0, "flaky": True}

    def ssh(host, cmd):
        if "rev-parse HEAD" in cmd:
            calls["n"] += 1
            return 0, f"sha{calls['n']}\n"   # 每次调用 head 都变（模拟又提交了）
        if calls["flaky"]:                     # 第一次 runner 故障 → error 留 reviewing
            calls["flaky"] = False
            raise ConnectionError("临时故障")
        return 0, "ok"
    tmp, L, g, notes = fresh(ssh)
    try:
        c = dict(BASE, gates=["G0"], g0_command="true")
        t, aid = mk_reviewing(L, c)
        g.tick()   # sha1：error（runner 故障）→ 留 reviewing
        assert L.get_task(t)["status"] == "reviewing"
        g.tick()   # head 变 sha2 → sha1 的旧结果不匹配，须重新验收
        rows = L.conn.execute(
            "SELECT subject_sha, status FROM validations ORDER BY created_at"
        ).fetchall()
        assert len(rows) == 2 and rows[0]["subject_sha"] != rows[1]["subject_sha"]
        assert rows[1]["status"] == "passed"
        assert L.get_task(t)["status"] == "awaiting_merge"
        ok("4 结果绑 SHA：新提交自动失配并重新验收，聚合只认当前 sha")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_g2_judge():
    judge = FakeJudgeBridge("VERDICT: PASS\n理由：符合合同")

    def ssh(host, cmd):
        if "rev-parse HEAD" in cmd:
            return 0, "shaHEAD\n"
        if "rev-parse main" in cmd:
            return 0, "shaBASE\n"
        return 0, "diff --git a/x b/x"   # diff 抓取
    tmp, L, g, notes = fresh(ssh, judge=judge)
    try:
        c = dict(BASE, gates=["G2"], judge_backend="codex", judge_host="mac")
        t, aid = mk_reviewing(L, c)
        g._await_verdict = lambda bridge, sid: ("PASS", "理由：符合合同（桩）")  # 时序桩
        g.tick()
        row = L.conn.execute("SELECT * FROM validations WHERE gate='G2'"
                             ).fetchone()
        assert row["status"] == "passed" and row["evaluator_type"] == "agent"
        assert row["evaluator_id"] == "codex"
        assert L.get_task(t)["status"] == "awaiting_merge"
        ok("5 G2 异源评判：agent 入账 passed，聚合推进 awaiting_merge")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_all_pass_to_awaiting_merge()
    test_failed_to_changes_requested()
    test_error_not_failed()
    test_sha_binding_invalidates_on_new_commit()
    test_g2_judge()
    print(f"\nE2.4 gates 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
