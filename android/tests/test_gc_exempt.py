"""GC 豁免测试（纯 stdlib，裸跑：python3 tests/test_gc_exempt.py）。

场景：临时 ledger 库造 merge_requests / attempts / tasks 关联，
验证 can_gc：open MR 引用→False；merged/无 MR→True；
blocked/awaiting_merge 等待人工任务关联→False；终态任务→True。
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bridge"))

from bridge.gc_worktree import can_gc, ledger_exempt  # noqa: E402

SCHEMA = """
CREATE TABLE tasks (
  task_id TEXT PRIMARY KEY,
  status  TEXT NOT NULL
);
CREATE TABLE attempts (
  attempt_id   TEXT PRIMARY KEY,
  task_id      TEXT NOT NULL REFERENCES tasks(task_id),
  workspace_id TEXT
);
CREATE TABLE merge_requests (
  merge_request_id TEXT PRIMARY KEY,
  task_id          TEXT NOT NULL,
  attempt_id       TEXT NOT NULL,
  status           TEXT NOT NULL
);
"""


class GcExemptTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SCHEMA)

    def _task(self, task_id, status):
        self.conn.execute("INSERT INTO tasks VALUES (?,?)", (task_id, status))

    def _attempt(self, attempt_id, task_id, wsid):
        self.conn.execute(
            "INSERT INTO attempts VALUES (?,?,?)", (attempt_id, task_id, wsid))

    def _mr(self, mr_id, task_id, attempt_id, status):
        self.conn.execute(
            "INSERT INTO merge_requests VALUES (?,?,?,?)",
            (mr_id, task_id, attempt_id, status))
        self.conn.commit()

    def test_open_mr_blocks_gc(self):
        self._task("t1", "awaiting_merge")
        self._attempt("a1", "t1", "ws-open")
        self._mr("mr1", "t1", "a1", "open")
        self.assertFalse(can_gc("ws-open", self.conn))
        self.assertTrue(ledger_exempt("ws-open", self.conn)[0])

    def test_merged_mr_falls_through_to_gates(self):
        self._task("t1", "merged")
        self._attempt("a1", "t1", "ws-merged")
        self._mr("mr1", "t1", "a1", "merged")
        self.assertTrue(can_gc("ws-merged", self.conn))

    def test_no_mr_no_active_task_can_gc(self):
        self.assertTrue(can_gc("ws-clean", self.conn))

    def test_blocked_task_blocks_gc(self):
        self._task("t2", "blocked")
        self._attempt("a2", "t2", "ws-blocked")
        self.assertFalse(can_gc("ws-blocked", self.conn))
        self.assertTrue(ledger_exempt("ws-blocked", self.conn)[0])

    def test_human_pending_statuses_block_gc(self):
        for status in ("awaiting_merge", "reviewing", "changes_requested"):
            with self.subTest(status=status):
                self._task(f"t-{status}", status)
                self._attempt(f"a-{status}", f"t-{status}", f"ws-{status}")
                self.assertFalse(can_gc(f"ws-{status}", self.conn))

    def test_terminal_task_falls_through_to_gates(self):
        self._task("t3", "merged")
        self._attempt("a3", "t3", "ws-terminal")
        self.assertTrue(can_gc("ws-terminal", self.conn))

    def test_unavailable_ledger_conservative_block(self):
        self.assertFalse(can_gc("ws-any", None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
