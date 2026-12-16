"""CP-WEB-01 测试：控制面 Web 管理台（静态页 + admin grants 端点）。

- GET /admin 返回 200 且页面含导航区（总览/主机目录/授权管理/验收器/设置）；
- /api/v1/admin/grants：无 token 401（写端点鉴权）；dispatcher token 放行
  （require_caps 闸）；POST 幂等（同 principal+capability 存活 grant 复用）；
  DELETE 吊销幂等。
纯 stdlib unittest，pytest 亦可收集。
"""
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger.core import Ledger

NAV_AREAS = ("总览", "主机目录", "授权管理", "验收器", "模型提供方", "设置")


class CpWebAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-cpweb-test-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = str(self.db)
        # 凭证加密密钥落临时目录，避免 data/cred.key 污染仓库
        self._old_data_dir = os.environ.get("LEDGER_DATA_DIR")
        os.environ["LEDGER_DATA_DIR"] = self.tmp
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
        if self._old_data_dir is None:
            os.environ.pop("LEDGER_DATA_DIR", None)
        else:
            os.environ["LEDGER_DATA_DIR"] = self._old_data_dir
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

    # ---------- 模型提供方（凭证控制面 B 期 · 管理台 UI） ----------

    CRED_VIEW_IDS = ("view-providers", "cred-new", "cred-reload", "cred-list",
                     "cred-form", "cred-form-title", "cred-form-error",
                     "cred-name", "cred-backend", "cred-base-url",
                     "cred-token", "cred-models", "cred-provider-key",
                     "cred-save", "cred-cancel", "cred-grants-card",
                     "cred-grants-list", "cred-grants-count")

    def test_cred_view_elements_present(self):
        html = self.client.get("/admin").text
        self.assertIn('<button data-view="providers" data-cap="admin.ops">',
                      html)
        self.assertIn('<section id="view-providers" class="hidden">', html)
        for elem_id in self.CRED_VIEW_IDS:
            self.assertIn('id="%s"' % elem_id, html)
        # 后端下拉三选一
        for backend in ("kimi", "codex", "claude"):
            self.assertIn('<option value="%s">%s</option>' % (backend, backend),
                          html)
        # token 输入永不回显真值：password 类型 + 留空不改占位符
        token_input = re.search(r"<input id=\"cred-token\"[^>]*>", html).group(0)
        self.assertIn('type="password"', token_input)
        self.assertIn("已配置，留空不改", html)

    def test_cred_view_productization_affordances(self):
        """不懂配置文件的客户可自助配完：刷新入口、授权计数、格式示例。"""
        html = self.client.get("/admin").text
        # 列表刷新按钮（改完配置不必手动刷浏览器）
        self.assertIn('id="cred-reload"', html)
        # 授权面板即时计数（勾一个不用靠 toast 猜有没有生效）
        self.assertIn('id="cred-grants-count"', html)
        # 模型格式示例：kimi 要 kimi-code/k3；codex 可 auto:codex
        self.assertIn("kimi-code/k3", html)
        self.assertIn("auto:codex", html)
        # provider_key 选填提示
        self.assertIn("留空自动生成", html)
        # 模型输入框是 textarea，且必须吃到与 input 同一套深色样式
        self.assertIn('<textarea id="cred-models"', html)
        self.assertRegex(html, r"input,select,textarea\{background:#121417")
        # 授权复选框沿用既有 .host-checks 布局（不裸排 label）
        self.assertIn('class="host-checks"', html)

    def test_cred_view_handles_endpoints(self):
        html = self.client.get("/admin").text
        self.assertIn("/api/v1/admin/llm-credentials", html)
        self.assertIn("/api/v1/admin/bridges-lifecycle", html)
        # 授权键必须取 route（桥拉取按 route 比对授权）；桥清单缓存须有声明
        self.assertIn("let credBridges = [];", html)
        self.assertIn("b.bridge_id || b.route", html)
        for act in ("probe", "grants", "edit", "del"):
            self.assertIn('data-act="%s"' % act, html)

    def test_llm_credentials_api_roundtrip(self):
        secret = "sk-ui-roundtrip-secret-0001"
        created = self.client.post("/api/v1/admin/llm-credentials", json={
            "name": "UI 测试", "backend": "kimi",
            "base_url": "https://api.example.com/v1", "auth_token": secret,
            "models": ["kimi-code/k3"]}, headers=self._auth())
        self.assertEqual(created.status_code, 200, created.text)
        cred_id = created.json()["cred_id"]
        self.assertNotIn(secret, created.text)
        self.assertTrue(created.json()["auth_token_configured"])
        self.assertEqual(created.json()["auth_token_tail"], "0001")

        listed = self.client.get("/api/v1/admin/llm-credentials",
                                 headers=self._auth())
        self.assertEqual(listed.json()["count"], 1)
        self.assertNotIn(secret, listed.text)
        self.assertNotIn("auth_token_enc", listed.text)

        # token 留空 = 不改
        updated = self.client.put("/api/v1/admin/llm-credentials/%s" % cred_id,
                                  json={"name": "改名", "auth_token": ""},
                                  headers=self._auth())
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["name"], "改名")
        self.assertEqual(updated.json()["auth_token_tail"], "0001")

        # 授权即时保存
        granted = self.client.post(
            "/api/v1/admin/llm-credentials/%s/grants" % cred_id,
            json={"bridge_id": "bridge-a", "decision": "allow"},
            headers=self._auth())
        self.assertEqual(granted.status_code, 200, granted.text)
        grants = self.client.get(
            "/api/v1/admin/llm-credentials/%s/grants" % cred_id,
            headers=self._auth()).json()["grants"]
        self.assertEqual([g["bridge_id"] for g in grants if g["decision"] == "allow"],
                         ["bridge-a"])

        # 校验错误原样可展示
        bad = self.client.post("/api/v1/admin/llm-credentials", json={
            "name": "x", "backend": "kimi", "base_url": "not-a-url",
            "auth_token": "12345678", "models": ["a"]}, headers=self._auth())
        self.assertEqual(bad.status_code, 400)
        self.assertIn("http(s)://", bad.json()["detail"])

        # 未认证拒绝
        self.assertEqual(self.client.get("/api/v1/admin/llm-credentials").status_code, 401)


if __name__ == "__main__":
    unittest.main()
