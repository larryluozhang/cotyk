"""E2-REG-DIR：注册表目录访问带 realm 绑定服务凭证 + realm 键归一。

2026-12-15 实证：
- registry GET /api/v1/realms/{realm}/bridges 要求 realm 绑定 service
  credential（ADR-REALM-v1 §7-4 T4）；但 cotyk-registry.service 没有
  EnvironmentFile → 一枚凭证都没配 → 任何调用方 401。
- 账本两处调用（admin_api 主机目录代理 / bridge_admin 上线判定）裸
  urlopen 不带 Authorization → 配了凭证也还是 401。
- 账本 default realm 的 realm_state 是 M0 UVNID UUID，注册表内桥挂在
  字面 "default" → 不归一，接对凭证也只能拿到空目录。
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest

from ledger import auth as ledger_auth
from ledger import registry_directory as regdir


class TestNormalizeRealm:
    def test_default_uuid_maps_to_default(self):
        assert regdir.normalize_realm(ledger_auth.DEFAULT_REALM_ID) == "default"
        assert regdir.normalize_realm("default") == "default"
        assert regdir.normalize_realm("") == "default"

    def test_other_realm_unchanged(self):
        assert regdir.normalize_realm("family") == "family"
        assert regdir.normalize_realm("realm-test-1") == "realm-test-1"


class TestServiceToken:
    def test_prefers_ledger_registry_token_env(self, monkeypatch):
        monkeypatch.setenv("LEDGER_REGISTRY_TOKEN", "ledger-svc-tok")
        monkeypatch.delenv("REGISTRY_REALM_TOKENS", raising=False)
        assert regdir.service_token("default") == "ledger-svc-tok"

    def test_reads_realm_tokens_json_by_realm(self, monkeypatch):
        monkeypatch.delenv("LEDGER_REGISTRY_TOKEN", raising=False)
        monkeypatch.setenv("REGISTRY_REALM_TOKENS", json.dumps({
            "default": "svc-default", "family": "svc-family"}))
        assert regdir.service_token("default") == "svc-default"
        assert regdir.service_token("family") == "svc-family"

    def test_default_alias_accepts_uuid_key(self, monkeypatch):
        monkeypatch.delenv("LEDGER_REGISTRY_TOKEN", raising=False)
        monkeypatch.setenv("REGISTRY_REALM_TOKENS", json.dumps({
            ledger_auth.DEFAULT_REALM_ID: "svc-uuid"}))
        assert regdir.service_token("default") == "svc-uuid"

    def test_missing_token_is_none(self, monkeypatch):
        monkeypatch.delenv("LEDGER_REGISTRY_TOKEN", raising=False)
        monkeypatch.delenv("REGISTRY_REALM_TOKENS", raising=False)
        assert regdir.service_token("default") is None


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestFetchDirectory:
    def test_sends_bearer_and_normalizes_realm(self, monkeypatch):
        monkeypatch.setenv("LEDGER_REGISTRY_TOKEN", "svc-tok")
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["auth"] = req.get_header("Authorization")
            return _Resp(json.dumps(
                {"realm_id": "default", "bridges": [{"bridge_id": "mac:kimi"}]}
            ).encode())

        monkeypatch.setattr(regdir.urllib.request, "urlopen", fake_urlopen)
        data = regdir.fetch_directory(ledger_auth.DEFAULT_REALM_ID,
                                      url="http://reg:9400")
        assert seen["url"] == "http://reg:9400/api/v1/realms/default/bridges"
        assert seen["auth"] == "Bearer svc-tok"
        assert data["bridges"][0]["bridge_id"] == "mac:kimi"

    def test_missing_token_raises_before_request(self, monkeypatch):
        monkeypatch.delenv("LEDGER_REGISTRY_TOKEN", raising=False)
        monkeypatch.delenv("REGISTRY_REALM_TOKENS", raising=False)
        called = []
        monkeypatch.setattr(regdir.urllib.request, "urlopen",
                            lambda *a, **k: called.append(1))
        with pytest.raises(RuntimeError, match="服务凭证未配置"):
            regdir.fetch_directory("default", url="http://reg:9400")
        assert called == [], "缺凭证不得发请求再吃 401"

    def test_fetch_bridges_reads_bridges_key(self, monkeypatch):
        monkeypatch.setenv("LEDGER_REGISTRY_TOKEN", "svc-tok")
        monkeypatch.setattr(
            regdir.urllib.request, "urlopen",
            lambda req, timeout=None: _Resp(json.dumps(
                {"realm_id": "default", "bridges": [{"bridge_id": "a"}]}
            ).encode()))
        assert regdir.fetch_bridges("default", url="http://reg:9400") == [
            {"bridge_id": "a"}]


class TestRegistryBridgesEndpoint:
    def test_admin_proxy_returns_items(self, monkeypatch):
        """管理台主机目录代理：前端读 data.items；旧实现原样返回 bridges 键，
        且裸 urlopen 不带凭证 → 401/空。"""
        import ledger.admin_api as admin_api

        monkeypatch.setattr(admin_api, "_current_realm_id",
                            lambda: ledger_auth.DEFAULT_REALM_ID)
        captured = {}

        def fake_fetch(realm, *, timeout=8.0, url=None):
            captured["realm"] = realm
            return {"realm_id": realm, "bridges": [{"bridge_id": "mac:kimi"}]}

        import ledger.registry_directory as rd
        monkeypatch.setattr(rd, "fetch_directory", fake_fetch)

        data = admin_api.registry_bridges(principal={"principal_id": "owner"})
        assert captured["realm"] == "default"
        assert data["items"] == [{"bridge_id": "mac:kimi"}]
        assert data["bridges"] == [{"bridge_id": "mac:kimi"}]

    def test_online_check_uses_authed_fetch(self, monkeypatch):
        from ledger import bridge_admin as ba
        from ledger import registry_directory as rd

        called = {}

        def fake_fetch(realm, *, timeout=8.0, url=None):
            called["realm"] = realm
            called["url"] = url
            return [{"bridge_id": "mac:new1"}]

        monkeypatch.setattr(rd, "fetch_bridges", fake_fetch)
        assert ba._default_online_check(
            "mac:new1", registry="http://reg:9400", realm="default") is True
        assert called == {"realm": "default", "url": "http://reg:9400"}

        assert ba._default_online_check(
            "mac:other", registry="http://reg:9400", realm="default") is False
