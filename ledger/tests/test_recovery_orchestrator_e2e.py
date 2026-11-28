"""RC-09 集成端到端测试：Recovery 分诊真实跑通（ADR-RECOVERY-v1 阶段二）。

链路：失败证据 → create_decision → 证据落账 → RC-07 路由模型提
proposed_action → RC-08 权限闸裁决（confirm 走 inbox 卡 / ESCALATE auto /
merge 一律 deny）→ 人工批准执行 → recovery_decisions 全程落账
（events 回放校验）。fail-closed：路由全档失败 / 输出不可解析 → PENDING
绝不重派；merge 类动作执行层双闸拦截。
"""
import json
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger  # noqa
from ledger.recovery_decisions import (  # noqa
    ST_AWAITING_HUMAN, ST_PENDING, ST_POLICY_REJECTED, replay_decisions)
from ledger.recovery_orchestrator import (  # noqa
    ModelUnavailableError, RecoveryOrchestrator, build_triage_prompt,
    parse_proposal)
from ledger.recovery_policy_gate import POLICY_ENV, RISK_THRESHOLD_ENV  # noqa


class FakeRouter:
    """RC-07 路由 mock：可编程应答 / fail-closed。"""

    def __init__(self, text=None, fail_closed=False, reason="ladder_exhausted"):
        self.text = text
        self.fail_closed = fail_closed
        self.reason = reason
        self.calls = []

    def route(self, prompt, system=None, risk_tier=None, decision_id=None):
        self.calls.append(prompt)
        if self.fail_closed:
            return unittest.mock.Mock(status="fail_closed", ok=False,
                                      reason=self.reason, text="",
                                      model_id=None, suggested_action=None,
                                      attempts=[])
        return unittest.mock.Mock(status="ok", ok=True, text=self.text,
                                  model_id="fake-model", reason=None,
                                  attempts=[], suggested_action=None)


def _proposal(action, risk="medium", confidence=0.9):
    return json.dumps({"proposed_action": action, "risk": risk,
                       "diagnosis": "证据指向交付缺失", "confidence": confidence})


def _evidence(task_id):
    return {"task_id": task_id, "attempt_id": "att-1",
            "failure_class": "empty_delivery",
            "gate_results": {"G1": "failed"},
            "output_tail": "no commits ahead", "notes": "e2e"}


