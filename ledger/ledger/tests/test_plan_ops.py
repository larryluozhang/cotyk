"""FIX-13a 验收测试：计划启动/调度/改派/依赖门禁（账本侧 API 底座）。

场景：
- 依赖未满足启动 409（ON_SUCCESS：前序 failed 不满足，列缺项）；
- 免费窗自动启动（23-09 Asia/Shanghai）+ 到点依赖未满足保持等待（30 分钟通知节流）；
- 改派校验（合法 host:backend 枚举；未启动才可改）；
- 幂等重复启动拒绝；
- inbox plan_item 卡。

运行：python3 -m pytest ledger/tests/test_plan_ops.py -q
（或 python3 ledger/tests/test_plan_ops.py）
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import plan_layer, plan_ops, plan_scheduler
from ledger.plan_compiler import materialize
from ledger.core import Ledger


def make_plan(plan_id="P13a", revision=1, extra_stages=None):
    stages = [{
        "key": "stage-a", "backend": "claude", "host": "mac",
        "allowed_paths": ["ledger/"], "prompt": "do a",
        "contract_overrides": {"judge": "g0+g1", "gates": ["G0", "G1"],
                               "repo": "/tmp/repo", "branch_base": "main",
                               "g0_command": "true"},
    }]
    if extra_stages:
        stages.extend(extra_stages)
    return {"plan_id": plan_id, "revision": revision, "objective": "t",
            "mode": "M1", "risk": "low", "stages": stages}


def make_materialized(tmp, plan_id="P13a", revision=1, extra_stages=None):
    db = str(Path(tmp) / "ledger.db")
    result = materialize(make_plan(plan_id, revision, extra_stages), db)
    return db, result


def add_cross_dep(db, succ_task_id, pred_status="failed"):
    """插一条跨计划依赖：predecessor 在另一计划，状态可设。"""
    conn = plan_ops._connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        pid = f"PRE-{succ_task_id[:6]}"
        conn.execute(
            "INSERT INTO tasks (task_id, title, contract, contract_hash,"
            " plan_id, plan_revision, version, created_at, updated_at)"
            " VALUES (?,?,?,?,?,1,1,?,?)",
            (f"pred-{succ_task_id[:6]}", "pred",
             json.dumps({"repo": "/tmp/repo"}),
             "sha256:x", pid,
             datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        pred = f"pred-{succ_task_id[:6]}"
        conn.execute(
            "UPDATE tasks SET status=? WHERE task_id=?", (pred_status, pred))
        conn.execute(
            "INSERT INTO task_dependencies (dependency_id, plan_id,"
            " plan_revision, predecessor_task_id, successor_task_id,"
            " condition, on_failure, created_at) VALUES"
            " (?,?,?,?,?, 'completed', 'block', ?)",
            (f"dep-{pred}", pid, 1, pred, succ_task_id,
             datetime.now(timezone.utc).isoformat()))
        conn.execute("COMMIT")
        return pred
    finally:
        conn.close()


class StartGateTest(unittest.TestCase):
    """启动门禁：依赖未满足 409 列缺项；满足放行；重复启动拒绝。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_dependency_unmet_409_with_missing_list(self):
        db, result = make_materialized(self.tmp)
        tid = result["stage_tasks"]["stage-a"]
        add_cross_dep(db, tid, pred_status="failed")
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.start_plan("P13a", db=db)
        self.assertEqual(ctx.exception.code, 409)
        self.assertTrue(ctx.exception.missing)
        self.assertIn("failed", ctx.exception.missing[0])
        # 被拦原因落库 → inbox plan_item 可见
        conn = plan_ops._connect(db)
        try:
            items = plan_ops.inbox_plan_items(conn)
        finally:
            conn.close()
        self.assertEqual(items[0]["kind"], "plan_item")
        self.assertTrue(items[0]["blocked"])
        self.assertEqual(items[0]["severity"], "high")

    def test_dependency_cancelled_unmet(self):
        db, result = make_materialized(self.tmp)
        add_cross_dep(db, result["stage_tasks"]["stage-a"],
                      pred_status="cancelled")
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.start_plan("P13a", db=db)
        self.assertEqual(ctx.exception.code, 409)

    def test_start_ok_then_duplicate_rejected(self):
        db, _ = make_materialized(self.tmp)
        result = plan_ops.start_plan("P13a", db=db)
        self.assertEqual(result["status"], "started")
        self.assertTrue(result["started_at"])
        nodes = {n["title"]: n for n in result["nodes"]}
        self.assertEqual(nodes["stage-a"]["status"], "ready")
        # FIX-32：materialized+已启动且未完成 → 幂等返回当前状态（不报错）
        again = plan_ops.start_plan("P13a", db=db)
        self.assertEqual(again["status"], "started")
        self.assertTrue(again["idempotent_noop"])

    def test_unmaterialized_plan_409(self):
        db = str(Path(self.tmp) / "ledger.db")
        Ledger(db)  # 初始化 schema
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.start_plan("NOPE", db=db)
        self.assertEqual(ctx.exception.code, 404)

    def test_awaiting_approval_409(self):
        from ledger import plan_flow
        db, _ = make_materialized(self.tmp, plan_id="P13b")
        conn = plan_ops._connect(db)
        try:
            conn.execute(
                "UPDATE plans SET status='awaiting_approval' WHERE plan_id=?",
                ("P13b",))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.start_plan("P13b", db=db)
        self.assertEqual(ctx.exception.code, 409)
        self.assertIn("待批准", ctx.exception.missing[0])


