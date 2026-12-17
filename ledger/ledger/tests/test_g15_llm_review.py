"""G15-LLM-A：critical/high 审批接入 LLM 复核（A 保守档）单测。

五路径（合同验收）：
1. high + mock approve → 自动批准合并（llm_auto_merge 审计 + merged）
2. high + mock reject → g15 blocked 转人工（附 LLM 理由）
3. critical + mock approve → 仍待人工（不自动、无倒计时）且审批卡含 llm_review
4. LLM 失败（fail-closed）→ ESCALATE_HUMAN 转人工，绝不静默放行
5. 幂等：同一 MR 的 LLM 复核只调一次（llm_g15_judge 存在即跳过）

还覆盖：一审结合合同验收判据逐条判断（extract_acceptance_criteria
+ build_review_prompt 【合同验收判据】 + ACCEPTANCE 解析 + REJECT/OBJECTIVE_GAP 路径)

e2e 用本地临时 git 仓（远端目录当 origin），真实走 candidate→merge 管道。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_g15_llm_review.py -q
"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import Ledger
from ledger.change_risk import ensure_pipeline_schema
from ledger.g15_llm_review import (ACCEPTANCE_MAX_CHARS, DIFF_MAX_CHARS,
                                   build_review_prompt,
                                   extract_acceptance_criteria,
                                   llm_review_card, llm_tier_for,
                                   parse_acceptance_coverage,
                                   parse_verdict, run_llm_judge)
from ledger.change_risk import (FULL_DIFF_EXCLUDE, FULL_DIFF_MAX_CHARS,
                                collect_full_diff)
from ledger.merge_gate import MergeGate
from ledger import g15_jobs as gj


# ---------- 纯函数 ----------
class PureFnTest(unittest.TestCase):
    def test_parse_verdict_and_reason(self):
        v, r = parse_verdict("VERDICT: APPROVE\nREASON: 无红线，diff 与任务一致")
        self.assertEqual(v, "APPROVE")
        self.assertIn("无红线", r)
        v, r = parse_verdict("verdict: reject\nreason: 命中密钥特征\n")
        self.assertEqual(v, "REJECT")

    def test_parse_verdict_failure_returns_none(self):
        v, r = parse_verdict("我不知道，随便说说")
        self.assertIsNone(v)
        self.assertTrue(r)

    def test_llm_tier_mapping(self):
        self.assertEqual(llm_tier_for("high"), "high")
        self.assertEqual(llm_tier_for("critical"), "low")
        self.assertEqual(llm_tier_for(None), "low")

    def test_build_prompt_contains_materials(self):
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        report = {"tier": "high", "blocking": False,
                  "hits": [{"check": "path_scope", "severity": "high",
                            "detail": "越界"}]}
        data = {"files": [("a.py", "M"), ("b.py", "A")],
                "diff_text": "--- a.py\n+++ a.py\n+print(1)"}
        p = build_review_prompt(mr, report, data)
        self.assertIn("a.py", p)
        self.assertIn("path_scope", p)
        self.assertIn("print(1)", p)
        big = {"files": [(f"f{i}", "M") for i in range(100)],
               "diff_text": "x" * (DIFF_MAX_CHARS + 100)}
        p2 = build_review_prompt(mr, report, big)
        self.assertLess(len(p2), DIFF_MAX_CHARS + 4000)

    def test_low_tier_prompt_omits_full_diff(self):
        """JUDGE-EVPACK：low/standard 档不附全量 diff（省 token）。"""
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        report = {"tier": "low", "blocking": False, "hits": []}
        data = {"files": [("a.py", "M")], "diff_text": "+x",
                "full_diff": "+FULLBODY", "full_diff_meta": {}}
        self.assertNotIn("【diff 全量】", build_review_prompt(mr, report, data))
        report_high = dict(report, tier="high")
        p = build_review_prompt(mr, report_high, data)
        self.assertIn("【diff 全量】", p)
        self.assertIn("+FULLBODY", p)

    def test_high_prompt_with_full_diff_has_body_no_missing_note(self):
        """EVIDENCE-DEGRADE：送审的 high prompt 必含【diff 全量】正文，
        且不再出现"未提供"标注（降级案在 merge_gate 侧拦截，不送 LLM）。"""
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        report = {"tier": "high", "blocking": False, "hits": []}
        body = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n"
        data = {"files": [("x.py", "M")], "diff_text": body,
                "full_diff": body, "full_diff_meta": {"excluded": 0,
                                                      "truncated": False,
                                                      "original_chars": len(body)}}
        p = build_review_prompt(mr, report, data)
        self.assertIn("【diff 全量】", p)
        self.assertIn("+new", p)
        self.assertNotIn("未提供——", p)


    def test_extract_acceptance_criteria_field(self):
        """合同 acceptance_criteria 字段直接取用（字符串/列表）。"""
        self.assertEqual(
            extract_acceptance_criteria({"acceptance_criteria": "A1: 迁移有 DEFAULT"}),
            "A1: 迁移有 DEFAULT")
        lst = ["A1 迁移有 DEFAULT", "A2 全量 diff 入库"]
        self.assertEqual(extract_acceptance_criteria({"acceptance_criteria": lst}),
                         "A1 迁移有 DEFAULT\nA2 全量 diff 入库")

    def test_extract_acceptance_criteria_markdown_section(self):
        """从 prompt 的 ## 验收 markdown 小节提取，至下一同级标题截止。"""
        prompt = ("# 目标\n造迁移\n\n## 验收\n- A1 迁移有 DEFAULT\n"
                  "- A2 对账脚本无漂移\n\n## 其他\n无关内容")
        out = extract_acceptance_criteria({"prompt": prompt})
        self.assertIn("A1 迁移有 DEFAULT", out)
        self.assertIn("A2 对账脚本无漂移", out)
        self.assertNotIn("无关内容", out)

    def test_extract_acceptance_criteria_absent_returns_empty(self):
        """两者皆无 → 空串。"""
        self.assertEqual(extract_acceptance_criteria({}), "")
        self.assertEqual(extract_acceptance_criteria({"prompt": "no acceptance"}),
                         "")
        self.assertEqual(extract_acceptance_criteria(None), "")

    def test_extract_acceptance_criteria_truncates(self):
        """超长截断并标注 …（截断）。"""
        long = "A" * (ACCEPTANCE_MAX_CHARS + 100)
        out = extract_acceptance_criteria({"acceptance_criteria": long})
        self.assertEqual(len(out), ACCEPTANCE_MAX_CHARS + len("\n…（截断）"))
        self.assertTrue(out.endswith("…（截断）"))

    def test_build_prompt_includes_acceptance_section(self):
        """build_review_prompt 带上【合同验收判据】及验收文本。"""
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        report = {"tier": "low", "blocking": False, "hits": []}
        data = {"files": [], "diff_text": "",
                "acceptance": "验收A: 迁移有 DEFAULT"}
        p = build_review_prompt(mr, report, data)
        self.assertIn("【合同验收判据】", p)
        self.assertIn("验收A: 迁移有 DEFAULT", p)
        self.assertNotIn("（未提供）", p)

    def test_build_prompt_acceptance_not_provided_marked(self):
        """未提供验收判据时明确标注（未提供），不静默省略。"""
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        report = {"tier": "low", "blocking": False, "hits": []}
        data = {"files": [], "diff_text": ""}
        p = build_review_prompt(mr, report, data)
        self.assertIn("【合同验收判据】（未提供）", p)

    def test_parse_acceptance_coverage(self):
        """ACCEPTANCE: 行解析成逐项覆盖判断；非法/缺失返回 []。"""
        text = ("VERDICT: REJECT\nREJECTION_CLASS: OBJECTIVE_GAP\n"
                "ACCEPTANCE: [{\"item\": \"迁移 DEFAULT\", \"status\": \"missing\"}]")
        cov = parse_acceptance_coverage(text)
        self.assertEqual(cov, [{"item": "迁移 DEFAULT", "status": "missing"}])
        self.assertEqual(parse_acceptance_coverage("no acceptance line"), [])
        self.assertEqual(parse_acceptance_coverage("ACCEPTANCE: []"), [])
        self.assertEqual(parse_acceptance_coverage(""), [])

    def test_rejection_class_parsing(self):
        """REJECTION_CLASS 经 run_llm_judge 落入返回值。"""
        class _R:
            def __init__(self, text):
                self.ok = True
                self.text = text
                self.model_id = "m"
                self.reason = None
                self.attempt_log = []
        class _Router:
            def route(self, prompt, system=None, risk_tier=None, **kw):
                return _R("VERDICT: REJECT\nREJECTION_CLASS: OBJECTIVE_GAP\n"
                          "REASON: 迁移无 DEFAULT\nACCEPTANCE: []")
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        out = run_llm_judge(None, mr, {"tier": "high"},
                            {"files": [], "diff_text": ""}, router=_Router())
        self.assertEqual(out["verdict"], "REJECT")
        self.assertEqual(out["rejection_class"], "OBJECTIVE_GAP")
        self.assertEqual(out["acceptance_coverage"], [])


    def test_build_second_pass_prompt_carries_acceptance(self):
        """二审重建 prompt 带上合同验收判据。"""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        gj.ensure_g15_jobs_schema(conn)
        job_id = gj.enqueue(
            conn, "mr" + "1" * 30, "t" * 32,
            head_sha="h" * 40, diff_text="+def hello():",
            objective="obj", risk_report={"tier": "high"},
            prompt_json={"first_pass": {"model_id": "m", "verdict": "APPROVE"},
                         "acceptance": "验收A: 迁移必须带 DEFAULT"},
            files=[("ledger/a.py", "M")], file_list=["ledger/a.py"],
            binary_list=[], tier="high",
            policy_version=gj.G15_POLICY_VERSION)
        self.assertIsNotNone(job_id)
        job = dict(conn.execute("SELECT * FROM g15_jobs WHERE g15_job_id=?",
                                (job_id,)).fetchone())
        prompt = gj.build_second_pass_prompt(job)
        self.assertIn("【合同验收判据】", prompt)
        self.assertIn("验收A: 迁移必须带 DEFAULT", prompt)

    def test_build_second_pass_prompt_marks_acceptance_absent(self):
        """未提供验收判据时二审 prompt 明确标注。"""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        gj.ensure_g15_jobs_schema(conn)
        job_id = gj.enqueue(
            conn, "mr" + "2" * 30, "t" * 32,
            head_sha="h" * 40, diff_text="+x",
            objective="obj", risk_report={"tier": "high"},
            prompt_json={"first_pass": {"model_id": "m", "verdict": "APPROVE"}},
            files=[("a.py", "M")], file_list=["a.py"],
            binary_list=[], tier="high",
            policy_version=gj.G15_POLICY_VERSION)
        self.assertIsNotNone(job_id)
        job = dict(conn.execute("SELECT * FROM g15_jobs WHERE g15_job_id=?",
                                (job_id,)).fetchone())
        prompt = gj.build_second_pass_prompt(job)
        self.assertIn("【合同验收判据】（未提供）", prompt)


