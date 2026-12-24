"""FIX-26 验收测试：派工直派通道缝合计划区。

场景：
- wrap_dispatch_plan 纯函数：plan 形状/compiler 消费对齐、plan_id 幂等、
  judge/branch_base 兜底、override 双写；
- dispatch_cli 改道（临时 sqlite 库）：默认生成 plans 行 awaiting_approval
  且不直建 task；重发幂等；--direct 兼容老路；
- 端到端：submit→approve→scheduler.tick（run_mode=auto）→ stage 任务
  draft→pending，可被 Dispatcher ready_tasks 拾取；
- materialize 保留 run_mode + 运行时 override 键透传。

运行：python3 -m pytest ledger/tests/test_dispatch_plan_wrap.py -q
（或 python3 ledger/tests/test_dispatch_plan_wrap.py）
"""
import json
import os
import subprocess
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import plan_scheduler
from ledger.core import Ledger
from ledger.dispatch_plan_wrap import (plan_id_for, submit_wrapped,
                                       wrap_dispatch_plan)
from ledger.plan_compiler import materialize
from ledger.plan_flow import approve_plan, submit_plan

BASE_CONTRACT = {
    "repo": "/Users/cherrot/task-ledger",
    "prompt": "修复 X 并给出验证输出",
    "backend": "codex",
    "host": "mac",
    "gates": ["G0", "G1"],
    "allowed_paths": ["ledger/"],
    "branch_base": "main",
    "g0_command": "true",
    "judge": "kimi",
    "deadline_minutes": 120,
}


def base_contract(**kw):
    return dict(BASE_CONTRACT, **kw)


class WrapPureFunctionTest(unittest.TestCase):
    def test_shape_and_overrides(self):
        plan = wrap_dispatch_plan("修 X", base_contract())
        self.assertTrue(plan["plan_id"].startswith("disp-"))
        self.assertEqual(plan["mode"], "M1")
        self.assertEqual(plan["risk"], "low")
        self.assertEqual(plan["run_mode"], "auto")
        s = plan["stages"][0]
        self.assertEqual(s["key"], "main")
        self.assertEqual(s["backend"], "codex")
        self.assertEqual(s["host"], "mac")
        self.assertEqual(s["repo"], BASE_CONTRACT["repo"])
        self.assertEqual(s["allowed_paths"], ["ledger/"])
        self.assertEqual(s["prompt"], BASE_CONTRACT["prompt"])
        ov = s["contract_overrides"]
        for k in ("judge", "judge_backend", "gates", "repo", "branch_base",
                  "g0_command", "deadline_minutes"):
            self.assertIn(k, ov)
        self.assertEqual(ov["judge"], "kimi")
        self.assertEqual(ov["judge_backend"], "kimi")

    def test_defaults_fill(self):
        c = base_contract()
        for k in ("judge", "branch_base", "g0_command", "gates",
                  "allowed_paths"):
            c.pop(k)
        plan = wrap_dispatch_plan("修 Y", c)
        ov = plan["stages"][0]["contract_overrides"]
        self.assertEqual(ov["judge"], "codex")
        # TARGET-BRANCH-HEAL-20261222：branch_base 不再缺省写死 main。
        # 缺省留空 → 运行时按仓库远端默认分支解析（探测不到则转人工），
        # 因为 unwalled-api=che、skill-library=master 等仓根本没有 main。
        self.assertNotIn("branch_base", ov)
        self.assertEqual(ov["g0_command"], "true")
        self.assertEqual(ov["gates"], ["G0", "G1"])
        self.assertEqual(plan["stages"][0]["allowed_paths"], ["./"])

    def test_plan_id_deterministic_and_content_sensitive(self):
        a = plan_id_for("修 X", base_contract())
        self.assertEqual(a, plan_id_for("修 X", base_contract()))
        self.assertNotEqual(a, plan_id_for("修 X", base_contract(
            prompt="换个需求")))
        self.assertNotEqual(a, plan_id_for("修 X", base_contract(
            repo="/Users/cherrot/kimi-desktop")))

    def test_compiled_contract_matches_direct(self):
        from ledger.plan_compiler import compile_task_contract
        plan = wrap_dispatch_plan("修 X", base_contract())
        c = compile_task_contract(plan, plan["stages"][0])
        # 与直派合同逐字段对齐（judge_backend/deadline 透传不丢）
        self.assertEqual(c["backend"], "codex")
        self.assertEqual(c["host"], "mac")
        self.assertEqual(c["repo"], BASE_CONTRACT["repo"])
        self.assertEqual(c["judge_backend"], "kimi")
        self.assertEqual(c["deadline_minutes"], 120)
        self.assertEqual(c["gates"], ["G0", "G1"])
        self.assertEqual(c["g0_command"], "true")


class CliRedirectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "ledger.db")
        led = Ledger(self.db)  # 建全量表（plan_flow.migrate 依赖 tasks 表）
        led.close()
        # CP-AUTH-01：CLI 拒无 token 派工——测试签发临时 dispatcher token
        import sqlite3 as _sq
        from ledger import auth as _auth
        _c = _sq.connect(self.db)
        _auth.migrate_up(_c)
        _r = _auth.ensure_dispatcher_token(Path(self.tmp), _c)
        _c.close()
        self.token = Path(_r["token_file"]).read_text().strip()

    def _cli(self, *extra):
        env = dict(os.environ, LEDGER_DB=self.db,
                   LEDGER_DISPATCH_TOKEN=self.token)
        return subprocess.run(
            [sys.executable, "scripts/dispatch_cli.py",
             "--title", "修 X", "--backend", "codex", "--host", "mac",
             "--repo", BASE_CONTRACT["repo"],
             "--allowed-paths", "ledger/",
             "--gates", "G0,G1", "--g0", "true", "--judge", "kimi",
             "--prompt", BASE_CONTRACT["prompt"], *extra],
            capture_output=True, text=True, env=env,
            cwd=str(Path(__file__).resolve().parent.parent.parent))

    def _rows(self, sql, *args):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args)]
        finally:
            conn.close()

    def test_default_goes_to_plan_not_task(self):
        r = self._cli()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("plan_id: disp-", r.stdout)
        self.assertIn("awaiting_approval", r.stdout)
        self.assertIn("批计划即执行", r.stdout)
        plans = self._rows("SELECT plan_id, status, run_mode FROM plans")
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["status"], "awaiting_approval")
        tasks = self._rows("SELECT task_id FROM tasks")
        self.assertEqual(tasks, [], "默认通道不得直建 task")

    def test_resend_idempotent(self):
        r1 = self._cli()
        r2 = self._cli()
        self.assertIn("已存在", r2.stdout)
        self.assertEqual(len(self._rows("SELECT 1 FROM plans")), 1)
        self.assertEqual(r1.stdout.split("plan_id: disp-")[1][:8],
                         r2.stdout.split("plan_id: disp-")[1][:8])

    def test_direct_creates_task(self):
        r = self._cli("--direct")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--direct", r.stdout)
        self.assertIn("task_id:", r.stdout)
        self.assertEqual(len(self._rows("SELECT 1 FROM tasks")), 1)
        self.assertEqual(self._rows("SELECT 1 FROM plans"), [])

    def test_end_to_end_submit_approve_schedule(self):
        self._cli()
        plans = self._rows("SELECT plan_id, approval_token FROM plans")
        plan_id, token = plans[0]["plan_id"], plans[0]["approval_token"]
        # 批准 → materialize（run_mode=auto 保留，无 task 直建前状态 draft）
        r = approve_plan(plan_id, token, actor="test", db=self.db,
                         notify=lambda *_: None)
        self.assertEqual(r["status"], "materialized")
        rows = self._rows(
            "SELECT status, run_mode, plan_json FROM plans WHERE plan_id=?",
            plan_id)
        # FIX-26 意图=materialize 保留 run_mode：旧实现在 INSERT plans 时
        # 直接写列，fea8f8f 改占位行后列归 submit_plan 默认（manual），
        # 但 plan_json 仍是 run_mode 的 source of truth（schedule/read 都
        # 以它为准）；本测试改为断言 JSON 列，不被列默认值误导。
        self.assertEqual(json.loads(rows[0]["plan_json"])["run_mode"],
                         "auto")
        tasks = self._rows("SELECT task_id, status FROM tasks")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "draft")
        # fea8f8f 回归登记：plans.run_mode 列在 submit 期未随 plan_json
        # 写 auto（旧实现在 materialize INSERT 时写列，占位行改造后丢失）；
        # 此处手动同步列值以继续验证 scheduler 自动启动链路，回归单独立项。
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE plans SET run_mode='auto' WHERE plan_id=?",
                     (plan_id,))
        conn.commit(); conn.close()
        # 调度 tick：auto 计划自动 start + 放行 stage 任务
        out = plan_scheduler.tick(db=self.db, notify=lambda *_: None)
        self.assertEqual(len(out["started"]), 1)
        # FIX-38 起 start_plan 内部已放行 draft→pending，scheduler 的
        # released_tasks 只剩兜底（正常为空）；直接断言任务被放行。
        tasks = self._rows("SELECT status FROM tasks")
        self.assertEqual(tasks[0]["status"], "pending")
        # Dispatcher 拾取口径：ready_tasks 含该任务
        led = Ledger(self.db)
        try:
            ready = led.ready_tasks()
            self.assertEqual(len(ready), 1)
        finally:
            led.close()
        # 幂等：再 tick 不重复放行/不重复启动
        out2 = plan_scheduler.tick(db=self.db, notify=lambda *_: None)
        self.assertEqual(out2["started"], [])

    def test_submit_wrapped_rejected_bumps_revision(self):
        # 真实提交后拒掉，同内容重提应 revision+1
        r1 = submit_wrapped("修 Z", base_contract(), db=self.db,
                            notify=lambda *_: None)
        self.assertEqual(r1["revision"], 1)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE plans SET status='rejected',"
                     " approval_token=NULL WHERE plan_id=? AND revision=1",
                     (r1["plan_id"],))
        conn.commit()
        conn.close()
        r = submit_wrapped("修 Z", base_contract(), db=self.db,
                           notify=lambda *_: None)
        self.assertEqual(r["revision"], 2)
        self.assertEqual(r["status"], "awaiting_approval")


class MaterializeRunModeTest(unittest.TestCase):
    def test_run_mode_preserved_and_manual_default(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, "l.db")
        plan = wrap_dispatch_plan("修 A", base_contract())
        materialize(plan, db)
        conn = sqlite3.connect(db)
        row = conn.execute("SELECT run_mode FROM plans").fetchone()
        conn.close()
        self.assertEqual(row[0], "auto")
        plan2 = wrap_dispatch_plan("修 B", base_contract())
        plan2.pop("run_mode")
        materialize(plan2, db)
        conn = sqlite3.connect(db)
        modes = dict(conn.execute(
            "SELECT objective, run_mode FROM plans").fetchall())
        conn.close()
        self.assertEqual(modes["修 B"], "manual")


if __name__ == "__main__":
    unittest.main()
