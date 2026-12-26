"""Tests for ledger.plan_gate (stdlib unittest, bare runnable)."""

import copy
import datetime
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.plan_gate import evaluate_plan


SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))

BASE_REGISTRY = {
    "hosts": {
        "mac": {"ssh": "mac", "role": "execution"},
        "146": {"ssh": "146", "role": "execution"},
        "deck": {"role": "scheduler"},
    },
    "backends": ["claude", "codex", "kimi"],
    "valid_pairs": [["mac", "claude"], ["mac", "codex"], ["mac", "kimi"], ["146", "claude"]],
    "repos": {"mac": ["/tmp/fake-repo"], "146": ["/home/x/repo"]},
}

DEFAULTS = {
    "judge": "g0",
    "gates": ["g0"],
    "branch_base": "main",
    "g0_command": "make test",
}


def _stage(sid, **kw):
    stage = {
        "stage_id": sid,
        "backend": "claude",
        "host": "mac",
        "repo": "/tmp/fake-repo",
        "allowed_paths": ["src/api/"],
        "prompt": "do something",
    }
    stage.update(kw)
    return stage


VALID_PLAN = {
    "plan_id": "p-001",
    "revision": 1,
    "objective": "implement feature",
    "mode": "M2",
    "risk": "low",
    "stages": {"s1": _stage("s1")},
    "defaults": dict(DEFAULTS),
}


