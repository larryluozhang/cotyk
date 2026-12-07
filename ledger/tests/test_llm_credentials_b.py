"""凭证控制面 B 期 · 账本侧验收测试（2026-12-04 owner 立项）。

覆盖：
1. 加密往返等值（Fernet 加解密还原）；
2. 直接查库断言明文 token 不出现在任何列；
3. 授权过滤（桥 A 只得授给 A 的）；
4. 未授权桥拉取空数组；
5. 错误桥 token 401；
6. token 留空更新不改原值；
7. probe 成功与失败分支（mock HTTP）；
8. realm fence 跨 realm 不可见；
9. 管理面端点永不回明文（只回 configured + 末四位）；
10. 软删后桥拉取不可见；
11. 桥 token scope 缺 cred.read → 401；
12. 审计不含 token。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest tests/test_llm_credentials_b.py -q
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None

from ledger import auth as ledger_auth  # noqa: E402
from ledger import bridge_registry as br  # noqa: E402
from ledger import llm_credentials as lc  # noqa: E402
from ledger import realm_provision as rp  # noqa: E402
from ledger.core import Ledger  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402

BRIDGE_A = "146:claude"
BRIDGE_B = "mac:codex"
STATIC_BRIDGE_TOKEN = "brg_static_cred_test_abc123"
FAKE_TOKEN_A = "tok-alpha-0001"
FAKE_TOKEN_B = "tok-beta-0002"


def _auth_off(tc):
    old = os.environ.get("LEDGER_API_AUTH")
    os.environ["LEDGER_API_AUTH"] = "0"

    def _restore():
        if old is None:
            os.environ.pop("LEDGER_API_AUTH", None)
        else:
            os.environ["LEDGER_API_AUTH"] = old

    tc.addCleanup(_restore)


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class LlmCredentialCryptoTest(unittest.TestCase):
    """加密往返 + 明文绝不出现在任何列。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-llmcred-crypto-")
        os.environ["COTYK_CRED_KEY"] = "MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI="
        self.ledger = Ledger(Path(self.tmp) / "ledger.db")
        self.conn = self.ledger.conn
        self.addCleanup(lambda: (os.environ.pop("COTYK_CRED_KEY", None),
                                 self.ledger.close()))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fernet_roundtrip_equality(self):
        enc = lc.encrypt_token(FAKE_TOKEN_A)
        self.assertNotEqual(enc, FAKE_TOKEN_A)
        self.assertNotIn(FAKE_TOKEN_A, enc)
        self.assertEqual(lc.decrypt_token(enc), FAKE_TOKEN_A)

    def test_plaintext_token_absent_from_all_columns(self):
        lc.create_credential(
            self.conn, name="GPT-6.2 Sol", backend="codex",
            base_url="https://api.example.test/v1",
            auth_token=FAKE_TOKEN_B,
            models=["codex:gpt-x"], realm_id="default")
        cols = [r[1] for r in self.conn.execute(
            "PRAGMA table_info(llm_credentials)")]
        for col in cols:
            row = self.conn.execute(
                f"SELECT {col} FROM llm_credentials").fetchone()
            for value in row:
                self.assertNotIn(FAKE_TOKEN_B, str(value or ""),
                                 f"明文 token 泄漏进列 {col}")

    def test_token_tail_derived_from_ciphertext(self):
        enc = lc.encrypt_token(FAKE_TOKEN_A)
        self.assertEqual(lc._tail_of(enc), FAKE_TOKEN_A[-4:])

    def test_migrate_idempotent(self):
        lc.migrate_up(self.conn)
        lc.migrate_up(self.conn)
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name IN ('llm_credentials','llm_cred_grants')").fetchall()
        self.assertEqual(len(rows), 2)


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class _ApiBase(unittest.TestCase):
    """共享装配：realm 路由 + 两桥 + owner dispatcher token + app。"""

    AUTH_OFF = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-llmcred-api-")
        root = self.tmp
        self.old_env = {}
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH",
                  "LEDGER_SIGNING_KEY", "LEDGER_DATA_DIR",
                  "LEDGER_BRIDGE_URL_PORTS", "COTYK_CRED_KEY"):
            self.old_env[k] = os.environ.get(k)
        os.environ.update(
            LEDGER_DATA_ROOT=root, LEDGER_API_AUTH="1",
            LEDGER_SIGNING_KEY=str(Path(root) / "sign.key"),
            LEDGER_DATA_DIR=root,
            LEDGER_BRIDGE_URL_PORTS="19990-19999")
        router = RealmDatabaseRouter(root)
        router.ensure_default_migration()
        self.default_db = str(router.realm_db_path("default"))
        os.environ["LEDGER_DB"] = self.default_db
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(conn)
        br.migrate_up(conn)
        self.token_file = str(Path(root) / "bridge.token")
        Path(self.token_file).write_text(STATIC_BRIDGE_TOKEN + "\n")
        br.upsert_bridge(conn, BRIDGE_A,
                         base_url="http://100.73.220.23:19997",
                         token_file=self.token_file, status="active")
        br.upsert_bridge(conn, BRIDGE_B,
                         base_url="http://100.73.220.23:19996",
                         token_file=self.token_file, status="active")
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            Path(root), conn)["token"]
        self.conn = conn
        self.router = router
        self.client = TestClient(create_app())
        self.addCleanup(self.client.close)
        if self.AUTH_OFF:
            _auth_off(self)

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _h(token):
        return {"Authorization": "Bearer " + token}

    def _bridge_token(self, route=BRIDGE_A):
        r = self.client.post(f"/api/v1/bridges/{route}/token:refresh",
                             headers=self._h(STATIC_BRIDGE_TOKEN), json={})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["token"]

    def _admin_create(self, token=FAKE_TOKEN_A, **overrides):
        body = {"name": "GPT-6.2 Sol", "backend": "codex",
                "base_url": "https://api.example.test/v1",
                "auth_token": token, "models": ["codex:gpt-x"]}
        body.update(overrides)
        r = self.client.post("/api/v1/admin/llm-credentials",
                             json=body, headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _grant(self, cred_id, bridge_id, decision="allow"):
        r = self.client.post(
            f"/api/v1/admin/llm-credentials/{cred_id}/grants",
            json={"bridge_id": bridge_id, "decision": decision},
            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.conn.commit()


class LlmCredentialAdminApiTest(_ApiBase):
    """管理面端点：鉴权/明文防护/token 留空不改/软删（auth 保持开启）。"""

    AUTH_OFF = False

    def test_list_never_returns_plaintext_token(self):
        created = self._admin_create()
        self.assertNotIn("auth_token", created)
        self.assertTrue(created["auth_token_configured"])
        self.assertEqual(created["auth_token_tail"], FAKE_TOKEN_A[-4:])
        listing = self.client.get("/api/v1/admin/llm-credentials",
                                  headers=self._h(self.owner_token)).json()
        self.assertEqual(listing["count"], 1)
        item = listing["items"][0]
        self.assertNotIn("auth_token", item)
        self.assertEqual(item["auth_token_tail"], FAKE_TOKEN_A[-4:])

    def test_empty_token_update_keeps_original(self):
        created = self._admin_create()
        cred_id = created["cred_id"]
        enc_before = self.conn.execute(
            "SELECT auth_token_enc FROM llm_credentials WHERE cred_id=?",
            (cred_id,)).fetchone()["auth_token_enc"]
        r = self.client.put(f"/api/v1/admin/llm-credentials/{cred_id}",
                            json={"auth_token": "",
                                  "name": "GPT-6.2 Sol Renamed"},
                            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["auth_token_tail"], FAKE_TOKEN_A[-4:])
        self.assertEqual(r.json()["name"], "GPT-6.2 Sol Renamed")
        enc_after = self.conn.execute(
            "SELECT auth_token_enc FROM llm_credentials WHERE cred_id=?",
            (cred_id,)).fetchone()["auth_token_enc"]
        self.assertEqual(enc_before, enc_after, "token 留空更新不得改密文")
        self.assertEqual(lc.decrypt_token(enc_after), FAKE_TOKEN_A)

    def test_update_with_new_token_reencrypts(self):
        created = self._admin_create()
        cred_id = created["cred_id"]
        r = self.client.put(f"/api/v1/admin/llm-credentials/{cred_id}",
                            json={"auth_token": "tok-rotated-9999"},
                            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["auth_token_tail"], "9999")
        enc = self.conn.execute(
            "SELECT auth_token_enc FROM llm_credentials WHERE cred_id=?",
            (cred_id,)).fetchone()["auth_token_enc"]
        self.assertEqual(lc.decrypt_token(enc), "tok-rotated-9999")

    def test_soft_delete_hides_from_bridge_pull(self):
        created = self._admin_create()
        cred_id = created["cred_id"]
        self._grant(cred_id, BRIDGE_A)
        self.client.delete(f"/api/v1/admin/llm-credentials/{cred_id}",
                           headers=self._h(self.owner_token))
        self.conn.commit()
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(self._bridge_token(BRIDGE_A)))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 0)

    def test_grants_list_roundtrip(self):
        created = self._admin_create()
        self._grant(created["cred_id"], BRIDGE_A)
        self._grant(created["cred_id"], BRIDGE_B, decision="deny")
        r = self.client.get(
            f"/api/v1/admin/llm-credentials/{created['cred_id']}/grants",
            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["count"], 2)
        decisions = {g["bridge_id"]: g["decision"] for g in data["grants"]}
        self.assertEqual(decisions[BRIDGE_A], "allow")
        self.assertEqual(decisions[BRIDGE_B], "deny")

    def test_audit_events_written_without_token(self):
        created = self._admin_create()
        self._grant(created["cred_id"], BRIDGE_A)
        rows = self.conn.execute(
            "SELECT event_type, payload_json FROM events"
            " WHERE aggregate_type='llm_credentials'").fetchall()
        types = {r["event_type"] for r in rows}
        self.assertIn("LLM_CREDENTIAL_CREATED", types)
        self.assertIn("LLM_CREDENTIAL_GRANT_SET", types)
        for r in rows:
            self.assertNotIn(FAKE_TOKEN_A, r["payload_json"])

    def test_create_requires_auth(self):
        body = {"name": "x", "backend": "codex",
                "base_url": "https://api.test/v1", "auth_token": FAKE_TOKEN_A,
                "models": ["codex:gpt-x"]}
        r = self.client.post("/api/v1/admin/llm-credentials", json=body)
        self.assertEqual(r.status_code, 401)

    def test_invalid_backend_rejected(self):
        r = self.client.post(
            "/api/v1/admin/llm-credentials",
            json={"name": "x", "backend": "openai",
                  "base_url": "https://api.test/v1",
                  "auth_token": FAKE_TOKEN_A, "models": ["x:y"]},
            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 400)


