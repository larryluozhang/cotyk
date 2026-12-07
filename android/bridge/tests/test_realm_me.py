"""ADR-REALM-v1 D3：GET /api/v1/me 能力集真源（Owner 兼容期 / grant 设备 / 后端隔离）。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from bridge import devices, grants
from bridge.grants import GRANTS_FILE
from bridge.main import TOKEN, app

client = TestClient(app, raise_server_exceptions=False)
_AUTH = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}


def _reset():
    if GRANTS_FILE.exists():
        GRANTS_FILE.unlink()
    if devices.DEVICES_FILE.exists():
        devices.DEVICES_FILE.unlink()
    devices._pairings.clear()


def _pair_device(name: str, role: str | None = None) -> dict:
    r = client.post("/api/v1/pairing/start", json={}, headers=_AUTH)
    assert r.status_code == 200
    data = r.json()["data"]
    body = {"pairing_id": data["pairing_id"], "secret": data["secret"],
            "device_name": name, "device_pubkey": "testpubkey-" + name}
    if role:
        body["role"] = role
    r = client.post("/api/v1/pairing/complete", json=body,
                    headers={"Host": "localhost:9199"})
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_me_owner_token_full_caps():
    _reset()
    r = client.get("/api/v1/me", headers=_AUTH)
    assert r.status_code == 200 and r.json()["code"] == 0, r.text
    me = r.json()["data"]
    assert me["role"] == "owner"
    assert "session.create" in me["capabilities"] and "config.write" in me["capabilities"]


def test_me_grant_device_caps_and_backend_isolation():
    _reset()
    _pair_device("phone-owner")  # 首台设备自动成为 Owner
    dev = _pair_device("partner")
    h = {"X-Device-Key": dev["device_token"], "Host": "localhost:9199"}
    grants.add_grant({"member_id": "alice", "device_id": dev["device_id"],
                      "bridge_id": "claude", "role": "operator",
                      "capabilities": ["session.create"]})

    me = client.get("/api/v1/me", headers=h).json()["data"]
    assert me["role"] == "operator"
    assert me["capabilities"] == ["session.create"]
    assert me["backends"] == ["claude"]

    # 同设备在 kimi 后端未授权：role/caps/backends 全空（跨 backend 隔离）
    from bridge import backend as backend_mod
    original = backend_mod.BACKEND
    backend_mod.BACKEND = "kimi"
    try:
        me2 = client.get("/api/v1/me", headers=h).json()["data"]
        assert me2["role"] is None and me2["capabilities"] == [] and me2["backends"] == []
    finally:
        backend_mod.BACKEND = original


def test_me_device_without_grant_falls_back_to_device_role():
    _reset()
    _pair_device("phone-owner")  # 首台设备自动成为 Owner
    dev = _pair_device("plain", role="viewer")
    h = {"X-Device-Key": dev["device_token"], "Host": "localhost:9199"}
    me = client.get("/api/v1/me", headers=h).json()["data"]
    assert me["role"] == "viewer" and me["capabilities"] == []


def test_me_unauthorized():
    _reset()
    r = client.get("/api/v1/me", headers={"Host": "localhost:9199"})
    assert r.status_code == 401