class TestPlanGate(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.registry_path = os.path.join(self.tmpdir, "registry.json")
        with open(self.registry_path, "w", encoding="utf-8") as f:
            json.dump(BASE_REGISTRY, f)

    def _evaluate(self, plan):
        return evaluate_plan(plan, registry_path=self.registry_path,
                             now=datetime.datetime(2026, 11, 16, 12, 0, tzinfo=SHANGHAI))

    def _gate(self, verdict, gate_id):
        for g in verdict["gates"]:
            if g["gate"] == gate_id:
                return g
        self.fail("gate %s missing" % gate_id)

    def test_valid_plan_pass(self):
        verdict = self._evaluate(copy.deepcopy(VALID_PLAN))
        self.assertNotEqual(verdict["overall"], "reject",
                            json.dumps(verdict, ensure_ascii=False, indent=2))

    def test_cycle_reject_h5(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "a": _stage("a", depends_on=["b"]),
            "b": _stage("b", depends_on=["a"]),
        }
        verdict = self._evaluate(plan)
        self.assertEqual(verdict["overall"], "reject")
        self.assertEqual(self._gate(verdict, "H5")["status"], "reject")

    def test_unknown_host_reject_h3(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"]["s1"]["host"] = "mars"
        verdict = self._evaluate(plan)
        self.assertEqual(verdict["overall"], "reject")
        self.assertEqual(self._gate(verdict, "H3")["status"], "reject")

    def test_bad_paths_reject_h4(self):
        for bad in ("/abs/path", "../escape", "a/../b"):
            plan = copy.deepcopy(VALID_PLAN)
            plan["stages"]["s1"]["allowed_paths"] = [bad]
            verdict = self._evaluate(plan)
            self.assertEqual(verdict["overall"], "reject", bad)
            self.assertEqual(self._gate(verdict, "H4")["status"], "reject", bad)

    def test_parallel_overlap_warning_h4(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "a": _stage("a", allowed_paths=["src/"]),
            "b": _stage("b", allowed_paths=["src/api/"]),
        }
        verdict = self._evaluate(plan)
        self.assertNotEqual(verdict["overall"], "reject")
        self.assertEqual(self._gate(verdict, "H4")["status"], "warning")

    def test_critical_overlap_reject_h4(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "a": _stage("a", allowed_paths=["src/api/contract.ts"]),
            "b": _stage("b", allowed_paths=["src/api/"]),
        }
        verdict = self._evaluate(plan)
        self.assertEqual(verdict["overall"], "reject")
        self.assertEqual(self._gate(verdict, "H4")["status"], "reject")

    def test_repo_not_registered_reject_h2(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"]["s1"]["repo"] = "/tmp/other-repo"
        verdict = self._evaluate(plan)
        self.assertEqual(verdict["overall"], "reject")
        self.assertEqual(self._gate(verdict, "H2")["status"], "reject")

    def test_no_personalized_time_window_gate(self):
        # 固定钟点窗口门禁已移除：白天/夜间提交 codex 均无 H6 窗口告警，
        # 即便 registry 残留旧 windows 字段也一律忽略。
        import json as _json
        with open(self.registry_path, encoding="utf-8") as f:
            reg = _json.load(f)
        reg["windows"] = {"codex_zcode": {"timezone": "Asia/Shanghai",
                                           "nightly": {"start": "23:00", "end": "09:00"},
                                           "weekend_extended": True}}
        with open(self.registry_path, "w", encoding="utf-8") as f:
            _json.dump(reg, f)
        for hour in (12, 23, 3):
            plan = copy.deepcopy(VALID_PLAN)
            plan["stages"]["s1"]["backend"] = "codex"
            now = datetime.datetime(2026, 11, 16, hour, 0, tzinfo=SHANGHAI)
            verdict = evaluate_plan(plan, registry_path=self.registry_path, now=now)
            self.assertNotEqual(verdict["overall"], "reject")
            self.assertFalse(any(g["gate"] == "H6" for g in verdict["gates"]))

    def test_missing_registry_reject(self):
        verdict = evaluate_plan(VALID_PLAN, registry_path="/nonexistent/registry.json")
        self.assertEqual(verdict["overall"], "reject")

    # ---------- 2026-11-24：depends_on 结构硬校验（提交期，原物化期才炸） ----------

    def _h0_reject_detail(self, verdict, check_id):
        h0 = self._gate(verdict, "H0")
        self.assertEqual(h0["status"], "reject")
        for c in h0["checks"]:
            if c["id"] == check_id:
                return c["detail"]
        self.fail("check %s missing in H0: %s"
                  % (check_id, json.dumps(h0, ensure_ascii=False)))

    def test_dep_string_item_reject_h0(self):
        """字符串项 ["desktop"]：2026-11-24 两次实证的爆炸形态，全过 H0-H6
        到批准物化期才 AttributeError -> 500，必须在提交期拒。
        直接调 evaluate_plan 需显式 strict_depends_on=True（模拟 plan_flow
        提交期视图）；旧契约兼容（strict=False）下字符串仅做引用检查。"""
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "base": _stage("base"),
            "top": _stage("top", depends_on=["base"]),
        }
        verdict = evaluate_plan(
            plan, registry_path=self.registry_path,
            now=datetime.datetime(2026, 11, 16, 12, 0, tzinfo=SHANGHAI),
            strict_depends_on=True)
        self.assertEqual(verdict["overall"], "reject")
        detail = self._h0_reject_detail(verdict, "h0.dep_not_dict")
        self.assertIn("top", detail)
        self.assertIn("str", detail)
        self.assertIn('"condition"', detail)  # 给出正确格式示例
        # 旧契约兼容：strict=False 时字符串项只做引用检查，不 reject
        compat = evaluate_plan(
            plan, registry_path=self.registry_path,
            now=datetime.datetime(2026, 11, 16, 12, 0, tzinfo=SHANGHAI))
        h0_compat = self._gate(compat, "H0")
        self.assertNotIn("h0.dep_not_dict",
                         [c["id"] for c in h0_compat["checks"]])

    def test_dep_unknown_stage_reject_h0(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "base": _stage("base"),
            "top": _stage("top",
                          depends_on=[{"stage": "nope", "condition": "completed"}]),
        }
        verdict = self._evaluate(plan)
        self.assertEqual(verdict["overall"], "reject")
        detail = self._h0_reject_detail(verdict, "h0.unknown_dep")
        self.assertIn("nope", detail)

    def test_dep_bad_condition_reject_h0(self):
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "base": _stage("base"),
            "top": _stage(
                "top",
                depends_on=[{"stage": "base", "condition": "all_green"}]),
        }
        verdict = self._evaluate(plan)
        self.assertEqual(verdict["overall"], "reject")
        detail = self._h0_reject_detail(verdict, "h0.dep_bad_condition")
        self.assertIn("all_green", detail)
        for cond in ("completed", "gates_passed", "merged"):
            self.assertIn(cond, detail)  # 列出合法值，提交者可自改

    def test_dep_dict_valid_passes_h0(self):
        """合法 dict 依赖（物化期消费格式）提交期放行，由视图转换后走
        H4/H5 的 DAG 引用检查。"""
        plan = copy.deepcopy(VALID_PLAN)
        plan["stages"] = {
            "base": _stage("base"),
            "top": _stage(
                "top",
                depends_on=[{"stage": "base", "condition": "gates_passed"}]),
        }
        verdict = self._evaluate(plan)
        self.assertNotEqual(verdict["overall"], "reject",
                            json.dumps(verdict, ensure_ascii=False, indent=2))
        h0 = self._gate(verdict, "H0")
        self.assertNotIn("h0.dep_not_dict",
                         [c["id"] for c in h0["checks"]])
        self.assertNotIn("h0.dep_bad_condition",
                         [c["id"] for c in h0["checks"]])
        # 视图把 dict 剥成字符串后不得再被字符串引用检查误杀
        self.assertNotIn("h0.unknown_dep",
                         [c["id"] for c in h0["checks"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
