"""CP-WEB-01 测试：控制面 Web 管理台（静态页 + admin grants 端点）。

- GET /admin 返回 200 且页面含导航区（总览/主机目录/授权管理/验收器/设置）；
- /api/v1/admin/grants：无 token 401（写端点鉴权）；dispatcher token 放行
  （require_caps 闸）；POST 幂等（同 principal+capability 存活 grant 复用）；
  DELETE 吊销幂等。
纯 stdlib unittest，pytest 亦可收集。
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger.core import Ledger

NAV_AREAS = ("总览", "主机目录", "授权管理", "验收器", "设置")


class CpWebAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-cpweb-test-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = str(self.db)
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        # 签发长期 dispatcher token（owner 走 P0 过渡凭证）
        result = ledger_auth.ensure_dispatcher_token(Path(self.tmp),
                                                     self.led.conn)
        self.token = result.get("token") or (Path(self.tmp)
                                             / "dispatcher.token"
                                             ).read_text().strip()
        self.grant_id = result["grant_id"]
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self.led.close()
        if self._old_env is None:
            os.environ.pop("LEDGER_DB", None)
        else:
            os.environ["LEDGER_DB"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _auth(self):
        return {"Authorization": "Bearer " + self.token}

    # ---------- 静态页 ----------

    def test_admin_page_200_with_nav(self):
        resp = self.client.get("/admin")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.headers["content-type"])
        for area in NAV_AREAS:
            self.assertIn(area, resp.text)

    def test_admin_static_200(self):
        resp = self.client.get("/admin/index.html")
        self.assertEqual(resp.status_code, 200)

    def test_api_v1_routes_unaffected(self):
        resp = self.client.get("/api/v1/health")
        self.assertEqual(resp.status_code, 200)

    # ---------- overview ----------

    def test_overview_requires_auth(self):
        self.assertEqual(self.client.get("/api/v1/admin/overview").status_code,
                         401)

    def test_overview_with_token(self):
        resp = self.client.get("/api/v1/admin/overview", headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("task_status_counts", data)
        self.assertIn("inbox_counts", data)
        self.assertIn("scheduler_health", data)
        self.assertEqual(data["realm"]["realm_id"], "default")

    # ---------- grants：鉴权 / 幂等 ----------

    def test_grants_endpoints_require_auth(self):
        for method, path in (("GET", "/api/v1/admin/grants"),
                             ("POST", "/api/v1/admin/grants"),
                             ("DELETE", "/api/v1/admin/grants/g-x")):
            resp = getattr(self.client, method.lower())(path)
            self.assertEqual(resp.status_code, 401, f"{method} {path}")

    def test_grant_create_list_idempotent(self):
        body = {"principal_id": "dispatcher:web-test", "principal_type":
                "dispatcher", "capability": ["task.dispatch"]}
        resp = self.client.post("/api/v1/admin/grants", json=body,
                                headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["created"])
        grant_id = data["grant"]["grant_id"]
        # 幂等：同 principal+capability 再次签发返回既有
        resp2 = self.client.post("/api/v1/admin/grants", json=body,
                                 headers=self._auth())
        self.assertEqual(resp2.json()["created"], False)
        self.assertEqual(resp2.json()["grant"]["grant_id"], grant_id)
        # 列表可见，且不泄露 token_hash
        listing = self.client.get("/api/v1/admin/grants",
                                  headers=self._auth()).json()
        ids = [g["grant_id"] for g in listing["items"]]
        self.assertIn(grant_id, ids)
        self.assertTrue(all("token_hash" not in g for g in listing["items"]))

    def test_grant_role_shortcut_and_revoke_idempotent(self):
        body = {"principal_id": "worker:op-1", "principal_type": "worker",
                "role": "operator"}
        resp = self.client.post("/api/v1/admin/grants", json=body,
                                headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        grant = resp.json()["grant"]
        self.assertIn("task.dispatch", grant["capability"])
        # 吊销
        resp = self.client.delete(f"/api/v1/admin/grants/{grant['grant_id']}",
                                  headers=self._auth())
        self.assertEqual(resp.json()["revoked"], True)
        # 幂等：再吊销返回 already_revoked
        resp = self.client.delete(f"/api/v1/admin/grants/{grant['grant_id']}",
                                  headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["already_revoked"], True)
        # 不存在的 grant 404
        resp = self.client.delete("/api/v1/admin/grants/grant-nothing00",
                                  headers=self._auth())
        self.assertEqual(resp.status_code, 404)

    def test_grant_invalid_role_rejected(self):
        resp = self.client.post("/api/v1/admin/grants",
                                json={"principal_id": "x",
                                      "principal_type": "worker",
                                      "role": "superuser"},
                                headers=self._auth())
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
