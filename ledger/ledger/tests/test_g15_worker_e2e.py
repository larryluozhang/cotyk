"""G15 二审 worker 端到端契约测试（六条目标行为锁定）。

背景（G15 v2 设计意图）：一审（模型 A，如 auto:check）只出初判；high
风险必须由【另一个模型】（目标默认档 auto:review01）、【看着真实 diff】
独立复核，worker 另做 git tree 清单 vs 送审清单的确定性覆盖核验
（review_state_json），最后过 EligibilityChecker 全条件矩阵才允许自动
合并。本文件只锁 worker 侧契约（prompt 组装 / 持久化 / 模型异构 /
覆盖核验 / 过期清扫），不碰 merge_gate 收结果侧。

锁定的六条契约：
1. build_review_prompt（high 档）的 prompt 同时含【diff 全量】标记、
   full_diff 正文（diff 摘要里不出现的特征行）与文件清单路径——
   worker 侧送审 prompt 必须达到同等级证据强度。
2. enqueue 入队时把 diff 正文持久化在 job 行上（存哪列不限——新列或
   prompt_json 内嵌均可），worker 仅凭 job 行就能构造含真实 diff 的
   prompt。当前实现只存 diff_hash，worker 无从拿 diff——预期失败。
3. run_job_once 送模型的 prompt 是 review prompt（含【diff 全量】与
   diff 正文），不是 prompt_json 的 JSON 序列化（不得以
   '{"first_pass"' 开头）。当前实现直接 json.dumps(prompt_json) 送模型
   ——预期失败。
4. 二审模型与一审不同：g15_jobs 暴露的常量/函数（如 SECOND_PASS_MODEL，
   目标默认档 auto:review01）不得等于一审模型。当前无任何暴露——预期
   失败。
5. _SSH_FN 注入下，worker 跑一轮必落 review_state_json，未送审路径进
   uncovered_paths（file_list 缺 b.py → uncovered == ["ledger/b.py"]）。
6. sweep_expired_pending：deadline_at 已过仍 PENDING 的 job 被清扫到
   终态 REVIEW_TIMEOUT（不再 PENDING），claim_job 不再认领。当前无此
   函数——预期失败。

每个测试独立 :memory: 库、独立 job；不 sleep、不 ssh、不触网
（router 一律注入 fake）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_g15_worker_e2e.py -q
"""
import json
import sqlite3
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import g15_jobs as gj
from ledger.g15_llm_review import build_review_prompt

MR_ID = "mr" + "1" * 31
TASK_ID = "t" * 32
BASE_SHA = "b" * 40
HEAD_SHA = "h" * 40
# diff 正文（含特征行 +def hello():，仅存在于 full_diff，摘要里不出现）
DIFF_TEXT = ("diff --git a/ledger/a.py b/ledger/a.py\n"
             "--- a/ledger/a.py\n+++ b/ledger/a.py\n@@ -0,0 +1,2 @@\n"
             "+def hello():\n+    return 1\n")
DIFF_SUMMARY = "diff --git a/ledger/a.py b/ledger/a.py（仅摘要）"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    gj.ensure_g15_jobs_schema(conn)
    return conn


def _enqueue(conn, **over) -> str:
    args = dict(head_sha=HEAD_SHA, diff_text=DIFF_TEXT,
                objective="把 hello() 加进 ledger/a.py",
                risk_report={"tier": "high", "blocking": True},
                prompt_json={"first_pass": {"model_id": "auto:check",
                                            "verdict": "APPROVE"}},
                files=[("ledger/a.py", "M")], file_list=["ledger/a.py"],
                binary_list=[], tier="high",
                policy_version=gj.G15_POLICY_VERSION)
    args.update(over)
    return gj.enqueue(conn, MR_ID, TASK_ID, **args)


def _second_pass_model_declared():
    """从 g15_jobs 暴露的常量/函数取二审模型声明（目标行为入口）。"""
    for name in ("SECOND_PASS_MODEL", "SECOND_PASS_LADDER", "REVIEW_MODEL"):
        v = getattr(gj, name, None)
        if isinstance(v, str) and v.strip():
            return v.strip()
    fn = getattr(gj, "second_pass_model", None)
    if callable(fn):
        return fn("auto:check")
    return None


