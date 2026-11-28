"""SESSION-ANNOT 测试（纯 stdlib unittest，裸跑：python3 tests/test_session_annotations.py）。

三场景：9102 桥视图 id（task_sessions.session_id）/
native 视图 id（alt_session_ids 与 attempts.session_key）/未知 id 空注解；
外加物化标题断言（objective 而非 disp-xxx#N/key 占位符）。
"""
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger
from ledger.plan_compiler import materialize
from ledger.session_annotations import get_annotations, register_alt_session_id

NOW = "2026-11-19T12:00:00+08:00"


class SessionAnnotationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-annot-test-")
        self.db = Path(self.tmp) / "ledger.db"
        self.led = Ledger(self.db)
        self.task_id = self.led.create_task(
            "CP-PORT-01：三接口抽离", json.dumps({"prompt": "do it"}),
            task_id=uuid.uuid4().hex, actor="test")
        self.led.conn.execute(
            "INSERT INTO plans (plan_id, revision, schema_version, objective,"
            " mode, risk, status, plan_json, plan_hash, created_at)"
            " VALUES ('disp-abc12345', 1, 1, 'CP-PORT-01：三接口抽离（真标题）',"
            " 'M1', 'low', 'materialized', '{}', 'h', ?)", (NOW,))
        self.led.conn.execute(
            "UPDATE tasks SET plan_id='disp-abc12345' WHERE task_id=?",
            (self.task_id,))
        self.led.conn.commit()
        self.session_id = "11111111-2222-3333-4444-555555555555"  # 桥视图 id
        self.native_id = "e0e67af3-5974-4ab2-b162-17eecde86a21"   # native 视图 id
        self._insert_binding()

    def tearDown(self):
        self.led.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert_binding(self, session_id=None, alt=None):
        self.led.conn.execute(
            "INSERT INTO task_sessions (id, task_id, session_id,"
            " alt_session_ids, generation, state, backend, host_id,"
            " idempotency_key, create_reason_code, create_evidence_json,"
            " resolved_target_json, target_fingerprint, request_hash,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, self.task_id, session_id or self.session_id,
             alt, 1, "ACTIVE", "kimi", "mac",
             self.task_id + ":1", "FIRST_SESSION", "{}",
             json.dumps({"worktree_branch": "bridge/abc"}), "fp", "rh",
             NOW, NOW))
        self.led.conn.commit()

    def _insert_attempt(self, session_key):
        self.led.conn.execute(
            "INSERT INTO attempts (attempt_id, task_id, attempt_no,"
            " contract_hash, dependency_snapshot, status, session_key,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, self.task_id, 1, "h", "[]", "running",
             session_key, NOW, NOW))
        self.led.conn.commit()

    def test_bridge_view_id_annotated(self):
        ann = get_annotations(self.led.conn, [self.session_id])[self.session_id]
        self.assertEqual(ann["kind"], "dispatch_worker")
        self.assertEqual(ann["task_id"], self.task_id)
        self.assertEqual(ann["plan_id"], "disp-abc12345")
        self.assertEqual(ann["plan_objective"], "CP-PORT-01：三接口抽离（真标题）")
        self.assertEqual(ann["worktree_branch"], "bridge/abc")

    def test_native_view_id_via_alt_session_ids(self):
        register_alt_session_id(self.led.conn, self.session_id, self.native_id)
        self.assertTrue(register_alt_session_id(self.led.conn, self.session_id,
                                                self.native_id) is False)  # 幂等
        bridge_ann = get_annotations(self.led.conn, [self.session_id])
        native_ann = get_annotations(self.led.conn, [self.native_id])
        self.assertEqual(native_ann[self.native_id],
                         bridge_ann[self.session_id])
        self.assertEqual(native_ann[self.native_id]["kind"], "dispatch_worker")

    def test_native_view_id_via_attempt_session_key(self):
        self._insert_attempt(self.native_id)
        ann = get_annotations(self.led.conn, [self.native_id])[self.native_id]
        self.assertEqual(ann["kind"], "dispatch_worker")
        self.assertEqual(ann["task_id"], self.task_id)

    def test_unknown_id_empty_annotation(self):
        ann = get_annotations(self.led.conn, ["no-such-id"])[
            "no-such-id"]
        self.assertEqual(ann, {})

    def test_materialized_title_uses_objective(self):
        plan = {"plan_id": "disp-title01", "revision": 1,
                "objective": "SEARCH-1：快速搜索直达历史对话", "mode": "M1",
                "risk": "low",
                "defaults": {"judge": "glm", "gates": ["G0"], "repo": "/r",
                             "branch_base": "main",
                             "g0_command": "true"},
                "stages": [{"key": "main", "backend": "codex", "host": "deck",
                            "allowed_paths": ["x/"], "prompt": "p"}]}
        result = materialize(plan, self.db)
        tid = result["stage_tasks"]["main"]
        title = self.led.conn.execute(
            "SELECT title FROM tasks WHERE task_id=?", (tid,)).fetchone()[0]
        self.assertEqual(title, "SEARCH-1：快速搜索直达历史对话")
        self.assertFalse(title.startswith("disp-"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