# ---------- mock router ----------
class _FakeResult:
    def __init__(self, ok, text="", model_id="kimi-k2.8", reason=None,
                 attempt_log=None):
        self.ok = ok
        self.text = text
        self.model_id = model_id
        self.reason = reason
        self.attempt_log = attempt_log or []


class FakeRouter:
    """按脚本回放；记录调用次数与入参。"""

    def __init__(self, script):
        self.script = list(script)     # [(RouteResult, expected_tier)]
        self.calls = 0
        self.prompts = []
        self.tiers = []

    def route(self, prompt, system=None, risk_tier=None, **kw):
        self.calls += 1
        self.prompts.append(prompt)
        self.tiers.append(risk_tier)
        result, want_tier = self.script.pop(0)
        assert risk_tier == want_tier, (risk_tier, want_tier)
        return result


def _approve(text="VERDICT: APPROVE\nREASON: 七项全过且无红线"):
    return _FakeResult(True, text=text)


def _reject(reason="越界写入 etc/passwd", cls=None, acc=None):
    lines = ["VERDICT: REJECT", f"REASON: {reason}"]
    if cls:
        lines.append(f"REJECTION_CLASS: {cls}")
    if acc is not None:
        import json as _json
        lines.append("ACCEPTANCE: " + _json.dumps(acc, ensure_ascii=False))
    return _FakeResult(True, text="\n".join(lines))


