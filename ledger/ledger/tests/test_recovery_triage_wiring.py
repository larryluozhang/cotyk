"""RC-13 A：真实路由接线、队列隔离与 llm_triage advisory 审计。"""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ledger.core import Ledger
from ledger.recovery_llm_router import Attempt, RecoveryLLMRouter, RouteResult
from ledger.recovery_orchestrator import RecoveryOrchestrator
from ledger.recovery_limited_auto import LIMITED_AUTO_ENV


def _body(action="RETRY_AFTER_BACKOFF"):
    return json.dumps({"proposed_action": action, "risk": "low",
                       "diagnosis": "evidence", "confidence": 0.8})


def _http(code=200, rc=0):
    if rc or code != 200:
        return code, rc, "", "timeout" if rc else "unavailable"
    return code, 0, json.dumps({
        "choices": [{"message": {"content": _body()}}],
        "usage": {"input_tokens": 100, "output_tokens": 20}}), ""


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    from ledger import verifier_config as vc
    vc.invalidate_resolve_cache()
    from ledger.recovery_llm_router import invalidate_config_cache
    invalidate_config_cache()
    monkeypatch.delenv(LIMITED_AUTO_ENV, raising=False)
    ledger = Ledger(tmp_path / "trial.db")
    task_id = ledger.create_task("真实 incident 分诊", json.dumps({
        "repo": "/tmp/not-a-production-repo", "risk_tier": "low"}))
    ledger.transition_task(task_id, "pending", actor_type="test")
    ledger.transition_task(task_id, "dispatched", actor_type="test")
    ledger.transition_task(task_id, "failed", actor_type="test")
    yield ledger, task_id
    from ledger import verifier_config as vc
    vc.invalidate_resolve_cache()
    from ledger.recovery_llm_router import invalidate_config_cache
    invalidate_config_cache()
    ledger.close()


def _triage(setup, transport):
    ledger, task_id = setup
    router = transport if hasattr(transport, "route") else RecoveryLLMRouter(
        conn=ledger.conn, transport=transport, sleeper=lambda _: None)
    orch = RecoveryOrchestrator(ledger, router=router)
    try:
        return orch, orch.triage(task_id=task_id, task_version=1,
            evidence={"task_id": task_id, "failure_class": "model_unavailable",
                      "attempt_history": [{"attempt_id": "a1", "status": "failed"}]},
            attempt_id="a1")
    finally:
        orch.close()


def _audit(ledger, decision_id):
    row = ledger.conn.execute(
        "SELECT * FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()
    return row, json.loads(row["diagnosis_json"])


def test_200_default_router_queue_and_audit(setup):
    seen = []
    def transport(*args):
        seen.append(args)
        return _http()
    orch, result = _triage(setup, transport)
    row, audit = _audit(setup[0], result["decision_id"])
    assert row["decision"] == "llm_triage"
    assert row["model_id"] == "zcode"
    assert result["status"] == "AWAITING_HUMAN"
    assert audit["advisory_only"] is True
    assert audit["attempt_log"][0]["model_id"] == "zcode"
    assert audit["elapsed_ms"] >= 0
    assert "真实 incident 分诊" in seen[0][2]
    assert "attempt_history" in seen[0][2]
    assert seen[0][1] == "zcode"


@pytest.mark.parametrize("failure", [(429, 0), (503, 0), (None, 28)])
def test_failures_fail_closed_with_escalation_audit(setup, failure):
    orch, result = _triage(setup, lambda *a: _http(*failure))
    row, audit = _audit(setup[0], result["decision_id"])
    assert result["status"] == "PENDING"
    assert row["decision"] == "llm_triage"
    assert row["proposed_action"] == "ESCALATE_HUMAN"
    assert row["approved_action"] is None
    assert row["status"] == "PENDING"
    assert audit["suggested_action"] == "ESCALATE_HUMAN"
    assert audit["attempt_log"]
    assert setup[0].get_task(setup[1])["status"] == "failed"


def test_200_parse_failure_still_audited(setup):
    orch, result = _triage(setup, lambda *a: (200, 0,
        '{"choices":[{"message":{"content":"not json"}}]}', ""))
    row, audit = _audit(setup[0], result["decision_id"])
    assert result["status"] == "PENDING"
    assert row["decision"] == "llm_triage"
    assert row["model_id"] == "zcode"
    assert audit["attempt_log"][0]["error_class"] is None


def test_advisory_cannot_merge_or_set_approval(setup):
    def transport(*a):
        return 200, 0, json.dumps({"choices": [{"message": {"content":
            json.dumps({"proposed_action": "merge_main", "risk": "low",
                        "approved_action": "merge_main", "approval_type": "auto"})
        }}]}), ""
    orch, result = _triage(setup, transport)
    row, audit = _audit(setup[0], result["decision_id"])
    assert result["verdict"] == "deny"
    assert row["decision"] == "llm_triage"
    assert row["approved_action"] is None
    assert row["approval_type"] is None
    assert audit["advisory_only"] is True


def test_standard_tier_never_calls_model(setup):
    ledger, task_id = setup
    ledger.conn.execute("UPDATE tasks SET contract=? WHERE task_id=?",
                        (json.dumps({"risk_tier": "standard"}), task_id))
    called = []
    router = RecoveryLLMRouter(conn=ledger.conn,
                               transport=lambda *a: called.append(a) or _http())
    result = RecoveryOrchestrator(ledger, router=router).triage(
        task_id=task_id, task_version=1, evidence={}, attempt_id="std")
    row = ledger.conn.execute("SELECT * FROM recovery_decisions WHERE decision_id=?",
                              (result["decision_id"],)).fetchone()
    assert called == []
    assert row["decision"] == "manual_tier"
    assert result["status"] == "AWAITING_HUMAN"


def test_injected_legacy_route_only_router_is_normalized(setup):
    """旧 ShadowProposalRouter 无需改为队列，编排器提供薄队列适配。"""
    class Legacy:
        def route(self, prompt, system=None, risk_tier=None):
            return RouteResult(status="ok", text=_body(), model_id="legacy")
    orch, result = _triage(setup, Legacy())
    assert result["status"] == "AWAITING_HUMAN"


def test_queue_worker_uses_submission_config_snapshot(setup):
    ledger, task_id = setup
    from ledger import verifier_config as vc
    vc.put_override(ledger.conn, "gate", gate="recovery_triage",
                    model_id="glm-5.3-flash", concurrency_limit=1, timeout_s=30)
    vc.invalidate_resolve_cache()
    from ledger.recovery_llm_router import invalidate_config_cache
    invalidate_config_cache()
    seen = []
    def transport(url, model, prompt, system, timeout):
        seen.append((model, timeout, ledger.conn.in_transaction))
        return _http()
    orch, result = _triage(setup, transport)
    row, audit = _audit(ledger, result["decision_id"])
    assert row["model_id"] == "glm-5.3-flash"
    assert seen[0] == ("glm-5.3-flash", 30, False)
    assert audit["config_version"] == 1
    assert audit["config_source"] == "gate"
