"""ADR-REALM-v1 M5 前置补偿闸回归测试（2026-11-29 V1 事故钉死）。

覆盖合同验收线（realm-bound token = realm_token_bindings 在册 token）：
- 跨 realm 建码 = 403；建本 realm 码 = 放行；
- global 端点 = 403 + authz.global_admin_denied 审计事件（落 default 库）；
- /admin/realms GET 只见本 realm、POST 拒绝；
- /internal/config/reload 拒绝；
- 桥管理写端点（restart/config/register-wizard/生命周期写）拒绝；
- available-hosts 只见本 realm 可见桥；
- 根 dispatcher（未绑定 token）全部不受影响；
- 无 token 401 不变。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_global_admin_denylist.py -q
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
from ledger import realm_provision as rp  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class GlobalAdminDenylistTest(unittest.TestCase):
    """两 realm 并存：default（owner 根 dispatcher）+ family（rtk_ 绑定 token）。"""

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

        router = RealmDatabaseRouter(self.data_root)
        router.ensure_default_migration()
        default_db = router.realm_db_path("default")
        conn = sqlite3.connect(default_db)
        conn.row_factory = sqlite3.Row
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            self.data_root, conn)["token"]
        conn.close()
        os.environ["LEDGER_DB"] = str(default_db)
        self.default_db = str(default_db)

        result = rp.provision_realm(router, "family", display="家人")
        self.family_realm_id = result["realm_id"]
        self.family_token = result["token"]

        # runner.json：两台桥（一台将标记为 family 可见）
        self.token_file = self.data_root / "bridge.token"
        self.token_file.write_text("fake-bridge-token\n")
        runner = self.data_root / "runner.json"
        runner.write_text(json.dumps({"bridges": {
            "mac": {"base": "http://mac.invalid:9100",
                    "token_file": str(self.token_file)},
            "146:kimi": {"base": "http://146.invalid:9200",
                         "token_file": str(self.token_file)},
        }}))
        os.environ["LEDGER_RUNNER_CONFIG"] = str(runner)

        # family realm 历史配对会话：owner 曾勾选 mac:claude 对 family 可见
        # （available-hosts 过滤的服务端事实源）
        from ledger import pairing as _pairing
        fconn = sqlite3.connect(self.default_db)
        fconn.row_factory = sqlite3.Row
        _pairing.migrate_up(fconn)
        _pairing.create_session(
            fconn, realm_id=self.family_realm_id, target_role="client",
            visible_hosts=["mac:claude"], created_by="owner",
            created_via="admin")
        fconn.close()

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

    def _family(self):
        return self._auth(self.family_token)

    def _owner(self):
        return self._auth(self.owner_token)

    def _denied_events(self):
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM events WHERE event_type='authz.global_admin_denied'"
            " ORDER BY rowid").fetchall()
        conn.close()
        return rows

    # ---------- 1. pairing is_admin 修复（V1 事故点） ----------

    def test_family_token_cross_realm_pairing_403(self):
        """family token 跨 realm（default）建码 → 403。"""
        r = self.client.post("/api/v1/pairing/sessions", headers=self._family(),
                             json={"realm_id": "default",
                                   "target_role": "client"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_family_token_other_realm_pairing_403(self):
        """family token 给第三个 realm 建码 → 403。"""
        r = self.client.post("/api/v1/pairing/sessions", headers=self._family(),
                             json={"realm_id": "stranger",
                                   "target_role": "client"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_family_token_own_realm_pairing_allowed(self):
        """family token 建本 realm 码 → 放行。"""
        r = self.client.post("/api/v1/pairing/sessions", headers=self._family(),
                             json={"realm_id": self.family_realm_id,
                                   "target_role": "client"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("pairing_code", r.json())

    def test_owner_token_any_realm_pairing_allowed(self):
        """根 dispatcher（未绑定）建任意 realm 码不受影响。"""
        r = self.client.post("/api/v1/pairing/sessions", headers=self._owner(),
                             json={"realm_id": "default",
                                   "target_role": "client"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post("/api/v1/pairing/sessions", headers=self._owner(),
                             json={"realm_id": self.family_realm_id,
                                   "target_role": "client"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_no_token_pairing_401(self):
        """无 token 建码 → 401（既有行为不变）。"""
        r = self.client.post("/api/v1/pairing/sessions",
                             json={"realm_id": "default"})
        self.assertEqual(r.status_code, 401, r.text)

    # ---------- 2. /admin/realms：GET 过滤 / POST 拒绝 ----------

    def test_family_token_realms_list_filtered(self):
        """family token GET /admin/realms 只见本 realm。"""
        r = self.client.get("/api/v1/admin/realms", headers=self._family())
        self.assertEqual(r.status_code, 200, r.text)
        ids = [x["realm_id"] for x in r.json()["realms"]]
        self.assertEqual(ids, [self.family_realm_id])

    def test_family_token_provision_realm_403(self):
        """family token POST /admin/realms → 403 + 审计。"""
        before = len(self._denied_events())
        r = self.client.post("/api/v1/admin/realms", headers=self._family(),
                             json={"name": "evil"})
        self.assertEqual(r.status_code, 403, r.text)
        rows = self._denied_events()
        self.assertEqual(len(rows), before + 1)
        payload = json.loads(rows[-1]["payload_json"])
        self.assertEqual(payload["realm_id"], self.family_realm_id)
        self.assertIn("/api/v1/admin/realms", payload["endpoint"])

    def test_owner_token_realms_unfiltered(self):
        """根 dispatcher GET /admin/realms 全量不受影响。"""
        r = self.client.get("/api/v1/admin/realms", headers=self._owner())
        self.assertEqual(r.status_code, 200, r.text)
        ids = {x["realm_id"] for x in r.json()["realms"]}
        self.assertEqual(ids, {"default", self.family_realm_id})

    # ---------- 3. config reload / 桥管理写端点拒绝 + 审计 ----------

    def test_family_token_config_reload_403(self):
        before = len(self._denied_events())
        r = self.client.post("/internal/config/reload", headers=self._family(),
                             json={})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(len(self._denied_events()), before + 1)

    def test_family_token_bridge_restart_403(self):
        before = len(self._denied_events())
        r = self.client.post("/api/v1/admin/bridges/mac:claude/restart",
                             headers=self._family(),
                             json={"confirm": True,
                                   "confirm_route": "mac:claude"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(len(self._denied_events()), before + 1)

    def test_family_token_bridge_config_403(self):
        before = len(self._denied_events())
        r = self.client.put("/api/v1/admin/bridges/mac:claude/config",
                            headers=self._family(),
                            json={"default_model": "x"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(len(self._denied_events()), before + 1)

    def test_family_token_register_wizard_403(self):
        r = self.client.post("/api/v1/admin/bridges/register-wizard",
                             headers=self._family(),
                             json={"bridge_id": "evil:claude",
                                   "base_url": "http://evil:1"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_family_token_install_endpoints_403(self):
        r = self.client.post("/api/v1/admin/bridge-install-token",
                             headers=self._family(),
                             json={"bridge_id": "evil:claude"})
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.post("/api/v1/admin/bridge-install-remote",
                             headers=self._family(),
                             json={"bridge_id": "evil:claude",
                                   "ssh_host": "evil", "dry_run": True})
        self.assertEqual(r.status_code, 403, r.text)

    def test_family_token_lifecycle_writes_403(self):
        for method, path, body in (
            ("post", "/api/v1/admin/bridges/mac:claude/drain", {"reason": "x"}),
            ("post", "/api/v1/admin/bridges/mac:claude/retire",
             {"reason": "x", "confirm_route": "mac:claude"}),
            ("post", "/api/v1/admin/bridges/mac:claude/force-isolate",
             {"confirm": True, "confirm_route": "mac:claude"}),
            ("post", "/api/v1/admin/bridges/mac:claude/token/rotate", {}),
        ):
            r = getattr(self.client, method)(path, headers=self._family(),
                                             json=body)
            self.assertEqual(r.status_code, 403, f"{path}: {r.text}")

    def test_owner_token_bridge_admin_unaffected(self):
        """根 dispatcher 桥管理写端点不受影响（走到业务逻辑而非 403）。"""
        r = self.client.put("/api/v1/admin/bridges/mac:claude/config",
                            headers=self._owner(),
                            json={"default_model": "sonnet"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_no_token_global_endpoints_401(self):
        """无 token 访问 global 端点 → 401 不变。"""
        r = self.client.get("/api/v1/admin/realms")
        self.assertEqual(r.status_code, 401, r.text)
        for method, path in (("post", "/internal/config/reload"),
                             ("put", "/api/v1/admin/bridges/mac:claude/config")):
            r = getattr(self.client, method)(path, json={})
            self.assertEqual(r.status_code, 401, f"{path}: {r.text}")

    # ---------- 4. available-hosts：realm token 只见本 realm 可见桥 ----------

    def test_family_token_available_hosts_filtered(self):
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._family())
        self.assertEqual(r.status_code, 200, r.text)
        routes = {h["route"] for h in r.json()["items"]}
        self.assertEqual(routes, {"mac:claude"})

    def test_owner_token_available_hosts_full(self):
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._owner())
        self.assertEqual(r.status_code, 200, r.text)
        routes = {h["route"] for h in r.json()["items"]}
        self.assertEqual(routes, {"mac:claude", "146:kimi"})

    # ---------- 5. 审计事件内容钉死 ----------

    def test_denied_audit_event_payload(self):
        self.client.post("/internal/config/reload", headers=self._family(),
                         json={})
        rows = self._denied_events()
        self.assertGreaterEqual(len(rows), 1)
        row = rows[-1]
        self.assertEqual(row["aggregate_type"], "authz")
        self.assertEqual(row["aggregate_id"], self.family_realm_id)
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["realm_id"], self.family_realm_id)
        self.assertEqual(payload["endpoint"], "POST /internal/config/reload")
        self.assertIn("principal_id", payload)


if __name__ == "__main__":
    unittest.main()
