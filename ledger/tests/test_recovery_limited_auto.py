"""RC-10 Limited Auto 低风险自动测试（ADR-RECOVERY-v1 阶段三）。

验收（合同）：护栏测试 + 审计断言。
- 护栏：开关/毕业 fail-closed、交付保全、环境退避封顶、有限换道封顶、
  SWITCH_CLI 与高风险仍人工、merge 永不授权；
- 审计：自动批准 approval_type='auto'、actor_type='limited_auto' 落
  events（可回放），执行结果全程落 recovery_decisions。
"""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger  # noqa
from ledger.recovery_decisions import replay_decisions  # noqa
from ledger.recovery_limited_auto import (  # noqa
    GRADUATION_REPORT_ENV, LIMITED_AUTO_ENV, RETRY_AUTO_MAX,
    SWITCH_LANE_AUTO_MAX, approve_limited_auto, check_graduation,
    decide_limited_auto, limited_auto_enabled)
from ledger.recovery_orchestrator import RecoveryOrchestrator  # noqa
from ledger.recovery_policy_gate import POLICY_ENV, RISK_THRESHOLD_ENV  # noqa


class FakeRouter:
    def __init__(self, text):
        self.text = text

    def route(self, prompt, system=None, risk_tier=None, decision_id=None):
        return unittest.mock.Mock(status="ok", ok=True, text=self.text,
                                  model_id="fake-model", reason=None,
                                  attempts=[], suggested_action=None)


def _proposal(action, risk="low"):
    return json.dumps({"proposed_action": action, "risk": risk,
                       "diagnosis": "d", "confidence": 0.95})


def _graduation_report(ready=True):
    return {"graduation": {"ready": ready, "scenarios_pass": ready,
                           "labels": 10 if ready else 2,
                           "labels_required": 10}}


