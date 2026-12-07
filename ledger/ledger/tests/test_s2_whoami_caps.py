"""REALM-DISC s2 单测：/whoami 身份自描述 + capability 闸行为。

验收（任务书 s2-1 服务端侧）：
- 无 token → 401（复用 _authenticate）
- dispatcher 过渡凭证 → whoami 回 token_kind=dispatcher、capabilities=[]
  （其权力隐含于 require_caps 对 dispatcher 的放行），admin 端点可达
- capability token（scopes 含 admin.ops）→ whoami 回真实 scopes，
  admin 端点可达
- capability token（scopes 不含 admin.ops）→ whoami 200，admin 端点 403
- realm fence：X-Realm-Id 头不匹配 → 409（router 级依赖，回归确认）

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_s2_whoami_caps.py -q
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:  # pragma: no cover - 环境缺依赖时整文件跳过
    TestClient = None

from ledger import auth, realm  # noqa: E402
from ledger.change_risk import ensure_pipeline_schema  # noqa: E402


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class WhoamiCapsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.token_file = str(Path(self.tmp.name) / "dispatcher.token")
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        auth.migrate_up(conn)
        realm.migrate_up(conn)
        ensure_pipeline_schema(conn)
        token = auth.ensure_dispatcher_token(
            Path(self.tmp.name), conn)["token"]
        # 独立 signing key，避免与全局 data/ 下的真实 key 互相污染
        os.environ["LEDGER_SIGNING_KEY"] = str(Path(self.tmp.name) / "cap.key")
        self.admin_grant = auth.create_grant(
            conn, principal_id="ops:test", principal_type="service",
            capability=["admin.ops"])
        self.viewer_grant = auth.create_grant(
            conn, principal_id="ops:viewer", principal_type="service",
            capability=["task.schedule"])
        disk = sqlite3.connect(self.db)
        conn.backup(disk)
        disk.close()
        conn.close()
        self.token = token
        self.old_env = {}
        for k in ("LEDGER_DB", "LEDGER_API_AUTH", "LEDGER_DATA_DIR",
                  "LEDGER_SIGNING_KEY", "LEDGER_URL"):
            self.old_env[k] = os.environ.get(k)
        os.environ["LEDGER_DB"] = self.db
        os.environ["LEDGER_API_AUTH"] = "1"
        os.environ["LEDGER_DATA_DIR"] = self.tmp.name
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _issue(self, grant_id, **kw):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return auth.issue_capability_token(conn, grant_id, **kw)
        finally:
            conn.close()

    # ---- /whoami ----

    def test_whoami_no_token_401(self):
        r = self.client.get("/api/v1/whoami")
        self.assertEqual(r.status_code, 401, r.text)

    def test_whoami_dispatcher(self):
        r = self.client.get("/api/v1/whoami",
                            headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["token_kind"], "dispatcher")
        self.assertIn("task.dispatch", body["capabilities"])
        self.assertTrue(body["principal_id"])
        self.assertTrue(body["realm_id"])

    def test_whoami_capability_token_scopes(self):
        tok = self._issue(self.admin_grant["grant_id"], ttl_seconds=600)
        r = self.client.get("/api/v1/whoami",
                            headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["token_kind"], "capability")
        self.assertIn("admin.ops", body["capabilities"])
        self.assertEqual(body["principal_id"], "ops:test")

    def test_whoami_capability_token_limited_scopes(self):
        tok = self._issue(self.viewer_grant["grant_id"], ttl_seconds=600)
        r = self.client.get("/api/v1/whoami",
                            headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertNotIn("admin.ops", body["capabilities"])
        self.assertIn("task.schedule", body["capabilities"])

    # ---- capability 闸行为（服务端裁决，管理台显隐的数据基础） ----

    def test_admin_status_dispatcher_reachable(self):
        r = self.client.get("/api/v1/auto-merge/status",
                            headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_admin_status_with_admin_ops_cap(self):
        tok = self._issue(self.admin_grant["grant_id"], ttl_seconds=600)
        r = self.client.get("/api/v1/auto-merge/status",
                            headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_admin_status_without_admin_ops_403(self):
        tok = self._issue(self.viewer_grant["grant_id"], ttl_seconds=600)
        r = self.client.get("/api/v1/auto-merge/status",
                            headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_realm_fence_mismatch_403(self):
        """router 级 realm fence（M5 默认拒绝）：X-Realm-Id 与已验证
        principal 绑定 realm 不符 → 403。"""
        r = self.client.get("/api/v1/whoami",
                            headers={"Authorization": f"Bearer {self.token}",
                                     "X-Realm-Id": "not-this-realm"})
        self.assertEqual(r.status_code, 403, r.text)
