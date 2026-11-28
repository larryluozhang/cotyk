"""REALM-DISC s1 单测：服务端 Manifest 账本发现。

验收（任务书 s1-4）：
- 签名伪造 → 401 语义（验签 False）
- 过期 manifest → 拒绝
- 老库迁移：deploy_manifests 无 ledger_url 列 → ALTER 幂等补
- ledger_url 来源优先级：realm_state 登记 > LEDGER_URL env > 拒绝(503)
- ledger_url 在签名域内：篡改地址 → 验签失败
- 无鉴权可发现（配对前客户端无 token）

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_manifest_disc.py -q
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import auth, realm, manifest_disc, realm_identity
from ledger.change_risk import ensure_pipeline_schema

LEDGER_URL = "http://ledger.internal:8000"


def fresh_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    auth.migrate_up(conn)
    realm.migrate_up(conn)
    manifest_disc.ensure_manifest_schema(conn)  # realm_state 补 ledger_url 列
    return conn


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class ManifestDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        conn = fresh_conn()
        conn.execute("UPDATE realm_state SET ledger_url=?",
                     (LEDGER_URL,))
        conn.commit()
        # 落到文件库：TestClient 端点按 LEDGER_DB 打开
        disk = sqlite3.connect(self.db)
        conn.backup(disk)
        disk.close()
        conn.close()
        self.old_env = {}
        for k in ("LEDGER_DB", "LEDGER_API_AUTH", "LEDGER_URL",
                  "LEDGER_DATA_DIR", "LEDGER_REALM", "LEDGER_REALM_KEY"):
            self.old_env[k] = os.environ.get(k)
        os.environ["LEDGER_DB"] = self.db
        os.environ["LEDGER_API_AUTH"] = "0"   # 测无鉴权发现
        os.environ["LEDGER_DATA_DIR"] = self.tmp.name
        os.environ.pop("LEDGER_URL", None)
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_discovery_returns_signed_manifest_with_ledger_url(self):
        r = self.client.get("/api/v1/manifest")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        m = body["manifest"]
        self.assertEqual(body["signed_by"], "ledger")
        self.assertEqual(m["ledger_url"], LEDGER_URL)
        self.assertEqual(m["manifest_version"],
                         manifest_disc.DISCOVERY_MANIFEST_VERSION)
        self.assertTrue(m["signature"] and m["public_key"])
        # 服务端自检：真 manifest 通过验签+未过期
        self.assertTrue(manifest_disc.validate_discovery_manifest(m))
        # v1 realm 验签函数只认 v1 七字段签名域：v2 manifest 版本号不符，
        # 必然 False——客户端必须走 validate_discovery_manifest 的 v2 域
        self.assertFalse(realm_identity.verify_manifest(m))

    def test_unauthenticated_client_can_discover(self):
        # 配对前客户端没有 token：无 Authorization 头也必须能发现
        os.environ["LEDGER_API_AUTH"] = "1"
        r = self.client.get("/api/v1/manifest")
        self.assertEqual(r.status_code, 200, r.text)

    def test_forged_signature_rejected(self):
        """s1-4：签名伪造 → 401 语义（验签 False）。"""
        m = manifest_disc.build_discovery_manifest(
            _conn_with_url(LEDGER_URL))
        m["signature"] = "00" * 64  # 伪造
        self.assertFalse(manifest_disc.validate_discovery_manifest(m))
        m2 = manifest_disc.build_discovery_manifest(
            _conn_with_url(LEDGER_URL))
        m2["ledger_url"] = "http://evil-shadow-ledger:9999"  # 篡改地址
        self.assertFalse(manifest_disc.validate_discovery_manifest(m2),
                         "ledger_url 在签名域内，篡改必须验签失败")
        m3 = manifest_disc.build_discovery_manifest(
            _conn_with_url(LEDGER_URL))
        m3["realm_id"] = "realm-forged"
        self.assertFalse(manifest_disc.validate_discovery_manifest(m3))

    def test_expired_manifest_rejected(self):
        """s1-4：过期拒绝。客户端必须同时查 expires_at。"""
        m = manifest_disc.build_discovery_manifest(
            _conn_with_url(LEDGER_URL))
        self.assertTrue(manifest_disc.validate_discovery_manifest(m))
        exp = datetime.fromisoformat(m["expires_at"])
        past = exp + timedelta(seconds=1)
        self.assertFalse(manifest_disc.validate_discovery_manifest(m, now=past))
        # realm_identity.verify_manifest 不含过期检查，且只认 v1 域——
        # 客户端实现必须走 validate_discovery_manifest（v2 域 + 过期）
        self.assertFalse(realm_identity.verify_manifest(m))

    def test_ledger_url_source_priority(self):
        conn = _conn_with_url("")  # realm_state.ledger_url = ''
        conn.execute("UPDATE realm_state SET ledger_url=NULL")
        # 无登记无 env → 拒绝（不出错误地址，防回退记忆主机名）
        with self.assertRaises(manifest_disc.ManifestDiscoveryError):
            manifest_disc.resolve_ledger_url(conn, env={})
        url, source = manifest_disc.resolve_ledger_url(
            conn, env={"LEDGER_URL": "http://env-fallback:8000"})
        self.assertEqual((url, source), ("http://env-fallback:8000", "env"))
        # 登记优先于 env
        conn.execute("UPDATE realm_state SET ledger_url=?",
                     ("http://registered:8000",))
        url, source = manifest_disc.resolve_ledger_url(
            conn, env={"LEDGER_URL": "http://env-fallback:8000"})
        self.assertEqual((url, source), ("http://registered:8000",
                                         "realm_state"))

    def test_missing_ledger_url_returns_503(self):
        conn = fresh_conn()
        disk = sqlite3.connect(self.db)
        conn.backup(disk)
        disk.close()
        conn.close()
        os.environ.pop("LEDGER_URL", None)
        r = self.client.get("/api/v1/manifest")
        self.assertEqual(r.status_code, 503, r.text)

    def test_env_fallback_when_realm_state_blank(self):
        conn = fresh_conn()
        disk = sqlite3.connect(self.db)
        conn.backup(disk)
        disk.close()
        conn.close()
        os.environ["LEDGER_URL"] = "http://env-ledger:8000"
        r = self.client.get("/api/v1/manifest")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["manifest"]["ledger_url"],
                         "http://env-ledger:8000")

    def test_record_discovery_audit(self):
        conn = _conn_with_url(LEDGER_URL)
        manifest_disc.ensure_manifest_schema(conn)
        m = manifest_disc.build_discovery_manifest(conn)
        manifest_disc.record_discovery(conn, m)
        row = conn.execute(
            "SELECT ledger_url, manifest FROM manifest_discovery"
            " WHERE discovery_id='discovery:latest'").fetchone()
        self.assertEqual(row["ledger_url"], LEDGER_URL)
        import json
        self.assertEqual(json.loads(row["manifest"])["realm_id"],
                         m["realm_id"])


class ManifestSchemaMigrationTest(unittest.TestCase):
    """s1-1：老库 deploy_manifests 无 ledger_url → 幂等迁移补列。"""

    def test_ensure_manifest_schema_adds_ledger_url(self):
        conn = fresh_conn()
        # 模拟老库：按旧 DDL 建表（无 ledger_url）
        conn.execute("DROP TABLE IF EXISTS deploy_manifests")
        conn.execute("""
            CREATE TABLE deploy_manifests (
              manifest_id   TEXT PRIMARY KEY,
              repo          TEXT NOT NULL,
              release_id    TEXT NOT NULL,
              commit_sha    TEXT NOT NULL,
              target        TEXT NOT NULL,
              health_status TEXT NOT NULL DEFAULT 'pending',
              previous_sha  TEXT,
              created_at    TEXT NOT NULL
            )""")
        conn.execute(
            "INSERT INTO deploy_manifests (manifest_id, repo, release_id,"
            " commit_sha, target, created_at) VALUES ('dm-old','r','rel',"
            "'sha','main','2026-01-01T00:00:00+00:00')")
        manifest_disc.ensure_manifest_schema(conn)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(deploy_manifests)")}
        self.assertIn("ledger_url", cols)
        # 老行不受影响
        row = conn.execute(
            "SELECT ledger_url FROM deploy_manifests WHERE"
            " manifest_id='dm-old'").fetchone()
        self.assertIsNone(row["ledger_url"])
        # 幂等
        manifest_disc.ensure_manifest_schema(conn)
        manifest_disc.ensure_manifest_schema(conn)

    def test_change_risk_pipeline_schema_also_covers(self):
        """启动路径 ensure_pipeline_schema（api.py 启动时跑）同步带列。"""
        conn = fresh_conn()
        conn.execute("DROP TABLE IF EXISTS deploy_manifests")
        conn.execute("""
            CREATE TABLE deploy_manifests (
              manifest_id   TEXT PRIMARY KEY,
              repo          TEXT NOT NULL,
              release_id    TEXT NOT NULL,
              commit_sha    TEXT NOT NULL,
              target        TEXT NOT NULL,
              health_status TEXT NOT NULL DEFAULT 'pending',
              previous_sha  TEXT,
              created_at    TEXT NOT NULL
            )""")
        ensure_pipeline_schema(conn)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(deploy_manifests)")}
        self.assertIn("ledger_url", cols)


def _conn_with_url(url: str) -> sqlite3.Connection:
    conn = fresh_conn()
    conn.execute("UPDATE realm_state SET ledger_url=?", (url,))
    conn.commit()
    return conn


if __name__ == "__main__":
    unittest.main()
