"""FIX-40 单测：attempt_silent 抢救式回收。

- 有提交+静默 → 不判 lost，记 attempt_silent_rescued，转 completed 走门禁
- 无提交+静默 → 维持 lost 原判（确定性 git 事实，不引入模型判断）

运行：cd task-ledger && python3 tests/test_fix40_silent_rescue.py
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
        self.fail = False

    def busy(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return self.busy_map.get(sid, False)

    def get_worktree(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return dict(self.snap)

    def touch_lease(self, *a, **k):
        pass

    def find_by_dispatch_id(self, did):
        return None


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="fix40-test-"))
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


def test_silent_rescued_when_branch_has_commits():
    """FIX-40：有提交+静默 → 不判 lost，转 completed 走门禁（MIG-2 场景）。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "3\n")  # 分支相对基线 3 提交
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.session_allocator.guard_scheduler()   # 先拿调度器租约
        d.monitor.tick(now)
        d.monitor.tick(now + 1)   # 静默超上限，但分支有提交
        att = L.get_attempt(aid)
        assert att["status"] == "completed", f"应抢救为 completed: {att['status']}"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt_silent_rescued'"
            " AND payload_json LIKE ?",
            (f"%{aid}%",)).fetchone()
        assert ev, "应记 attempt_silent_rescued 事件"
        task = L.get_task(t)
        assert task["status"] == "reviewing", \
            f"应走 completed→reviewing 门禁路径: {task['status']}"
        assert task["blocked_reason"] != "attempt_silent"
        assert any("抢救" in n for n in notes), "应发抢救通知"
        ok("FIX-40 静默+有提交→rescued：复用累计交付走门禁，记 attempt_silent_rescued")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_silent_lost_when_no_commits():
    """FIX-40：无提交+静默 → 维持 lost 原判（确定性，不引入模型判断）。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n")  # 分支 0 提交
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.session_allocator.guard_scheduler()   # 先拿调度器租约
        d.monitor.tick(now)
        d.monitor.tick(now + 1)
        att = L.get_attempt(aid)
        assert att["status"] == "lost" and "attempt_silent" in att["exit_reason"]
        assert L.get_task(t)["blocked_reason"] == "attempt_silent"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt_silent_rescued'"
            " LIMIT 1").fetchone()
        assert not ev, "无提交不得触发抢救事件"
        ok("FIX-40 静默+无提交→维持 lost 原判")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_silent_rescued_when_branch_has_commits()
    test_silent_lost_when_no_commits()
    print(f"\nFIX-40 单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
