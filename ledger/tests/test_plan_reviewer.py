"""tests for ledger/plan_reviewer.py（注入 mock LLM，不调真网关）。"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.plan_reviewer import (  # noqa: E402
    PlanReviewError, aggregate, gate_rows, parse_review_json, review_plan,
    write_plan_validations,
)

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from plan_review import main as cli_main  # noqa: E402


def _plan():
    return {
        "plan_id": "p-test", "revision": 1, "objective": "do two things",
        "mode": "M2", "risk": "low",
        "stages": [
            {"stage_id": "s1", "backend": "codex", "host": "mac",
             "repo": "/Users/cherrot/task-ledger", "allowed_paths": ["a/"],
             "prompt": "task one"},
            {"stage_id": "s2", "backend": "codex", "host": "mac",
             "repo": "/Users/cherrot/task-ledger", "allowed_paths": ["b/"],
             "prompt": "task two"},
        ],
    }


def _mock(critical=False, high=False, medium=False):
    findings = []
    if critical:
        findings.append({"code": "GOAL_NOT_COVERED", "gate": "P0",
                         "severity": "critical", "stage": None,
                         "description": "目标未覆盖", "evidence": "无集成阶段",
                         "suggested_action": "补集成 stage"})
    if high:
        findings.append({"code": "UNDECLARED_DEPENDENCY", "gate": "P2",
                         "severity": "high", "stage": "s2",
                         "description": "缺依赖", "evidence": "s2 需要 s1 产物",
                         "suggested_action": None})
    if medium:
        findings.append({"code": "WEAK_ACCEPTANCE", "gate": "P4",
                         "severity": "medium", "stage": "s1",
                         "description": "验收弱", "evidence": "g0 太宽松",
                         "suggested_action": None})
    return lambda prompt: json.dumps({
        "verdict": "reject" if critical else ("warning" if high else "pass"),
        "summary": "mock", "findings": findings,
        "recommendation": "revise" if (critical or high) else "proceed",
    })


class TestAggregate(unittest.TestCase):
    def test_critical_means_reject_and_revise(self):
        verdict, rec = aggregate([{"severity": "critical", "gate": "P0"}])
        self.assertEqual((verdict, rec), ("reject", "revise"))

    def test_high_means_warning(self):
        verdict, rec = aggregate([{"severity": "high", "gate": "P2"}])
        self.assertEqual((verdict, rec), ("warning", "revise"))

    def test_only_medium_means_pass(self):
        verdict, rec = aggregate([{"severity": "medium", "gate": "P4"},
                                  {"severity": "low", "gate": "P5"}])
        self.assertEqual((verdict, rec), ("pass", "proceed"))


class TestGateRows(unittest.TestCase):
    def test_gate_mapping_and_worst(self):
        findings = [
            {"gate": "P0", "severity": "critical", "code": "A"},
            {"gate": "P0", "severity": "low", "code": "B"},
            {"gate": "P2", "severity": "high", "code": "C"},
            {"gate": "P4", "severity": "medium", "code": "D"},
        ]
        rows = gate_rows(findings)
        self.assertEqual([r[0] for r in rows], ["P0", "P2", "P4"])
        self.assertEqual([r[1] for r in rows], ["reject", "warning", "pass"])
        self.assertEqual(len(rows[0][2]), 2)


class TestReviewPlan(unittest.TestCase):
    _REGISTRY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "resource_registry_fixture.json")

    def test_critical_mock(self):
        result = review_plan(_plan(), objective="x", call_llm=_mock(critical=True), registry_path=self._REGISTRY)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["recommendation"], "revise")

    def test_high_mock(self):
        result = review_plan(_plan(), objective="x", call_llm=_mock(high=True), registry_path=self._REGISTRY)
        self.assertEqual(result["verdict"], "warning")

    def test_medium_mock_pass(self):
        result = review_plan(_plan(), objective="x", call_llm=_mock(medium=True), registry_path=self._REGISTRY)
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["recommendation"], "proceed")

    def test_illegal_llm_output_raises(self):
        with self.assertRaises(PlanReviewError):
            review_plan(_plan(), objective="x", call_llm=lambda p: "不是 JSON", registry_path=self._REGISTRY)
        with self.assertRaises(PlanReviewError):
            review_plan(_plan(), objective="x", call_llm=lambda p: '{"verdict": "ok"}', registry_path=self._REGISTRY)

    def test_fenced_json_accepted(self):
        fenced = "```json\n" + json.dumps(
            {"verdict": "pass", "summary": "s", "findings": []}) + "\n```"
        result = review_plan(_plan(), objective="x", call_llm=lambda p: fenced, registry_path=self._REGISTRY)
        self.assertEqual(result["verdict"], "pass")


class TestDbWrite(unittest.TestCase):
    _REGISTRY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "resource_registry_fixture.json")

    def test_write_rows_by_gate(self):
        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            conn = sqlite3.connect(db_path)
            try:
                review = review_plan(_plan(), objective="x", call_llm=_mock(high=True), registry_path=self._REGISTRY)
                rows = write_plan_validations(conn, _plan(), review)
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0][1], rows[0][2]), ("P2", "warning"))
                stored = conn.execute(
                    "SELECT validator_type, gate, verdict, result_json"
                    " FROM plan_validations").fetchall()
                self.assertEqual(len(stored), 1)
                self.assertEqual((stored[0][0], stored[0][1], stored[0][2]),
                                 ("llm_reviewer", "P2", "warning"))
                payload = json.loads(stored[0][3])
                self.assertEqual(payload["findings"][0]["code"], "UNDECLARED_DEPENDENCY")
            finally:
                conn.close()
        finally:
            os.unlink(db_path)


class TestCli(unittest.TestCase):
    def test_malformed_plan_json_exits_1(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("{not valid json")
            rc = cli_main(["--plan", path, "--objective", "x"])
            self.assertEqual(rc, 1)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