class _FakeResult:
    def __init__(self, ok=True, text="VERDICT: APPROVE\nREASON: 二审复核通过",
                 model_id="auto:review01", reason=None):
        self.ok = ok
        self.text = text
        self.model_id = model_id
        self.reason = reason


class CaptureRouter:
    """注入用 fake router：捕获 route() 实收 prompt，绝不真调网关。"""

    def __init__(self, result=None):
        self.result = result or _FakeResult()
        self.calls = 0
        self.prompts = []
        self.systems = []
        self.tiers = []

    def route(self, prompt, system=None, risk_tier=None, **kw):
        self.calls += 1
        self.prompts.append(prompt)
        self.systems.append(system)
        self.tiers.append(risk_tier)
        return self.result


# ---------- 契约 1：review prompt 必须含全量 diff 正文 ----------
class BuildReviewPromptTest(unittest.TestCase):
    def test_build_review_prompt_includes_full_diff(self):
        mr = {"merge_request_id": MR_ID, "task_id": TASK_ID,
              "target_branch": "main", "target_base_sha": BASE_SHA,
              "head_sha": HEAD_SHA}
        data = {"files": [("ledger/a.py", "M"), ("ledger/b.py", "A")],
                "diff_text": DIFF_SUMMARY, "full_diff": DIFF_TEXT}
        p = build_review_prompt(mr, {"tier": "high", "blocking": True}, data)
        self.assertIn("【diff 全量】", p)
        # 特征行只存在于 full_diff（摘要刻意不含）→ 强制全量正文进 prompt
        self.assertIn("+def hello():", p)
        self.assertIn("ledger/a.py", p)
        self.assertIn("ledger/b.py", p)


# ---------- 契约 2：入队持久化必须留住 diff 正文（worker 的弹药） ----------
class EnqueuePersistenceTest(unittest.TestCase):
    def test_job_prompt_persisted_by_enqueue_contains_diff(self):
        conn = _conn()
        job_id = _enqueue(conn)
        self.assertIsNotNone(job_id)
        row = conn.execute("SELECT * FROM g15_jobs WHERE g15_job_id=?",
                           (job_id,)).fetchone()
        self.assertIsNotNone(row)
        # 不规定存哪一列（新列 / prompt_json 内嵌均可）：把整行序列化后
        # 特征行必须在场——worker 仅凭 job 行就能构造含真实 diff 的 prompt。
        persisted = json.dumps(dict(row), ensure_ascii=False)
        self.assertIn("+def hello():", persisted,
                      "enqueue 必须把 diff 正文持久化到 job 行（当前只存 "
                      "diff_hash，worker 无法构造含 diff 的送审 prompt）")
        self.assertIn("ledger/a.py", persisted)


# ---------- 契约 3：worker 送的是 review prompt，不是 prompt_json 原样 JSON ----------
class WorkerPromptTest(unittest.TestCase):
    def test_worker_uses_review_prompt_not_raw_prompt_json(self):
        conn = _conn()
        job_id = _enqueue(conn)
        self.assertIsNotNone(job_id)
        router = CaptureRouter()
        try:
            gj._SSH_FN = lambda host, cmd: (
                0, "M\tledger/a.py\n" if "--name-status" in cmd
                else DIFF_TEXT)
            out = gj.run_job_once(conn, "w-test", router=router,
                                  sleep=lambda s: None)
        finally:
            gj._SSH_FN = None
        self.assertIsNotNone(out)
        self.assertEqual(out["job_id"], job_id)
        self.assertEqual(out["status"], gj.JOB_ELIGIBILITY)
        self.assertEqual(router.calls, 1)
        prompt = router.prompts[0]
        self.assertIn("【diff 全量】", prompt,
                      "worker 送审 prompt 必须含【diff 全量】段（真实 diff "
                      "正文），不能只有一审 prompt_json")
        self.assertIn("+def hello():", prompt)
        self.assertFalse(prompt.lstrip().startswith('{"first_pass"'),
                         "worker 不得把 prompt_json 原样 JSON 序列化送模型")


