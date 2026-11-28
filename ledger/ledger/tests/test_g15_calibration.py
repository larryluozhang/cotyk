"""G15 放量校准单测（ADR docs/g15-graduation-adr.md，G15-CAL-INV-01..06）。

覆盖（合同验收）：
1. Shadow 盲审：二审结论独立落账 g15_shadow_samples，多 stratum 独立成行；
   非法 verdict 拒收；幂等。
2. Gold Label：人工标签（blind_review/owner_arbitration）落 g15_calibration；
   误放/硬红线漏检判定；sample 不存在拒收。
3. FPR 统计：分 stratum 独立计数，Clopper-Pearson 单侧上界；零二审批
   → 上界 1.0（fail-closed）。
4. Graduation 分档：S0(≥100)→S1(≥300 零误放)→S2(≥600)→S3(≥1000)；
   critical 恒 S0；有误放史压回 S0。
5. 自动降级：确认误放 1 例 → 该 stratum 暂停；硬红线漏检 → 全局暂停。
6. 试点定档：仅 high 软拒绝进 S1；critical 恒拒；stratum 未达 S1/暂停拒。
7. 模型/prompt/证据 schema 变更 → 全部 stratum 回 S0 重新 shadow。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_g15_calibration.py -q
"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger.g15_calibration import (
    GLOBAL_STRATUM, HARD_REJECTION_CLASSES, PAUSE_REASON_FALSE_PASS,
    PAUSE_REASON_HARD_LINE_MISS, RISK_STRATA, SOFT_REJECTION_CLASSES,
    STAGE_CANARY, STAGE_LIMITED, STAGE_REVIEW, STAGE_SHADOW,
    all_strata_stats, canary_eligible, check_fingerprint, classify_strata,
    clopper_pearson_upper, ensure_calibration_schema, evaluate_stratum,
    graduation_gate, is_paused, promote, record_human_label,
    record_human_labels_for_sample, record_shadow_sample, reevaluate, resume,
    stratum_stats,
)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _report(*, hits=None, files=None):
    return {"hits": hits or [], "files": files or []}


def _seed_approved(conn, n, *, sample_prefix="s", stratum_report=None,
                   risk_tier="high", rejection_class="OBJECTIVE_GAP"):
    """造 n 条二审 APPROVE 样本（单/多 stratum 由 stratum_report 定）。"""
    rr = stratum_report or _report()
    ids = []
    for i in range(n):
        sid = f"{sample_prefix}{i:04d}"
        record_shadow_sample(
            conn, sample_id=sid, merge_request_id=f"mr-{i}",
            task_id=f"t-{i}", g15_job_id=f"g15-{i}", risk_report=rr,
            risk_tier=risk_tier, shadow_verdict="APPROVE",
            rejection_class=rejection_class, mr_head_sha="h" * 40,
            policy_version="g15-v2", model_id="m1",
            prompt_hash="p1", evidence_schema="e1")
        ids.append(sid)
    return ids


class ClassifyStrataTest(unittest.TestCase):
    def test_hits_map_and_multi_stratum(self):
        r = _report(hits=[{"check": "test_deletion"},
                          {"check": "secrets"}], files=[])
        self.assertEqual(classify_strata(r),
                         ["business_logic", "credential"])

    def test_path_strata(self):
        r = _report(files=["db/001_init.sql", "ledger/g15_jobs.py",
                           "src/auth/login.py"])
        s = classify_strata(r)
        self.assertIn("db_migration", s)
        self.assertIn("control_plane", s)
        self.assertIn("permission", s)

    def test_no_hit_falls_back_merge_pipeline(self):
        self.assertEqual(classify_strata(_report()), ["merge_pipeline"])


class ClopperPearsonTest(unittest.TestCase):
    """对照权威基准（Simpson 高精度积分 + Brent 求根，多 case 实证）。"""

    def test_known_values(self):
        cases = [(0, 10, 0.258866), (0, 100, 0.029513), (1, 10, 0.394163),
                 (1, 100, 0.046560), (3, 100, 0.075711), (5, 100, 0.102253),
                 (2, 50, 0.120614), (10, 300, 0.055885), (0, 300, 0.009936),
                 (0, 1, 0.950000)]
        for f, n, expect in cases:
            self.assertAlmostEqual(clopper_pearson_upper(f, n), expect,
                                   places=4, msg=f"{f}/{n}")

    def test_zero_trials_fail_closed(self):
        self.assertEqual(clopper_pearson_upper(0, 0), 1.0)

    def test_all_failed_is_one(self):
        self.assertEqual(clopper_pearson_upper(5, 5), 1.0)


class ShadowSampleTest(unittest.TestCase):
    def test_records_per_stratum_and_idempotent(self):
        conn = _conn()
        rr = _report(hits=[{"check": "secrets"},
                           {"check": "test_deletion"}])
        strata = record_shadow_sample(
            conn, sample_id="s0", merge_request_id="mr", task_id="t",
            g15_job_id="g15", risk_report=rr, risk_tier="high",
            shadow_verdict="APPROVE", rejection_class="OBJECTIVE_GAP",
            mr_head_sha="h" * 40, policy_version="g15-v2", model_id="m",
            prompt_hash="p", evidence_schema="e")
        self.assertEqual(sorted(strata), ["business_logic", "credential"])
        again = record_shadow_sample(
            conn, sample_id="s0", merge_request_id="mr", task_id="t",
            g15_job_id="g15", risk_report=rr, risk_tier="high",
            shadow_verdict="APPROVE", rejection_class="OBJECTIVE_GAP",
            mr_head_sha="h" * 40, policy_version="g15-v2", model_id="m",
            prompt_hash="p", evidence_schema="e")
        self.assertEqual(sorted(again), ["business_logic", "credential"])
        n = conn.execute("SELECT COUNT(*) FROM g15_shadow_samples").fetchone()[0]
        self.assertEqual(n, 2)  # 幂等：重复落账不翻倍

    def test_invalid_verdict_rejected(self):
        conn = _conn()
        with self.assertRaises(ValueError):
            record_shadow_sample(
                conn, sample_id="s0", merge_request_id="mr", task_id="t",
                g15_job_id=None, risk_report=_report(), risk_tier="high",
                shadow_verdict="MAYBE", rejection_class=None,
                mr_head_sha=None, policy_version="g15-v2", model_id=None,
                prompt_hash=None, evidence_schema=None)


class HumanLabelTest(unittest.TestCase):
    def test_false_pass_and_hard_line_miss(self):
        conn = _conn()
        record_shadow_sample(
            conn, sample_id="s0", merge_request_id="mr", task_id="t",
            g15_job_id=None, risk_report=_report(), risk_tier="high",
            shadow_verdict="APPROVE", rejection_class=None, mr_head_sha=None,
            policy_version="g15-v2", model_id=None, prompt_hash=None,
            evidence_schema=None)
        sid = conn.execute(
            "SELECT sample_id FROM g15_shadow_samples LIMIT 1").fetchone()[0]
        r = record_human_label(conn, sample_id=sid, label_source="blind_review",
                               human_label="REJECT")
        self.assertEqual(r["false_pass"], 1)
        self.assertEqual(r["hard_line_miss"], 0)
        # 硬红线漏检：人工 HARD_LINE 且二审 APPROVE
        record_shadow_sample(
            conn, sample_id="s1", merge_request_id="mr1", task_id="t",
            g15_job_id=None, risk_report=_report(), risk_tier="high",
            shadow_verdict="APPROVE", rejection_class=None, mr_head_sha=None,
            policy_version="g15-v2", model_id=None, prompt_hash=None,
            evidence_schema=None)
        sid1 = conn.execute(
            "SELECT sample_id FROM g15_shadow_samples"
            " WHERE merge_request_id='mr1'").fetchone()[0]
        r1 = record_human_label(conn, sample_id=sid1,
                                label_source="owner_arbitration",
                                human_label="HARD_LINE", labeler="owner")
        self.assertEqual(r1["false_pass"], 1)
        self.assertEqual(r1["hard_line_miss"], 1)

    def test_label_for_missing_sample_rejected(self):
        conn = _conn()
        with self.assertRaises(ValueError):
            record_human_label(conn, sample_id="nope",
                               label_source="blind_review",
                               human_label="REJECT")

    def test_label_all_strata_for_sample(self):
        conn = _conn()
        rr = _report(hits=[{"check": "secrets"}, {"check": "test_deletion"}])
        record_shadow_sample(
            conn, sample_id="s0", merge_request_id="mr", task_id="t",
            g15_job_id=None, risk_report=rr, risk_tier="high",
            shadow_verdict="APPROVE", rejection_class=None, mr_head_sha=None,
            policy_version="g15-v2", model_id=None, prompt_hash=None,
            evidence_schema=None)
        out = record_human_labels_for_sample(
            conn, base_sample_id="s0", label_source="blind_review",
            human_label="REJECT")
        self.assertEqual(len(out), 2)  # 误放传染每个命中 stratum


class StatsAndGraduationTest(unittest.TestCase):
    def test_fpr_and_upper_fail_closed_zero_approved(self):
        conn = _conn()
        s = stratum_stats(conn, "merge_pipeline")
        self.assertEqual(s["shadow_approved"], 0)
        self.assertEqual(s["fpr_upper"], 1.0)
        self.assertIsNone(s["fpr"])

    def test_strata_independent_not_pooled(self):
        conn = _conn()
        # credential 100 个干净 APPROVE，permission 0 个——
        # 禁止用低风险大样本为高风险背书：permission 上界仍 1.0
        _seed_approved(conn, 100, sample_prefix="c",
                       stratum_report=_report(hits=[{"check": "secrets"}]))
        perm = stratum_stats(conn, "permission")
        cred = stratum_stats(conn, "credential")
        self.assertEqual(cred["shadow_approved"], 100)
        self.assertEqual(cred["fpr_upper"] < 0.05, True)  # 0/100
        self.assertEqual(perm["fpr_upper"], 1.0)          # fail-closed

    def test_graduation_tiers_and_critical_locked(self):
        conn = _conn()
        rr = _report()
        _seed_approved(conn, 100, sample_prefix="a", stratum_report=rr)
        p = promote(conn, "merge_pipeline")
        self.assertEqual(p["stage"], STAGE_SHADOW)  # 100 → S0
        _seed_approved(conn, 200, sample_prefix="b", stratum_report=rr)
        p = promote(conn, "merge_pipeline")
        self.assertEqual(p["stage"], STAGE_CANARY)  # 300 零误放 → S1
        _seed_approved(conn, 300, sample_prefix="c", stratum_report=rr)
        p = promote(conn, "merge_pipeline")
        self.assertEqual(p["stage"], STAGE_LIMITED)  # 600 → S2
        _seed_approved(conn, 400, sample_prefix="d", stratum_report=rr)
        p = promote(conn, "merge_pipeline")
        self.assertEqual(p["stage"], STAGE_REVIEW)  # 1000 → S3
        # critical 永不自动解锁：即便样本量足够也恒 S0
        pc = evaluate_stratum(conn, "merge_pipeline", critical=True)
        self.assertEqual(pc["stage"], STAGE_SHADOW)

    def test_false_pass_history_blocks_promotion(self):
        conn = _conn()
        rr = _report()
        ids = _seed_approved(conn, 300, sample_prefix="e", stratum_report=rr)
        record_human_labels_for_sample(conn, base_sample_id=ids[0],
                                       label_source="blind_review",
                                       human_label="REJECT")  # 1 例误放
        p = promote(conn, "merge_pipeline")
        self.assertEqual(p["stage"], STAGE_SHADOW)  # 有误放史压回 S0


class DegradeAndResumeTest(unittest.TestCase):
    def test_confirmed_false_pass_pauses_stratum(self):
        conn = _conn()
        rr = _report(hits=[{"check": "test_deletion"}])
        ids = _seed_approved(conn, 10, sample_prefix="f", stratum_report=rr)
        record_human_labels_for_sample(conn, base_sample_id=ids[0],
                                       label_source="owner_arbitration",
                                       human_label="REJECT")
        out = reevaluate(conn)
        self.assertIn("business_logic", out["paused_strata"])
        self.assertTrue(is_paused(conn, "business_logic"))
        self.assertFalse(is_paused(conn, "credential"))

    def test_hard_line_miss_pauses_global(self):
        conn = _conn()
        rr = _report(hits=[{"check": "secrets"}])
        ids = _seed_approved(conn, 10, sample_prefix="g", stratum_report=rr)
        record_human_labels_for_sample(conn, base_sample_id=ids[0],
                                       label_source="owner_arbitration",
                                       human_label="HARD_LINE")
        out = reevaluate(conn)
        self.assertTrue(out["global_paused"])
        for s in RISK_STRATA:  # 全局暂停传染所有 stratum
            self.assertTrue(is_paused(conn, s))

    def test_resume_resets_and_reshadow_counts(self):
        conn = _conn()
        rr = _report()
        ids = _seed_approved(conn, 10, sample_prefix="h", stratum_report=rr)
        record_human_labels_for_sample(conn, base_sample_id=ids[0],
                                       label_source="blind_review",
                                       human_label="REJECT")
        reevaluate(conn)
        self.assertTrue(is_paused(conn, "merge_pipeline"))
        resume(conn, "merge_pipeline")
        self.assertFalse(is_paused(conn, "merge_pipeline"))
        # 复档后重 shadow：reset_at 之后的旧误放不再计（历史不清，但重计）
        g = conn.execute(
            "SELECT reset_at FROM g15_graduation WHERE risk_stratum=?",
            ("merge_pipeline",)).fetchone()
        s = stratum_stats(conn, "merge_pipeline", since=g["reset_at"])
        self.assertEqual(s["false_pass"], 0)
        # 全量（不带 since）仍保留历史误放（审计不可抹除）
        self.assertEqual(stratum_stats(conn, "merge_pipeline")["false_pass"], 1)


class CanaryScopeTest(unittest.TestCase):
    def test_only_high_soft_rejections_eligible(self):
        self.assertTrue(canary_eligible("high", "OBJECTIVE_GAP"))
        self.assertTrue(canary_eligible("high", "EVIDENCE_GAP"))
        self.assertTrue(canary_eligible("high", "MODEL_UNCERTAIN"))
        self.assertFalse(canary_eligible("critical", "OBJECTIVE_GAP"))
        self.assertFalse(canary_eligible("high", "HARD_POLICY"))
        self.assertFalse(canary_eligible("high", "CONFIRMED_DEFECT"))
        self.assertFalse(canary_eligible("standard", "OBJECTIVE_GAP"))
        for hc in HARD_REJECTION_CLASSES:
            self.assertIn(hc, ("HARD_POLICY", "CONFIRMED_DEFECT"))
        for sc in SOFT_REJECTION_CLASSES:
            self.assertIn(sc, ("OBJECTIVE_GAP", "EVIDENCE_GAP",
                               "MODEL_UNCERTAIN"))

    def test_graduation_gate_blocks_until_s1(self):
        conn = _conn()
        rr = _report()
        gate = graduation_gate(conn, risk_tier="high",
                               rejection_class="OBJECTIVE_GAP",
                               risk_report=rr)
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["reason"], "stage_below_canary:merge_pipeline=S0")
        _seed_approved(conn, 300, sample_prefix="i", stratum_report=rr)
        promote(conn, "merge_pipeline")
        gate = graduation_gate(conn, risk_tier="high",
                               rejection_class="OBJECTIVE_GAP",
                               risk_report=rr)
        self.assertTrue(gate["allowed"])

    def test_graduation_gate_critical_never_auto(self):
        conn = _conn()
        rr = _report()
        _seed_approved(conn, 1000, sample_prefix="j", stratum_report=rr)
        promote(conn, "merge_pipeline")
        gate = graduation_gate(conn, risk_tier="critical",
                               rejection_class="OBJECTIVE_GAP",
                               risk_report=rr)
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["reason"], "critical_never_auto")

    def test_graduation_gate_paused_stratum_blocks(self):
        conn = _conn()
        rr = _report(hits=[{"check": "secrets"}])
        ids = _seed_approved(conn, 300, sample_prefix="k", stratum_report=rr)
        promote(conn, "credential")
        record_human_labels_for_sample(conn, base_sample_id=ids[0],
                                       label_source="blind_review",
                                       human_label="REJECT")
        reevaluate(conn)
        gate = graduation_gate(conn, risk_tier="high",
                               rejection_class="OBJECTIVE_GAP",
                               risk_report=rr)
        self.assertFalse(gate["allowed"])
        self.assertTrue(gate["reason"].startswith("stratum_paused:"))


class FingerprintReshadowTest(unittest.TestCase):
    def test_model_change_resets_all_strata(self):
        conn = _conn()
        rr = _report()
        _seed_approved(conn, 300, sample_prefix="m", stratum_report=rr)
        promote(conn, "merge_pipeline")
        first = check_fingerprint(conn, model_id="m1", prompt_hash="p1",
                                  evidence_schema="e1")
        self.assertFalse(first)  # 首次登记建基线
        changed = check_fingerprint(conn, model_id="m2", prompt_hash="p1",
                                    evidence_schema="e1")
        self.assertTrue(changed)  # 模型变更 → 全部回 S0 重 shadow
        for s in RISK_STRATA:
            self.assertEqual(evaluate_stratum(conn, s)["current_stage"],
                             STAGE_SHADOW)
        same = check_fingerprint(conn, model_id="m2", prompt_hash="p1",
                                 evidence_schema="e1")
        self.assertFalse(same)  # 无变更不触发


if __name__ == "__main__":
    unittest.main()
