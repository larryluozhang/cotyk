"""RC-13 B：/verifier-llm 配置管理、版本穿透与权限回归。"""
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ledger import auth
from ledger import verifier_config as vc
from ledger.api import create_app
from ledger.core import Ledger


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_DB", str(tmp_path / "config.db"))
    monkeypatch.delenv("LEDGER_REALM", raising=False)
    ledger = Ledger(tmp_path / "config.db")
    auth.migrate_up(ledger.conn)
    vc.migrate_up(ledger.conn)
    vc.invalidate_resolve_cache()
    token = auth.ensure_dispatcher_token(tmp_path, ledger.conn)["token"]
    if token is None:
        token = (tmp_path / "dispatcher.token").read_text()
    client = TestClient(create_app())
    yield ledger, client, {"Authorization": "Bearer " + token.strip()}
    client.close()
    vc.invalidate_resolve_cache()
    ledger.close()


def _post(client, headers, **body):
    payload = {"model_id": "glm-5.3-flash", "scope": "gate",
               "gate": "recovery_triage", **body}
    return client.post("/api/v1/admin/verifier-llm", json=payload,
                       headers=headers)


def test_get_empty_config_and_chain(admin):
    ledger, client, headers = admin
    response = client.get("/api/v1/admin/verifier-llm", headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["layers"]["global"] is None
    assert [x["scope"] for x in data["chain"]] == [
        "builtin", "global", "gate", "tier"]
    assert data["resolved"]["recovery_triage"]["global"]["source"] == "builtin"


def test_post_gate_override_version_and_audit(admin):
    ledger, client, headers = admin
    first = _post(client, headers, concurrency_limit=2, timeout_s=30,
                  per_call_budget_usd=0.01, daily_budget_usd=0.5)
    assert first.status_code == 200, first.text
    assert first.json()["version"] == 1
    second = _post(client, headers, concurrency_limit=3)
    assert second.status_code == 200, second.text
    assert second.json()["version"] == 2
    rows = ledger.conn.execute(
        "SELECT version, concurrency_limit FROM verifier_llm_config"
        " ORDER BY version").fetchall()
    assert [(r["version"], r["concurrency_limit"]) for r in rows] == [(1, 2), (2, 3)]
    events = ledger.conn.execute(
        "SELECT actor_id, payload_json FROM events"
        " WHERE aggregate_type='verifier_config'").fetchall()
    assert len(events) == 2
    assert json.loads(events[-1]["payload_json"])["diff"]["concurrency_limit"] == {
        "old": 2, "new": 3}


def test_three_level_precedence_and_get_resolution(admin):
    ledger, client, headers = admin
    _post(client, headers, scope="global", gate=None, model_id="m-global")
    _post(client, headers, model_id="m-gate")
    _post(client, headers, scope="tier", risk_tier="high", model_id="m-high")
    data = client.get("/api/v1/admin/verifier-llm", headers=headers).json()
    assert data["resolved"]["recovery_triage"]["tiers"]["high"]["model_id"] == "m-high"
    assert data["resolved"]["recovery_triage"]["tiers"]["low"]["model_id"] == "m-gate"
    assert data["resolved"]["g2_judge"]["global"]["model_id"] == "m-global"


def test_cache_hit_and_version_change_pierces_ttl(admin):
    ledger, client, headers = admin
    _post(client, headers, model_id="m-v1")
    first = vc.resolve_cached("recovery_triage", "low", conn=ledger.conn)
    assert first["model_id"] == "m-v1"
    assert first["cache_hit"] is False
    cached = vc.resolve_cached("recovery_triage", "low", conn=ledger.conn)
    assert cached["cache_hit"] is True
    _post(client, headers, model_id="m-v2")
    changed = vc.resolve_cached("recovery_triage", "low", conn=ledger.conn)
    assert changed["model_id"] == "m-v2"
    assert changed["version"] == 2
    assert changed["cache_hit"] is False


def test_cache_does_not_leak_between_connections(admin):
    ledger, client, headers = admin
    _post(client, headers, model_id="only-first-db")
    assert vc.resolve_cached("recovery_triage", conn=ledger.conn)["model_id"] == \
        "only-first-db"
    other = Ledger(Path(ledger.db_path).with_name("other.db"))
    try:
        vc.migrate_up(other.conn)
        assert vc.resolve_cached("recovery_triage", conn=other.conn)["source"] == \
            "builtin"
    finally:
        other.close()


def test_unauthenticated_write_401_and_read_401(admin):
    ledger, client, headers = admin
    assert _post(client, {}).status_code == 401
    assert client.get("/api/v1/admin/verifier-llm").status_code == 401


def test_wrong_capability_write_403(admin):
    ledger, client, headers = admin
    grant = auth.create_grant(ledger.conn, principal_id="dispatcher-only",
                              principal_type="dispatcher",
                              capability=["task.dispatch"], ttl_days=1)
    token = auth.issue_capability_token(ledger.conn, grant["grant_id"])
    assert _post(client, {"Authorization": "Bearer " + token}).status_code == 403


def test_invalid_layer_values_do_not_write(admin):
    ledger, client, headers = admin
    for extra in ({"concurrency_limit": 0}, {"timeout_s": 0},
                  {"daily_budget_usd": -1}, {"gateway_url": "file:///tmp/x"},
                  {"per_call_budget_usd": 1, "daily_budget_usd": 0.1}):
        response = _post(client, headers, **extra)
        assert response.status_code == 400, response.text
    assert ledger.conn.execute(
        "SELECT COUNT(*) c FROM verifier_llm_config").fetchone()["c"] == 0


def test_invalid_gate_and_tier_rejected(admin):
    ledger, client, headers = admin
    assert _post(client, headers, gate="not-a-gate").status_code == 400
    assert _post(client, headers, scope="tier", risk_tier="standard").status_code == 400


def test_queue_snapshot_updates_model_without_stale_concurrency(admin):
    from ledger.recovery_llm_router import RecoveryLLMRouter
    ledger, client, headers = admin
    _post(client, headers, model_id="m-v1", concurrency_limit=1)
    seen = []
    def transport(url, model, prompt, system, timeout):
        seen.append(model)
        return 200, 0, '{"choices":[{"message":{"content":"ok"}}]}', ""
    router = RecoveryLLMRouter(conn=ledger.conn, transport=transport)
    router.submit("first").result(timeout=5)
    assert router._queue._pool._max_workers == 1
    _post(client, headers, model_id="m-v2", concurrency_limit=3)
    router.submit("second").result(timeout=5)
    assert seen == ["m-v1", "m-v2"]
    # 同一 config 快照同时决定并发与模型，不能旧并发配置配新模型。
    assert router._queue._pool._max_workers == 3
    router.shutdown_queue()


def test_legacy_verifier_config_routes_still_registered(admin):
    ledger, client, headers = admin
    response = client.put("/api/v1/admin/verifier/config/gate/recovery_triage",
                          json={"model_id": "legacy-compatible"}, headers=headers)
    assert response.status_code == 200, response.text
    assert client.get("/api/v1/admin/verifier/config", headers=headers).status_code == 200
    assert vc.resolve(ledger.conn, "recovery_triage")["model_id"] == "legacy-compatible"
    invalid = client.put("/api/v1/admin/verifier/config/global",
                         json={"model_id": "bad", "concurrency_limit": 0},
                         headers=headers)
    assert invalid.status_code == 400
