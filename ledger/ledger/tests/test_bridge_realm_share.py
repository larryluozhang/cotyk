"""ADR-REALM-v1 D2 例外通道回归测试：bridge_realm_grants 跨 realm 共享授权。

覆盖合同验收线：
- family available-hosts = 自有 2 桥 + 共享 mac:codex 共 3 条；
- default 视角不变（不因共享获得 family 桥可见性）；
- family 派单可命中 mac:codex（dispatchable_routes + _registry_gate）；
- 未共享桥仍不可见；撤销共享即不可见；
- 迁移可重放幂等（grant 恰一条）；
- 共享端点 global_admin_only 闸（realm 绑定 token 403）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_bridge_realm_share.py -q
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
from ledger import bridge_registry as br  # noqa: E402
from ledger import realm_provision as rp  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402


class RealmShareRegistryTest(unittest.TestCase):
    """grant 可见性/派单路由/幂等/撤销（单连接注册表级）。"""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        br.migrate_up(self.conn)
        br.upsert_bridge(self.conn, "x1:claude",
                         base_url="http://100.107.27.96:9100", status="active")
        br.upsert_bridge(self.conn, "x1:kimi",
                         base_url="http://100.107.27.96:9101", status="active")
        br.upsert_bridge(self.conn, "mac:codex",
                         base_url="http://100.73.220.23:9200", status="active")
        br.assign_bridge_realms(self.conn)
        # 存量部署口径：桥已在库后迁移重放 → seed grant 落地
        br.migrate_up(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_seed_grant_from_migration(self):
        # mac:codex 已在库 → migrate_up 自动落 mac:codex→family 共享
        self.assertTrue(br.realm_has_grant(self.conn, "mac:codex", "family"))
        self.assertFalse(br.realm_has_grant(self.conn, "x1:claude", "family"))

    def test_family_sees_owned_plus_shared(self):
        family = {b["bridge_id"] for b in
                  br.bridges_for_realm(self.conn, "family")}
        self.assertEqual(family,
                         {"x1:claude", "x1:kimi", "mac:codex"})
        self.assertEqual(br.dispatchable_routes_for_realm(self.conn, "family"),
                         {"x1:claude", "x1:kimi", "mac:codex"})

    def test_default_view_unchanged(self):
        default = {b["bridge_id"] for b in
                   br.bridges_for_realm(self.conn, "default")}
        self.assertEqual(default, {"mac:codex"})
        self.assertEqual(
            br.dispatchable_routes_for_realm(self.conn, "default"),
            {"mac:codex"})

    def test_unshared_bridge_invisible_to_family(self):
        br.upsert_bridge(self.conn, "146:codex",
                         base_url="http://100.73.220.24:9300",
                         status="active")
        self.assertNotIn("146:codex",
                         {b["bridge_id"] for b in
                          br.bridges_for_realm(self.conn, "family")})
        self.assertNotIn("146:codex",
                         br.dispatchable_routes_for_realm(self.conn, "family"))

    def test_revoke_hides_bridge(self):
        self.assertIn("mac:codex",
                      {b["bridge_id"] for b in
                       br.bridges_for_realm(self.conn, "family")})
        self.assertTrue(br.revoke_bridge_share(self.conn, "mac:codex",
                                               "family"))
        self.assertNotIn("mac:codex",
                         {b["bridge_id"] for b in
                          br.bridges_for_realm(self.conn, "family")})
        self.assertNotIn("mac:codex",
                         br.dispatchable_routes_for_realm(self.conn, "family"))
        # 重复撤销幂等
        self.assertFalse(br.revoke_bridge_share(self.conn, "mac:codex",
                                                "family"))

    def test_migrate_replay_grant_idempotent(self):
        br.migrate_up(self.conn)
        br.migrate_up(self.conn)
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM bridge_realm_grants"
            " WHERE bridge_id='mac:codex' AND realm_id='family'"
        ).fetchone()["n"]
        self.assertEqual(n, 1)

    def test_seed_skipped_without_bridge(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        br.migrate_up(conn)   # 库里没有 mac:codex → 不产生悬挂 grant
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) AS n FROM bridge_realm_grants"
        ).fetchone()["n"], 0)
        conn.close()

    def test_dispatch_gate_grant_exemption(self):
        from ledger.dispatch import _registry_gate
        from ledger import realm as _realm_m
        _realm_m.migrate_up(self.conn)
        now = __import__("datetime").datetime.now().isoformat()
        self.conn.execute(
            "UPDATE realm_state SET realm_id='family', realm_epoch=1,"
            " updated_at=?, created_at=?", (now, now))
        # grant 放行前提：显式共享（归属闸豁免只认 bridge_realm_grants）
        br.grant_bridge_share(self.conn, "mac:codex", "family", actor="owner")
        # family 任务派共享桥 mac:codex → grant 放行
        self.assertIsNone(_registry_gate(self.conn, "mac:codex", {}))
        # family 任务派未共享 default 桥 → 仍拒
        br.upsert_bridge(self.conn, "146:codex",
                         base_url="http://100.73.220.24:9300",
                         status="active")
        reason = _registry_gate(self.conn, "146:codex", {})
        self.assertIsNotNone(reason)
        self.assertIn("bridge_realm_mismatch", reason)
        # 撤销共享 → mac:codex 立即不可派
        br.revoke_bridge_share(self.conn, "mac:codex", "family")
        reason = _registry_gate(self.conn, "mac:codex", {})
        self.assertIsNotNone(reason)
        self.assertIn("bridge_realm_mismatch", reason)


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class RealmShareApiTest(unittest.TestCase):
    """端到端：available-hosts 共享口径 + share 端点鉴权。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.old_env = {}
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH",
                  "LEDGER_SIGNING_KEY", "LEDGER_DATA_DIR",
                  "LEDGER_RUNNER_CONFIG", "LEDGER_BRIDGE_URL_PORTS"):
            self.old_env[k] = os.environ.get(k)
        os.environ.update(LEDGER_DATA_ROOT=root, LEDGER_API_AUTH="1",
                          LEDGER_SIGNING_KEY=str(Path(root) / "sign.key"),
                          LEDGER_DATA_DIR=root,
                          LEDGER_BRIDGE_URL_PORTS="19990-19999,9000-9999")
        router = RealmDatabaseRouter(root)
        router.ensure_default_migration()
        self.default_db = str(router.realm_db_path("default"))
        os.environ["LEDGER_DB"] = self.default_db
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(conn)
        br.migrate_up(conn)
        token_file = str(Path(root) / "bridge.token")
        Path(token_file).write_text("static-bridge-token\n")
        br.upsert_bridge(conn, "x1:claude",
                         base_url="http://100.107.27.96:19999",
                         token_file=token_file, status="active")
        br.upsert_bridge(conn, "x1:kimi",
                         base_url="http://100.107.27.96:19998",
                         token_file=token_file, status="active")
        br.upsert_bridge(conn, "mac:codex",
                         base_url="http://100.73.220.23:19997",
                         token_file=token_file, status="active")
        br.assign_bridge_realms(conn)
        br.migrate_up(conn)   # 存量部署重放：seed mac:codex→family grant
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            Path(root), conn)["token"]
        conn.close()
        res = rp.provision_realm(router, "family", display="家人")
        self.family_token = res["token"]
        runner = Path(root) / "runner.json"
        runner.write_text(json.dumps({"bridges": {
            "x1:claude": {"base": "http://100.107.27.96:19999",
                          "token_file": token_file},
            "x1:kimi": {"base": "http://100.107.27.96:19998",
                        "token_file": token_file},
            "mac:codex": {"base": "http://100.73.220.23:19997",
                          "token_file": token_file},
        }}))
        os.environ["LEDGER_RUNNER_CONFIG"] = str(runner)
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    @staticmethod
    def _h(token):
        return {"Authorization": "Bearer " + token}

    def test_family_available_hosts_with_shared_bridge(self):
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._h(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual({h["route"] for h in r.json()["items"]},
                         {"x1:claude", "x1:kimi", "mac:codex"})

    def test_owner_available_hosts_unchanged(self):
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._h(self.owner_token))
        self.assertEqual({h["route"] for h in r.json()["items"]},
                         {"x1:claude", "x1:kimi", "mac:codex"})

    def test_share_endpoint_requires_global_admin(self):
        # realm 绑定 token（family）→ global-admin 闸 403
        r = self.client.post("/api/v1/admin/bridges/mac:codex/share",
                             headers=self._h(self.family_token),
                             json={"realm_id": "family"})
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.request("DELETE", "/api/v1/admin/bridges/mac:codex/share",
                               headers=self._h(self.family_token),
                               json={"realm_id": "family"})
        self.assertEqual(r.status_code, 403, r.text)

    def test_share_and_revoke_roundtrip(self):
        # 先撤销 seed 共享 → family 不可见
        r = self.client.request("DELETE", "/api/v1/admin/bridges/mac:codex/share",
                               headers=self._h(self.owner_token),
                               json={"realm_id": "family"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["revoked"])
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._h(self.family_token))
        self.assertEqual({h["route"] for h in r.json()["items"]},
                         {"x1:claude", "x1:kimi"})
        # 重新共享 → 恢复可见；重复共享幂等 200
        r = self.client.post("/api/v1/admin/bridges/mac:codex/share",
                             headers=self._h(self.owner_token),
                             json={"realm_id": "family"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post("/api/v1/admin/bridges/mac:codex/share",
                             headers=self._h(self.owner_token),
                             json={"realm_id": "family"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._h(self.family_token))
        self.assertEqual({h["route"] for h in r.json()["items"]},
                         {"x1:claude", "x1:kimi", "mac:codex"})

    def test_share_unknown_bridge_404(self):
        r = self.client.post("/api/v1/admin/bridges/nope:codex/share",
                             headers=self._h(self.owner_token),
                             json={"realm_id": "family"})
        self.assertEqual(r.status_code, 404, r.text)

    def test_share_body_validation(self):
        r = self.client.post("/api/v1/admin/bridges/mac:codex/share",
                             headers=self._h(self.owner_token),
                             json={"realm_id": ""})
        self.assertEqual(r.status_code, 422, r.text)


if __name__ == "__main__":
    unittest.main()
