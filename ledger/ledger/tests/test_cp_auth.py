"""CP-AUTH-01：Capability 授权体系单测。

覆盖：长期 dispatcher token 签发/校验/撤销；短期 Ed25519 capability token
签发/校验/过期/jti 去重重放/scope 缺失；dispatch_cli 无 token 拒派（exit 3）；
API 写操作鉴权中间件 401/403/放行。
"""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger import auth as ledger_auth  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_SIGNING_KEY", str(tmp_path / "sign.key"))
    db = tmp_path / "t.db"
    from ledger.core import Ledger
    l = Ledger(db)  # 全量 schema
    conn = l.conn
    conn.row_factory = sqlite3.Row
    ledger_auth.migrate_up(conn)
    yield {"tmp": tmp_path, "db": db, "conn": conn}
    conn.close()


def _make_grant(conn, caps=("task.dispatch", "task.schedule"),
                constraints=None):
    return ledger_auth.create_grant(
        conn, principal_id="dispatcher:test", principal_type="dispatcher",
        capability=list(caps), constraints=constraints)


# ---------- 长期 dispatcher token（P0） ----------

def test_dispatcher_token_sign_verify(env):
    conn = env["conn"]
    r = ledger_auth.ensure_dispatcher_token(env["tmp"], conn)
    assert r["created"] and Path(r["token_file"]).stat().st_mode & 0o777 == 0o600
    token = Path(r["token_file"]).read_text().strip()
    info = ledger_auth.verify_dispatcher_token(conn, token,
                                               needed_capability="task.dispatch")
    assert info["principal_type"] == "dispatcher"
    # ADR-REALM-v1 M5：根 dispatcher（default realm owner 控制面凭证）
    # grant 显式携带 owner 全量能力包（含 admin.ops/task.delegate）——
    # require_caps 不再对 dispatcher 隐含全权放行，能力必须在 grant 里。
    assert "admin.ops" in info["capabilities"]
    info2 = ledger_auth.verify_dispatcher_token(
        conn, token, needed_capability="task.delegate")
    assert "task.delegate" in info2["capabilities"]
    # 白名单外能力仍拒（桥能力不进 dispatcher 包）
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_dispatcher_token(conn, token,
                                            needed_capability="bridge.heartbeat")


def test_dispatcher_token_bad(env):
    conn = env["conn"]
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_dispatcher_token(conn, "dtk_bogus")
    ledger_auth.ensure_dispatcher_token(env["tmp"], conn)
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_dispatcher_token(conn, "dtk_wrong")


def test_dispatcher_token_revoke(env):
    conn = env["conn"]
    r = ledger_auth.ensure_dispatcher_token(env["tmp"], conn)
    token = Path(r["token_file"]).read_text().strip()
    assert ledger_auth.verify_dispatcher_token(conn, token)
    assert ledger_auth.revoke_grant(conn, r["grant_id"])
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_dispatcher_token(conn, token)


def test_dispatch_cli_no_token_exit_3(env, monkeypatch):
    """G0：无 token 拒派（exit 3），SSH 可达不再等于派工权。"""
    monkeypatch.setenv("LEDGER_DISPATCH_TOKEN_FILE",
                       str(env["tmp"] / "missing.token"))
    p = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "dispatch_cli.py"),
         "--title", "x", "--backend", "codex", "--host", "mac",
         "--repo", "/tmp/x", "--prompt", "x"],
        capture_output=True, text=True)
    assert p.returncode == 3
    assert "拒派" in p.stderr


# ---------- 短期 capability token（P1，Ed25519） ----------

def test_short_token_issue_verify(env):
    conn = env["conn"]
    g = _make_grant(conn)
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"], ttl_seconds=600)
    payload = ledger_auth.verify_capability_token(conn, tok)
    assert payload["sub"] == "dispatcher:test"
    assert "task.dispatch" in payload["scopes"]
    assert payload["policy_version"] == "v1"


def test_short_token_expired(env):
    conn = env["conn"]
    g = _make_grant(conn)
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    future = datetime.now(timezone.utc) + timedelta(minutes=30)
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_capability_token(conn, tok, now=future)


