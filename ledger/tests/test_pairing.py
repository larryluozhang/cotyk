"""ADR-DEVICE-ENROLLMENT-001 统一设备入网协议测试。

全生命周期：生成 → 兑换 → manifest → 过期 410 → 复用 409 →
跨 realm 隔离 → 审计事件 → 撤销；manifest 字段完整性。

运行：python3 tests/test_pairing.py  （或 pytest tests/test_pairing.py）
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger import pairing
from ledger.core import Ledger


class PairingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-pairing-test-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = {k: os.environ.get(k)
                         for k in ("LEDGER_DB", "LEDGER_API_AUTH",
                                   "LEDGER_DATA_ROOT")}
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ["LEDGER_API_AUTH"] = "0"   # 测试免 token（admin 路径）
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        pairing.migrate_up(self.led.conn)
        # 模拟 default realm 已做 M0 身份迁移（realm_state 真源为 UUID）
        self.realm_truth = self.led.conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()["realm_id"]

    def tearDown(self):
        self.led.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 生成 ----------

    def test_create_returns_code_qr_deeplink(self):
        r = pairing.create_session(
            self.led.conn, realm_id="family", target_role="client",
            visible_hosts=["mac:claude"], created_by="owner")
        self.assertTrue(r["pairing_code"].startswith("COTYK-PAIR-"))
        self.assertTrue(r["deep_link"].startswith("cotyk://pair?code="))
        qr = json.loads(r["qr_payload"])
        self.assertEqual(qr["v"], 1)
        self.assertEqual(qr["type"], "cotyk_pair")
        self.assertEqual(qr["pairing"]["code"], r["pairing_code"])
        self.assertEqual(qr["pairing"]["target_role"], "client")
        # 二维码绝不含长期 token
        self.assertNotIn("token", json.dumps(qr).lower())
        self.assertNotIn("dvc_", r["qr_payload"])

    def test_code_hashed_at_rest(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        row = self.led.conn.execute(
            "SELECT code_hash FROM pairing_sessions WHERE session_id=?",
            (r["session_id"],)).fetchone()
        expect = "sha256:" + hashlib.sha256(
            r["pairing_code"].encode()).hexdigest()
        self.assertEqual(row["code_hash"], expect)
        self.assertNotIn(r["pairing_code"], row["code_hash"])

    def test_ttl_clamped(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client", ttl_seconds=99999)
        self.assertLessEqual(r["ttl_seconds"], pairing.MAX_TTL_SECONDS)

    def test_bad_role_rejected(self):
        with self.assertRaises(pairing.PairingError):
            pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="root")

    # ---------- 兑换 ----------

    def test_redeem_issues_credential_once(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        out = pairing.redeem(self.led.conn, r["pairing_code"])
        self.assertTrue(out["ok"])
        self.assertTrue(out["device_token"].startswith("dvc_"))
        self.assertEqual(out["realm_id"], "family")
        self.assertEqual(out["target_role"], "client")
        self.assertTrue(out["grant_id"])
        # grant 落库：realm 戳 = auth.DEFAULT_REALM_ID（verify 期望真源）
        g = self.led.conn.execute(
            "SELECT realm_id, resource_scope_json FROM capability_grants"
            " WHERE grant_id=?",
            (out["grant_id"],)).fetchone()
        self.assertEqual(g["realm_id"], ledger_auth.DEFAULT_REALM_ID)

    def test_redeem_reuse_rejected_409(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        pairing.redeem(self.led.conn, r["pairing_code"])
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.redeem(self.led.conn, r["pairing_code"])
        self.assertEqual(cm.exception.code, 409)

    def test_redeem_expired_410(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client", ttl_seconds=30)
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.led.conn.execute(
            "UPDATE pairing_sessions SET expires_at=? WHERE session_id=?",
            (past, r["session_id"]))
        self.led.conn.commit()
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.redeem(self.led.conn, r["pairing_code"])
        self.assertEqual(cm.exception.code, 410)

    def test_redeem_unknown_404(self):
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.redeem(self.led.conn, "COTYK-PAIR-XXXX-XXXX")
        self.assertEqual(cm.exception.code, 404)

    def test_redeem_revoked_409(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        pairing.revoke(self.led.conn, r["session_id"])
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.redeem(self.led.conn, r["pairing_code"])
        self.assertEqual(cm.exception.code, 409)

    def test_bridge_redeem_returns_registration(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="bridge")
        out = pairing.redeem(self.led.conn, r["pairing_code"])
        self.assertEqual(out["target_role"], "bridge")
        self.assertIn("bridge_registration", out)
        self.assertEqual(out["bridge_registration"]["realm_id"], "family")

    # ---------- manifest ----------

    def test_manifest_fields_complete(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client",
                                   visible_hosts=["mac:claude"])
        out = pairing.redeem(self.led.conn, r["pairing_code"])
        m = pairing.manifest(self.led.conn, r["pairing_code"],
                             device_token=out["device_token"])
        for field in ("server_version", "min_client_version", "realm_id",
                      "realm_display", "visible_hosts", "features"):
            self.assertIn(field, m)
        self.assertEqual(m["realm_id"], "family")
        self.assertEqual(m["target_role"], "client")
        self.assertIn("pairing", m["features"])

    def test_manifest_requires_device_token(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        pairing.redeem(self.led.conn, r["pairing_code"])
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.manifest(self.led.conn, r["pairing_code"],
                             device_token=None)
        self.assertEqual(cm.exception.code, 401)
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.manifest(self.led.conn, r["pairing_code"],
                             device_token="dvc_wrong")
        self.assertEqual(cm.exception.code, 401)

    def test_manifest_before_redeem_409(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        with self.assertRaises(pairing.PairingError) as cm:
            pairing.manifest(self.led.conn, r["pairing_code"],
                             device_token="x")
        self.assertEqual(cm.exception.code, 409)

    # ---------- 跨 realm 隔离 ----------

    def test_cross_realm_isolation(self):
        ra = pairing.create_session(self.led.conn, realm_id="family",
                                    target_role="client")
        rb = pairing.create_session(self.led.conn, realm_id="work",
                                    target_role="client")
        out_a = pairing.redeem(self.led.conn, ra["pairing_code"])
        out_b = pairing.redeem(self.led.conn, rb["pairing_code"])
        self.assertEqual(out_a["realm_id"], "family")
        self.assertEqual(out_b["realm_id"], "work")
        # realm 由生成时预绑（pairing_sessions.realm_id），manifest 不可改；
        # 设备凭证 realm 戳 = DEFAULT_REALM_ID
        ga = self.led.conn.execute(
            "SELECT realm_id FROM capability_grants WHERE grant_id=?",
            (out_a["grant_id"],)).fetchone()
        self.assertEqual(ga["realm_id"], ledger_auth.DEFAULT_REALM_ID)
        ma = pairing.manifest(self.led.conn, ra["pairing_code"],
                              device_token=out_a["device_token"])
        self.assertEqual(ma["realm_id"], "family")

    # ---------- 审计 ----------

    def test_audit_events_written(self):
        from ledger.pairing_api import _audit
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client", created_by="owner")
        _audit(self.led.conn, event_type="pairing.session_created",
               session_id=r["session_id"], actor="owner",
               payload={"realm_id": "family", "target_role": "client"})
        row = self.led.conn.execute(
            "SELECT * FROM events WHERE aggregate_type='pairing'"
            " AND aggregate_id=?", (r["session_id"],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["event_type"], "pairing.session_created")
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["realm_id"], "family")

    # ---------- 清理 / 列表 ----------

    def test_cleanup_expired(self):
        r = pairing.create_session(self.led.conn, realm_id="family",
                                   target_role="client")
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.led.conn.execute(
            "UPDATE pairing_sessions SET expires_at=? WHERE session_id=?",
            (past, r["session_id"]))
        self.led.conn.commit()
        n = pairing.cleanup_expired(self.led.conn)
        self.assertEqual(n, 1)
        self.assertEqual(pairing.list_sessions(self.led.conn), [])

    def test_list_hides_code_and_token(self):
        pairing.create_session(self.led.conn, realm_id="family",
                               target_role="client")
        items = pairing.list_sessions(self.led.conn)
        self.assertEqual(len(items), 1)
        blob = json.dumps(items[0])
        self.assertNotIn("COTYK-PAIR", blob)
        self.assertNotIn("code_hash", blob)


class PairingApiTest(unittest.TestCase):
    """HTTP 端到端（TestClient）：验收标准全路径。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-pairing-api-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = {k: os.environ.get(k)
                         for k in ("LEDGER_DB", "LEDGER_API_AUTH")}
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ["LEDGER_API_AUTH"] = "0"
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self.led.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_request_base_rejects_loopback(self):
        """_request_base 拒绝 loopback Host（2026-12-06 mi-9 配对实证）：
        客户端经本地转发/隧道连入时 Host=127.0.0.1/localhost，派生给客户端
        会让 bridge-proxy 打向客户端本机即死——必须回落（返回 "" 走 env）。"""
        from ledger.pairing_api import _request_base

        class _Url:
            scheme = "http"

        class _Req:
            def __init__(self, host):
                self.url = _Url()
                self.headers = {"host": host} if host else {}

        # loopback 一律拒绝 → ""（回落 LEDGER_PUBLIC_URL）
        for h in ("127.0.0.1:9300", "127.0.0.1", "localhost:9300",
                  "localhost", "::1:9300", "0.0.0.0:9300"):
            self.assertEqual(_request_base(_Req(h)), "", f"loopback {h} 应拒绝")
        # 正常 Host 按 Host 派生
        self.assertEqual(_request_base(_Req("100.111.255.71:9300")),
                         "http://100.111.255.71:9300")
        self.assertEqual(_request_base(_Req("192.168.2.146:9300")),
                         "http://192.168.2.146:9300")
        # 无 Host → ""
        self.assertEqual(_request_base(_Req("")), "")
        self.assertEqual(_request_base(None), "")

    def test_full_lifecycle_over_http(self):
        # 1. 管理台生成 family realm 的 client 码
        r = self.client.post("/api/v1/pairing/sessions", json={
            "realm_id": "family", "target_role": "client",
            "visible_hosts": ["mac:claude"], "ttl_seconds": 300})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        code = data["pairing_code"]
        self.assertTrue(code.startswith("COTYK-PAIR-"))
        self.assertTrue(data["deep_link"].startswith("cotyk://pair?code="))
        self.assertIn("expires_at", data)

        # 2. curl 兑换得凭证
        r = self.client.post("/api/v1/pairing/redeem",
                             json={"pairing_code": code})
        self.assertEqual(r.status_code, 200, r.text)
        redeemed = r.json()
        device_token = redeemed["device_token"]
        self.assertTrue(device_token.startswith("dvc_"))
        self.assertEqual(redeemed["realm_id"], "family")

        # 3. manifest 返回 family realm 信息（凭设备凭证）
        r = self.client.get(
            f"/api/v1/pairing/manifest?code={code}",
            headers={"Authorization": "Bearer " + device_token})
        self.assertEqual(r.status_code, 200, r.text)
        m = r.json()
        self.assertEqual(m["realm_id"], "family")
        for field in ("server_version", "min_client_version",
                      "realm_display", "visible_hosts", "features"):
            self.assertIn(field, m)

        # 4. 复用 409
        r = self.client.post("/api/v1/pairing/redeem",
                             json={"pairing_code": code})
        self.assertEqual(r.status_code, 409, r.text)

    def test_expired_code_410_over_http(self):
        r = self.client.post("/api/v1/pairing/sessions", json={
            "realm_id": "family", "target_role": "client",
            "ttl_seconds": 30})
        code = r.json()["pairing_code"]
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.led.conn.execute(
            "UPDATE pairing_sessions SET expires_at=?", (past,))
        self.led.conn.commit()
        r = self.client.post("/api/v1/pairing/redeem",
                             json={"pairing_code": code})
        self.assertEqual(r.status_code, 410, r.text)

    def test_available_hosts_lists_runner_routes(self):
        token_file = Path(self.tmp) / "bridge.token"
        token_file.write_text("fake-bridge-token\n")
        runner = Path(self.tmp) / "runner.json"
        runner.write_text(json.dumps({"bridges": {
            "mac": {"base": "http://mac.invalid:9100",
                    "token_file": str(token_file)},
            "146:kimi": {"base": "http://146.invalid:9200",
                         "token_file": str(token_file)},
        }}))
        old_cfg = os.environ.get("LEDGER_RUNNER_CONFIG")
        os.environ["LEDGER_RUNNER_CONFIG"] = str(runner)
        try:
            r = self.client.get("/api/v1/pairing/available-hosts")
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            routes = {h["route"] for h in data["items"]}
            self.assertEqual(routes, {"mac:claude", "146:kimi"})
            by_route = {h["route"]: h for h in data["items"]}
            self.assertEqual(by_route["mac:claude"]["backend"], "claude")
            self.assertEqual(by_route["146:kimi"]["name"],
                             "http://146.invalid:9200")
            self.assertNotIn("token", r.text)
        finally:
            if old_cfg is None:
                os.environ.pop("LEDGER_RUNNER_CONFIG", None)
            else:
                os.environ["LEDGER_RUNNER_CONFIG"] = old_cfg

    def test_available_hosts_config_missing_503(self):
        old_cfg = os.environ.get("LEDGER_RUNNER_CONFIG")
        os.environ["LEDGER_RUNNER_CONFIG"] = str(Path(self.tmp)
                                                 / "no-such-runner.json")
        try:
            r = self.client.get("/api/v1/pairing/available-hosts")
            self.assertEqual(r.status_code, 503, r.text)
        finally:
            if old_cfg is None:
                os.environ.pop("LEDGER_RUNNER_CONFIG", None)
            else:
                os.environ["LEDGER_RUNNER_CONFIG"] = old_cfg

    def test_manifest_without_token_401(self):
        r = self.client.post("/api/v1/pairing/sessions", json={
            "realm_id": "family", "target_role": "client"})
        code = r.json()["pairing_code"]
        self.client.post("/api/v1/pairing/redeem",
                         json={"pairing_code": code})
        r = self.client.get(f"/api/v1/pairing/manifest?code={code}")
        self.assertEqual(r.status_code, 401, r.text)


