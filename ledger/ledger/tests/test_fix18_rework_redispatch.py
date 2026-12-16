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


class RedispatchNoteReplayTest(unittest.TestCase):
    """FIX-NOTE-REPLAY：人工重派附言必须进新工人的 prompt。

    实证（bf501895，2026-12-08）：连续三次 redispatch 都没带附言，工人只
    看到原合同，于是反复交同一个旧 head——人工想说「先 rebase 到当前 main」
    却没有通道。这里锁定：附言落事件 → 读回 → 拼进 prompt 首部。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.tid = make_changes_requested_task(self.L)
        self.retry = RetryManager(self.L, bridges={}, notify=lambda m: None,
                                  session_allocator=BlockAllocator(self.L))

    def _redispatch(self, note, action="redispatch"):
        """记一条重派事件。状态机不允许重复 pending→pending，故先确保
        任务处于重派前置态（changes_requested）。"""
        if self.L.get_task(self.tid)["status"] == "pending":
            # 走一轮 dispatched→running→reviewing→changes_requested
            for nxt in ("dispatched", "running", "reviewing",
                        "changes_requested"):
                self.L.transition_task(self.tid, nxt, actor_type="dispatcher")
        self.L.transition_task(self.tid, "pending", actor_type="human",
                               actor_id="app",
                               event_type="task.redispatched"
                               if action == "redispatch" else "task.takeover",
                               payload={"action": action,
                                        **({"note": note} if note else {})})

    def test_note_round_trip_and_injection(self):
        self._redispatch("请先 rebase 到当前 main，再重跑 G0")
        self.assertEqual(
            self.retry.last_redispatch_note(self.tid),
            "请先 rebase 到当前 main，再重跑 G0")
        extra = self.retry.rework_prompt_extra(self.tid)
        self.assertIn("【人工重派指令·优先执行】", extra)
        self.assertIn("请先 rebase 到当前 main", extra)

    def test_note_absent_does_not_add_noise(self):
        self._redispatch(None)
        self.assertEqual(self.retry.last_redispatch_note(self.tid), "")
        self.assertNotIn("人工重派指令", self.retry.rework_prompt_extra(self.tid))

    def test_latest_note_wins(self):
        """只取最近一条：旧附言描述的现场可能早已不成立。"""
        self._redispatch("旧指令：先 rebase")
        self._redispatch("新指令：直接重跑 G0 即可")
        self.assertEqual(self.retry.last_redispatch_note(self.tid),
                         "新指令：直接重跑 G0 即可")
        extra = self.retry.rework_prompt_extra(self.tid)
        self.assertIn("新指令", extra)
        self.assertNotIn("旧指令", extra)

    def test_takeover_note_also_replayed(self):
        self._redispatch("接管后先看 candidate 分支", action="takeover")
        self.assertIn("candidate 分支",
                      self.retry.rework_prompt_extra(self.tid))

    def test_rework_feedback_and_note_coexist(self):
        """返工意见与人工附言是两件事，都要给到工人。"""
        self.L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
            " uri, meta_json, created_at) VALUES"
            " ('a1', ?, NULL, 'rework_feedback', '', ?, datetime('now'))",
            (self.tid, json.dumps({"comments": ["G0 断言失败"]})))
        self.L.conn.commit()
        self._redispatch("补齐依赖后重跑")
        extra = self.retry.rework_prompt_extra(self.tid)
        self.assertIn("G0 断言失败", extra)
        self.assertIn("补齐依赖后重跑", extra)


if __name__ == "__main__":
    unittest.main()
