"""FIX-18 缺口3 验收：分配器 BLOCK 决策可见化。

回归背景（2026-11-18 一晚三次）：ensure_session 返回 BLOCK（QUARANTINE/
NO_AUTHORIZED_CREATE_REASON/STALE_SCHEDULER 等）时任务静默 pending，
无 inbox 项无日志。修复后：BLOCK 统一出口写 session_blocks 表
（task+reason 幂等）+ notify 一次 + /api/v1/inbox kind=session_block 卡。

运行：python3 -m unittest ledger.tests.test_fix18_session_block -q
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.session_allocator import SessionAllocator


class EchoBridge:
    """stub bridge：只够 _route/resolved_target 走通。"""
    def __init__(self):
        self.calls = []

    def session_info(self, sid):
        raise RuntimeError("bridge down")


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


class SessionBlockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.notes: list[str] = []
        contract = json.dumps({"repo": "/tmp/repo", "prompt": "p",
                               "backend": "codex", "host": "mac"})
        self.tid = self.L.create_task("blocked-task", contract)
        self.L.transition_task(self.tid, "pending", actor_type="human")
        aid = self.L.create_attempt(self.tid, backend="codex",
                                    dispatch_id=f"{self.tid}:a1")
        self.att = self.L.get_attempt(aid)

    def _allocator(self) -> SessionAllocator:
        return SessionAllocator(self.L, {"mac:codex": EchoBridge()},
                                scheduler_id="s1", notify=self.notes.append)

    def test_invalid_operation_writes_block_and_notifies_once(self):
        alloc = self._allocator()
        r1 = alloc.ensure_session(self.tid, self.att, operation="bogus")
        self.assertEqual(r1.decision.value, "BLOCK")
        self.assertEqual(r1.reason_code, "INVALID_SESSION_OPERATION")
        rows = self.L.conn.execute(
            "SELECT * FROM session_blocks WHERE task_id=?",
            (self.tid,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.notes, 1 * [self.notes[0]] if self.notes else [])
        self.assertIn("INVALID_SESSION_OPERATION", self.notes[0])
        self.assertIn("建议动作", self.notes[0])
        # 同 task+reason 重复 BLOCK：幂等不重复通知
        alloc.ensure_session(self.tid, self.att, operation="bogus")
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(len(self.L.conn.execute(
            "SELECT * FROM session_blocks WHERE task_id=?",
            (self.tid,)).fetchall()), 1)

    def test_different_reason_notifies_again(self):
        alloc = self._allocator()
        alloc.ensure_session(self.tid, self.att, operation="bogus")
        # 直接写第二个 reason（绕过探活链路，验证幂等键按 reason 区分）
        alloc._block(self.tid, {}, "STALE_SCHEDULER", {"error": "fenced"})
        self.assertEqual(len(self.notes), 2)
        reasons = {r["reason_code"] for r in self.L.conn.execute(
            "SELECT * FROM session_blocks WHERE task_id=?", (self.tid,))}
        self.assertEqual(reasons, {"INVALID_SESSION_OPERATION", "STALE_SCHEDULER"})


if __name__ == "__main__":
    unittest.main()
