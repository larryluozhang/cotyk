"""FIX-32 验收测试：计划生命周期终态——completed 闭环 + 防重复启动。

场景（合同三场景 + 标签/字段）：
- 全部 stage task → merged/cancelled：tick 自动闭环 status='completed'，
  completed_at 落库，plan_completed 事件入账；幂等（重复 tick 不再产出）；
- completed 计划再 start → 409「计划已完成，不可重复启动」；
  materialized+started_at 非空但全节点终态（tick 未跑过）同样 409；
  materialized+started_at 非空且节点未完成 → 返回当前状态不动（幂等空转）；
- 部分节点仍 running：不误判——tick 不闭环，start 幂等返回当前状态；
- GET /plans 透出 completed_at 与派生状态标签
  （completed / running = materialized+started_at 非空 / awaiting_approval）。

运行：python3 -m pytest ledger/tests/test_plan_completion.py -q
（或 python3 ledger/tests/test_plan_completion.py）
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import plan_ops, plan_read, plan_scheduler
from ledger.plan_compiler import materialize


def make_plan(plan_id="PX1", revision=1, two_stages=False):
    stages = [{
        "key": "stage-a", "backend": "claude", "host": "mac",
        "allowed_paths": ["ledger/"], "prompt": "do a",
        "contract_overrides": {"judge": "g0+g1", "gates": ["G0", "G1"],
                               "repo": "/tmp/repo", "branch_base": "main",
                               "g0_command": "true"},
    }]
    if two_stages:
        stages.append({
            "key": "stage-b", "backend": "codex", "host": "deck",
            "allowed_paths": ["ledger/"], "prompt": "do b",
            "contract_overrides": {"judge": "g0+g1", "gates": ["G0", "G1"],
                                   "repo": "/tmp/repo", "branch_base": "main",
                                   "g0_command": "true"},
        })
    return {"plan_id": plan_id, "revision": revision, "objective": "t",
            "mode": "M1", "risk": "low", "stages": stages}


def _set_task_status(db, task_id, status):
    conn = plan_ops._connect(db)
    try:
        conn.execute("UPDATE tasks SET status=? WHERE task_id=?",
                     (status, task_id))
        conn.commit()
    finally:
        conn.close()


class TestPlanCompletion(unittest.TestCase):
    """FIX-32：completed 终态闭环 + start 防重复启动。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _materialize(self, plan_id="PX1", two_stages=False):
        db = str(Path(self.tmp) / "ledger.db")
        result = materialize(make_plan(plan_id, 1, two_stages), db)
        conn = plan_ops._connect(db)
        try:
            conn.execute(
                "UPDATE plans SET status='materialized' WHERE plan_id=?"
                " AND revision=?", (plan_id, 1))
            conn.commit()
        finally:
            conn.close()
        return db, result

    def test_all_merged_closes_to_completed(self):
        """场景一：全 merged → tick 闭环 completed；幂等；事件入账。"""
        db, result = self._materialize("PX1")
        plan_ops.start_plan("PX1", db=db, notify=lambda *_: None)
        _set_task_status(db, result["stage_tasks"]["stage-a"], "merged")
        out = plan_scheduler.tick(db=db, notify=lambda *_: None)
        self.assertEqual(len(out["completed"]), 1)
        self.assertEqual(out["completed"][0]["plan_id"], "PX1")
        conn = plan_ops._connect(db)
        try:
            row = conn.execute(
                "SELECT status, completed_at FROM plans WHERE plan_id='PX1'"
                " AND revision=1").fetchone()
            evs = [r[0] for r in conn.execute(
                "SELECT event_type FROM events WHERE aggregate_type='plan'"
                " AND aggregate_id='PX1' ORDER BY aggregate_version")]
        finally:
            conn.close()
        self.assertEqual(row["status"], "completed")
        self.assertTrue(row["completed_at"])
        self.assertIn("plan_completed", evs)
        # 幂等：重复 tick 不再闭环
        again = plan_scheduler.tick(db=db, notify=lambda *_: None)
        self.assertEqual(again["completed"], [])

    def test_start_after_completed_409(self):
        """场景二：completed 再 start → 409「计划已完成，不可重复启动」。"""
        db, result = self._materialize("PX2")
        plan_ops.start_plan("PX2", db=db, notify=lambda *_: None)
        _set_task_status(db, result["stage_tasks"]["stage-a"], "cancelled")
        plan_scheduler.tick(db=db, notify=lambda *_: None)
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.start_plan("PX2", db=db, notify=lambda *_: None)
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(ctx.exception.detail, "计划已完成，不可重复启动")

    def test_start_all_terminal_without_tick_409(self):
        """materialized+started_at 非空且全节点终态（tick 未跑过）→ 409。"""
        db, result = self._materialize("PX3")
        plan_ops.start_plan("PX3", db=db, notify=lambda *_: None)
        _set_task_status(db, result["stage_tasks"]["stage-a"], "merged")
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.start_plan("PX3", db=db, notify=lambda *_: None)
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(ctx.exception.detail, "计划已完成，不可重复启动")

    def test_start_running_plan_idempotent_noop(self):
        """materialized+已启动且未完成 → 幂等返回当前状态，不报错。"""
        db, _ = self._materialize("PX4")
        first = plan_ops.start_plan("PX4", db=db, notify=lambda *_: None)
        second = plan_ops.start_plan("PX4", db=db, notify=lambda *_: None)
        self.assertEqual(second["status"], "started")
        self.assertEqual(second["started_at"], first["started_at"])
        self.assertEqual(second["nodes"], first["nodes"])
        conn = plan_ops._connect(db)
        try:
            row = conn.execute(
                "SELECT status, started_at FROM plans WHERE plan_id='PX4'"
                " AND revision=1").fetchone()
        finally:
            conn.close()
        self.assertEqual(row["status"], "materialized")

    def test_partial_running_not_misjudged(self):
        """场景三：部分节点 running → 不误判（tick 不闭环；start 幂等）。"""
        db, result = self._materialize("PX5", two_stages=True)
        plan_ops.start_plan("PX5", db=db, notify=lambda *_: None)
        _set_task_status(db, result["stage_tasks"]["stage-a"], "merged")
        _set_task_status(db, result["stage_tasks"]["stage-b"], "running")
        out = plan_scheduler.tick(db=db, notify=lambda *_: None)
        self.assertEqual(out["completed"], [])
        # start 仍是幂等空转而非"已完成 409"
        again = plan_ops.start_plan("PX5", db=db, notify=lambda *_: None)
        self.assertEqual(again["status"], "started")
        conn = plan_ops._connect(db)
        try:
            row = conn.execute(
                "SELECT status, completed_at FROM plans WHERE plan_id='PX5'"
                " AND revision=1").fetchone()
        finally:
            conn.close()
        self.assertEqual(row["status"], "materialized")
        self.assertFalse(row["completed_at"])

    def test_plan_read_status_label_and_completed_at(self):
        """GET /plans 底座：completed_at 透出 + 派生状态标签正确。"""
        db, result = self._materialize("PX6")
        plan_ops.start_plan("PX6", db=db, notify=lambda *_: None)
        _set_task_status(db, result["stage_tasks"]["stage-a"], "merged")
        plan_scheduler.tick(db=db, notify=lambda *_: None)
        items = {p["plan_id"]: p for p in plan_read.list_plans(db=db)}
        done = items["PX6"]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["status_label"], "completed")
        self.assertTrue(done["started_at"])
        self.assertTrue(done["completed_at"])
        # 过滤可用新状态
        only = plan_read.list_plans(status="completed", db=db)
        self.assertEqual([p["plan_id"] for p in only], ["PX6"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