# ---------- 契约 4：二审模型必须与一审不同 ----------
class SecondPassModelTest(unittest.TestCase):
    def test_second_pass_model_differs_from_first_pass(self):
        first_pass_model = "auto:check"   # prompt_json.first_pass.model_id
        second = _second_pass_model_declared()
        self.assertIsNotNone(
            second,
            "g15_jobs 应暴露二审模型选择（模块常量 SECOND_PASS_MODEL/"
            "SECOND_PASS_LADDER 或 second_pass_model() 函数；目标默认档 "
            "auto:review01），当前无任何暴露")
        self.assertNotEqual(second, first_pass_model,
                            "二审不得与一审同模型（一审 %s，二审 %s）"
                            % (first_pass_model, second))


# ---------- 契约 5：覆盖核验（_SSH_FN 注入 → review_state_json） ----------
class ReviewStateCoverageTest(unittest.TestCase):
    def _seed_mr_task(self, conn):
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY,"
                     " title TEXT, contract_json TEXT)")
        conn.execute("CREATE TABLE merge_requests (merge_request_id TEXT"
                     " PRIMARY KEY, task_id TEXT, target_branch TEXT,"
                     " target_base_sha TEXT, head_sha TEXT, status TEXT,"
                     " risk_report TEXT)")
        conn.execute("INSERT INTO tasks VALUES (?,?,?)",
                     (TASK_ID, "G15 二审任务",
                      json.dumps({"host": "h1", "repo": "/r"})))
        conn.execute("INSERT INTO merge_requests VALUES (?,?,?,?,?,?,?)",
                     (MR_ID, TASK_ID, "main", BASE_SHA, HEAD_SHA,
                      "approved", json.dumps({"tier": "high"})))
        conn.commit()

    def test_ssh_fn_injection_produces_review_state(self):
        conn = _conn()
        self._seed_mr_task(conn)
        job_id = _enqueue(conn, file_list=["ledger/a.py"])  # b.py 未送审
        self.assertIsNotNone(job_id)
        gj._SSH_FN = lambda host, cmd: (0, "M\tledger/a.py\nA\tledger/b.py\n")
        try:
            router = CaptureRouter()
            out = gj.run_job_once(conn, "w-test", router=router,
                                  sleep=lambda s: None)
        finally:
            gj._SSH_FN = None
        self.assertIsNotNone(out)
        row = conn.execute("SELECT review_state_json FROM g15_jobs"
                           " WHERE g15_job_id=?", (job_id,)).fetchone()
        self.assertTrue(row["review_state_json"],
                        "worker 必须落 review_state_json（git tree 变更清单 "
                        "vs 送审清单的确定性比对结果）")
        state = json.loads(row["review_state_json"])
        self.assertEqual(state["uncovered_paths"], ["ledger/b.py"])


# ---------- 契约 6：过期 PENDING 清扫到终态，不再被认领 ----------
class ExpiredPendingSweepTest(unittest.TestCase):
    def test_expired_pending_job_is_swept_to_terminal(self):
        conn = _conn()
        job_id = _enqueue(conn)
        self.assertIsNotNone(job_id)
        conn.execute("UPDATE g15_jobs SET deadline_at=?"
                     " WHERE g15_job_id=?",
                     (gj._iso(time.time() - 5), job_id))
        conn.commit()
        gj.sweep_expired_pending(conn)     # 目标行为：新增清扫函数
        row = conn.execute("SELECT status FROM g15_jobs WHERE g15_job_id=?",
                           (job_id,)).fetchone()
        self.assertEqual(row["status"], gj.JOB_TIMEOUT,   # REVIEW_TIMEOUT 终态
                         "deadline 已过仍 PENDING 的 job 必须被清扫到"
                         " REVIEW_TIMEOUT 终态，实际=%s" % row["status"])
        self.assertIsNone(gj.claim_job(conn, "w-other"),
                          "终态 job 不得再被 claim_job 认领")


if __name__ == "__main__":
    unittest.main()


