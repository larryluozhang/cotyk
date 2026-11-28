"""2026-11-28 锁风暴根治单测（任务书 #5）：

- 终态任务（merged/cancelled）的 stale attempts 被扫描跳过：零 ssh 调用
- 增量游标正确性：第二 tick 只扫新增/变化的 stale，不重复扫旧行；
  full_scan=True 手动全量兜底
- 复活路径不持锁：ssh 探测期间无 sqlite 写事务（假 ssh_runner 断言
  conn.in_transaction 边界）
- stale→launching 非法迁移前置拦截：不打 ⚠️ notify（降级 debug）

运行：cd task-ledger && python3 tests/test_stale_recover_hardening.py
"""
import json
import logging
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class ProbeBridge:
    def busy(self, sid):
        return False

    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "b1"}

    def session_info(self, sid):
        return {"busy": False, "metadata": {"worktree_path": "/wt"}}

    def find_by_dispatch_id(self, did):
        return None


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="stale-harden-test-"))
    L = Ledger(tmp / "ledger.db")
    notes = []
    d = Dispatcher(L, {"h": ProbeBridge()}, notify=lambda t: notes.append(t))
    assert d.session_allocator.guard_scheduler()
    return tmp, L, d, notes


_SEQ = [0]


def mk_stale(L, task_status="failed", host_id="h", session_key="s1"):
    """造一个 stale attempt，母任务落在指定状态。"""
    _SEQ[0] += 1
    t = L.create_task(f"T-{_SEQ[0]}", json.dumps({
        "repo": "/r", "prompt": f"p-{_SEQ[0]}", "host": "h"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.transition_attempt(aid, "suspected", actor_type="system",
                         actor_id="monitor", payload={"reason": "x"})
    L.transition_attempt(aid, "lost", actor_type="system",
                         actor_id="monitor", payload={"reason": "x"})
    L.transition_attempt(aid, "stale", actor_type="human", actor_id="app",
                         payload={"action": "redispatch"})
    L.conn.execute(
        "UPDATE attempts SET host_id=?, session_key=? WHERE attempt_id=?",
        (host_id, session_key, aid))
    # 母任务落到目标状态
    if task_status == "failed":
        L.transition_task(t, "failed", actor_type="dispatcher",
                          payload={"reason": "x"})
    elif task_status == "merged":
        L.transition_task(t, "reviewing", actor_type="dispatcher")
        L.transition_task(t, "awaiting_merge", actor_type="dispatcher")
        L.transition_task(t, "merged", actor_type="dispatcher")
    elif task_status == "cancelled":
        L.transition_task(t, "failed", actor_type="dispatcher",
                          payload={"reason": "x"})
        L.transition_task(t, "cancelled", actor_type="human", actor_id="app")
    return t, aid


class SshSpy:
    """假 ssh_runner：记录调用次数与调用时的事务状态。"""

    def __init__(self, conn, rc_out=(0, "2\n")):
        self.conn = conn
        self.calls = []
        self.in_tx_at_call = []
        self.rc_out = rc_out

    def __call__(self, host, cmd):
        self.calls.append((host, cmd))
        self.in_tx_at_call.append(self.conn.in_transaction)
        return self.rc_out


def test_terminal_task_stale_skipped_zero_ssh():
    """30 个终态任务（merged/cancelled）的 stale attempts：recover 阶段
    零 ssh 调用、零复活、零 ⚠️ notify。"""
    tmp, L, d, notes = fresh()
    spy = SshSpy(L.conn)
    d._ssh = d.monitor._ssh = spy
    try:
        for i in range(15):
            mk_stale(L, task_status="merged")
        for i in range(15):
            mk_stale(L, task_status="cancelled")
        d.recover()
        assert len(spy.calls) == 0, \
            f"终态任务 stale 不得触发 ssh 探测: {len(spy.calls)} 次"
        assert not any("重交付" in n for n in notes), "不得发复活通知"
        assert not any(n.startswith("⚠️") for n in notes), \
            f"不得打 ⚠️ 告警: {notes}"
        ok("30 个终态任务 stale：零 ssh 调用、零复活、零 ⚠️")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_incremental_cursor_scans_only_new():
    """增量游标：第一 tick 扫存量，第二 tick 零候选；新增 stale 后第三
    tick 只扫新行。"""
    tmp, L, d, notes = fresh()
    spy = SshSpy(L.conn, rc_out=(0, "0\n"))   # 分支无提交：探测但不复活
    d._ssh = d.monitor._ssh = spy
    try:
        t1, a1 = mk_stale(L, task_status="failed")
        d.recover()
        assert len(spy.calls) == 1, f"首 tick 应探测 1 条: {len(spy.calls)}"
        # 第二 tick：无新增 stale → 零 ssh
        d.recover()
        assert len(spy.calls) == 1, \
            f"增量游标下第二 tick 不得重复扫旧行: {len(spy.calls)}"
        # 新增一条 stale → 第三 tick 只扫新行
        t2, a2 = mk_stale(L, task_status="failed")
        d.recover()
        assert len(spy.calls) == 2, \
            f"新增 stale 后第三 tick 只扫新行: {len(spy.calls)}"
        ok("增量游标：首扫存量→次 tick 零候选→只扫新增")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_full_scan_manual_entry():
    """手动全量入口：full_scan=True 无视游标重扫全部 stale。"""
    tmp, L, d, notes = fresh()
    spy = SshSpy(L.conn, rc_out=(0, "0\n"))
    d._ssh = d.monitor._ssh = spy
    try:
        mk_stale(L, task_status="failed")
        d.recover()                      # 增量首扫：1 次
        assert len(spy.calls) == 1
        d.recover()                      # 增量次扫：0 次新
        assert len(spy.calls) == 1
        d.recover(full_scan=True)        # 手动全量：重扫存量
        assert len(spy.calls) == 2, \
            f"full_scan 应重扫存量: {len(spy.calls)}"
        ok("full_scan=True 手动全量兜底入口")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_rescue_holds_no_write_tx_during_ssh():
    """复活路径不持锁：ssh 探测期间 conn.in_transaction 必须为 False；
    命中后复活写入在短事务内完成。"""
    tmp, L, d, notes = fresh()
    spy = SshSpy(L.conn, rc_out=(0, "2\n"))   # 分支有提交 → 复活
    d._ssh = d.monitor._ssh = spy
    try:
        t, aid = mk_stale(L, task_status="failed")
        d.recover()
        assert len(spy.calls) == 1, f"应探测 1 次: {len(spy.calls)}"
        assert spy.in_tx_at_call == [False], \
            f"ssh 探测期间不得持有写事务: {spy.in_tx_at_call}"
        assert L.get_attempt(aid)["status"] == "launching", \
            "命中后复活写入应完成"
        assert L.get_task(t)["status"] == "pending"
        ok("ssh 探测零写事务；命中后短事务复活写入")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_illegal_transition_precheck_no_warn():
    """状态机非法迁移前置拦截：stale→launching 不在白名单时（模拟：
    临时把 ATTEMPT_TRANSITIONS 改掉）跳过且不打 ⚠️。"""
    import ledger.core as core
    tmp, L, d, notes = fresh()
    spy = SshSpy(L.conn, rc_out=(0, "2\n"))
    d._ssh = d.monitor._ssh = spy
    saved = core.ATTEMPT_TRANSITIONS["stale"]
    try:
        core.ATTEMPT_TRANSITIONS["stale"] = set()   # 模拟非法
        t, aid = mk_stale(L, task_status="failed")
        d.recover()
        assert len(spy.calls) == 0, \
            "非法迁移应在前置检查拦截，不进入 ssh 探测"
        assert not any(n.startswith("⚠️") for n in notes), \
            f"非法迁移不得打 ⚠️: {notes}"
        assert L.get_attempt(aid)["status"] == "stale"
        ok("stale→launching 非法时前置拦截，零 ssh 零 ⚠️")
    finally:
        core.ATTEMPT_TRANSITIONS["stale"] = saved
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_terminal_task_stale_skipped_zero_ssh()
    test_incremental_cursor_scans_only_new()
    test_full_scan_manual_entry()
    test_rescue_holds_no_write_tx_during_ssh()
    test_illegal_transition_precheck_no_warn()
    print(f"\nstale-recover 锁风暴根治单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
