"""FIX-18 缺口2 验收：G 门禁失败 → changes_requested → 自动续派不断链。

回归背景（2026-11-18 实证，FIX-14/15 卡 30 分钟）：
- 旧实现对终态 attempt 也调 ensure_session(inspect)，桥重启后探活返回
  BLOCK/RECONCILE → _maybe_rework 静默 return，changes_requested 永不续派；
- 非终态 attempt 被跳过时也无任何事件/通知，静默不可见。

断言：
1. G-fail → changes_requested → retry.tick 后任务自动转 dispatched（事件链闭合）；
2. 评审意见落 artifacts（rework_feedback），供新 attempt prompt 注入；
3. 非终态 attempt + 分配器 BLOCK → 不返工，但写 task.rework_skipped 事件并通知一次，
   重复 tick 不刷屏（幂等）。

运行：python3 -m unittest ledger.tests.test_fix18_rework_redispatch -q
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.retry import RetryManager


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


class BlockAllocator:
    """stub：任何 ensure_session 都返回 BLOCK（模拟桥重启后探活失联）。

    reject-feedback-01 之后 retry.py 依赖 transition_task_guarded；
    测试语义是"探活 BLOCK"，guarded 转换直通裸 transition_task 即可。"""

    def __init__(self, ledger=None):
        self._ledger = ledger

    def transition_task_guarded(self, task_id, to, **kw):
        return self._ledger.transition_task(task_id, to, **kw)

    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self._ledger.transition_attempt(attempt_id, to, **kw)

    class _Result:
        decision = "BLOCK"
        reason_code = "STALE_SCHEDULER"

        def __init__(self):
            self.binding = {}

    def ensure_session(self, task, attempt, *, operation="allocate"):
        return self._Result()


def make_changes_requested_task(L: Ledger, *, attempt_status="completed") -> str:
    contract = json.dumps({"repo": "/tmp/repo", "prompt": "p",
                           "backend": "claude", "host": "mac",
                           "gates": ["G0"], "g0_command": "true"})
    tid = L.create_task("fix18", contract)
    L.transition_task(tid, "pending", actor_type="human")
    aid = L.create_attempt(tid, backend="claude", dispatch_id=f"{tid}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    if attempt_status != "running":
        L.transition_attempt(aid, attempt_status, actor_type="dispatcher")
    L.transition_task(tid, "dispatched", actor_type="dispatcher")
    L.transition_task(tid, "running", actor_type="dispatcher")
    L.transition_task(tid, "reviewing", actor_type="dispatcher")
    L.record_validation(attempt_id=aid, gate="G0", status="failed",
                        subject_sha=aid, evaluator_type="script",
                        evaluator_id="gate-runner", idempotency_key=f"{aid}:G0:1",
                        evidence={"output_tail": "assertion failed"})
    L.transition_task(tid, "changes_requested", actor_type="dispatcher")
    return tid


class ReworkRedispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.notes: list[str] = []

    def _retry(self, allocator=None) -> RetryManager:
        return RetryManager(self.L, bridges={}, notify=self.notes.append,
                            session_allocator=allocator or BlockAllocator(self.L))

    def test_g_fail_to_changes_requested_auto_redispatch(self):
        tid = make_changes_requested_task(self.L)
        self._retry().tick()
        self.assertEqual(self.L.get_task(tid)["status"], "dispatched")
        # 评审意见已落 artifacts（新 attempt 派单时注入 prompt 的数据源）
        row = self.L.conn.execute(
            "SELECT kind FROM artifacts WHERE task_id=? AND kind='rework_feedback'",
            (tid,)).fetchone()
        self.assertIsNotNone(row)

    def test_nonterminal_attempt_block_is_visible_not_silent(self):
        tid = make_changes_requested_task(self.L, attempt_status="running")
        retry = self._retry()
        retry.tick()
        self.assertEqual(self.L.get_task(tid)["status"], "changes_requested")
        events = self.L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.rework_skipped'",
            (tid,)).fetchone()["c"]
        self.assertEqual(events, 1)
        self.assertEqual(len(self.notes), 1)
        retry.tick()
        events = self.L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.rework_skipped'",
            (tid,)).fetchone()["c"]
        self.assertEqual(events, 1)
        self.assertEqual(len(self.notes), 1)

    def test_terminal_attempt_does_not_touch_allocator(self):
        """终态 attempt（如 G 失败时已完成）返工完全不依赖旧会话探活。"""

        class Boom:
            def ensure_session(self, *a, **kw):
                raise AssertionError("terminal attempt must not probe session")

            def transition_task_guarded(self, task_id, to, **kw):
                return self.__class__  # placeholder, rebound below

        tid = make_changes_requested_task(self.L)
        boom = Boom()
        boom.transition_task_guarded = lambda tid_, to, **kw: \
            self.L.transition_task(tid_, to, **kw)
        self._retry(boom).tick()
        self.assertEqual(self.L.get_task(tid)["status"], "dispatched")


if __name__ == "__main__":
    unittest.main()
