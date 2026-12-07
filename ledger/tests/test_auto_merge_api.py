"""FIX-AUTOM-1 A：auto_merge 放量 HTTP 端点与双端卡面数据源。"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger
from ledger import auth as ledger_auth
from ledger.auto_merge import ensure_auto_merge_schema


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class AutoMergeApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="automerge-api-test-")
        self.db = Path(self.tmp.name) / "ledger.db"
        ledger = Ledger(self.db)
        ledger_auth.migrate_up(ledger.conn)
        self.old_signing_key = os.environ.get("LEDGER_SIGNING_KEY")
        os.environ["LEDGER_SIGNING_KEY"] = str(Path(self.tmp.name) / "signing.key")
        ledger_auth.ensure_signing_key(Path(self.tmp.name) / "signing.key")
        grant = ledger_auth.create_grant(
            ledger.conn, principal_id="owner:test", principal_type="owner",
            capability=["admin.ops"])
        self.admin_token = ledger_auth.issue_capability_token(
            ledger.conn, grant["grant_id"])
        # ADR-REALM-v1 M5：dispatcher token 不再隐含全权——grant 须显式
        # 携带能力。本套件钉两条线：(a) 无 admin.ops 的凭证 force 403；
        # (b) 持 admin.ops 的 dispatcher 非 force 走业务闸（409）。
        # 故 dispatcher grant 显式带 admin.ops（过 require_caps 闸），
        # force 403 线由 test_force_requires_admin_capability_even_for_dispatcher
        # 用显式无 admin.ops 的 capability token 钉（见该测试）。
        disp_grant = ledger_auth.create_grant(
            ledger.conn, principal_id="dispatcher:test",
            principal_type="dispatcher",
            capability=["admin.ops", "task.dispatch", "task.schedule"],
            token="dtk_test_dispatcher")
        self.dispatcher_token = "dtk_test_dispatcher"
        # 无 admin.ops 的受限凭证（force 403 线专用）
        limited_grant = ledger_auth.create_grant(
            ledger.conn, principal_id="dispatcher:limited",
            principal_type="dispatcher",
            capability=["task.dispatch", "task.schedule"])
        self.limited_token = ledger_auth.issue_capability_token(
            ledger.conn, limited_grant["grant_id"])
        ensure_auto_merge_schema(ledger.conn)
        ledger.close()
        self.old_db = os.environ.get("LEDGER_DB")
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ["LEDGER_API_AUTH"] = "1"
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        for key, previous in (("LEDGER_DB", self.old_db),
                              ("LEDGER_API_AUTH", self.old_auth),
                              ("LEDGER_SIGNING_KEY", self.old_signing_key)):
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
        self.tmp.cleanup()

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _post(self, body, token=None):
        headers = self._auth(token) if token else {}
        return self.client.post("/api/v1/auto-merge/canary", json=body,
                                headers=headers)

    def _insert_shadow(self, count=20):
        conn = sqlite3.connect(self.db)
        for i in range(count):
            conn.execute(
                "INSERT INTO merge_decisions (decision_id, merge_request_id,"
                " task_id, decision, tier, policy_version, head_sha, base_sha,"
                " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"md-api-{i}", f"mr-api-{i}", f"t-api-{i}",
                 "shadow_decision", "low", "g1.5-v1.0", f"h{i}", "b",
                 json.dumps({"would_auto_merge": True}),
                 "2026-01-01T00:00:00+00:00"))
        conn.commit()
        conn.close()

    def _audits(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT action, actor, detail FROM auto_merge_audit")]
        conn.close()
        return rows

    def test_canary_requires_bearer(self):
        response = self._post({"enabled": True, "force": False})
        self.assertEqual(response.status_code, 401)

    def test_gate_rejection_is_409_with_full_status(self):
        response = self._post({"enabled": True, "force": False},
                              self.dispatcher_token)
        self.assertEqual(response.status_code, 409, response.text)
        detail = response.json()["detail"]
        expected = {"shadow_true_count": 0, "shadow_target": 20,
                    "wrong_count": 0, "eligible": False,
                    "canary_enabled": False, "canary_tiers": ["low"]}
        self.assertEqual(detail["shadow_gate_status"], expected)
        for key, value in expected.items():
            self.assertEqual(detail[key], value)
        self.assertFalse(detail["forced"])
        self.assertEqual([r["action"] for r in self._audits()],
                         ["canary_enable_rejected"])

    def test_force_requires_admin_capability_even_for_dispatcher(self):
        # M5：force 需显式 admin.ops——无 admin.ops 的凭证（即使
        # dispatcher 类型）一律 403，不再有过渡旁路。
        response = self._post({"enabled": True, "force": True},
                              self.limited_token)
        self.assertEqual(response.status_code, 403, response.text)
        response = self._post({"enabled": False, "force": True},
                              self.limited_token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self._audits(), [])

    def test_force_records_dedicated_audit_and_forced_response(self):
        response = self._post({"enabled": True, "force": True},
                              self.admin_token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["forced"])
        self.assertTrue(body["enabled"])
        self.assertTrue(body["canary_enabled"])
        self.assertFalse(body["shadow_gate_status"]["eligible"])
        audit = self._audits()
        self.assertEqual([r["action"] for r in audit],
                         ["canary_force_enabled"])
        self.assertEqual(audit[0]["actor"], "owner:test")
        detail = json.loads(audit[0]["detail"])
        self.assertTrue(detail["forced"])
        self.assertFalse(detail["shadow_gate_status"]["eligible"])

    def test_status_returns_complete_gate_and_canary_state(self):
        self._insert_shadow()
        response = self.client.get("/api/v1/auto-merge/status",
                                   headers=self._auth(self.admin_token))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "shadow_true_count": 20, "shadow_target": 20,
            "wrong_count": 0, "eligible": True, "canary_enabled": False,
            "canary_tiers": ["low"]})
        response = self._post({"enabled": True, "force": False},
                              self.dispatcher_token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["forced"])
        self.assertTrue(response.json()["canary_enabled"])
        self.assertEqual(response.json()["canary_tiers"], ["low"])
        self.assertEqual([r["action"] for r in self._audits()],
                         ["canary_enabled"])

    # ---------- STD-CANARY：canary_tiers 走 API 变更 ----------
    def test_canary_tiers_change_via_endpoint_records_audit(self):
        response = self._post({"enabled": True, "force": True,
                               "canary_tiers": "low,standard"},
                              self.admin_token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["canary_tiers"], ["low", "standard"])
        self.assertTrue(body["canary_enabled"])
        audit = self._audits()
        self.assertIn("canary_tiers_changed", [r["action"] for r in audit])
        tiers_audit = next(r for r in audit
                           if r["action"] == "canary_tiers_changed")
        detail = json.loads(tiers_audit["detail"])
        self.assertEqual(detail, {"old": "low", "new": "low,standard"})
        # status 端点同步
        response = self.client.get("/api/v1/auto-merge/status",
                                   headers=self._auth(self.admin_token))
        self.assertEqual(response.json()["canary_tiers"], ["low", "standard"])

    def test_canary_tiers_requires_admin_capability(self):
        # 与 force 同级闸：无 admin.ops 的凭证不放行 tier 变更（M5：
        # dispatcher 过渡旁路退役，显式能力判定）。
        response = self._post({"enabled": False, "force": False,
                               "canary_tiers": "low,standard"},
                              self.limited_token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self._audits(), [])

    def test_canary_tiers_rejected_invalid_value(self):
        response = self._post({"enabled": False, "force": True,
                               "canary_tiers": "low,critical"},
                              self.admin_token)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("永远人工", response.json()["detail"]["message"])
        audit = self._audits()
        self.assertIn("canary_tiers_rejected", [r["action"] for r in audit])
        # 配置未被污染
        response = self.client.get("/api/v1/auto-merge/status",
                                   headers=self._auth(self.admin_token))
        self.assertEqual(response.json()["canary_tiers"], ["low"])


if __name__ == "__main__":
    unittest.main()