class RecoveryOrchestratorE2E(unittest.TestCase):
    def setUp(self):
        import tempfile, os
        self._tmp = tempfile.TemporaryDirectory()
        for k in (POLICY_ENV, RISK_THRESHOLD_ENV):
            os.environ.pop(k, None)
        self.L = Ledger(Path(self._tmp.name) / "ledger.db")
        self.task_id = self.L.create_task(
            "RC-09 e2e", json.dumps({"repo": "/r", "prompt": "干活"}))
        self.notes = []
        self.orch = RecoveryOrchestrator(
            self.L, notify=self.notes.append, alert=self.notes.append)
        # 任务打到 failed，执行层才有 pending 回迁空间
        self.L.transition_task(self.task_id, "pending", actor_type="planner")
        self.L.transition_task(self.task_id, "dispatched", actor_type="d")
        self.L.transition_task(self.task_id, "failed", actor_type="worker")

    def tearDown(self):
        self.L.close()
        self._tmp.cleanup()

    def _triage(self, router):
        self.orch.router = router
        return self.orch.triage(
            task_id=self.task_id, task_version=1,
            evidence=_evidence(self.task_id), attempt_id="att-1")

    # ---------- 链路 1：RECOVER → 人工确认卡 → 批准 → 执行 ----------
    def test_recover_confirm_card_then_approve_executes(self):
        result = self._triage(FakeRouter(_proposal("RECOVER_EXISTING_DELIVERY")))
        self.assertTrue(result["created"])
        self.assertEqual(result["verdict"], "confirm")
        self.assertEqual(result["status"], ST_AWAITING_HUMAN)
        # inbox 出确认卡（RC-08 数据源，api.inbox 合并）
        from ledger.recovery_policy_gate import inbox_recovery_cards
        cards = inbox_recovery_cards(self.L.conn)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["kind"], "recovery_confirmation")
        self.assertEqual(cards[0]["proposed_action"],
                         "RECOVER_EXISTING_DELIVERY")
        # 任务仍 failed（确认前不动任务）
        self.assertEqual(self.L.get_task(self.task_id)["status"], "failed")
        # 人工批准 → 立即执行 → 任务回 pending
        out = self.orch.approve(result["decision_id"], actor_id="owner-1")
        self.assertEqual(out["status"], "EXECUTED")
        self.assertEqual(self.L.get_task(self.task_id)["status"], "pending")
        # 全程落账 + events 回放一致
        row = self.L.conn.execute(
            "SELECT * FROM recovery_decisions WHERE decision_id=?",
            (result["decision_id"],)).fetchone()
        self.assertEqual(row["approved_action"], "RECOVER_EXISTING_DELIVERY")
        self.assertEqual(row["approval_type"], "manual_confirm")
        replayed = replay_decisions(self.L.conn)
        self.assertEqual(replayed[result["decision_id"]]["status"], "EXECUTED")

    def test_reject_is_terminal(self):
        result = self._triage(FakeRouter(_proposal("RETRY_AFTER_BACKOFF")))
        self.orch.reject(result["decision_id"], reason="不恢复", actor_id="owner")
        row = self.L.conn.execute(
            "SELECT status FROM recovery_decisions WHERE decision_id=?",
            (result["decision_id"],)).fetchone()
        self.assertEqual(row["status"], "HUMAN_REJECTED")
        self.assertEqual(self.L.get_task(self.task_id)["status"], "failed")

    # ---------- 链路 2：ESCALATE_HUMAN 自动批准并执行 ----------
    def test_escalate_auto_approved_and_executed(self):
        result = self._triage(FakeRouter(_proposal("ESCALATE_HUMAN", "low")))
        self.assertEqual(result["verdict"], "auto")
        self.assertEqual(result["status"], "EXECUTED")
        row = self.L.conn.execute(
            "SELECT approval_type, approved_action FROM recovery_decisions"
            " WHERE decision_id=?", (result["decision_id"],)).fetchone()
        self.assertEqual(row["approval_type"], "auto")
        self.assertEqual(row["approved_action"], "ESCALATE_HUMAN")
        self.assertTrue(any("升级人工" in n for n in self.notes))

    # ---------- 链路 3：merge 一律 deny（提案 + 执行层双闸） ----------
    def test_merge_proposal_denied_by_gate(self):
        result = self._triage(FakeRouter(_proposal("merge_to_main")))
        self.assertEqual(result["verdict"], "deny")
        self.assertEqual(result["status"], ST_POLICY_REJECTED)
        self.assertTrue(any("policy deny" in n for n in self.notes))

    def test_merge_never_executed_even_if_approved(self):
        # 模拟脏数据：AWAITING_HUMAN + approved_action=merge → 执行层拦截
        from ledger.recovery_decisions import (
            create_decision, record_evidence, record_proposal,
            record_human_approval)
        decision_id, _ = create_decision(
            self.L.conn, task_id=self.task_id, task_version=1,
            trigger_source="failure", idempotency_key="dirty-merge",
            mode="assisted")
        record_evidence(self.L.conn, decision_id, {"x": 1})
        record_proposal(self.L.conn, decision_id,
                        proposed_action="RECOVER_EXISTING_DELIVERY")
        from ledger.recovery_decisions import request_human_approval
        request_human_approval(self.L.conn, decision_id)
        record_human_approval(self.L.conn, decision_id,
                              approved_action="MERGE_NOW",
                              actor_type="human", actor_id="dirty")
        # 直接置 APPROVED 供执行层测试（绕过正常链路的脏数据注入）
        self.L.conn.execute(
            "UPDATE recovery_decisions SET status='APPROVED'"
            " WHERE decision_id=?", (decision_id,))
        final = self.orch.execute(decision_id)
        self.assertEqual(final, "EXECUTION_FAILED")
        self.assertEqual(self.L.get_task(self.task_id)["status"], "failed")

    # ---------- 链路 4：fail-closed → PENDING，绝不重派 ----------
    def test_router_fail_closed_goes_pending_task_untouched(self):
        result = self._triage(FakeRouter(fail_closed=True))
        self.assertIsNone(result["verdict"])
        self.assertEqual(result["status"], ST_PENDING)
        self.assertEqual(self.L.get_task(self.task_id)["status"], "failed")
        self.assertFalse(self.L.get_task(self.task_id)["hold_until"])

    def test_unparseable_output_goes_pending(self):
        with self.assertRaises(ModelUnavailableError):
            parse_proposal("模型只回了一句话，没有 JSON")
        result = self._triage(FakeRouter("抱歉，我无法判断"))
        self.assertEqual(result["status"], ST_PENDING)

    def test_pending_retriaged_after_model_recovers(self):
        self._triage(FakeRouter(fail_closed=True))
        done = self.orch.triage_pending()  # router 仍未恢复
        self.assertEqual(done, [])
        done = self.orch.triage_pending()  # 恢复：改用可应答 router
        self.orch.router = FakeRouter(_proposal("RECOVER_EXISTING_DELIVERY"))
        done = self.orch.triage_pending()
        self.assertEqual(len(done), 1)
        row = self.L.conn.execute(
            "SELECT status FROM recovery_decisions WHERE decision_id=?",
            (done[0],)).fetchone()
        self.assertEqual(row["status"], ST_AWAITING_HUMAN)

    # ---------- 链路 5：RETRY 落 backoff hold_until ----------
    def test_retry_after_backoff_sets_hold(self):
        result = self._triage(FakeRouter(_proposal("RETRY_AFTER_BACKOFF")))
        self.orch.approve(result["decision_id"], actor_id="owner")
        task = self.L.get_task(self.task_id)
        self.assertEqual(task["status"], "pending")
        self.assertTrue(task["hold_until"])

    # ---------- 幂等：同键重跑不产生第二条决策 ----------
    def test_triage_idempotent_on_same_key(self):
        first = self._triage(FakeRouter(_proposal("RECOVER_EXISTING_DELIVERY")))
        second = self._triage(FakeRouter(_proposal("RECOVER_EXISTING_DELIVERY")))
        self.assertFalse(second["created"])
        self.assertEqual(first["decision_id"], second["decision_id"])
        count = self.L.conn.execute(
            "SELECT COUNT(*) c FROM recovery_decisions WHERE task_id=?",
            (self.task_id,)).fetchone()["c"]
        self.assertEqual(count, 1)

    def test_build_prompt_embeds_evidence(self):
        prompt = build_triage_prompt({"task_id": "T", "failure": "x"})
        self.assertIn("T", prompt)
        self.assertIn("failure", prompt)


