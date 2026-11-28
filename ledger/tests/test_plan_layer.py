"""计划层数据层测试（纯 stdlib unittest，裸跑：python3 tests/test_plan_layer.py）。"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger
from ledger import plan_layer


def sample_plan(plan_id="plan-001", revision=1):
    return {
        "plan_id": plan_id,
        "revision": revision,
        "objective": "打通计划层",
        "mode": "M1",
        "risk": "low",
        "defaults": {
            "judge": "glm", "gates": ["P0", "P5"],
            "repo": "/Users/cherrot/task-ledger",
            "branch_base": "main", "g0_command": "python3 -m compileall -q ledger/",
        },
        "stages": [
            {"key": "s1", "objective": "建表", "backend": "codex", "host": "deck",
             "allowed_paths": ["ledger/"], "prompt": "do it",
             "depends_on": [], "contract_overrides": {}, "acceptance": ["G0-OK"]},
            {"key": "s2", "objective": "验收", "backend": "claude", "host": "deck",
             "allowed_paths": ["tests/"], "prompt": "verify",
             "depends_on": [{"stage": "s1", "condition": "merged"}],
             "contract_overrides": {"judge": "human"}, "acceptance": []},
        ],
        "global_constraints": {"max_parallelism": 2, "require_human_approval": True},
        "failure_policy": {"max_replans": 1, "on_dependency_failure": "block"},
    }


class PlanLayerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-plan-test-")
        self.db = Path(self.tmp) / "ledger.db"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ledger(self):
        return Ledger(self.db)

    def test_migrate_creates_tables_and_columns(self):
        led = self._ledger()
        conn = led.conn
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("plans", "task_dependencies", "plan_validations",
                  "task_dependencies_legacy"):
            self.assertIn(t, tables, f"缺表 {t}")
        tasks_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        for c in ("plan_id", "plan_revision", "stage_key"):
            self.assertIn(c, tasks_cols, f"tasks 缺列 {c}")
        idx = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_tasks_plan_stage", idx)
        self.assertIn("idx_plan_validations_plan", idx)
        conn.close()

    def test_migrate_up_idempotent(self):
        led = self._ledger()
        led.conn.close()
        # 二次打开（重复 migrate_up）不报错
        led2 = self._ledger()
        tables = {r[0] for r in led2.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("plans", tables)
        led2.conn.close()

    def test_migrate_down_and_back(self):
        led = self._ledger()
        conn = led.conn
        plan_layer.migrate_down(conn)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("plans", tables)
        self.assertNotIn("plan_validations", tables)
        # legacy 还原为 task_dependencies，core.py 行为不受影响
        self.assertIn("task_dependencies", tables)
        self.assertNotIn("task_dependencies_legacy", tables)
        tasks_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        self.assertNotIn("plan_id", tasks_cols)
        self.assertNotIn("stage_key", tasks_cols)
        # 重复 migrate_down 幂等
        plan_layer.migrate_down(conn)
        # 再升回来
        plan_layer.migrate_up(conn)
        self.assertIn("plans", {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")})
        conn.close()

    def test_plan_dependency_validation_roundtrip(self):
        led = self._ledger()
        conn = led.conn
        now = "2026-11-15T12:00:00+08:00"
        p = sample_plan()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO plans (plan_id, revision, schema_version, objective,"
            " mode, risk, status, plan_json, plan_hash, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (p["plan_id"], p["revision"], plan_layer.PLAN_SCHEMA_VERSION,
             p["objective"], p["mode"], p["risk"], "proposed",
             json.dumps(p, ensure_ascii=False), plan_layer.plan_hash(p),
             "tester", now))
        conn.execute(
            "INSERT INTO tasks (task_id, title, contract, contract_hash,"
            " plan_id, plan_revision, stage_key, created_at, updated_at)"
            " VALUES ('t1','S1','c','h','plan-001',1,'s1',?,?)", (now, now))
        conn.execute(
            "INSERT INTO tasks (task_id, title, contract, contract_hash,"
            " plan_id, plan_revision, stage_key, created_at, updated_at)"
            " VALUES ('t2','S2','c','h','plan-001',1,'s2',?,?)", (now, now))
        conn.execute(
            "INSERT INTO task_dependencies (dependency_id, plan_id,"
            " plan_revision, predecessor_task_id, successor_task_id,"
            " condition, required_gates, on_failure, created_at)"
            " VALUES ('d1','plan-001',1,'t1','t2','merged','[\"P5\"]','block',?)",
            (now,))
        conn.execute(
            "INSERT INTO plan_validations (validation_id, plan_id,"
            " plan_revision, validator_type, validator_id, gate, verdict,"
            " input_hash, result_json, created_at)"
            " VALUES ('pv1','plan-001',1,'rule','rule-engine','P0','pass',"
            " 'sha256:abc','{}',?)", (now,))
        conn.execute("COMMIT")

        row = conn.execute(
            "SELECT plan_json, plan_hash, status FROM plans"
            " WHERE plan_id='plan-001' AND revision=1").fetchone()
        self.assertEqual(json.loads(row["plan_json"]), p)
        self.assertEqual(row["plan_hash"], plan_layer.plan_hash(p))
        self.assertEqual(row["status"], "proposed")
        dep = conn.execute(
            "SELECT successor_task_id, condition FROM task_dependencies"
            " WHERE dependency_id='d1'").fetchone()
        self.assertEqual(dep["successor_task_id"], "t2")
        self.assertEqual(dep["condition"], "merged")
        pv = conn.execute(
            "SELECT gate, verdict FROM plan_validations"
            " WHERE validation_id='pv1'").fetchone()
        self.assertEqual((pv["gate"], pv["verdict"]), ("P0", "pass"))
        conn.close()

    def test_constraints_enforced(self):
        led = self._ledger()
        conn = led.conn
        now = "2026-11-15T12:00:00+08:00"
        conn.execute("BEGIN IMMEDIATE")
        p = sample_plan("plan-x")
        conn.execute(
            "INSERT INTO plans (plan_id, revision, objective, mode, risk,"
            " plan_json, plan_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("plan-x", 1, "o", "M0", "low", "{}", "sha256:h", now))
        conn.execute("COMMIT")
        # 非法 mode 拒绝
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO plans (plan_id, revision, objective, mode, risk,"
                " plan_json, plan_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
                ("plan-y", 1, "o", "M9", "low", "{}", "sha256:h", now))
        # 同 plan+revision+stage 唯一索引拒绝
        for i, sk in ((1, "s1"), (2, "s2")):
            conn.execute(
                "INSERT INTO tasks (task_id, title, contract, contract_hash,"
                " plan_id, plan_revision, stage_key, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (f"tx{i}", "t", "c", "h", "plan-x", 1, sk, now, now))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO tasks (task_id, title, contract, contract_hash,"
                " plan_id, plan_revision, stage_key, created_at, updated_at)"
                " VALUES ('tx3','t','c','h','plan-x',1,'s1',?,?)", (now, now))
        # 自依赖拒绝
        conn.execute(
            "INSERT INTO tasks (task_id, title, contract, contract_hash,"
            " created_at, updated_at) VALUES ('ta','t','c','h',?,?)", (now, now))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO task_dependencies (dependency_id, predecessor_task_id,"
                " successor_task_id, condition, created_at)"
                " VALUES ('d-self','ta','ta','completed',?)", (now,))
        # 重复边拒绝（UNIQUE 四元组，plan 维度内）
        conn.execute(
            "INSERT INTO tasks (task_id, title, contract, contract_hash,"
            " created_at, updated_at) VALUES ('tb','t','c','h',?,?)", (now, now))
        edge = ("INSERT INTO task_dependencies (dependency_id, plan_id,"
                " plan_revision, predecessor_task_id, successor_task_id,"
                " condition, created_at) VALUES (?,?,?,?,?,?,?)")
        conn.execute(edge, ("d-a", "plan-x", 1, "ta", "tb", "completed", now))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(edge, ("d-b", "plan-x", 1, "ta", "tb", "completed", now))
        conn.close()

    def test_plan_hash_stable(self):
        p1 = sample_plan()
        p2 = sample_plan()
        # 键序不同 → 同 hash（规范化）
        p2_reordered = {k: p2[k] for k in reversed(list(p2.keys()))}
        self.assertEqual(plan_layer.plan_hash(p1), plan_layer.plan_hash(p2_reordered))
        # 内容变化 → hash 变化
        p3 = sample_plan()
        p3["objective"] = "改了"
        self.assertNotEqual(plan_layer.plan_hash(p1), plan_layer.plan_hash(p3))
        self.assertTrue(plan_layer.plan_hash(p1).startswith("sha256:"))

    def test_state_machine_constants(self):
        for s in plan_layer.PLAN_STATUSES:
            self.assertIn(s, plan_layer.PLAN_TRANSITIONS)
        for ev in plan_layer.PLAN_EVENTS:
            self.assertTrue(ev.startswith("plan_"))
        self.assertEqual(plan_layer.PLAN_GATES, ("P0", "P1", "P2", "P3", "P4", "P5"))
        # 终态无出边
        for t in ("rejected", "cancelled", "superseded"):
            self.assertEqual(plan_layer.PLAN_TRANSITIONS[t], set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
