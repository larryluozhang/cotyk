"""Plan Compiler 测试（纯 stdlib unittest，裸跑：python3 tests/test_plan_compiler.py）。"""
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger
from ledger.plan_compiler import (
    PlanCompileError, compile_task_contract, materialize, resolve_stage_task)
from ledger.plan_layer import plan_hash


def sample_plan(plan_id="plan-t2", revision=1, **stage_extra):
    def stage(key, backend="codex", host="deck", paths=None, prompt=None,
              depends_on=None, overrides=None):
        s = {"key": key, "objective": f"stage {key}",
             "backend": backend, "host": host,
             "allowed_paths": paths if paths is not None else [f"{key}/"],
             "prompt": prompt or f"do {key}",
             "depends_on": depends_on or []}
        if overrides:
            s["contract_overrides"] = overrides
        return s

    return {
        "plan_id": plan_id, "revision": revision,
        "objective": "四阶段 M2 计划", "mode": "M2", "risk": "medium",
        "defaults": {
            "judge": "glm", "gates": ["G0", "G1"],
            "repo": "/Users/cherrot/task-ledger",
            "branch_base": "main", "g0_command": "python3 -m compileall -q ledger/",
        },
        "stages": [
            stage("s1"),
            stage("s2", depends_on=[{"stage": "s1", "condition": "gates_passed"}]),
            stage("s3", backend="claude",
                  depends_on=[{"stage": "s1", "condition": "gates_passed",
                               "on_failure": "continue_with_warning"}]),
            stage("s4", overrides={"judge": "human", "branch_base": "dev"},
                  depends_on=[{"stage": "s2", "condition": "merged"},
                              {"stage": "s3", "condition": "merged"}]),
        ],
    }


class PlanCompilerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-compiler-test-")
        self.db = Path(self.tmp) / "ledger.db"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _task(self, conn, task_id):
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                           (task_id,)).fetchone()
        return dict(row) if row else None

    def test_compile_contract_mapping(self):
        plan = sample_plan()
        s1 = compile_task_contract(plan, plan["stages"][0])
        self.assertEqual(
            sorted(s1.keys()),
            sorted(["backend", "host", "judge", "gates", "allowed_paths",
                    "repo", "prompt", "branch_base", "g0_command"]))
        self.assertEqual((s1["backend"], s1["host"]), ("codex", "deck"))
        self.assertEqual((s1["judge"], s1["gates"]), ("glm", ["G0", "G1"]))
        self.assertEqual((s1["repo"], s1["branch_base"]),
                         ("/Users/cherrot/task-ledger", "main"))
        self.assertEqual(s1["allowed_paths"], ["s1/"])
        # overrides 优先于 defaults
        s4 = compile_task_contract(plan, plan["stages"][3])
        self.assertEqual((s4["judge"], s4["branch_base"]), ("human", "dev"))
        # 其余字段仍取 defaults
        self.assertEqual(s4["g0_command"], "python3 -m compileall -q ledger/")

    def test_compile_errors(self):
        plan = sample_plan()
        # 缺 backend
        bad = dict(plan["stages"][0]); bad.pop("backend")
        with self.assertRaises(PlanCompileError):
            compile_task_contract(plan, bad)
        # 缺 host
        bad = dict(plan["stages"][0]); bad.pop("host")
        with self.assertRaises(PlanCompileError):
            compile_task_contract(plan, bad)
        # 缺 prompt
        bad = dict(plan["stages"][0]); bad.pop("prompt")
        with self.assertRaises(PlanCompileError):
            compile_task_contract(plan, bad)
        # allowed_paths 不继承 defaults：defaults 放了 allowed_paths，
        # stage 不带 → 必须编译报错
        bad_plan = sample_plan()
        bad_plan["defaults"]["allowed_paths"] = ["/tmp/steal/"]
        bad_stage = dict(bad_plan["stages"][0]); bad_stage.pop("allowed_paths")
        with self.assertRaises(PlanCompileError):
            compile_task_contract(bad_plan, bad_stage)
        # judge/gates/repo 等都缺（无 defaults 也无 overrides）
        no_defaults = sample_plan()
        no_defaults.pop("defaults")
        bad = dict(no_defaults["stages"][0]); bad.pop("contract_overrides", None)
        with self.assertRaises(PlanCompileError):
            compile_task_contract(no_defaults, bad)
        # 合同里绝不出现 defaults 的 allowed_paths
        contract = compile_task_contract(bad_plan, bad_plan["stages"][0])
        self.assertEqual(contract["allowed_paths"], ["s1/"])

    def test_materialize_full(self):
        plan = sample_plan()
        result = materialize(plan, self.db)
        self.assertEqual(result["plan_id"], "plan-t2")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(sorted(result["stage_tasks"]),
                         ["s1", "s2", "s3", "s4"])
        led = Ledger(self.db)
        conn = led.conn
        try:
            # plans 行 + 状态流转
            prow = dict(conn.execute(
                "SELECT * FROM plans WHERE plan_id='plan-t2' AND revision=1").fetchone())
            self.assertEqual(prow["status"], "materialized")
            self.assertIsNotNone(prow["materialized_at"])
            self.assertIsNone(prow["approved_by"])
            self.assertEqual(prow["plan_hash"], plan_hash(plan))
            # 4 个 task 合同逐一断言
            for key, tid in result["stage_tasks"].items():
                task = self._task(conn, tid)
                self.assertEqual((task["plan_id"], task["plan_revision"],
                                  task["stage_key"]),
                                 ("plan-t2", 1, key))
                contract = json.loads(task["contract"])
                stage = next(s for s in plan["stages"] if s["key"] == key)
                expect = compile_task_contract(plan, stage)
                self.assertEqual(contract, expect)
            # 依赖边：s2<-s1, s3<-s1, s4<-s2, s4<-s3（4 条）
            dep_rows = [dict(r) for r in conn.execute(
                "SELECT td.*, pt.stage_key pre, st.stage_key succ"
                " FROM task_dependencies td"
                " JOIN tasks pt ON pt.task_id=td.predecessor_task_id"
                " JOIN tasks st ON st.task_id=td.successor_task_id"
                " WHERE td.plan_id='plan-t2' AND td.plan_revision=1")]
            self.assertEqual(len(dep_rows), 4)
            by_pair = {(d["pre"], d["succ"]): d for d in dep_rows}
            self.assertEqual(by_pair[("s1", "s2")]["condition"], "gates_passed")
            self.assertEqual(by_pair[("s1", "s3")]["condition"], "gates_passed")
            self.assertEqual(by_pair[("s1", "s3")]["on_failure"],
                             "continue_with_warning")
            self.assertEqual(by_pair[("s1", "s2")]["on_failure"], "block")
            self.assertEqual(by_pair[("s2", "s4")]["condition"], "merged")
            self.assertEqual(by_pair[("s3", "s4")]["condition"], "merged")
            self.assertEqual(json.loads(by_pair[("s1", "s2")]["required_gates"]), [])
            # dependency_snapshot：stage→task 映射 + hash 稳定
            snap = json.loads(prow["dependency_snapshot"])
            self.assertEqual(snap["stage_task_map"], result["stage_tasks"])
            self.assertEqual(len(snap["edges"]), 4)
            self.assertTrue(prow["dependency_snapshot_hash"].startswith("sha256:"))
            canonical = json.dumps(snap, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"))
            self.assertEqual(prow["dependency_snapshot_hash"],
                             "sha256:" + __import__("hashlib").sha256(
                                 canonical.encode()).hexdigest())
            # events
            evs = [r["event_type"] for r in conn.execute(
                "SELECT event_type FROM events WHERE aggregate_type='plan'"
                " AND aggregate_id='plan-t2' ORDER BY rowid")]
            self.assertEqual(evs, ["plan_proposed", "plan_materialized"])
        finally:
            led.close()

    def test_materialize_idempotent(self):
        plan = sample_plan()
        first = materialize(plan, self.db)
        led = Ledger(self.db)
        n_before = led.conn.execute("SELECT COUNT(*) n FROM tasks").fetchone()["n"]
        led.close()
        second = materialize(plan, self.db)
        self.assertEqual(first, second)
        led = Ledger(self.db)
        n_after = led.conn.execute("SELECT COUNT(*) n FROM tasks").fetchone()["n"]
        self.assertEqual(n_before, n_after)
        # plans 行只有一行，状态仍是 materialized
        rows = led.conn.execute(
            "SELECT status FROM plans WHERE plan_id='plan-t2'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "materialized")
        led.close()

    def test_materialize_rollback_on_unknown_dependency(self):
        plan = sample_plan()
        plan["stages"][1]["depends_on"] = [{"stage": "ghost", "condition": "merged"}]
        with self.assertRaises(PlanCompileError):
            materialize(plan, self.db)
        led = Ledger(self.db)
        try:
            conn = led.conn
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) n FROM plans").fetchone()["n"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) n FROM tasks").fetchone()["n"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) n FROM task_dependencies WHERE"
                " plan_id='plan-t2'").fetchone()["n"], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) n FROM events WHERE"
                " aggregate_type='plan'").fetchone()["n"], 0)
        finally:
            led.close()

    def test_resolve_stage_task(self):
        plan = sample_plan()
        result = materialize(plan, self.db)
        self.assertEqual(resolve_stage_task(self.db, "plan-t2", 1, "s1"),
                         result["stage_tasks"]["s1"])
        self.assertIsNone(resolve_stage_task(self.db, "plan-t2", 1, "nope"))
        self.assertIsNone(resolve_stage_task(self.db, "plan-t2", 99, "s1"))

    def test_materialize_minimal_plan_fields(self):
        plan = sample_plan()
        del plan["defaults"]["gates"]
        plan["stages"][0]["contract_overrides"] = {"gates": ["G0"]}
        contract = compile_task_contract(plan, plan["stages"][0])
        self.assertEqual(contract["gates"], ["G0"])
        # stage overrides 逐字段优先，未覆盖的回退 defaults
        plan["stages"][0]["contract_overrides"] = {"judge": "codex", "gates": ["G0"]}
        contract = compile_task_contract(plan, plan["stages"][0])
        self.assertEqual(contract["judge"], "codex")
        self.assertEqual(contract["gates"], ["G0"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