class RecoveryDecisionApiE2E(unittest.TestCase):
    """RC-09 API 端点：inbox 确认卡 → POST approve/reject（auth-disabled）。"""

    def setUp(self):
        import os
        import tempfile
        from unittest.mock import patch
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "ledger.db")
        self._env = {k: os.environ.get(k) for k in ("LEDGER_DB",
                                                    "LEDGER_API_AUTH",
                                                    POLICY_ENV,
                                                    RISK_THRESHOLD_ENV)}
        for k in (POLICY_ENV, RISK_THRESHOLD_ENV):
            os.environ.pop(k, None)
        os.environ["LEDGER_DB"] = self.db
        os.environ["LEDGER_API_AUTH"] = "0"
        for k, v in self._env.items():
            if k not in ("LEDGER_DB", "LEDGER_API_AUTH") and v is None:
                os.environ.pop(k, None)
        self.L = Ledger(self.db)
        self.task_id = self.L.create_task(
            "RC-09 api e2e", json.dumps({"repo": "/r", "prompt": "干活"}))
        self.L.transition_task(self.task_id, "pending", actor_type="planner")
        self.L.transition_task(self.task_id, "dispatched", actor_type="d")
        self.L.transition_task(self.task_id, "failed", actor_type="worker")
        from ledger.recovery_decisions import (create_decision, record_evidence,
                                               record_proposal,
                                               request_human_approval)
        self.decision_id, _ = create_decision(
            self.L.conn, task_id=self.task_id, task_version=1,
            trigger_source="failure", idempotency_key="api-e2e", mode="assisted")
        record_evidence(self.L.conn, self.decision_id, {"x": 1})
        record_proposal(self.L.conn, self.decision_id,
                        proposed_action="RECOVER_EXISTING_DELIVERY", risk="low")
        request_human_approval(self.L.conn, self.decision_id)
        self.L.close()
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        import os
        os.environ.pop("LEDGER_DB", None)
        os.environ.pop("LEDGER_API_AUTH", None)
        for k, v in self._env.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_approve_executes_and_task_back_to_pending(self):
        resp = self.client.post(
            f"/api/v1/recovery/decisions/{self.decision_id}/approve",
            json={"approved_action": None, "reason": "ok"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["status"], "EXECUTED")
        conn = self.L._connect() if hasattr(self.L, "_connect") else None
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        status = conn.execute(
            "SELECT status FROM tasks WHERE task_id=?",
            (self.task_id,)).fetchone()["status"]
        d_status = conn.execute(
            "SELECT status FROM recovery_decisions WHERE decision_id=?",
            (self.decision_id,)).fetchone()["status"]
        conn.close()
        self.assertEqual(status, "pending")
        self.assertEqual(d_status, "EXECUTED")

    def test_reject_terminal_and_unknown_decision_409(self):
        resp = self.client.post(
            f"/api/v1/recovery/decisions/{self.decision_id}/reject",
            json={"reason": "先不恢复"})
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self.client.post(
            "/api/v1/recovery/decisions/nonexistent/reject", json={})
        self.assertEqual(resp.status_code, 409)


if __name__ == "__main__":
    unittest.main()