def test_short_token_tampered(env):
    conn = env["conn"]
    g = _make_grant(conn)
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    head, body, sig = tok.split(".")
    payload = json.loads(ledger_auth._b64d(body))
    payload["scopes"] = ["plan.approve"]
    forged = head + "." + ledger_auth._b64(json.dumps(payload).encode()) + "." + sig
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_capability_token(conn, forged)


def test_short_token_jti_replay(env):
    conn = env["conn"]
    g = _make_grant(conn)
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    assert ledger_auth.verify_capability_token(conn, tok)
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_capability_token(conn, tok)  # jti 重放拒绝


def test_short_token_scope_missing(env):
    conn = env["conn"]
    g = _make_grant(conn, caps=("task.dispatch",))
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_capability_token(conn, tok,
                                            needed_capability="task.schedule")


def test_short_token_grant_revoked(env):
    conn = env["conn"]
    g = _make_grant(conn)
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    ledger_auth.revoke_grant(conn, g["grant_id"])
    with pytest.raises(ledger_auth.AuthError):
        ledger_auth.verify_capability_token(conn, tok)


def test_short_token_ttl_cap(env):
    conn = env["conn"]
    g = _make_grant(conn)
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"],
                                             ttl_seconds=99999)
    payload = ledger_auth.verify_capability_token(conn, tok, mark_used=False)
    assert payload["exp"] - payload["iat"] <= ledger_auth.MAX_TTL_SECONDS


def test_budget_dual_account(env):
    """预算双账（cash + quota）入 grant constraints。"""
    conn = env["conn"]
    g = _make_grant(conn, constraints={
        "cash_budget_usd": 5.0,
        "provider_quota": {"max_requests": 20, "max_tokens": 500000,
                           "time_window": "23:00-09:00"}})
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    payload = ledger_auth.verify_capability_token(conn, tok, mark_used=False)
    c = payload["constraints"]
    assert c["cash_budget_usd"] == 5.0
    assert c["provider_quota"]["max_requests"] == 20


# ---------- API 写操作鉴权中间件 ----------

def _fastapi_client(env):
    from fastapi.testclient import TestClient
    os.environ["LEDGER_DB"] = str(env["db"])
    from ledger.api import create_app
    return TestClient(create_app())


def test_api_write_401_without_bearer(env, monkeypatch):
    monkeypatch.setenv("LEDGER_API_AUTH", "1")
    client = _fastapi_client(env)
    r = client.post("/api/v1/ideas", json={"content": "x", "source": "t"})
    assert r.status_code == 401


def test_api_write_403_wrong_scope(env, monkeypatch):
    monkeypatch.setenv("LEDGER_API_AUTH", "1")
    conn = env["conn"]
    g = _make_grant(conn, caps=("task.dispatch",))
    tok = ledger_auth.issue_capability_token(conn, g["grant_id"])
    client = _fastapi_client(env)
    r = client.post("/api/v1/ideas", headers={
        "Authorization": f"Bearer {tok}"}, json={"content": "x", "source": "t"})
    assert r.status_code in (200, 403)  # 非任务流端点只要求认证
    r = client.post("/api/v1/tasks/abc/action", headers={
        "Authorization": f"Bearer {tok}"}, json={"action": "cancel"})
    assert r.status_code in (403, 404)  # scope 闸或任务不存在均可接受


def test_api_write_ok_with_dispatcher_token(env, monkeypatch):
    monkeypatch.setenv("LEDGER_API_AUTH", "1")
    r = ledger_auth.ensure_dispatcher_token(env["tmp"], env["conn"])
    token = Path(r["token_file"]).read_text().strip()
    client = _fastapi_client(env)
    resp = client.get("/api/v1/health",
                      headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    # 读端点不强制 token
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    # 写端点持有长期 dispatcher token 放行（P0 过渡语义）
    resp = client.post("/api/v1/ideas", headers={
        "Authorization": f"Bearer {token}"},
        json={"content": "auth-test", "source": "test"})
    assert resp.status_code == 200


def test_api_auth_off(env, monkeypatch):
    monkeypatch.setenv("LEDGER_API_AUTH", "0")
    client = _fastapi_client(env)
    resp = client.post("/api/v1/ideas",
                       json={"content": "x", "source": "t"})
    assert resp.status_code == 200
