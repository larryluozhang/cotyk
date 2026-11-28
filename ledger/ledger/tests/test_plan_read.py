"""FIX-30 验收测试：计划区读模型（GET /api/v1/plans 列表 + 详情）。

场景：
- 列表空表返回 []（路由层包 {"items":[]}，不 500）；
- 造两个 plan：一个 awaiting_approval（带 approval_token 脱敏标记），
  一个 materialized + 已派 task（dispatched）；断言 nodes 状态关联正确
  （task 状态映射节点状态，stage 运行时字段 key/backend/host/repo/allowed_paths 透出）；
- status 过滤、limit、created_at 倒序；
- 详情前缀解析与 404/409。

运行：python3 -m pytest ledger/tests/test_plan_read.py -q
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import plan_flow, plan_read
from ledger.core import Ledger
from ledger.plan_compiler import materialize
from ledger.dispatch_plan_wrap import wrap_dispatch_plan


def _review_llm(prompt: str) -> str:
    return "verdict: pass\nsummary: ok\nfindings: 无\nrecommendation: approve"


CONTRACT_A = {"repo": "/Users/cherrot/task-ledger", "backend": "codex",
              "host": "mac", "allowed_paths": ["ledger/"],
              "prompt": "修复 A", "g0_command": "true", "judge": "kimi"}
CONTRACT_B = {"repo": "/Users/cherrot/task-ledger", "backend": "codex",
              "host": "146", "allowed_paths": ["ledger/"],
              "prompt": "修复 B", "g0_command": "true", "judge": "kimi"}


class TestPlanRead(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "ledger.db")
        Ledger(self.db).close()  # 建库：E2.1 base schema + 计划层迁移
        # plan A：wrapped dispatch → submit 流程到 awaiting_approval（带 token）
        self.plan_a = wrap_dispatch_plan("验收计划A", CONTRACT_A)
        flow = plan_flow.submit_plan(self.plan_a, actor="test", db=self.db,
                                     review_llm=_review_llm,
                                     notify=lambda *_: None)
        self.assertEqual(flow["status"], "awaiting_approval")
        self.token_a = flow["approval_token"]
        # plan B：materialize（stage 带 repo/stage_id，过 H0 视角）+ 派 task
        self.plan_b = wrap_dispatch_plan("验收计划B", CONTRACT_B)
        self.plan_b["stages"][0]["depends_on"] = []
        mat = materialize(self.plan_b, self.db)
        conn = Ledger(self.db).conn
        try:
            conn.execute("UPDATE plans SET status='materialized'"
                         " WHERE plan_id=? AND revision=?",
                         (self.plan_b["plan_id"], self.plan_b["revision"]))
            conn.commit()
        finally:
            conn.close()
        self.task_b = mat["stage_tasks"]["main"]
        conn = Ledger(self.db)
        try:
            conn.transition_task(self.task_b, "pending",
                                 actor_type="human", actor_id="test",
                                 payload={})
            conn.transition_task(self.task_b, "dispatched",
                                 actor_type="human", actor_id="test",
                                 payload={})
        finally:
            conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_empty_db_returns_empty_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "empty.db")
            Ledger(db).close()  # 建库（无 plans 内容）
            self.assertEqual(plan_read.list_plans(db=db), [])
            self.assertEqual(plan_read.list_plans(status="materialized", db=db), [])

    def test_list_and_node_status_linkage(self):
        items = plan_read.list_plans(db=self.db)
        self.assertEqual({p["plan_id"] for p in items},
                         {self.plan_a["plan_id"], self.plan_b["plan_id"]})
        by_id = {p["plan_id"]: p for p in items}
        # created_at 倒序：后建的 plan B 排在前
        self.assertEqual([p["plan_id"] for p in items][0],
                         self.plan_b["plan_id"])

        pa = by_id[self.plan_a["plan_id"]]
        self.assertEqual(pa["status"], "awaiting_approval")
        self.assertTrue(pa["approval_token"])  # 脱敏标记：有 token → true
        self.assertEqual(pa["objective"], "验收计划A")
        self.assertEqual(pa["run_mode"], "manual")  # 包装单默认 manual
        self.assertEqual(pa["mode"], "M1")
        # FIX-26 wrap_dispatch_plan 硬编码 risk=low（直派包装单不评级），
        # 断言改与产品实际值对齐
        self.assertEqual(pa["risk"], "low")
        self.assertIn("created_by", pa)
        self.assertIn("created_at", pa)
        node_a = pa["nodes"][0]
        self.assertEqual(node_a["id"], "main")
        self.assertEqual(node_a["task_id"], "")  # 未物化，无 task
        self.assertIn(node_a["status"], ("ready", "waiting", "pending"))
        stage_a = pa["stages"][0]
        self.assertEqual(stage_a["key"], "main")
        # CONTRACT_A 定义 backend=codex/host=mac/repo=/Users/cherrot/task-ledger，
        # 断言改与夹具合同对齐
        self.assertEqual(stage_a["backend"], "codex")
        self.assertEqual(stage_a["host"], "mac")
        self.assertEqual(stage_a["repo"], "/Users/cherrot/task-ledger")
        self.assertEqual(stage_a["allowed_paths"], ["ledger/"])

        pb = by_id[self.plan_b["plan_id"]]
        self.assertEqual(pb["status"], "materialized")
        self.assertFalse(pb["approval_token"])  # 无 token → false
        node_b = pb["nodes"][0]
        self.assertEqual(node_b["stage_key"], "main")
        self.assertEqual(node_b["task_id"], self.task_b)
        self.assertEqual(node_b["status"], "running")  # dispatched → running
        self.assertEqual(node_b["agent"], "codex")
        self.assertEqual(node_b["host"], "146")
        self.assertEqual(pb["stages"][0]["status"], "running")

    def test_status_filter_and_limit(self):
        only = plan_read.list_plans(status="materialized", db=self.db)
        self.assertEqual([p["plan_id"] for p in only],
                         [self.plan_b["plan_id"]])
        none = plan_read.list_plans(status="rejected", db=self.db)
        self.assertEqual(none, [])
        limited = plan_read.list_plans(limit=1, db=self.db)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["plan_id"],
                         self.plan_b["plan_id"])

    def test_detail_prefix_and_not_found(self):
        detail = plan_read.plan_detail(self.plan_b["plan_id"], db=self.db)
        self.assertEqual(detail["plan_id"], self.plan_b["plan_id"])
        self.assertEqual(detail["nodes"][0]["task_id"], self.task_b)
        with self.assertRaises(plan_read.PlanReadError) as ctx:
            plan_read.plan_detail("NOPE", db=self.db)
        self.assertEqual(ctx.exception.code, 404)

    def test_detail_ambiguous_terminal(self):
        with self.assertRaises(plan_read.PlanReadError) as ctx:
            common = next(iter({self.plan_a["plan_id"][:4],
                                  self.plan_b["plan_id"][:4]}))
            plan_read.plan_detail(common, db=self.db)
        self.assertEqual(ctx.exception.code, 409)


if __name__ == "__main__":
    unittest.main()