def _failing():
    return _FakeResult(False, reason="ladder_exhausted", model_id=None)


# ---------- e2e 基建 ----------
def _run(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, shell=True,
                       capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stdout + p.stderr)


class _Local:
    def __init__(self, d):
        self.d = d

    def ssh(self, host, cmd):
        return _run(cmd, cwd=self.d)


class G15LlmReviewE2E(unittest.TestCase):
    """临时库 + 本地 git 仓，真实走 candidate → merge 管道。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = str(root / "ledger.db")
        self.L = Ledger(self.db)
        ensure_pipeline_schema(self.L.conn)
        # 本地 git 仓：init main → 基线提交；克隆到 worker 加提交
        self.remote = root / "origin.git"
        _run(f"git init --bare -b main {self.remote}")
        seed = root / "seed"
        seed.mkdir()
        _run("git init -b main . && git config user.email t@t && "
             "git config user.name t", cwd=seed)
        (seed / "README.md").write_text("base\n")
        _run("git add -A && git commit -m base", cwd=seed)
        _run(f"git remote add origin {self.remote} && "
             "git push origin main", cwd=seed)
        self.wt = root / "wt"
        _run(f"git clone -b main {self.remote} {self.wt}")
        _run("git config user.email t@t && git config user.name t &&"
             " git checkout -b bridge/test", cwd=self.wt)
        # 三档 diff 分开提交，各用例按 tier 取对应 head_sha：
        # feat.py → standard；payment.py → high；.gitmodules → critical。
        (self.wt / "feat.py").write_text("print('ok')\n")
        _run("git add -A && git commit -m feat", cwd=self.wt)
        rc, head = _run("git rev-parse HEAD", cwd=self.wt)
        self.standard_head = head.strip()
        (self.wt / "payment.py").write_text("def pay(): pass\n")
        _run("git add -A && git commit -m payment", cwd=self.wt)
        rc, head = _run("git rev-parse HEAD", cwd=self.wt)
        self.high_head = head.strip()
        (self.wt / ".gitmodules").write_text('[submodule "x"]\n')
        _run("git add -A && git commit -m subm", cwd=self.wt)
        rc, head = _run("git rev-parse HEAD", cwd=self.wt)
        self.critical_head = head.strip()
        # candidate 管道在合同 repo 上合并：worker 交付后必须回到 main，
        # 否则 merge --no-ff candidate 在 bridge 分支上是 "Already up to date"
        # 假成功（worker 仓的 main 永远停在 base，ancestor 核验必挂）
        _run("git checkout main", cwd=self.wt)
        rc, base = _run("git merge-base HEAD origin/main", cwd=self.wt)
        self.base = base.strip()
        self.repo = str(self.wt)
        # diff 采集目录兜底（resolve_wt_path 无 bridge/session meta 时空串，
        # 等价 FIX-9 plain 复用会话的 session meta worktree_path 兜底）
        self.diff_cwd = self.repo
        self._notices = []

    def tearDown(self):
        self.L.close()
        self.tmp.cleanup()

    # -- 建 task/attempt/MR 并调 _run_g15 --
    def _make_mr(self, tier, contract_extra=None):
        """按 tier 取对应 head_sha（真实 analyze 路径）。"""
        base = {"repo": self.repo, "host": "local",
                "prompt": "p", "target_branch": "main"}
        base.update(contract_extra or {})
        contract = json.dumps(base)
        t = self.L.create_task(f"G15-LLM {tier} 任务", contract)
        self.L.transition_task(t, "pending", actor_type="planner")
        aid = self.L.create_attempt(t, dispatch_id=f"{t}:a1")
        for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
            self.L.transition_task(t, st, actor_type="d")
        self.L.conn.execute(
            "UPDATE attempts SET session_key='s1', host_id='local',"
            " status='completed' WHERE attempt_id=?", (aid,))
        head = {"standard": self.standard_head, "high": self.high_head,
                "critical": self.critical_head}[tier]
        mr_id = "mr" + {"standard": "1", "high": "2", "critical": "3"}[tier] \
            + "0" * 29
        self.L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr_id, t, aid, head, "main", self.base, "sha256:x",
             "approved", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"))
        self.L.conn.commit()
        # G15-REGRESSION-FIX：授权门第 3 条要求任务持有 G0/G1 通过证据，
        # 第 4 条要求 worker 侧覆盖核验能拿到 git tree 清单。原夹具两者
        # 都没造（`_SSH_FN` 更是从未注入），导致「high approve → 委托批准」
        # 这条主路径恒失败——测的是一条从未接通的路。这里补齐真实前提。
        for gate_name in ("G0", "G1"):
            self.L.record_validation(
                attempt_id=aid, gate=gate_name, status="passed",
                subject_sha=head, evaluator_type="command",
                idempotency_key=f"{aid}:{gate_name}:fixture",
                evidence={"by": "test-fixture"})
        self.L.conn.commit()
        gj.configure_ssh(_Local(self.diff_cwd).ssh)
        return t, aid, mr_id

    def _gate(self):
        gate = MergeGate(self.L, notify=self._notices.append,
                         ssh=_Local(self.wt).ssh, bridges={})
        gate._wt_path = lambda att: self.diff_cwd   # 采集目录兜底
        # candidate 管道 merge --no-ff 取的是工人分支（bridge/*）——
        # 但本地测试仓 worker 交付后已 checkout main（真实现场 worker
        # worktree 停在 bridge 分支），_branch_of 从现场 git 问到 main
        # 会得 "Already up to date" 假成功。覆盖为真实工人分支。
        gate._branch_of = lambda attempt_id, host="": "bridge/test"
        return gate

    def _run_g15_with(self, mr_id, router):
        """调真实 _run_g15，只把 LLM judge 换成 mock router。
        注入路径：替换 gate 实例的 _llm_router（惰性持有者），
        不动模块级 run_llm_judge。"""
        gate = self._gate()
        gate._llm_router = router
        mr = self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        return gate._run_g15(mr)

    def _mr(self, mr_id):
        self.L.conn.commit()
        return self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()

    def _decisions(self, mr_id, kind):
        return [json.loads(r["evidence"]) for r in self.L.conn.execute(
            "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=?", (mr_id, kind))]

    # ---------- 路径 1：high approve → 入队二审 job → 授权门批准合并 ----------
    def test_high_approve_auto_merges(self):
        """G15 v2：high 一审 approve 不再同步自动批——入队异步二审 job，
        授权门（EligibilityChecker 全条件矩阵）全过后由 merge_gate 收结果
        置 DELEGATED_APPROVED，与人工批2 同效进 candidate 管道。"""
        t, aid, mr_id = self._make_mr("high")
        router = FakeRouter([(_approve(), "high")])
        cont = self._run_g15_with(mr_id, router)
        # 新语义：不立即续管道，等异步二审
        self.assertFalse(cont, f"notices={self._notices}")
        self.assertEqual(router.calls, 1)
        mr = self._mr(mr_id)
        self.assertEqual(mr["g15_status"], "blocked")   # 等二审
        # 二审 job 已入队
        job = self.L.conn.execute(
            "SELECT * FROM g15_jobs WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], gj.JOB_PENDING)
        # 模拟 worker 写回 APPROVE + 授权门全条件满足的 review_state
        gj._write_review_state(self.L.conn, dict(job))
        self.L.conn.execute(
            "UPDATE g15_jobs SET status=?, llm_verdict='APPROVE',"
            " llm_reason='ok', llm_model_id='kimi-k2.8', llm_elapsed_s=1.0"
            " WHERE g15_job_id=?", (gj.JOB_ELIGIBILITY, job["g15_job_id"]))
        self.L.conn.commit()
        # merge_gate 收结果 → 授权门全过 → DELEGATED_APPROVED
        gate = self._gate()
        gate._g15_jobs_tick()
        mr = self._mr(mr_id)
        self.assertEqual(mr["g15_status"], "approved")
        self.assertEqual(mr["status"], "approved")
        self.assertTrue(str(mr["approved_by"]).startswith("g15:"))
        # 委托批准决策落账（含七元组绑定）
        delg = self._decisions(mr_id, "g15_delegated_approve")
        self.assertEqual(len(delg), 1)
        self.assertIn("seven_tuple", delg[0])
        self.assertEqual(delg[0]["job_id"], job["g15_job_id"])
        # 续走 candidate → merge 管道
        gate._execute_approved()
        mr = self._mr(mr_id)
        self.assertEqual(mr["status"], "merged")
        self.assertEqual(self.L.get_task(t)["status"], "merged")
        rc, out = _run(f"git -C {self.remote} log --oneline main | head -5")
        self.assertIn("payment", out)

    # ---------- 路径 2：high reject → 转人工附理由 ----------
    def test_high_reject_blocked_with_reason(self):
        _, _, mr_id = self._make_mr("high")
        router = FakeRouter([(_reject("命中密钥特征"), "high")])
        cont = self._run_g15_with(mr_id, router)
        self.assertFalse(cont)
        mr = self._mr(mr_id)
        self.assertEqual(mr["status"], "approved")
        self.assertEqual(mr["g15_status"], "blocked")
        judge = self._decisions(mr_id, "llm_g15_judge")
        self.assertEqual(judge[0]["verdict"], "REJECT")
        self.assertIn("密钥", judge[0]["reason"])
        auto = self._decisions(mr_id, "llm_auto_merge")
        self.assertFalse(auto[0]["auto_approved"])

    # ---------- 路径 3：critical approve → 只预审不自动 ----------
    def test_critical_approve_precheck_only(self):
        t, aid, mr_id = self._make_mr("critical")
        router = FakeRouter([(_approve(), "low")])
        cont = self._run_g15_with(mr_id, router)
        self.assertFalse(cont)
        mr = self._mr(mr_id)
        self.assertEqual(mr["status"], "approved")
        self.assertEqual(mr["g15_status"], "blocked")   # 仍待人工，无自动
        self.assertNotEqual(mr["approved_by"], "llm:g15_recovery_judge")
        judge = self._decisions(mr_id, "llm_g15_judge")
        self.assertEqual(judge[0]["verdict"], "APPROVE")
        self.assertTrue(judge[0]["is_precheck"])
        auto = self._decisions(mr_id, "llm_auto_merge")
        self.assertFalse(auto[0]["auto_approved"])
        # 人工批2后才合并：手动解锁 g15 再走管道
        self.L.conn.execute(
            "UPDATE merge_requests SET g15_status='approved' WHERE"
            " merge_request_id=?", (mr_id,))
        self._gate()._execute_approved()
        self.assertEqual(self._mr(mr_id)["status"], "merged")
        self.assertEqual(self.L.get_task(t)["status"], "merged")

    # ---------- 路径 4：LLM 失败 fail-closed → ESCALATE_HUMAN ----------
    def test_acceptance_gap_reject_objective_gap_and_card(self):
        """一审：物资验收判据 + diff 缺项 + REJECT/OBJECTIVE_GAP。
        验证 parse 出 verdict=REJECT、rejection_class=OBJECTIVE_GAP、
        acceptance_coverage 解析成功，并透出到 llm_review_card。"""
        t, aid, mr_id = self._make_mr(
            "critical", {"acceptance_criteria": [
                "迁移路径必须带 DEFAULT",
                "新建 attempt 时 lifecycle_state 不落 NULL"]})
        router = FakeRouter([(_reject(
            "迁移没写 DEFAULT，对应第一条验收判据缺失",
            cls="OBJECTIVE_GAP", acc=[
                {"item": "迁移 DEFAULT", "status": "missing"},
                {"item": "lifecycle_state", "status": "covered"}]), "low")])
        self._run_g15_with(mr_id, router)
        judge = self._decisions(mr_id, "llm_g15_judge")
        self.assertEqual(judge[0]["verdict"], "REJECT")
        self.assertEqual(judge[0]["rejection_class"], "OBJECTIVE_GAP")
        self.assertEqual(judge[0]["acceptance_coverage"], [
            {"item": "迁移 DEFAULT", "status": "missing"},
            {"item": "lifecycle_state", "status": "covered"}])
        card = llm_review_card(judge[0])
        self.assertEqual(card["acceptance_coverage"], judge[0]["acceptance_coverage"])

    def test_llm_failure_fail_closed_escalate_human(self):
        _, _, mr_id = self._make_mr("high")
        router = FakeRouter([(_failing(), "high")])
        cont = self._run_g15_with(mr_id, router)
        self.assertFalse(cont)
        mr = self._mr(mr_id)
        self.assertEqual(mr["g15_status"], "blocked")
        judge = self._decisions(mr_id, "llm_g15_judge")
        self.assertTrue(judge[0]["fail_closed"])
        self.assertEqual(judge[0]["suggested_action"], "ESCALATE_HUMAN")
        self.assertIn("ladder_exhausted", judge[0]["error"])
        # 无自动批裁决
        self.assertEqual(self._decisions(mr_id, "llm_auto_merge"), [])

    # ---------- 路径 5：幂等，LLM 只调一次 ----------
    def test_idempotent_single_llm_call(self):
        """G15 v2：同一 MR 一审幂等（llm_g15_judge 在即跳过）+ 二审 job
        入队幂等（同 head+diff_hash 不重复入队）。"""
        _, _, mr_id = self._make_mr("high")
        router = FakeRouter([(_approve(), "high")])
        self.assertFalse(self._run_g15_with(mr_id, router))
        self.assertEqual(router.calls, 1)
        # 第二次（重启/tick 重入）：LLM 不再被调，依审计恢复可续性；
        # job 幂等键挡住，不重复入队
        router2 = FakeRouter([])
        self.assertFalse(self._run_g15_with(mr_id, router2))
        self.assertEqual(router2.calls, 0)
        n = self.L.conn.execute(
            "SELECT COUNT(*) FROM g15_jobs WHERE merge_request_id=?",
            (mr_id,)).fetchone()[0]
        self.assertEqual(n, 1, "同 head+diff_hash 幂等，不重复入队")
        # blocked 态（critical）同样不重复调用
        _, _, mr2 = self._make_mr("critical")
        router3 = FakeRouter([(_approve(), "low")])
        self.assertFalse(self._run_g15_with(mr2, router3))
        router4 = FakeRouter([])
        self.assertFalse(self._run_g15_with(mr2, router4))
        self.assertEqual(router4.calls, 0)

    # ---------- 附加：run_llm_judge fail-closed 兜底（router 抛异常） ----------
    def test_run_llm_judge_router_exception_fail_closed(self):
        class _Boom:
            def route(self, *a, **kw):
                raise RuntimeError("transport down")
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        out = run_llm_judge(self.L.conn, mr, {"tier": "high"},
                            {"files": [], "diff_text": ""}, router=_Boom())
        self.assertTrue(out["fail_closed"])
        self.assertIn("router_exception", out["error"])

    # ---------- JUDGE-EVPACK：LLM 收到全量 diff + 截断标注 ----------
    def test_high_judge_prompt_contains_full_diff_body(self):
        """mock 网关断言收到的 prompt 含 diff 正文（非仅清单）。"""
        _, _, mr_id = self._make_mr("high")
        router = FakeRouter([(_approve(), "high")])
        self._run_g15_with(mr_id, router)
        self.assertEqual(router.calls, 1)
        prompt = router.prompts[0]
        self.assertIn("【diff 全量】", prompt)
        self.assertIn("def pay(): pass", prompt)      # payment.py 正文
        self.assertNotIn("未提供——", prompt)

    def test_high_judge_prompt_marks_truncation(self):
        """截断路径断言 prompt 标注 truncated/截断。"""
        mr = {"merge_request_id": "mr" + "0" * 30, "task_id": "t" * 32,
              "target_branch": "main", "target_base_sha": "b" * 40,
              "head_sha": "h" * 40}
        report = {"tier": "high", "blocking": False, "hits": []}
        full = "+line\n" * (FULL_DIFF_MAX_CHARS)      # 远超 80KB 上限
        data = {"files": [("a.py", "M")], "diff_text": "",
                "full_diff": full[:FULL_DIFF_MAX_CHARS],
                "full_diff_meta": {"excluded": 2, "truncated": True,
                                   "original_chars": len(full)}}
        p = build_review_prompt(mr, report, data)
        self.assertIn("截断", p)
        self.assertIn("80KB", p)
        self.assertIn("已排除 2 个二进制/锁文件", p)
        # 真截断：截断点之后的内容不进入 prompt
        self.assertNotIn(full[FULL_DIFF_MAX_CHARS:], p)
        self.assertEqual(len(data["full_diff"]), FULL_DIFF_MAX_CHARS)

    def test_collect_full_diff_excludes_binary_and_locks(self):
        """采集层：二进制/锁文件排除、meta 形状正确。"""
        ssh = _Local(self.wt).ssh
        # 在 critical head 上加二进制 + 锁文件提交，单独取该范围的 diff
        _run("git checkout bridge/test", cwd=self.wt)
        (self.wt / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        (self.wt / "package-lock.json").write_text('{"lock": true}\n')
        (self.wt / "real.py").write_text("print('real')\n")
        _run("git add -A && git commit -m evpack", cwd=self.wt)
        rc, head = _run("git rev-parse HEAD", cwd=self.wt)
        rng = f"{self.critical_head}...{head.strip()}"
        full, meta = collect_full_diff(ssh, "local", str(self.wt), rng)
        self.assertIn("real.py", full)
        self.assertIn("print('real')", full)
        self.assertNotIn("icon.png", full)
        self.assertNotIn("package-lock.json", full)
        self.assertEqual(meta["excluded"], 2)
        self.assertFalse(meta["truncated"])
        self.assertGreater(meta["original_chars"], 0)
        _run("git reset --hard HEAD~1 && git checkout main", cwd=self.wt)

    def test_collect_full_diff_truncates_with_marker(self):
        """超大 diff 截断到 80KB 并标 truncated=True。"""
        ssh = _Local(self.wt).ssh
        _run("git checkout bridge/test", cwd=self.wt)
        (self.wt / "big.py").write_text("# pad\n" + ("x = 1\n" * 20000))
        _run("git add -A && git commit -m big", cwd=self.wt)
        rc, head = _run("git rev-parse HEAD", cwd=self.wt)
        rng = f"{self.critical_head}...{head.strip()}"
        full, meta = collect_full_diff(ssh, "local", str(self.wt), rng)
        self.assertTrue(meta["truncated"])
        self.assertLessEqual(len(full), FULL_DIFF_MAX_CHARS)
        self.assertGreater(meta["original_chars"], FULL_DIFF_MAX_CHARS)
        _run("git reset --hard HEAD~1 && git checkout main", cwd=self.wt)


if __name__ == "__main__":
    unittest.main()


# ---------- EVIDENCE-DEGRADE：采集重试与降级不送审 ----------
class _FlakySsh:
    """mock ssh：按脚本让指定步骤失败，模拟采集中途 ssh 瞬断。"""

    def __init__(self, fail_plan):
        """fail_plan: {命令子串: 剩余失败次数}；命中即 rc=1 并递减。"""
        self.fail_plan = dict(fail_plan)
        self.calls = []

    def __call__(self, host, cmd):
        self.calls.append(cmd)
        for pat, left in list(self.fail_plan.items()):
            if pat in cmd and left > 0:
                self.fail_plan[pat] = left - 1
                return 1, "ssh: connection reset"
        return 0, ""


class CollectRetryTest(unittest.TestCase):
    """任务2：探针失败等 2s 重试；采集序列任一步失败整体重试一次。"""

    def _collect(self, ssh, sleeps):
        from ledger.change_risk import collect_diff_via_ssh
        collect_diff_via_ssh.last_error = None
        return collect_diff_via_ssh(
            ssh, "h", "/r", "b" * 40, "h" * 40, cwd="/wt",
            sleep=sleeps.append)

    def test_probe_failure_waits_2s_then_retries(self):
        from ledger.change_risk import COLLECT_PROBE_RETRY_DELAY_S
        ssh = _FlakySsh({"rev-parse HEAD": 1})     # 探针挂一次
        sleeps = []
        data = self._collect(ssh, sleeps)
        self.assertIsNotNone(data)                  # 重试后成功
        self.assertEqual(sleeps, [COLLECT_PROBE_RETRY_DELAY_S])
        probes = [c for c in ssh.calls if "rev-parse HEAD" in c]
        self.assertEqual(len(probes), 2)            # 探针发了两次

    def test_mid_sequence_failure_retries_whole_sequence(self):
        ssh = _FlakySsh({"--name-status": 1})       # 序列中途挂一次
        sleeps = []
        data = self._collect(ssh, sleeps)
        self.assertIsNotNone(data)
        self.assertEqual(len(sleeps), 1)            # 整体重试一次
        name_status = [c for c in ssh.calls if "--name-status" in c]
        self.assertEqual(len(name_status), 2)       # 序列从头重跑

    def test_numstat_failure_keeps_legacy_soft_semantics(self):
        """numstat/diff 摘要维持历史软失败：不触发整体重试、不降级。"""
        ssh = _FlakySsh({"--numstat": 99})
        sleeps = []
        data = self._collect(ssh, sleeps)
        self.assertIsNotNone(data)
        self.assertEqual(sleeps, [])

    def test_persistent_failure_returns_none_with_last_error(self):
        ssh = _FlakySsh({"--name-status": 99})      # 一直挂
        sleeps = []
        data = self._collect(ssh, sleeps)
        self.assertIsNone(data)
        self.assertEqual(len(sleeps), 1)            # 只重试一次
        from ledger.change_risk import collect_diff_via_ssh
        err = collect_diff_via_ssh.last_error
        self.assertEqual(err["stage"], "name_status")
        self.assertEqual(err["attempts"], 2)


class EvidenceDegradedGateTest(G15LlmReviewE2E):
    """任务1/3/4/5：降级不送审 + 自动重采 + 可观测 + shadow 池防污染。"""

    def _run_g15_with_flaky(self, mr_id, router, fail_plan):
        gate = self._gate()
        gate._llm_router = router
        gate._now = lambda: 1000.0
        flaky = _FlakySsh(fail_plan)
        gate.ssh = flaky
        mr = self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        cont = gate._run_g15(mr)
        return gate, flaky, cont

    def test_degraded_not_sent_to_llm_then_auto_recollect(self):
        """mock ssh 全挂 → 不送审、标 evidence_degraded、决策留痕；
        网络恢复后下一 tick 自动重采 → 送审且 prompt 含【diff 全量】正文。"""
        _, _, mr_id = self._make_mr("high")
        router = FakeRouter([(_approve(), "high")])
        gate, flaky, cont = self._run_g15_with_flaky(
            mr_id, router, {"rev-parse HEAD": 99})
        self.assertFalse(cont)
        self.assertEqual(router.calls, 0, "降级期间绝不可调 LLM")
        mr = self._mr(mr_id)
        self.assertEqual(mr["g15_status"], "evidence_degraded")
        self.assertNotEqual(mr["g15_status"], "blocked")   # 不转人工
        # 可观测：merge_decisions 落 full_diff_meta（空值原因可查）
        evs = self._decisions(mr_id, "evidence_degraded")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["reason"], "collect_failed")
        self.assertIn("full_diff_meta", evs[0])
        self.assertTrue(evs[0]["auto_retry"])
        # shadow 池防污染：降级期间不产出 llm_g15_judge 决策
        self.assertEqual(self._decisions(mr_id, "llm_g15_judge"), [])
        # 告警：notify 有降级提示
        self.assertTrue(any("证据采集降级" in n for n in self._notices))
        # —— 网络恢复，下一 tick 自动重采（同一 gate，_now 拨快越过限流）
        gate.ssh = _Local(self.wt).ssh
        gate._now = lambda: 1000.0 + 3600
        mr = self._mr(mr_id)
        cont2 = gate._retry_evidence_degraded(mr)
        # G15 v2：恢复后送审 → 一审 approve → 入队二审 job（不直接续管道）
        self.assertFalse(cont2, f"notices={self._notices}")
        self.assertEqual(router.calls, 1, "恢复后必须送审")
        self.assertIn("【diff 全量】", router.prompts[0])
        self.assertNotIn("未提供——", router.prompts[0])
        self.assertIn("def pay", router.prompts[0])     # 全量正文在 prompt 里
        mr = self._mr(mr_id)
        self.assertEqual(mr["g15_status"], "blocked")   # 等异步二审
        job = self.L.conn.execute(
            "SELECT * FROM g15_jobs WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        self.assertIsNotNone(job)

    def test_full_diff_empty_mid_sequence_degrades_then_recovers(self):
        """full_diff 那一步瞬断（其余步骤成功）→ 整体重试一次仍挂 →
        标 evidence_degraded 不送审；下 tick 重采成功送审。"""
        _, _, mr_id = self._make_mr("high")
        router = FakeRouter([(_approve(), "high")])
        # 全量 diff 采集固定挂（首次+整体重试都挂），其余命令正常
        gate = self._gate()
        gate._llm_router = router
        gate._now = lambda: 1000.0
        real = _Local(self.wt).ssh

        def flaky(host, cmd):
            if cmd.rstrip().endswith(f"git -c core.quotepath=false diff"
                                     f" {self.base}...{self.high_head}"):
                return 1, "ssh: connection reset"
            return real(host, cmd)
        gate.ssh = flaky
        mr = self._mr(mr_id)
        cont = gate._run_g15(mr)
        self.assertFalse(cont)
        self.assertEqual(router.calls, 0)
        self.assertEqual(self._mr(mr_id)["g15_status"], "evidence_degraded")
        evs = self._decisions(mr_id, "evidence_degraded")
        self.assertEqual(evs[0]["reason"], "collect_failed")
        self.assertEqual(evs[0]["full_diff_meta"].get("stage"), "full_diff")
        # 恢复后自动重采 → 送审
        gate.ssh = real
        gate._now = lambda: 1000.0 + 3600
        cont2 = gate._retry_evidence_degraded(self._mr(mr_id))
        # G15 v2：恢复送审 → 一审 approve → 入队二审（不直接续管道）
        self.assertFalse(cont2)
        self.assertEqual(router.calls, 1)
        self.assertIn("【diff 全量】", router.prompts[0])
        self.assertIn("def pay", router.prompts[0])
        job = self.L.conn.execute(
            "SELECT * FROM g15_jobs WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        self.assertIsNotNone(job)

    def test_genuine_empty_diff_still_goes_to_llm(self):
        """真实空 diff（range 无文本变更，如纯二进制/锁文件被排除光）
        不算降级——critical/high 仍送 LLM（走"未提供"保守裁决的旧语义
        只保留给这种合法空）。"""
        # standard→high 区间只含 payment.py？不行。构造：base=head 父，
        # head 只改 lock 文件 → full_diff 空但 meta 无 error。
        (self.wt / "yarn.lock").write_text("lock v2\n")
        _run("git add -A && git commit -m lock", cwd=self.wt)
        rc, lock_head = _run("git rev-parse HEAD", cwd=self.wt)
        lock_head = lock_head.strip()
        # MR：base=high_head（上一提交），head=lock_head → range 只动 yarn.lock
        contract = json.dumps({"repo": self.repo, "host": "local",
                               "prompt": "p", "target_branch": "main"})
        t = self.L.create_task("G15-LLM lock-only", contract)
        self.L.transition_task(t, "pending", actor_type="planner")
        aid = self.L.create_attempt(t, dispatch_id=f"{t}:a1")
        for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
            self.L.transition_task(t, st, actor_type="d")
        self.L.conn.execute(
            "UPDATE attempts SET session_key='s1', host_id='local',"
            " status='completed' WHERE attempt_id=?", (aid,))
        mr_id = "mr" + "9" * 31
        self.L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr_id, t, aid, lock_head, "main", self.high_head, "sha256:x",
             "approved", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"))
        self.L.conn.commit()
        router = FakeRouter([(_approve(), "high")])
        gate = self._gate()
        gate._llm_router = router
        cont = gate._run_g15(self._mr(mr_id))
        # G15 v2：送审后一审 approve → 入队二审 job（不直接续管道）
        self.assertFalse(cont)
        self.assertEqual(router.calls, 1, "真实空 diff 属合法证据，照常送审")
        job = self.L.conn.execute(
            "SELECT * FROM g15_jobs WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        self.assertIsNotNone(job)


