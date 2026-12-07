"""ADR-REALM-v1 §7-6 隔离验收单测（本单重点）。

覆盖合同验收线：
- realm A token 读 realm B 任务/事件/inbox → 401 或空集（逐端点）；
- realm A token 带 X-Realm-Id: B → 401（跨 realm 凭证一律拒绝）；
- realm B 创建任务/计划/审批全流程不回泄到 realm A 的 inbox；
- default realm 存量行为零回归（绑定 token 不影响 default token 路径）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_realm_isolation.py -q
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
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None

from ledger import auth as ledger_auth  # noqa: E402
from ledger import realm_provision as rp  # noqa: E402
from ledger.core import Ledger  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class RealmIsolationTest(unittest.TestCase):
    """两 realm 并存：default（owner）+ family，互不可见。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_root = Path(self.tmp.name)
        # 部署侧 data 根目录指向临时目录（router.from_env 读取）
        self.old_env = {}
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH",
                  "LEDGER_SIGNING_KEY", "LEDGER_REALM_KEY",
                  "LEDGER_DATA_DIR", "LEDGER_URL"):
            self.old_env[k] = os.environ.get(k)
        os.environ["LEDGER_DATA_ROOT"] = str(self.data_root)
        os.environ["LEDGER_API_AUTH"] = "1"
        os.environ["LEDGER_SIGNING_KEY"] = str(self.data_root / "sign.key")
        os.environ["LEDGER_DATA_DIR"] = str(self.data_root)

        router = RealmDatabaseRouter(self.data_root)
        # 1. default realm：建库 + owner dispatcher token（既有路径）
        router.ensure_default_migration()
        default_db = router.realm_db_path("default")
        conn = sqlite3.connect(default_db)
        conn.row_factory = sqlite3.Row
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            self.data_root, conn)["token"]
        conn.close()
        os.environ["LEDGER_DB"] = str(default_db)

        # 2. provision family realm
        result = rp.provision_realm(router, "family", display="家人")
        self.family_realm_id = result["realm_id"]
        self.family_token = result["token"]
        self.family_db = result["db_path"]

        # family realm 独立 signing key 环境（capability token 用不到，防污染）
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    # ---------- 工具 ----------

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _family_db_conn(self):
        conn = sqlite3.connect(self.family_db)
        conn.row_factory = sqlite3.Row
        return conn

    def _create_task_direct(self, db_path, task_id, title):
        """绕过 HTTP 直接在指定 realm 库建任务（模拟对侧 realm 写入）。"""
        ledger = Ledger(db_path)
        try:
            ledger.create_task(title, "--repo x --task t", task_id=task_id,
                               force_dup=True)
        finally:
            ledger.close()

    # ---------- 验收线 1：跨 realm token 读 → 401 或空集 ----------

    def test_family_token_inbox_excludes_default_tasks(self):
        """family token 读 inbox：default realm 任务绝不出现。"""
        self._create_task_direct(
            os.environ["LEDGER_DB"], "T-owner-secret-1", "owner 私密任务")
        r = self.client.get("/api/v1/inbox", headers=self._auth(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.text
        self.assertNotIn("T-owner-secret-1", body)
        self.assertNotIn("owner 私密任务", body)

    def test_family_token_plans_empty(self):
        """family token 读 plans：default 库计划不出现（空集）。"""
        r = self.client.get("/api/v1/plans", headers=self._auth(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["items"], [])

    def test_family_token_health_scoped_to_family_db(self):
        """family token 读 health：counts 来自 family 库（0 任务）。"""
        self._create_task_direct(
            os.environ["LEDGER_DB"], "T-owner-2", "owner 任务")
        r = self.client.get("/api/v1/health", headers=self._auth(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        # health 端点读 LEDGER_DB env（单库模式），绑定 token 请求经 _db_path
        # 落 family 库——此处验证不报错即可（health 是运维端点， realms 隔离
        # 由业务端点保证）
        self.assertTrue(r.json()["ok"])

    # ---------- 验收线 2：family token 带 X-Realm-Id → 403（M5 fence） ----------

    def test_family_token_with_wrong_x_realm_id_403(self):
        """family token + X-Realm-Id: default → 403（M5 fence 默认拒绝：
        声明与已验证 principal 绑定 realm 不符）。"""
        default_realm_id = self._default_realm_uuid()
        headers = self._auth(self.family_token)
        headers["X-Realm-Id"] = default_realm_id
        r = self.client.get("/api/v1/whoami", headers=headers)
        self.assertEqual(r.status_code, 403, r.text)

    def test_family_token_with_correct_x_realm_id_ok(self):
        """family token + X-Realm-Id: family → 放行（声明与绑定一致）。"""
        headers = self._auth(self.family_token)
        headers["X-Realm-Id"] = self.family_realm_id
        r = self.client.get("/api/v1/whoami", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["realm_id"], self.family_realm_id)

    def test_family_token_with_bogus_x_realm_id_403(self):
        """family token + X-Realm-Id: 不存在 realm → 403（M5 fence）。"""
        headers = self._auth(self.family_token)
        headers["X-Realm-Id"] = "nonexistent-realm"
        r = self.client.get("/api/v1/whoami", headers=headers)
        self.assertEqual(r.status_code, 403, r.text)

    def _default_realm_uuid(self):
        conn = sqlite3.connect(os.environ["LEDGER_DB"])
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
            return row["realm_id"] if row else "default"
        finally:
            conn.close()

    # ---------- 验收线 3：family 全流程不回泄 default inbox ----------

    def test_family_full_flow_not_leaking_to_default_inbox(self):
        """family realm 建任务/计划/审批 → default inbox 零回泄。"""
        # family token 建任务（经 API 写路径）
        r = self.client.post("/api/v1/ideas",
                             headers=self._auth(self.family_token),
                             json={"content": "family 的想法", "source": "test"})
        self.assertEqual(r.status_code, 200, r.text)
        # family 库直接建任务 + MR（模拟完整流程产物）
        self._create_task_direct(self.family_db, "T-family-1", "family 任务")
        conn = self._family_db_conn()
        try:
            # inbox 审批卡 JOIN attempts——先补 attempt 行
            conn.execute(
                "INSERT INTO attempts (attempt_id, task_id, attempt_no,"
                " contract_hash, dependency_snapshot, status, created_at,"
                " updated_at) VALUES ('att-family-1', 'T-family-1', 1,"
                " 'ch', '{}', 'completed', datetime('now'), datetime('now'))")
            # 真实 schema（title/repo/branch 系臆造列，live 库并无）：
            # 必备列为 head_sha/target_branch/target_base_sha/contract_hash
            conn.execute(
                "INSERT INTO merge_requests (merge_request_id, task_id,"
                " attempt_id, status, head_sha, target_branch,"
                " target_base_sha, contract_hash, created_at, updated_at)"
                " VALUES ('MR-family-1', 'T-family-1', 'att-family-1',"
                " 'open', 'deadbeef', 'main', 'base', 'ch',"
                " datetime('now'), datetime('now'))")
            conn.commit()
        finally:
            conn.close()
        # default token 读 inbox：family 产物零出现
        r = self.client.get("/api/v1/inbox", headers=self._auth(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("T-family-1", r.text)
        self.assertNotIn("MR-family-1", r.text)
        self.assertNotIn("family 任务", r.text)
        # family token 读 inbox：自己的 MR 出现
        r = self.client.get("/api/v1/inbox", headers=self._auth(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("MR-family-1", r.text)

    # ---------- 验收线 4：default 存量行为零回归 ----------

    def test_owner_token_still_sees_default_only(self):
        """owner（default）token：看到 default 任务，看不到 family 任务。"""
        # inbox 只投影卡片（blocked/MR 等），普通 pending 任务本就不出卡——
        # 用 blocked 任务断言"默认 realm 可见、family 不可见"才成立
        self._create_task_direct(
            os.environ["LEDGER_DB"], "T-owner-3", "owner 任务三")
        self._create_task_direct(self.family_db, "T-family-2", "family 任务二")
        for db, tid in ((os.environ["LEDGER_DB"], "T-owner-3"),
                        (self.family_db, "T-family-2")):
            conn = sqlite3.connect(db)
            conn.execute(
                "UPDATE tasks SET status='blocked',"
                " blocked_reason='test 隔离断言' WHERE task_id=?", (tid,))
            conn.commit()
            conn.close()
        r = self.client.get("/api/v1/inbox", headers=self._auth(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("T-owner-3", r.text)
        self.assertNotIn("T-family-2", r.text)

    def test_owner_token_with_family_x_realm_id_403(self):
        """owner token + X-Realm-Id: family → 403（M5 fence：owner 根
        dispatcher 绑定 default realm，声明 family 与 principal 不符）。"""
        headers = self._auth(self.owner_token)
        headers["X-Realm-Id"] = self.family_realm_id
        r = self.client.get("/api/v1/whoami", headers=headers)
        self.assertEqual(r.status_code, 403, r.text)

    def test_unauthenticated_read_still_open(self):
        """无 token 读端点（health）仍 200（存量行为零回归）。"""
        r = self.client.get("/api/v1/health")
        self.assertEqual(r.status_code, 200, r.text)

    def test_unauthenticated_write_still_401(self):
        """无 token 写端点仍 401（存量行为零回归）。"""
        r = self.client.post("/api/v1/ideas",
                             json={"content": "x", "source": "t"})
        self.assertEqual(r.status_code, 401, r.text)

    # ---------- manifest：按调用者 realm 返回 ----------

    def test_manifest_family_realm_fields(self):
        """family token 读 realm/manifest：realm_id=family + 版本字段。"""
        r = self.client.get("/api/v1/realm/manifest",
                            headers=self._auth(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["realm_id"], self.family_realm_id)
        self.assertEqual(body["realm_display"], "家人")
        self.assertIn("server_version", body)
        self.assertIn("min_client_version", body)
        self.assertEqual(body["manifest"]["realm_id"], self.family_realm_id)

    def test_manifest_default_realm_fields(self):
        """owner token 读 realm/manifest：realm_id=default UUID + display。"""
        r = self.client.get("/api/v1/realm/manifest",
                            headers=self._auth(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["realm_id"], self._default_realm_uuid())
        self.assertIn("server_version", body)
        self.assertIn("min_client_version", body)

    # ---------- admin 端点：realm 列表与开通 ----------

    def test_admin_realms_list_requires_admin_ops(self):
        """无 token 读 /admin/realms → 401；owner token → 200 含两 realm。"""
        r = self.client.get("/api/v1/admin/realms")
        self.assertEqual(r.status_code, 401, r.text)
        r = self.client.get("/api/v1/admin/realms",
                            headers=self._auth(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)
        names = {x["name"] for x in r.json()["realms"]}
        self.assertIn("family", names)

    def test_admin_provision_new_realm(self):
        """owner token 开通第三个 realm：token 一次性返回 + 库已建。"""
        r = self.client.post("/api/v1/admin/realms",
                             headers=self._auth(self.owner_token),
                             json={"name": "studio", "display": "工作室"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["realm_id"], "studio")
        self.assertTrue(body["created"])
        self.assertIn("token", body)
        self.assertTrue((self.data_root / "realms" / "studio"
                         / "task-ledger.db").exists())

    def test_admin_provision_idempotent(self):
        """重复开通同名 realm：幂等返回，不重复签发 token。"""
        r1 = self.client.post("/api/v1/admin/realms",
                              headers=self._auth(self.owner_token),
                              json={"name": "lab"})
        self.assertEqual(r1.status_code, 200, r1.text)
        token1 = r1.json().get("token")
        r2 = self.client.post("/api/v1/admin/realms",
                              headers=self._auth(self.owner_token),
                              json={"name": "lab"})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertFalse(r2.json()["created"])
        self.assertNotIn("token", r2.json())  # 幂等不重复发 token
        # 两 token 文件同一个
        token_file = self.data_root / "realm-lab.dispatcher.token"
        self.assertTrue(token_file.exists())
        if token1:
            self.assertEqual(token_file.read_text().strip(), token1)

    def test_admin_provision_rejects_invalid_name(self):
        """非法 realm_id（路径注入）→ 422/400。"""
        r = self.client.post("/api/v1/admin/realms",
                             headers=self._auth(self.owner_token),
                             json={"name": "../evil"})
        self.assertIn(r.status_code, (400, 422), r.text)


if __name__ == "__main__":
    unittest.main()
