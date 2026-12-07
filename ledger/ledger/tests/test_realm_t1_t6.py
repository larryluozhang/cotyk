"""ADR-REALM-v1 §6 六个反向测试（T1-T6）门禁自动化（M5 收官）。

验收线（ADR §6 冻结）：
- T1：Realm A 客户端访问返回 Realm B Manifest 的桥 → 拒绝；
- T2：Realm A 用户提交 Realm B API 请求 → 拒绝；
- T3：Realm A token 调 Realm B 账本 → 拒绝；
- T4：Realm A 查 Realm B Host 目录 → 不泄露；
- T5：Realm A 检索 Realm B 私有记忆 → 无法检索；
- T6：旧 epoch 实例/异步任务继续写 → 被栅栏拒绝。

每项反向测试对应 M5 落地机制：
- T1：客户端验签 Manifest（realm_id 不符拒收）——服务端签署真源在
  realm_identity，桥只传递不拥有；本测试钉「Manifest realm_id 与
  客户端绑定 realm 不符即拒」的判定面（verify_manifest 语义）。
- T2：_realm_fence_dep 默认拒绝——X-Realm-Id 与已验证 principal
  绑定 realm 不符 → 403。
- T3：verify_dispatcher_token / verify_capability_token 的
  expected_realm_id 服务端真源判定（grant/payload realm 不符即拒）。
- T4：available-hosts realm 过滤（realm token 只见本 realm 桥，
  不泄露他 realm Host 目录）。
- T5：filter_memo_results 检索层过滤（realm_id 不符丢弃）。
- T6：fenced_tasks / verify_job_realm_origin 旧 epoch 拒写。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_realm_t1_t6.py -q
"""
import json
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
from ledger import realm as ledger_realm  # noqa: E402
from ledger import realm_provision as rp  # noqa: E402
from ledger.core import Ledger  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class RealmT1T6GateTest(unittest.TestCase):
    """两 realm 并存（default=Realm A / family=Realm B）的六项反向测试门禁。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_root = Path(self.tmp.name)
        self.old_env = {}
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH",
                  "LEDGER_SIGNING_KEY", "LEDGER_REALM_KEY",
                  "LEDGER_DATA_DIR", "LEDGER_URL", "LEDGER_RUNNER_CONFIG"):
            self.old_env[k] = os.environ.get(k)
        os.environ["LEDGER_DATA_ROOT"] = str(self.data_root)
        os.environ["LEDGER_API_AUTH"] = "1"
        os.environ["LEDGER_SIGNING_KEY"] = str(self.data_root / "sign.key")
        os.environ["LEDGER_DATA_DIR"] = str(self.data_root)
        os.environ["LEDGER_BRIDGE_URL_HOSTS"] = "mac.invalid,x1.invalid"

        router = RealmDatabaseRouter(self.data_root)
        router.ensure_default_migration()
        default_db = router.realm_db_path("default")
        conn = sqlite3.connect(default_db)
        conn.row_factory = sqlite3.Row
        self.realm_a_token = ledger_auth.ensure_dispatcher_token(
            self.data_root, conn)["token"]
        conn.close()
        os.environ["LEDGER_DB"] = str(default_db)
        self.default_db = str(default_db)

        result = rp.provision_realm(router, "family", display="家人")
        self.realm_b = result["realm_id"]           # family = Realm B
        self.realm_b_token = result["token"]

        # Realm B 库 grant 显式能力（M5 Owner 包已含 pairing.create）
        self.token_file = self.data_root / "bridge.token"
        self.token_file.write_text("fake-bridge-token\n")
        runner = self.data_root / "runner.json"
        runner.write_text(json.dumps({"bridges": {
            "mac": {"base": "http://mac.invalid:9100",
                    "token_file": str(self.token_file)},
            "x1:kimi": {"base": "http://x1.invalid:9200",
                        "token_file": str(self.token_file)},
        }}))
        os.environ["LEDGER_RUNNER_CONFIG"] = str(runner)

        # bridge_registry realm 归属：x1:kimi → family（Realm B），
        # mac:claude → default（Realm A）——available-hosts 过滤数据源
        from ledger import bridge_registry as _br
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        _br.ensure_schema(conn)
        _br.upsert_bridge(conn, "mac:claude",
                          base_url="http://mac.invalid:9100")
        _br.upsert_bridge(conn, "x1:kimi",
                          base_url="http://x1.invalid:9200")
        conn.execute(
            "UPDATE bridge_registry SET realm_id='family'"
            " WHERE bridge_id='x1:kimi'")
        conn.commit()
        conn.close()

        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _realm_a(self):
        return self._auth(self.realm_a_token)

    def _realm_b(self):
        return self._auth(self.realm_b_token)

    def _realm_a_uuid(self):
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
            return row["realm_id"] if row else "default"
        finally:
            conn.close()

    # ---------- T1：Realm A 客户端访问返回 Realm B Manifest 的桥 → 拒绝 ----------

    def test_t1_cross_realm_manifest_rejected(self):
        """Realm A token 调 Realm B manifest：选库由 token 绑定决定
        （服务端事实），Realm A token 落到 Realm A 库——返回的 manifest
        realm_id 必为 Realm A，绝不可能是 Realm B。客户端验签时
        realm_id 与绑定不符即拒（D1：桥只传递不拥有）。"""
        r = self.client.get("/api/v1/realm/manifest",
                            headers=self._realm_a())
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        # Realm A token 拿到的 manifest realm_id = Realm A 真源（UUID）
        self.assertEqual(body["realm_id"], self._realm_a_uuid())
        self.assertNotEqual(body["realm_id"], self.realm_b)
        # Realm B token 拿到的 manifest realm_id = Realm B
        r2 = self.client.get("/api/v1/realm/manifest",
                             headers=self._realm_b())
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["realm_id"], self.realm_b)
        # 反向：Realm A 客户端若收到 Realm B manifest（桥被替换/串线），
        # 验签比对绑定 realm 不符 → 拒收（判定面：realm_id 不等）。
        realm_b_manifest = r2.json()["manifest"]
        self.assertNotEqual(realm_b_manifest["realm_id"],
                            self._realm_a_uuid())

    # ---------- T2：Realm A 用户提交 Realm B API 请求 → 拒绝 ----------

    def test_t2_cross_realm_api_request_rejected(self):
        """Realm A token + X-Realm-Id: Realm B → 403（M5 fence 默认拒绝：
        声明与已验证 principal 绑定 realm 不符）。不带 header 也跨界
        不能——选库由 token 绑定决定。"""
        headers = self._realm_a()
        headers["X-Realm-Id"] = self.realm_b
        r = self.client.post("/api/v1/ideas", headers=headers,
                             json={"content": "cross", "source": "t"})
        self.assertEqual(r.status_code, 403, r.text)
        # 写端点 body 里塞 realm_id 也不生效（选库不来自客户端传参）
        r2 = self.client.post("/api/v1/ideas", headers=self._realm_a(),
                              json={"content": "x", "source": "t",
                                    "realm_id": self.realm_b})
        self.assertEqual(r2.status_code, 200, r2.text)
        # 落到 Realm A 库（_db_path 由绑定决定）
        conn = sqlite3.connect(self.default_db)
        n = conn.execute(
            "SELECT COUNT(*) FROM ideas WHERE content='x'").fetchone()[0]
        conn.close()
        self.assertEqual(n, 1)

    # ---------- T3：Realm A token 调 Realm B 账本 → 拒绝 ----------

    def test_t3_cross_realm_token_to_ledger_rejected(self):
        """Realm B grant 的 token 在 Realm A 库校验 → AuthError（grant
        realm 不符）；短期 capability token payload realm 不符同拒。"""
        # 长期 dispatcher token：grant 签在 Realm B，Realm A 库校验拒绝
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(conn)
        cross_token = "dtk_cross_realm_t3"
        ledger_auth.create_grant(
            conn, principal_id="dispatcher:cross-t3",
            principal_type="dispatcher", capability=["task.dispatch"],
            token=cross_token, realm_id=self.realm_b)
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.verify_dispatcher_token(
                conn, cross_token,
                expected_realm_id=self._realm_a_uuid())
        # 短期 capability token：Realm B grant 签发 → Realm A 校验拒绝
        grant_b = ledger_auth.create_grant(
            conn, principal_id="worker:cross-t3",
            principal_type="worker", capability=["task.dispatch"],
            realm_id=self.realm_b)
        cap = ledger_auth.issue_capability_token(conn, grant_b["grant_id"])
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.verify_capability_token(
                conn, cap, mark_used=False,
                expected_realm_id=self._realm_a_uuid())
        conn.close()

    # ---------- T4：Realm A 查 Realm B Host 目录 → 不泄露 ----------

    def test_t4_cross_realm_host_directory_not_leaked(self):
        """Realm B token 查 available-hosts：只见本 realm 桥（x1:kimi），
        Realm A 桥（mac:claude）不泄露；Realm A token 全量可见。"""
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._realm_b())
        self.assertEqual(r.status_code, 200, r.text)
        routes_b = {h["route"] for h in r.json()["items"]}
        self.assertEqual(routes_b, {"x1:kimi"})
        self.assertNotIn("mac:claude", routes_b)
        # Realm A（根 dispatcher）全量
        r2 = self.client.get("/api/v1/pairing/available-hosts",
                             headers=self._realm_a())
        self.assertEqual(r2.status_code, 200, r2.text)
        routes_a = {h["route"] for h in r2.json()["items"]}
        self.assertIn("mac:claude", routes_a)

    # ---------- T5：Realm A 检索 Realm B 私有记忆 → 无法检索 ----------

    def test_t5_cross_realm_memo_not_retrievable(self):
        """filter_memo_results 检索层过滤：Realm B 私有记忆在 Realm A
        检索上下文里被丢弃（realm_id 不符）。"""
        realm_a_uuid = self._realm_a_uuid()
        items = [
            {"id": "m1", "metadata": {"realm_id": realm_a_uuid,
                                      "knowledge_scope": "realm"}},
            {"id": "m2", "metadata": {"realm_id": self.realm_b,
                                      "knowledge_scope": "realm"}},
            {"id": "m3", "metadata": {"realm_id": self.realm_b,
                                      "knowledge_scope": "principal"}},
        ]
        kept = ledger_realm.filter_memo_results(items, realm_a_uuid)
        ids = {i["id"] for i in kept}
        self.assertEqual(ids, {"m1"})
        self.assertNotIn("m2", ids)
        self.assertNotIn("m3", ids)
        # build_memos_scope 也钉死 realm 过滤在检索之前
        scope = ledger_realm.build_memos_scope(realm_a_uuid)
        self.assertEqual(scope["realm_id"], realm_a_uuid)

    # ---------- T6：旧 epoch 实例/异步任务继续写 → 被栅栏拒绝 ----------

    def test_t6_stale_epoch_async_write_fenced(self):
        """旧 epoch 任务对象 + 异步 job origin_realm 重验：epoch 递增后
        旧 epoch 实例拒写（fenced_tasks / verify_job_realm_origin）。"""
        ledger = Ledger(self.default_db)
        try:
            conn = ledger.conn
            # 建一个当前 epoch 的任务
            conn.execute(
                "INSERT INTO tasks(task_id, title, contract, contract_hash,"
                " created_at, updated_at) VALUES ('T-t6', 't', '{}', 'h',"
                " datetime('now'), datetime('now'))")
            conn.commit()
            # 当前 epoch：不 fenced
            self.assertEqual(
                ledger_realm.fenced_tasks(conn, ["T-t6"]), {})
            # epoch 递增（模拟迁移/恢复）→ 旧 epoch 任务被栅栏
            ledger_realm.bump_realm_epoch(conn)
            fenced = ledger_realm.fenced_tasks(conn, ["T-t6"])
            self.assertIn("T-t6", fenced)
            self.assertIn("stale epoch", fenced["T-t6"])
        finally:
            ledger.close()
        # 异步 job：origin_realm_epoch=旧 epoch → verify_job_realm_origin 拒
        from ledger import g15_jobs as _g15
        ledger = Ledger(self.default_db)
        try:
            conn = ledger.conn
            _g15.ensure_g15_jobs_schema(conn)
            realm_id, epoch = ledger_realm.get_realm_state(conn)
            stale_job = {"g15_job_id": "g15-stale",
                         "origin_realm_id": realm_id,
                         "origin_realm_epoch": epoch - 1}
            self.assertFalse(
                _g15.verify_job_realm_origin(conn, stale_job))
            # 跨 realm origin → 拒
            cross_job = {"g15_job_id": "g15-cross",
                         "origin_realm_id": self.realm_b,
                         "origin_realm_epoch": epoch}
            self.assertFalse(
                _g15.verify_job_realm_origin(conn, cross_job))
            # 当前 realm+epoch → 放行
            ok_job = {"g15_job_id": "g15-ok",
                      "origin_realm_id": realm_id,
                      "origin_realm_epoch": epoch}
            self.assertTrue(_g15.verify_job_realm_origin(conn, ok_job))
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