# ---------- 契约 7：二审梯队不得被环境变量绕过（红线加固） ----------
class SecondPassLadderGuardTest(unittest.TestCase):
    def test_env_cannot_reintroduce_first_pass_model(self):
        """生产里 RECOVERY_LLM_LADDER 常被设成一审同款模型。

        若直接信任该环境变量，二审就会退回「同一模型自己核自己」——
        红线被一个环境变量静默绕过。second_pass_ladder 必须无条件剔除
        一审模型。
        """
        ladder = gj.second_pass_ladder(
            "auto:check", configured="auto:check,auto:review01")
        self.assertNotIn("auto:check", ladder)
        self.assertEqual(ladder[0], "auto:review01")

    def test_all_models_same_as_first_pass_still_yields_distinct(self):
        """梯队里只有一审模型时：返回 distinct 模型，或抛错（宁可不审也不自审）。

        绝不允许返回含一审模型的梯队——把自审当二审是最坏结果。
        """
        try:
            ladder = gj.second_pass_ladder("auto:review01",
                                           configured="auto:review01")
        except ValueError:
            return                      # 无替代模型 → 显式拒绝，可接受
        self.assertNotIn("auto:review01", ladder,
                         "二审梯队不得包含一审模型（自审）")
        self.assertTrue(ladder)


# ---------- 契约 8：没有 diff 的二审不得自动授权（红线最后一道闸） ----------
class NoDiffNoAutoApproveTest(unittest.TestCase):
    def test_eligibility_rejects_job_without_persisted_diff(self):
        """历史 job（无 evidence.diff_text）即使二审 APPROVE 也不得委托批准。

        「第二个模型没看过 diff 就点头」不是独立复核，必须转人工。
        """
        conn = _conn()
        job_id = _enqueue(conn)
        self.assertIsNotNone(job_id)
        # 抹掉 evidence.diff_text，模拟历史 job
        row = conn.execute("SELECT prompt_json FROM g15_jobs WHERE g15_job_id=?",
                           (job_id,)).fetchone()
        pj = json.loads(row["prompt_json"])
        pj["evidence"]["diff_text"] = ""
        conn.execute("UPDATE g15_jobs SET prompt_json=?, status=?,"
                     " llm_verdict='APPROVE', llm_reason='ok', llm_model_id=? "
                     " WHERE g15_job_id=?",
                     (json.dumps(pj), gj.JOB_ELIGIBILITY, "auto:review01",
                      job_id))
        conn.execute("UPDATE g15_jobs SET review_state_json=?"
                     " WHERE g15_job_id=?",
                     (json.dumps({"uncovered_paths": []}), job_id))
        conn.commit()
        job = conn.execute("SELECT * FROM g15_jobs WHERE g15_job_id=?",
                           (job_id,)).fetchone()

        class _NeedMR:
            def execute(self, *a, **k):
                class R:
                    def fetchone(self_inner):
                        return None
                return R()

        checker = gj.EligibilityChecker(_NeedMR())
        result = checker.check(dict(job))
        checks = {c["check"]: c["passed"] for c in result["checks"]}
        self.assertFalse(checks.get("reviewed_with_diff"),
                         "无 diff 的 job 必须 reviewed_with_diff=False")
        self.assertNotEqual(result["verdict"], gj.JOB_DELEGATED,
                            "无 diff 的二审不得委托批准")


# ---------- 契约 9：文件清单归一化（不把 A/M 当成路径） ----------
class FileListNormalizationTest(unittest.TestCase):
    def test_prompt_renders_paths_not_status_letters(self):
        conn = _conn()
        self._seed(conn)
        job_id = _enqueue(conn)
        job = dict(conn.execute("SELECT * FROM g15_jobs WHERE g15_job_id=?",
                                (job_id,)).fetchone())
        prompt = gj.build_second_pass_prompt(job)
        self.assertIn("ledger/a.py", prompt, "文件清单必须显示真实路径")
        self.assertNotIn("  - A\n", prompt, "不得把状态字母 A 当路径渲染")
        self.assertNotIn("  - M\n", prompt, "不得把状态字母 M 当路径渲染")

    def _seed(self, conn):
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY,"
                     " title TEXT, contract_json TEXT)")
        conn.execute("CREATE TABLE merge_requests (merge_request_id TEXT"
                     " PRIMARY KEY, task_id TEXT, target_branch TEXT,"
                     " target_base_sha TEXT, head_sha TEXT, status TEXT,"
                     " risk_report TEXT)")
        conn.commit()