class RecoveryLimitedAuto(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        for k in (POLICY_ENV, RISK_THRESHOLD_ENV):
            os.environ.pop(k, None)
        os.environ[LIMITED_AUTO_ENV] = "1"
        report = Path(self._tmp.name) / "grad.json"
        report.write_text(json.dumps(_graduation_report()))
        os.environ[GRADUATION_REPORT_ENV] = str(report)
        self.L = Ledger(Path(self._tmp.name) / "ledger.db")
        self.task_id = self.L.create_task(
            "RC-10", json.dumps({"repo": "/r", "prompt": "干活"}))
        self.notes = []
        self.orch = RecoveryOrchestrator(
            self.L, notify=self.notes.append, alert=self.notes.append)
        self.L.transition_task(self.task_id, "pending", actor_type="p")
        self.L.transition_task(self.task_id, "dispatched", actor_type="d")
        self.L.transition_task(self.task_id, "failed", actor_type="w")

    def tearDown(self):
        os.environ.pop(LIMITED_AUTO_ENV, None)
        os.environ.pop(GRADUATION_REPORT_ENV, None)
        self.L.close()
        self._tmp.cleanup()

    def _evidence(self, *, commits=1, failure_class="empty_delivery"):
        return {"task_id": self.task_id, "attempt_id": "att-1",
                "failure_class": failure_class,
                "git": {"commits_ahead": commits,
                        "branch": "attempt/att-1"},
                "delivery_report": {"branch": "attempt/att-1",
                                    "commit": "abc1234"}}

    def _triage(self, action, risk="low", evidence=None, attempt="att-1"):
        self.orch.router = FakeRouter(_proposal(action, risk))
        return self.orch.triage(
            task_id=self.task_id, task_version=1,
            evidence=evidence or self._evidence(), attempt_id=attempt)

    def _row(self, decision_id):
        return self.L.conn.execute(
            "SELECT * FROM recovery_decisions WHERE decision_id=?",
            (decision_id,)).fetchone()

    def _events(self, decision_id):
        return self.L.conn.execute(
            "SELECT event_type, actor_type, payload_json FROM events"
            " WHERE aggregate_type='recovery_decision' AND aggregate_id=?"
            " ORDER BY aggregate_version", (decision_id,)).fetchall()

    # ---------- 毕业判定 fail-closed ----------
    def test_graduation_fail_closed(self):
        os.environ.pop(GRADUATION_REPORT_ENV, None)
        self.assertFalse(check_graduation()["ready"])
        self.assertIsNone(decide_limited_auto(
            self.L.conn, proposed_action="RECOVER_EXISTING_DELIVERY",
            risk="low", evidence=self._evidence(), task_id=self.task_id))

    def test_graduation_unready_report(self):
        report = Path(self._tmp.name) / "unready.json"
        report.write_text(json.dumps(_graduation_report(ready=False)))
        os.environ[GRADUATION_REPORT_ENV] = str(report)
        self.assertFalse(check_graduation()["ready"])

    def test_switch_off_means_no_auto(self):
        os.environ.pop(LIMITED_AUTO_ENV, None)
        self.assertFalse(limited_auto_enabled())
        self.assertIsNone(decide_limited_auto(
            self.L.conn, proposed_action="RECOVER_EXISTING_DELIVERY",
            risk="low", evidence=self._evidence(), task_id=self.task_id))

    # ---------- 低风险自动 + 审计断言 ----------
    def test_recover_low_risk_auto_executes_with_audit(self):
        result = self._triage("RECOVER_EXISTING_DELIVERY")
        self.assertEqual(result["verdict"], "auto")
        self.assertEqual(result["status"], "EXECUTED")
        row = self._row(result["decision_id"])
        self.assertEqual(row["approved_action"], "RECOVER_EXISTING_DELIVERY")
        self.assertEqual(row["approval_type"], "auto")
        self.assertEqual(row["mode"], "auto")
        # 审计：events 回放 + limited_auto actor + reason 随行
        ev = [(e["event_type"], e["actor_type"]) for e in self._events(
            result["decision_id"])]
        self.assertIn(("RECOVERY_HUMAN_APPROVED", "limited_auto"), ev)
        replayed = replay_decisions(self.L.conn)
        self.assertEqual(replayed[result["decision_id"]]["status"], "EXECUTED")
        payload = [json.loads(e["payload_json"]) for e in
                   self._events(result["decision_id"])
                   if e["event_type"] == "RECOVERY_HUMAN_APPROVED"][0]
        self.assertIn("delivery_preserved", payload["reason"])
        # 任务回 pending（交付保全：恢复现存交付而非重派）
        self.assertEqual(self.L.get_task(self.task_id)["status"], "pending")

    def test_retry_auto_applies_env_backoff(self):
        result = self._triage("RETRY_AFTER_BACKOFF")
        self.assertEqual(result["verdict"], "auto")
        self.assertEqual(result["status"], "EXECUTED")
        row = self.L.conn.execute(
            "SELECT hold_until FROM tasks WHERE task_id=?",
            (self.task_id,)).fetchone()
        self.assertIsNotNone(row["hold_until"])

    def test_retry_cap_then_manual(self):
        for i in range(RETRY_AUTO_MAX):
            r = self._triage("RETRY_AFTER_BACKOFF", attempt=f"att-{i}")
            self.assertEqual(r["verdict"], "auto", i)
        r = self._triage("RETRY_AFTER_BACKOFF", attempt="att-cap")
        self.assertEqual(r["verdict"], "confirm")

    def test_switch_lane_capped(self):
        for i in range(SWITCH_LANE_AUTO_MAX):
            r = self._triage("SWITCH_LANE", attempt=f"att-{i}")
            self.assertEqual(r["verdict"], "auto", i)
        r = self._triage("SWITCH_LANE", attempt="att-cap")
        self.assertEqual(r["verdict"], "confirm")

    # ---------- 护栏：绝不自动的场景 ----------
    def test_recover_without_delivery_goes_manual(self):
        ev = self._evidence(commits=0)
        ev["git"]["commits_ahead"] = 0
        ev["delivery_report"] = {}
        r = self._triage("RECOVER_EXISTING_DELIVERY", evidence=ev)
        self.assertEqual(r["verdict"], "confirm")

    def test_retry_non_retryable_reason_goes_manual(self):
        r = self._triage("RETRY_AFTER_BACKOFF",
                         evidence=self._evidence(failure_class="unknown_x"))
        self.assertEqual(r["verdict"], "confirm")

    def test_switch_cli_never_auto(self):
        r = self._triage("SWITCH_CLI")
        self.assertEqual(r["verdict"], "confirm")

    def test_high_risk_never_auto(self):
        r = self._triage("RECOVER_EXISTING_DELIVERY", risk="high")
        self.assertEqual(r["verdict"], "confirm")

    def test_medium_risk_never_auto(self):
        r = self._triage("RETRY_AFTER_BACKOFF", risk="medium")
        self.assertEqual(r["verdict"], "confirm")

    def test_merge_still_denied_under_limited_auto(self):
        r = self._triage("MERGE_TO_MAIN")
        self.assertEqual(r["verdict"], "deny")
        row = self._row(r["decision_id"])
        self.assertEqual(row["status"], "POLICY_REJECTED")

    def test_unassisted_fallback_on_missing_evidence_shape(self):
        r = self._triage("RECOVER_EXISTING_DELIVERY", evidence={"task_id":
                                                               self.task_id})
        self.assertEqual(r["verdict"], "confirm")


if __name__ == "__main__":
    unittest.main()