class PairingDelegateTest(unittest.TestCase):
    """已入网 client 凭证代发（任务点 3）：只能发自己 realm 的 client 码。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-pairing-delegate-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = {k: os.environ.get(k)
                         for k in ("LEDGER_DB", "LEDGER_API_AUTH")}
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ["LEDGER_API_AUTH"] = "1"   # 开鉴权，验证代发 scope
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        self.realm_truth = self.led.conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()["realm_id"]
        # 管理 token（admin.ops 路径）+ 已入网 client 设备凭证
        self.admin_token = "dtk_admin_test"
        ledger_auth.create_grant(
            self.led.conn, principal_id="dispatcher:app-main",
            principal_type="dispatcher",
            capability=["admin.ops", "task.dispatch"], token=self.admin_token)
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self.led.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _admin(self):
        return {"Authorization": "Bearer " + self.admin_token}

    def _enrolled_client_token(self, realm_id: str) -> str:
        """走完整配对流程拿一个 client 设备凭证。"""
        r = self.client.post("/api/v1/pairing/sessions",
                             json={"realm_id": realm_id,
                                   "target_role": "client"},
                             headers=self._admin())
        code = r.json()["pairing_code"]
        r = self.client.post("/api/v1/pairing/redeem",
                             json={"pairing_code": code})
        return r.json()["device_token"]

    def test_enrolled_client_can_delegate_client_code(self):
        # 设备凭证 realm = DEFAULT_REALM_ID；代发到自己 realm 的 client 码
        dev_tok = self._enrolled_client_token("family")
        # 躺沙发发码：client 凭证代发自己 realm 的 client 码
        r = self.client.post("/api/v1/pairing/sessions",
                             json={"realm_id": ledger_auth.DEFAULT_REALM_ID,
                                   "target_role": "client"},
                             headers={"Authorization": "Bearer " + dev_tok})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["pairing_code"].startswith("COTYK-PAIR-"))

    def test_enrolled_client_cannot_delegate_bridge_code(self):
        dev_tok = self._enrolled_client_token("family")
        r = self.client.post("/api/v1/pairing/sessions",
                             json={"realm_id": ledger_auth.DEFAULT_REALM_ID,
                                   "target_role": "bridge"},
                             headers={"Authorization": "Bearer " + dev_tok})
        self.assertEqual(r.status_code, 403, r.text)

    def test_enrolled_client_cannot_delegate_cross_realm(self):
        dev_tok = self._enrolled_client_token("family")
        r = self.client.post("/api/v1/pairing/sessions",
                             json={"realm_id": "work",
                                   "target_role": "client"},
                             headers={"Authorization": "Bearer " + dev_tok})
        self.assertEqual(r.status_code, 403, r.text)

    def test_no_token_cannot_create(self):
        r = self.client.post("/api/v1/pairing/sessions",
                             json={"realm_id": "family",
                                   "target_role": "client"})
        self.assertEqual(r.status_code, 401, r.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