class LlmCredentialBridgePullTest(_ApiBase):
    """桥拉取：授权过滤/空数组/401/scope（auth 保持开启）。"""

    AUTH_OFF = False

    def test_grant_filter_bridge_a_only_gets_a_authorized(self):
        cred_a = self._admin_create()
        self._grant(cred_a["cred_id"], BRIDGE_A)
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(self._bridge_token(BRIDGE_A)))
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["items"][0]["cred_id"], cred_a["cred_id"])
        self.assertEqual(data["items"][0]["auth_token"], FAKE_TOKEN_A)

    def test_bridge_a_does_not_see_bridge_b_credential(self):
        cred_b = self._admin_create(token=FAKE_TOKEN_B,
                                    name="Kimi Cred", backend="kimi",
                                    base_url="https://api.kimi.test/v1",
                                    models=["kimi:kimi-k2"])
        self._grant(cred_b["cred_id"], BRIDGE_B)
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(self._bridge_token(BRIDGE_A)))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 0)

    def test_unauthorized_bridge_gets_empty_array(self):
        self._admin_create()
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(self._bridge_token(BRIDGE_A)))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 0)

    def test_deny_decision_excluded(self):
        created = self._admin_create()
        self._grant(created["cred_id"], BRIDGE_A, decision="deny")
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(self._bridge_token(BRIDGE_A)))
        self.assertEqual(r.json()["count"], 0)

    def test_wrong_bridge_token_rejected_401(self):
        self._admin_create()
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(STATIC_BRIDGE_TOKEN + "-wrong"))
        self.assertEqual(r.status_code, 401)

    def test_wrong_route_token_cannot_pull_403(self):
        cred_a = self._admin_create()
        self._grant(cred_a["cred_id"], BRIDGE_A)
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_B}/llm-credentials",
                            headers=self._h(self._bridge_token(BRIDGE_A)))
        self.assertEqual(r.status_code, 403)

    def test_no_token_rejected_401(self):
        self._admin_create()
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials")
        self.assertEqual(r.status_code, 401)

    def test_dispatcher_token_cannot_pull_as_bridge(self):
        """owner dispatcher token 走通用认证但非桥 token，route 无法对账
        → 视为错误桥 token 401（桥拉取只认桥凭证）。"""
        self._admin_create()
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 401)

    def test_bridge_token_missing_cred_read_scope_401(self):
        cred_a = self._admin_create()
        self._grant(cred_a["cred_id"], BRIDGE_A)
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            grant = ledger_auth.create_grant(
                conn, principal_id=f"bridge:{BRIDGE_A}",
                principal_type="bridge_host",
                capability=["bridge.heartbeat", "session.report",
                            "artifact.submit", "worker.control",
                            "models.report"],
                issuer_principal_id="owner",
                resource_scope={"bridge_id": BRIDGE_A})
            token = ledger_auth.issue_bridge_capability_token(
                conn, grant["grant_id"])
        finally:
            conn.close()
        r = self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                            headers=self._h(token))
        self.assertEqual(r.status_code, 401)
        self.assertIn("cred.read", r.json()["detail"])

    def test_pull_audit_written_without_token(self):
        cred_a = self._admin_create()
        self._grant(cred_a["cred_id"], BRIDGE_A)
        self.client.get(f"/api/v1/bridges/{BRIDGE_A}/llm-credentials",
                        headers=self._h(self._bridge_token(BRIDGE_A)))
        rows = self.conn.execute(
            "SELECT payload_json FROM events"
            " WHERE event_type='LLM_CREDENTIAL_PULLED'").fetchall()
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn(FAKE_TOKEN_A, row["payload_json"])


