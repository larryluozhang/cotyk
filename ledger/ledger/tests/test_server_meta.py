"""开源版本化（2026-11-26）单测：/api/v1/meta + manifest 版本注入。

验收（任务书）：
- GET /api/v1/meta 无鉴权返回完整四字段
  {server_version, git_commit, deployed_at, min_client_version}；
- server_version 取仓库根 VERSION 文件；git_commit 取 COMMIT 文件
  （缺省 unknown）；min_client_version 缺省 0.1.0；
- deployed_at 为服务启动时刻（ISO，进程内稳定）；
- Realm Manifest（GET /api/v1/manifest）注入 server_version /
  min_client_version 且在签名域内（篡改版本号验签失败）；
- 管理台 overview 数据源含 version 字段（页面版本行渲染源）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_server_meta.py -q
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
except ModuleNotFoundError:
    TestClient = None

from ledger import auth, manifest_disc, realm, realm_identity, server_meta
from ledger.core import Ledger

LEDGER_URL = "http://ledger.internal:8000"
META_KEYS = {"server_version", "git_commit", "deployed_at",
             "min_client_version"}


class ServerMetaUnitTest(unittest.TestCase):
    """文件/环境变量解析层（不开 app）。"""

    def setUp(self):
        server_meta.reset_cache_for_tests()
        self._env = dict(os.environ)
        for k in ("LEDGER_VERSION", "LEDGER_COMMIT",
                  "LEDGER_MIN_CLIENT_VERSION"):
            os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        server_meta.reset_cache_for_tests()

    def test_meta_fields_complete(self):
        m = server_meta.meta()
        self.assertEqual(set(m.keys()), META_KEYS)
        self.assertTrue(m["server_version"])
        self.assertTrue(m["git_commit"])
        self.assertTrue(m["min_client_version"])
        self.assertIn("T", m["deployed_at"])  # ISO 时间

    def test_version_from_repo_version_file(self):
        # 仓库根 VERSION 文件已随 v0.1.0 入库
        vf = server_meta.REPO_ROOT / "VERSION"
        self.assertTrue(vf.exists(), "VERSION 文件必须随版本入库")
        self.assertEqual(server_meta.server_version(),
                         vf.read_text().strip())

    def test_env_overrides_files(self):
        os.environ["LEDGER_VERSION"] = "v9.9.9"
        os.environ["LEDGER_COMMIT"] = "deadbeef"
        os.environ["LEDGER_MIN_CLIENT_VERSION"] = "0.2.0"
        server_meta.reset_cache_for_tests()
        m = server_meta.meta()
        self.assertEqual(m["server_version"], "v9.9.9")
        self.assertEqual(m["git_commit"], "deadbeef")
        self.assertEqual(m["min_client_version"], "0.2.0")

    def test_commit_fallback_unknown(self):
        # 生产位无 COMMIT 文件且无 env → unknown（不 exec git）
        self.assertEqual(server_meta.git_commit(), "unknown")

    def test_min_client_version_default(self):
        self.assertEqual(server_meta.min_client_version(),
                         server_meta.DEFAULT_MIN_CLIENT_VERSION)

    def test_deployed_at_stable_within_process(self):
        self.assertEqual(server_meta.deployed_at(), server_meta.deployed_at())


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class ServerMetaApiTest(unittest.TestCase):
    def setUp(self):
        server_meta.reset_cache_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        auth.migrate_up(conn)
        realm.migrate_up(conn)
        manifest_disc.ensure_manifest_schema(conn)
        conn.execute("UPDATE realm_state SET ledger_url=?", (LEDGER_URL,))
        conn.commit()
        led = Ledger(self.db)   # 建 tasks 等核心表（overview 端点依赖）
        led.close()
        disk = sqlite3.connect(self.db)
        conn.backup(disk)
        disk.close()
        conn.close()
        # backup 会把 :memory: 内容整体覆盖 self.db（连刚建的核心表一起冲掉），
        # 必须在 backup 之后补建一次
        led = Ledger(self.db)
        led.close()
        self.old_env = {k: os.environ.get(k) for k in (
            "LEDGER_DB", "LEDGER_API_AUTH", "LEDGER_URL",
            "LEDGER_DATA_DIR", "LEDGER_REALM", "LEDGER_REALM_KEY")}
        os.environ["LEDGER_DB"] = self.db
        os.environ["LEDGER_API_AUTH"] = "0"   # 测无鉴权 meta / manifest
        os.environ["LEDGER_DATA_DIR"] = self.tmp.name
        # overview 端点经 RealmDatabaseRouter 选库（LEDGER_DATA_ROOT），
        # 默认会落到仓库 data/ 真实目录——必须显式指向临时根并在
        # 解析出的 default realm 库上建全 schema，否则 tasks 表不存在
        os.environ["LEDGER_DATA_ROOT"] = self.tmp.name
        from ledger.realm_db import RealmDatabaseRouter, DEFAULT_REALM
        _router = RealmDatabaseRouter(self.tmp.name)
        _router.register_realm(DEFAULT_REALM)
        _rpath = _router.realm_db_path(DEFAULT_REALM)
        _rpath.parent.mkdir(parents=True, exist_ok=True)
        _led = Ledger(str(_rpath))
        _led.close()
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
        server_meta.reset_cache_for_tests()

    def test_meta_endpoint_no_auth_full_fields(self):
        r = self.client.get("/api/v1/meta")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(set(body.keys()), META_KEYS)
        self.assertEqual(body["server_version"],
                         (server_meta.REPO_ROOT / "VERSION")
                         .read_text().strip())
        self.assertTrue(body["deployed_at"])
        self.assertTrue(body["min_client_version"])
        self.assertTrue(body["git_commit"])

    def test_manifest_injects_version_fields(self):
        r = self.client.get("/api/v1/manifest")
        self.assertEqual(r.status_code, 200, r.text)
        m = r.json()["manifest"]
        self.assertEqual(m["server_version"], server_meta.server_version())
        self.assertEqual(m["min_client_version"],
                         server_meta.min_client_version())
        # 版本字段在签名域内：整体验签通过
        self.assertTrue(manifest_disc.validate_discovery_manifest(m))

    def test_manifest_version_tamper_fails_verify(self):
        m = self.client.get("/api/v1/manifest").json()["manifest"]
        m["server_version"] = "v999.0.0"
        self.assertFalse(manifest_disc.validate_discovery_manifest(m))
        m2 = self.client.get("/api/v1/manifest").json()["manifest"]
        m2["min_client_version"] = "0.0.1"
        self.assertFalse(manifest_disc.validate_discovery_manifest(m2))

    def test_overview_contains_version_row_source(self):
        r = self.client.get("/api/v1/admin/overview")
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()["version"]
        self.assertEqual(set(v.keys()), META_KEYS)
        self.assertEqual(v["server_version"], server_meta.server_version())


if __name__ == "__main__":
    unittest.main()
