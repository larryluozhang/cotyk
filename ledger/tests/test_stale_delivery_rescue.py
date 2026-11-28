"""G15-LLM-A stale-delivery 单测：stale attempt 重交付检测 + reviewing 卡点显式化。

场景（2026-11-23 实证）：worker 正常交付，但交付落在调度器重启窗口——
attempt 被标 stale，recover() 不再监控，任务永远 pending、MR 永不出现在
inbox。本测覆盖：
- stale attempt 分支出现新提交 → recover() 复活任务回 pending（重交付检测）
- 复活幂等：同分支 tip 不重复触发（rescued_head 记录）
- stale attempt 无新提交 → 不复活（stale 语义保持）
- reviewing 任务缺前置（worktree/head/门禁结果）→ hold_reasons 显式可见

运行：cd task-ledger && python3 tests/test_stale_delivery_rescue.py
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa
from ledger.gates import GateRunner  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class MonBridge:
    """可控 bridge：worktree 快照/异常都可编排。"""

    def __init__(self):
        self.snap = {"commits_ahead": 0, "dirty": False, "untracked": [],
                     "files": [], "base": "sha0", "branch": "b1", "path": "/wt"}
        self.fail = False
        self.calls = []          # 诊断：记录 get_worktree 调用

    def busy(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return False

    def get_worktree(self, sid):
        self.calls.append(("get_worktree", sid))
        if self.fail:
            raise ConnectionError("bridge down")
        return dict(self.snap)

    def session_info(self, sid):
        self.calls.append(("session_info", sid))
        if self.fail:
            raise ConnectionError("bridge down")
        return {"busy": False, "metadata": {"worktree_path": "/wt"}}

    def find_by_dispatch_id(self, did):
        return None


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="stale-dlv-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = MonBridge()
    notes = []
    d = Dispatcher(L, {"h": fb}, notify=lambda t: notes.append(t))
    # 直接调 recover() 的测试须先认领调度器租约——生产路径 tick() 开头
    # guard_scheduler() 已做，绕过 tick 直调 recover 时 _sa/_st 的
    # fencing 校验（T14 防双写）需要活跃租约才放行状态写入。
    assert d.session_allocator.guard_scheduler()
    return tmp, L, fb, d, notes


def mk_stale_delivered(d, L, fb):
    """造一个 stale 且分支有新提交的 attempt（交付落在重启窗口的残留）。

    host_id 置空模拟旧数据：真实事故里 stale attempt 的 host_id 经常未
    回填，_branch_has_commits 须能从合同 host 回退取到 bridge。
    """
    t = L.create_task("T", json.dumps({
        "repo": "/r", "prompt": "p", "host": "h"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.transition_attempt(aid, "suspected", actor_type="system", actor_id="monitor",
                         payload={"reason": "attempt_silent"})
    L.transition_attempt(aid, "lost", actor_type="system", actor_id="monitor",
                         payload={"reason": "attempt_silent"})
    L.transition_attempt(aid, "stale", actor_type="human", actor_id="app",
                         payload={"action": "redispatch"})
    L.transition_task(t, "failed", actor_type="dispatcher",
                      payload={"reason": "attempt_silent"})
    # host_id 置空 + session_key 回填：真实事故里 stale attempt 的 host_id
    # 经常未回填、但会话存在（get_worktree 仍可达）；_branch_has_commits
    # 须能从合同 host 回退取到 bridge 才能检测到分支新提交
    L.conn.execute(
        "UPDATE attempts SET host_id='', session_key='s1' WHERE attempt_id=?",
        (aid,))
    return t, aid


def test_recover_rescues_stale_delivery():
    """stale attempt 分支有新提交 → recover() 复活任务回 pending。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "2\n")   # 分支 2 提交
    try:
        t, aid = mk_stale_delivered(d, L, fb)
        d.recover()
        task = L.get_task(t)
        assert task["status"] == "pending", \
            f"应复活回 pending 走重派收卷: {task['status']}"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='stale_delivery_rescued'"
            " AND payload_json LIKE ?", (f"%{aid}%",)).fetchone()
        assert ev, "应记 stale_delivery_rescued 事件"
        assert any("重交付" in n for n in notes), "应发重交付复活通知"
        ok("stale 分支有新提交→recover() 复活回 pending，记 stale_delivery_rescued")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recover_no_rescue_without_commits():
    """stale attempt 无新提交 → 不复活（stale 语义保持，保守方向）。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n")   # 分支 0 提交
    try:
        t, aid = mk_stale_delivered(d, L, fb)
        d.recover()
        assert L.get_task(t)["status"] == "failed", \
            f"无提交不得复活: {L.get_task(t)['status']}"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='stale_delivery_rescued'"
            " LIMIT 1").fetchone()
        assert not ev, "无提交不得触发重交付事件"
        ok("stale 无提交→维持原状（保守，不复活）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recover_rescue_idempotent_per_head():
    """同一分支 tip 只复活一次（rescued_head 幂等）；分支前进才再触发。"""
    tmp, L, fb, d, notes = fresh()
    heads = iter(["h1", "h1", "h2"])       # 收卷写 rescued_head=h1；再查仍 h1
    def ssh(host, cmd):
        if "rev-parse HEAD" in cmd:
            return (0, f"{next(heads)}\n")
        return (0, "2\n")                   # rev-list 分支 2 提交
    d._ssh = d.monitor._ssh = ssh
    try:
        t, aid = mk_stale_delivered(d, L, fb)
        d.recover()
        assert L.get_task(t)["status"] == "pending"
        # 复活后 attempt 是 launching（recover 已转），CAS 直改模拟收卷完成
        # （launching→completed 非合法状态迁移，收卷路径不走状态机；生产由
        # _complete_attempt 写 rescued_head）
        assert L.get_attempt(aid)["status"] == "launching"
        L.conn.execute(
            "UPDATE attempts SET status='completed', version=version+1,"
            " exit_reason=? WHERE attempt_id=?",
            (json.dumps({"rescued_head": "h1"}), aid))
        # 再次 recover：rescued_head=h1 已记录，不得再写事件
        before = L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE event_type="
            "'stale_delivery_rescued'").fetchone()["c"]
        d.recover()
        after = L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE event_type="
            "'stale_delivery_rescued'").fetchone()["c"]
        assert after == before, "同 tip 重复 recover 不得重复触发复活"
        ok("rescued_head 幂等：同分支 tip 不重复复活")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_restart_window_redelivery_auto_flow():
    """验收：模拟调度器重启窗口交付——stale attempt 新提交自动走完收卷。

    stale →（recover 重交付检测）→ launching/pending → 重派续窗口 →
    worker busy→idle → completed → reviewing。无人工介入。
    """
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "2\n")   # 分支持续有提交
    try:
        t, aid = mk_stale_delivered(d, L, fb)
        # 1) recover() 检测到 stale attempt 分支新提交 → 复活
        d.recover()
        assert L.get_task(t)["status"] == "pending", L.get_task(t)["status"]
        assert L.get_attempt(aid)["status"] == "launching"
        # 2) 重派：复用复活的 attempt 续窗口（allocator REUSE 既有会话）
        fb.session_info = lambda sid: {"busy": False, "metadata": {
            "resolved_backend": "claude", "backend": "claude",
            "host_id": "h", "worktree_path": "/wt"}}
        fb.fail = False
        L.conn.execute(
            "UPDATE attempts SET host_id='h', session_key='s1'"
            " WHERE attempt_id=?", (aid,))
        fb.snap["commits_ahead"] = 2
        d._dispatch(t)
        assert L.get_task(t)["status"] == "running", L.get_task(t)["status"]
        assert L.get_attempt(aid)["status"] == "running"
        # 3) worker busy→idle 翻转 → 收卷
        d._seen_busy.add(aid)
        d._watch()
        att = L.get_attempt(aid)
        assert att["status"] == "completed", att["status"]
        assert L.get_task(t)["status"] == "reviewing", L.get_task(t)["status"]
        ok("模拟重启窗口交付：stale 新提交自动走完收卷进 reviewing，无人工介入")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_reviewing_hold_reasons_visible():
    """reviewing 卡点显式化：缺 G0 前置（无 worktree/无结果）→ 状态可见。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", json.dumps({
            "repo": "/r", "prompt": "p", "host": "h", "gates": ["G0"]}))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_attempt(aid, "launching", actor_type="dispatcher")
        L.transition_attempt(aid, "running", actor_type="dispatcher")
        L.transition_task(t, "dispatched", actor_type="dispatcher")
        L.transition_task(t, "running", actor_type="dispatcher")
        L.transition_attempt(aid, "completed", actor_type="dispatcher")
        L.transition_task(t, "reviewing", actor_type="dispatcher")
        # bridge 拿不到 worktree（get_worktree 抛错）→ 解析链全空
        fb.fail = True
        gr = GateRunner(L, {"h": fb}, notify=lambda x: None)
        reasons = gr.reviewing_hold_reasons(t)
        assert reasons, "reviewing 卡住时必须给出显式卡点（不得静默空）"
        assert any("worktree" in r or "head" in r for r in reasons), \
            f"应指出缺 worktree/head 前置: {reasons}"
        ok(f"reviewing 卡点可见: {reasons}")
        # 补上 worktree + head，但仍无门禁结果 → gate_missing 可见
        fb.fail = False
        gr2 = GateRunner(L, {"h": fb}, notify=lambda x: None)
        gr2.ssh = lambda host, cmd: (0, "abc123\n")
        L.conn.execute(
            "UPDATE attempts SET session_key='s1' WHERE attempt_id=?", (aid,))
        reasons2 = gr2.reviewing_hold_reasons(t)
        assert any("G0" in r for r in reasons2), \
            f"应指出 G0 门禁结果缺失: {reasons2}"
        ok(f"缺门禁结果可见: {reasons2}")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_reviewing_no_hold_when_advancing():
    """attempt 未 completed 时也有显式卡点（不静默）。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", json.dumps({
            "repo": "/r", "prompt": "p", "host": "h"}))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_attempt(aid, "launching", actor_type="dispatcher")
        L.transition_attempt(aid, "running", actor_type="dispatcher")
        L.transition_task(t, "dispatched", actor_type="dispatcher")
        L.transition_task(t, "running", actor_type="dispatcher")
        L.transition_task(t, "reviewing", actor_type="dispatcher")   # attempt 仍 running
        gr = GateRunner(L, {"h": fb}, notify=lambda x: None)
        reasons = gr.reviewing_hold_reasons(t)
        assert any("attempt_not_completed" in r for r in reasons), \
            f"应指出收卷未完成: {reasons}"
        ok(f"attempt 未 completed 卡点可见: {reasons}")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_recover_rescues_stale_delivery()
    test_recover_no_rescue_without_commits()
    test_recover_rescue_idempotent_per_head()
    test_restart_window_redelivery_auto_flow()
    test_reviewing_hold_reasons_visible()
    test_reviewing_no_hold_when_advancing()
    print(f"\nstale-delivery 单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