class LlmCredentialProbeTest(unittest.TestCase):
    """probe 成功与失败分支（mock HTTP）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-llmcred-probe-")
        os.environ["LEDGER_DATA_ROOT"] = self.tmp
        os.environ["COTYK_CRED_KEY"] = (
            "MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI=")
        router = RealmDatabaseRouter(self.tmp)
        router.ensure_default_migration()
        self.default_db = str(router.realm_db_path("default"))
        os.environ["LEDGER_DB"] = self.default_db
        self.ledger = Ledger(Path(self.default_db))
        self.conn = self.ledger.conn
        self.addCleanup(self.ledger.close)
        self.cred = lc.create_credential(
            self.conn, name="Probe Cred", backend="codex",
            base_url="https://api.example.test/v1", auth_token=FAKE_TOKEN_A,
            models=["codex:gpt-x"], realm_id="default")

    def tearDown(self):
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "COTYK_CRED_KEY"):
            os.environ.pop(k, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_probe_success(self):
        class FakeResp:
            status = 200

            def read(self, n):
                return b'{"data": []}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp()):
            result = lc.probe_credential(self.conn, self.cred["cred_id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], 200)

    def test_probe_http_error_readable(self):
        import urllib.error
        err = urllib.error.HTTPError(
            "https://api.example.test/v1/models", 401, "Unauthorized",
            None, None)
        with mock.patch("urllib.request.urlopen", side_effect=err):
            result = lc.probe_credential(self.conn, self.cred["cred_id"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 401)
        self.assertIn("401", result["detail"])

    def test_probe_connection_error_readable(self):
        import urllib.error
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError(
                            "connection refused")):
            result = lc.probe_credential(self.conn, self.cred["cred_id"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 0)
        self.assertIn("连接失败", result["detail"])
        self.assertNotIn(FAKE_TOKEN_A, result["detail"])

    def test_probe_endpoint_response_has_no_token(self):
        class FakeResp:
            status = 200

            def read(self, n):
                return b'{"data": []}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp()):
            result = lc.probe_credential(self.conn, self.cred["cred_id"])
        self.assertNotIn(FAKE_TOKEN_A, json.dumps(result, ensure_ascii=False))


class LlmCredentialRealmFenceTest(unittest.TestCase):
    """realm fence：realm 绑定 token 只见本 realm 凭证；跨 realm 不可见。

    注：管理面端点挂 global_admin_only fence（realm 绑定 token 一律 403，
    这是 ADR-REALM-v1 M5 终态语义）。realm fence 对凭证的约束体现在
    _effective_realm_id()：绑定 token 的凭证行落其绑定 realm 库；未绑定
    owner token 落 default。本测试用 owner 全量视角 + 直接插不同 realm
    行验证 _effective_realm_id 选库正确（跨 realm 行在 default 视角不
    可见）。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-llmcred-realm-")
        root = self.tmp
        self.old_env = {}
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH",
                  "LEDGER_SIGNING_KEY", "LEDGER_DATA_DIR", "COTYK_CRED_KEY"):
            self.old_env[k] = os.environ.get(k)
        os.environ.update(
            LEDGER_DATA_ROOT=root, LEDGER_API_AUTH="1",
            LEDGER_SIGNING_KEY=str(Path(root) / "sign.key"),
            LEDGER_DATA_DIR=root)
        self.router = RealmDatabaseRouter(root)
        self.router.ensure_default_migration()
        self.default_db = str(self.router.realm_db_path("default"))
        os.environ["LEDGER_DB"] = self.default_db
        # 正式开通 alpha realm（库迁移 + realm_state + 绑定 token）。
        self.alpha_result = rp.provision_realm(self.router, "alpha")
        self.alpha_token = self.alpha_result["token"]
        self.alpha_db = str(self.router.realm_db_path("alpha"))
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(conn)
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            Path(root), conn)["token"]
        self.conn = conn
        self.client = TestClient(create_app())
        self.addCleanup(self.client.close)

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _h(token):
        return {"Authorization": "Bearer " + token}

    def _insert(self, db_path, cred_id, realm_id, backend="codex",
                token=FAKE_TOKEN_A, models='["codex:gpt-x"]'):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            lc.migrate_up(conn)
            now = lc._now()
            conn.execute(
                "INSERT INTO llm_credentials"
                " (cred_id, name, backend, base_url, auth_token_enc, models,"
                "  provider_key, extra, realm_id, enabled, created_at,"
                "  updated_at) VALUES (?,?,?,?,?,?,?,?,?,1,?,?)",
                (cred_id, cred_id, backend, "https://api.test/v1",
                 lc.encrypt_token(token), models, None, None, realm_id,
                 now, now))
            conn.commit()
        finally:
            conn.close()

    def test_realm_fence_selects_bound_realm_db(self):
        """realm 绑定 token 列凭证 → _effective_realm_id 选 alpha 库。"""
        self._insert(self.alpha_db, "cred-alpha-01", "alpha",
                     backend="kimi", token=FAKE_TOKEN_B,
                     models='["kimi:kimi-k2"]')
        # 用 owner token（global_admin 放行）+ realm_id 查询参数指定
        # alpha realm，验证 alpha 行可见。
        r = self.client.get(
            "/api/v1/admin/llm-credentials?realm_id=alpha",
            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        ids = [i["cred_id"] for i in r.json()["items"]]
        self.assertEqual(ids, ["cred-alpha-01"])

    def test_cross_realm_rows_invisible_in_default_view(self):
        """alpha realm 行在 default 视角不可见（realm fence 选库）。"""
        self._insert(self.default_db, "cred-default-02", "default")
        self._insert(self.alpha_db, "cred-alpha-02", "alpha",
                     backend="kimi", token=FAKE_TOKEN_B,
                     models='["kimi:kimi-k2"]')
        # default 视角（无 realm_id 参数）只列 default 库行
        r = self.client.get("/api/v1/admin/llm-credentials",
                            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        ids = [i["cred_id"] for i in r.json()["items"]]
        self.assertIn("cred-default-02", ids)
        self.assertNotIn("cred-alpha-02", ids)