class SchedulerTest(unittest.TestCase):
    """调度器：免费窗/到点自动启动；依赖未满足保持等待+节流通知。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.notices = []

    def _notify(self, text):
        self.notices.append(text)

    def test_free_window_auto_start(self):
        db, _ = make_materialized(self.tmp, plan_id="PFREE")
        plan_ops.configure_run("PFREE", run_mode="scheduled",
                               run_at="free_window", db=db)
        # 免费窗内（北京 23:30）→ 启动
        now = datetime(2026, 11, 19, 23, 30,
                       tzinfo=timezone(timedelta(hours=8)))
        r = plan_scheduler.tick(db, notify=self._notify, now=now)
        self.assertEqual(len(r["started"]), 1)
        self.assertEqual(r["started"][0]["plan_id"], "PFREE")

    def test_free_window_outside_waits(self):
        db, _ = make_materialized(self.tmp, plan_id="PDAY")
        plan_ops.configure_run("PDAY", run_mode="scheduled",
                               run_at="free_window", db=db)
        now = datetime(2026, 11, 19, 14, 0,
                       tzinfo=timezone(timedelta(hours=8)))
        r = plan_scheduler.tick(db, notify=self._notify, now=now)
        self.assertEqual(r["started"], [])
        self.assertEqual(r["skipped"], 1)

    def test_due_but_deps_unmet_waits_30min_throttle(self):
        db, result = make_materialized(self.tmp, plan_id="PWAIT")
        add_cross_dep(db, result["stage_tasks"]["stage-a"],
                      pred_status="failed")
        plan_ops.configure_run("PWAIT", run_mode="scheduled",
                               run_at="2026-11-19T02:00:00+00:00", db=db)
        now = datetime(2026, 11, 19, 2, 5, tzinfo=timezone.utc)
        r = plan_scheduler.tick(db, notify=self._notify, now=now)
        self.assertEqual(r["started"], [])
        self.assertEqual(len(r["waiting"]), 1)
        self.assertEqual(len(self.notices), 1)  # 首次通知
        # 5 分钟后再 tick：不重复通知
        r2 = plan_scheduler.tick(db, notify=self._notify,
                                 now=now + timedelta(minutes=5))
        self.assertEqual(len(r2["waiting"]), 1)
        self.assertEqual(len(self.notices), 1)
        self.assertFalse(r2["waiting"][0].get("notified", True))
        # 31 分钟后：再通知一次
        r3 = plan_scheduler.tick(db, notify=self._notify,
                                 now=now + timedelta(minutes=31))
        self.assertEqual(len(self.notices), 2)
        # 前序转 merged → 到点自动启动
        conn = plan_ops._connect(db)
        try:
            conn.execute("UPDATE tasks SET status='merged' WHERE status='failed'")
            conn.commit()
        finally:
            conn.close()
        r4 = plan_scheduler.tick(db, notify=self._notify,
                                 now=now + timedelta(minutes=35))
        self.assertEqual(len(r4["started"]), 1)

    def test_auto_mode_starts_immediately(self):
        db, _ = make_materialized(self.tmp, plan_id="PAUTO")
        plan_ops.configure_run("PAUTO", run_mode="auto", db=db)
        r = plan_scheduler.tick(db, notify=self._notify)
        self.assertEqual(len(r["started"]), 1)

    def test_in_free_window_boundaries(self):
        f = plan_scheduler.in_free_window
        self.assertTrue(f(datetime(2026, 11, 19, 23, 0,
                                   tzinfo=timezone(timedelta(hours=8)))))
        self.assertTrue(f(datetime(2026, 11, 19, 8, 59,
                                   tzinfo=timezone(timedelta(hours=8)))))
        self.assertFalse(f(datetime(2026, 11, 19, 9, 0,
                                    tzinfo=timezone(timedelta(hours=8)))))
        self.assertFalse(f(datetime(2026, 11, 19, 22, 59,
                                    tzinfo=timezone(timedelta(hours=8)))))


class ReassignTest(unittest.TestCase):
    """改派：合法枚举校验；未启动可改；启动后拒绝。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_reassign_ok_and_invalid_route(self):
        db, _ = make_materialized(
            self.tmp, plan_id="PRS",
            extra_stages=[{"key": "stage-b", "backend": "codex",
                           "host": "146", "allowed_paths": ["ledger/"],
                           "prompt": "do b",
                           "contract_overrides": {
                               "judge": "g0+g1", "gates": ["G0", "G1"],
                               "repo": "/tmp/repo", "branch_base": "main",
                               "g0_command": "true"}}])
        # FIX-REASSIGN-REPO-TOLERANCE：跨主机改派缺同仓候选会 409——本用例
        # 验证路由合法性，改用同主机换 backend（保留原 repo）。
        r = plan_ops.reassign_node("PRS", "stage-b", "146:claude", db=db)
        self.assertEqual(r["assigned_route"], "146:claude")
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.reassign_node("PRS", "stage-a", "gpu:claude", db=db)
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.reassign_node("PRS", "stage-a", "146:codex2", db=db)
        self.assertEqual(ctx.exception.code, 400)

    def test_reassign_rejected_after_start(self):
        db, _ = make_materialized(self.tmp, plan_id="PRS2")
        plan_ops.start_plan("PRS2", db=db)
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.reassign_node("PRS2", "stage-a", "deck:codex", db=db)
        self.assertEqual(ctx.exception.code, 409)


class ConfigureRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_configure_validations(self):
        db, _ = make_materialized(self.tmp, plan_id="PCFG")
        r = plan_ops.configure_run("PCFG", run_mode="manual", db=db)
        self.assertEqual(r["run_mode"], "manual")
        with self.assertRaises(plan_ops.PlanOpsError):
            plan_ops.configure_run("PCFG", run_mode="whenever", db=db)
        with self.assertRaises(plan_ops.PlanOpsError):
            plan_ops.configure_run("PCFG", run_at="tomorrow", db=db)
        # FIX-REASSIGN-REPO-TOLERANCE（#4）：/schedule 不接受 assigned_route——
        # plans.assigned_route 仅作展示标签，不影响派发，直接 400 引导用节点
        # 改派接口，杜绝"以为改了实际没改"的静默失效。
        for bad_route in ("cloud:claude", "146:codex"):
            with self.assertRaises(plan_ops.PlanOpsError) as ctx:
                plan_ops.configure_run("PCFG", assigned_route=bad_route,
                                       db=db)
            self.assertEqual(ctx.exception.code, 400)
        r = plan_ops.configure_run("PCFG", run_mode="scheduled",
                                   run_at="free_window", db=db)
        self.assertEqual(r["run_at"], "free_window")

    def test_migration_idempotent(self):
        db, _ = make_materialized(self.tmp, plan_id="PMIG")
        conn = plan_ops._connect(db)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
            self.assertTrue({"run_mode", "run_at", "assigned_route",
                             "started_at", "start_blocked_reason",
                             "sched_last_notify"} <= cols)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("plan_nodes", tables)
            node_cols = {r[1] for r in
                         conn.execute("PRAGMA table_info(plan_nodes)")}
            self.assertTrue({"node_id", "plan_id", "seq", "title",
                             "assigned_route", "depends_on", "acceptance",
                             "status"} <= node_cols)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
