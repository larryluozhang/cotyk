"""E2.3 Monitor 测试：租约续期/快照差分/硬截止/静默超时/落点安全。

运行：cd task-ledger && python3 tests/test_monitor_e2_3.py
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

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class MonBridge:
    """可控 bridge：busy/快照/异常都可编排。"""

    def __init__(self):
        self.busy_map = {}
        self.snap = {"commits_ahead": 0, "dirty": False, "untracked": [],
                     "files": [], "base": "sha0", "branch": "b1", "path": "/wt"}
        self.fail = False          # 模拟 bridge 不可达
        self.lease_calls = 0

    def busy(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return self.busy_map.get(sid, False)

    def get_worktree(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return dict(self.snap)

    def touch_lease(self, *a, **k):
        self.lease_calls += 1

    def find_by_dispatch_id(self, did):
        return None


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="monitor-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = MonBridge()
    notes = []
    d = Dispatcher(L, {"h": fb}, notify=lambda t: notes.append(t))
    return tmp, L, fb, d, notes


def mk_running(d, L, fb, deadline_min=120, silent_min=30):
    import datetime as dt
    t = L.create_task("T", json.dumps({
        "repo": "/r", "prompt": "p", "host": "h",
        "deadline_minutes": deadline_min, "max_silent_minutes": silent_min}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    deadline = dt.datetime.fromtimestamp(
        time.time() + deadline_min * 60, dt.timezone.utc).isoformat()
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='running', version=2, deadline_at=?"
                   " WHERE attempt_id=?", (deadline, aid))
    fb.busy_map["s1"] = True
    return t, aid


def test_lease_and_snapshot():
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb)
        now = time.time()
        d.monitor.tick(now)
        att = L.get_attempt(aid)
        assert att["lease_until"], "busy 应续租"
        n1 = L.conn.execute("SELECT COUNT(*) c FROM artifacts").fetchone()["c"]
        assert n1 == 1, "首次快照应入账"
        d.monitor.tick(now + 10)   # 快照无变化：不写第二条
        n2 = L.conn.execute("SELECT COUNT(*) c FROM artifacts").fetchone()["c"]
        assert n2 == 1, "快照未变化不得重复入账"
        fb.snap["commits_ahead"] = 1   # 有进展：新快照
        d.monitor.tick(now + 20)
        n3 = L.conn.execute("SELECT COUNT(*) c FROM artifacts").fetchone()["c"]
        assert n3 == 2
        ok("1 租约续期 + 快照差分（变化才入账）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_down_no_lease():
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb)
        fb.fail = True
        d.monitor.tick(time.time())
        assert L.get_attempt(aid)["lease_until"] is None, "bridge 挂了不得续租"
        ok("2 bridge 不可达：不续租（租约会自然过期→恢复流程）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_deadline():
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, deadline_min=0)  # 立即过期
        d.session_allocator.guard_scheduler()   # 先拿调度器租约
        d.monitor.tick(time.time())
        att = L.get_attempt(aid)
        assert att["status"] == "lost" and "attempt_timeout" in att["exit_reason"]
        task = L.get_task(t)
        assert task["status"] == "blocked"
        assert task["blocked_reason"] == "attempt_timeout"
        assert notes and "attempt_timeout" in notes[0]
        ok("3 硬截止：suspected→lost(timeout)+task blocked+通知，不动 worktree")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_silent():
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)  # ~0.06s 上限
        now = time.time()
        d.session_allocator.guard_scheduler()   # 先拿调度器租约
        d.monitor.tick(now)
        d.monitor.tick(now + 1)   # 1s 无变化 >> 上限
        att = L.get_attempt(aid)
        assert att["status"] == "lost" and "attempt_silent" in att["exit_reason"]
        assert L.get_task(t)["blocked_reason"] == "attempt_silent"
        d.monitor.tick(now + 2)   # 已落点不得重复通知
        assert sum(1 for n in notes if "attempt_silent" in n) == 1
        ok("4 静默超时：busy 无进展→落点+单次通知（防重复）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_progress_resets_silent():
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.05)
        now = time.time()
        d.monitor.tick(now)
        fb.snap["dirty"] = True          # 有变化 → 静默计时重置
        d.monitor.tick(now + 1)
        att = L.get_attempt(aid)
        assert att["status"] == "running", f"有进展不应被判静默: {att['status']}"
        ok("5 快照有变化→静默计时重置（不误判正常长任务）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_lease_and_snapshot()
    test_bridge_down_no_lease()
    test_deadline()
    test_silent()
    test_progress_resets_silent()
    print(f"\nE2.3 monitor 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
