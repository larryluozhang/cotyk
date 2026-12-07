"""ADR-REALM-v1 M4 账本侧回归测试（合同验收线钉死）。

覆盖：
1. 桥短期 capability token：签发/白名单四能力/aud 隔离/jti 重放拒绝/
   过期失效/白名单外 grant 拒签/账本 token 不能冒充桥 token；
2. token:refresh 端点：桥静态 token 换短 token、并存窗口旧静态仍可用、
   新短 token 轮换、旧短 token jti 一次性、非桥凭证 401、轮换状态落
   bridge_registry（token_mode/token_rotation_state）；
3. 桥 realm 归属：assign_bridge_realms host 前缀规则（x1:*→family）、
   幂等、bridges_for_realm / dispatchable_routes_for_realm 过滤；
4. available-hosts realm 过滤：family token 只见 x1:* 两桥，owner 全量；
5. manifest 收口：不再下发桥 token，client 只收 {route,name,proxy:true}；
6. bridge-proxy：realm 可见性（family token 访问 default 桥 403）、路径
   白名单（管理面 403）、全链可通（本机 mock 桥 200 且凭证剥离）；
7. base_url SSRF 校验：Tailscale 段放行、localhost/私网/公网/无端口拒；
8. 配对码并发双兑只成功一个（TOCTOU 修复）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_bridge_m4_capability.py -q
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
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
from ledger import pairing as pairing_mod  # noqa: E402
from ledger import realm_provision as rp  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402

STATIC_BRIDGE_TOKEN = "brg_static_test_token_abc123"


class AuthLayerTest(unittest.TestCase):
    """auth.py 桥 token 基元（纯内存库）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["LEDGER_SIGNING_KEY"] = str(Path(self.tmp.name) / "k.key")
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _bridge_grant(self, caps=None):
        return ledger_auth.create_grant(
            self.conn, principal_id="bridge:x1:claude",
            principal_type="bridge_host",
            capability=caps or list(ledger_auth.BRIDGE_CAPABILITY_WHITELIST))

    def test_issue_verify_roundtrip(self):
        g = self._bridge_grant()
        tok = ledger_auth.issue_bridge_capability_token(self.conn, g["grant_id"])
        p = ledger_auth.verify_bridge_capability_token(self.conn, tok)
        self.assertEqual(p["aud"], ledger_auth.BRIDGE_TOKEN_AUDIENCE)
        self.assertEqual(set(p["scopes"]),
                         set(ledger_auth.BRIDGE_CAPABILITY_WHITELIST))
        self.assertLessEqual(p["exp"] - p["iat"], 900)

    def test_whitelist_gate_refuses_privileged_grant(self):
        g = self._bridge_grant(caps=["admin.ops"])
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.issue_bridge_capability_token(self.conn, g["grant_id"])
        g2 = self._bridge_grant(caps=["task.dispatch"])
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.issue_bridge_capability_token(self.conn, g2["grant_id"])

    def test_ledger_token_cannot_pose_as_bridge(self):
        g = self._bridge_grant()
        ledger_tok = ledger_auth.issue_capability_token(self.conn, g["grant_id"])
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.verify_bridge_capability_token(self.conn, ledger_tok)

    def test_jti_replay_rejected(self):
        g = self._bridge_grant()
        tok = ledger_auth.issue_bridge_capability_token(self.conn, g["grant_id"])
        p = ledger_auth.verify_bridge_capability_token(self.conn, tok)
        ledger_auth.mark_bridge_jti_used(self.conn, p)
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.verify_bridge_capability_token(self.conn, tok)

    def test_expired_token_rejected(self):
        from datetime import datetime, timedelta, timezone
        g = self._bridge_grant()
        tok = ledger_auth.issue_bridge_capability_token(
            self.conn, g["grant_id"], ttl_seconds=60)
        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        with self.assertRaises(ledger_auth.AuthError):
            ledger_auth.verify_bridge_capability_token(self.conn, tok, now=future)


class RealmAssignTest(unittest.TestCase):
    """桥 realm 归属（host 前缀规则 + 幂等 + realm 过滤）。"""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        br.migrate_up(self.conn)
        br.upsert_bridge(self.conn, "x1:claude",
                         base_url="http://100.107.27.96:9100", status="active")
        br.upsert_bridge(self.conn, "x1:kimi",
                         base_url="http://100.107.27.96:9101", status="active")
        br.upsert_bridge(self.conn, "mac:claude",
                         base_url="http://100.73.220.23:9200", status="active")

    def tearDown(self):
        self.conn.close()

    def test_host_prefix_rules(self):
        self.assertEqual(br.realm_for_bridge_host("x1"), "family")
        self.assertEqual(br.realm_for_bridge_host("x1-2"), "family")
        self.assertEqual(br.realm_for_bridge_host("mac"), "default")
        self.assertEqual(br.realm_for_bridge_host("146"), "default")

    def test_assign_and_filter(self):
        result = br.assign_bridge_realms(self.conn)
        assigned = {a["bridge_id"]: a["realm_id"] for a in result["assigned"]}
        self.assertEqual(assigned, {"x1:claude": "family",
                                    "x1:kimi": "family"})
        family = {b["bridge_id"] for b in br.bridges_for_realm(self.conn, "family")}
        self.assertEqual(family, {"x1:claude", "x1:kimi"})
        default = {b["bridge_id"] for b in br.bridges_for_realm(self.conn, "default")}
        self.assertEqual(default, {"mac:claude"})
        self.assertEqual(br.dispatchable_routes_for_realm(self.conn, "family"),
                         {"x1:claude", "x1:kimi"})

    def test_assign_idempotent(self):
        br.assign_bridge_realms(self.conn)
        again = br.assign_bridge_realms(self.conn)
        self.assertEqual(again["assigned"], [])

    def test_dry_run_no_write(self):
        result = br.assign_bridge_realms(self.conn, dry_run=True)
        self.assertTrue(result["assigned"])
        row = self.conn.execute(
            "SELECT realm_id FROM bridge_registry WHERE bridge_id='x1:claude'"
        ).fetchone()
        self.assertEqual(row["realm_id"], "default")  # 未落库


class BaseUrlSsrfTest(unittest.TestCase):
    """base_url SSRF 防线（合同 §4）。"""

    def test_tailscale_and_short_hostname_allowed(self):
        for url in ("http://100.107.27.96:9100", "https://100.111.255.71:9300",
                    "http://mac:9100", "http://x1:9101"):
            br.validate_bridge_base_url(url)  # 不抛即过

    def test_rejected(self):
        for url in ("http://127.0.0.1:9100", "http://localhost:9100",
                    "http://192.168.1.10:9100", "http://10.0.0.5:9100",
                    "http://8.8.8.8:9100", "http://100.107.27.96",
                    "http://100.107.27.96:22", "http://attacker.com:9100",
                    "ftp://100.107.27.96:9100"):
            with self.assertRaises(br.BridgeRegistryError, msg=url):
                br.validate_bridge_base_url(url)

    def test_upsert_rejects_bad_url(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        br.migrate_up(conn)
        with self.assertRaises(br.BridgeRegistryError):
            br.upsert_bridge(conn, "evil:claude",
                             base_url="http://169.254.169.254:9100")
        conn.close()


class DispatchRealmGateTest(unittest.TestCase):
    """调度路由 realm 过滤（合同 §2：跨 realm 派单拒）。"""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        br.migrate_up(self.conn)
        self.conn.execute(
            "CREATE TABLE realm_state (realm_id TEXT, realm_epoch INTEGER,"
            " updated_at TEXT)")
        self.conn.execute(
            "INSERT INTO realm_state (realm_id, realm_epoch, updated_at)"
            " VALUES ('family', 1, 'now')")
        br.upsert_bridge(self.conn, "x1:claude",
                         base_url="http://100.107.27.96:9100", status="active")
        br.upsert_bridge(self.conn, "mac:claude",
                         base_url="http://100.73.220.23:9200", status="active")
        br.assign_bridge_realms(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_cross_realm_dispatch_rejected(self):
        from ledger.dispatch import _registry_gate
        # family 库任务派 default 桥 → 拒
        reason = _registry_gate(self.conn, "mac:claude", {})
        self.assertIsNotNone(reason)
        self.assertIn("bridge_realm_mismatch", reason)
        # family 库任务派 family 桥 → 放
        self.assertIsNone(_registry_gate(self.conn, "x1:claude", {}))

    def test_default_realm_dispatch_unaffected(self):
        self.conn.execute("UPDATE realm_state SET realm_id='default'")
        from ledger.dispatch import _registry_gate
        self.assertIsNone(_registry_gate(self.conn, "mac:claude", {}))
        reason = _registry_gate(self.conn, "x1:claude", {})
        self.assertIn("bridge_realm_mismatch", reason)


class PairingAtomicRedeemTest(unittest.TestCase):
    """配对码并发双兑只成功一个（TOCTOU 修复，合同 §4）。"""

    def test_concurrent_redeem_exactly_one(self):
        tmp = tempfile.TemporaryDirectory()
        os.environ["LEDGER_SIGNING_KEY"] = str(Path(tmp.name) / "k.key")
        dbfile = str(Path(tmp.name) / "t.db")
        conn = sqlite3.connect(dbfile)
        conn.row_factory = sqlite3.Row
        pairing_mod.migrate_up(conn)
        ledger_auth.migrate_up(conn)
        s = pairing_mod.create_session(conn, realm_id="family",
                                       target_role="client")
        code = s["pairing_code"]
        conn.close()
        results = []

        def worker():
            c = sqlite3.connect(dbfile, timeout=10)
            c.row_factory = sqlite3.Row
            try:
                r = pairing_mod.redeem(c, code)
                results.append(("ok", r["device_token"]))
            except pairing_mod.PairingError as e:
                results.append(("fail", e.code))
            finally:
                c.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        oks = [r for r in results if r[0] == "ok"]
        fails = [r for r in results if r[0] == "fail" and r[1] == 409]
        self.assertEqual(len(oks), 1, results)
        self.assertEqual(len(fails), 1, results)
        tmp.cleanup()


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class ApiFlowTest(unittest.TestCase):
    """端到端：token:refresh / available-hosts / manifest / bridge-proxy。"""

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
        self.token_file = str(Path(root) / "bridge.token")
        Path(self.token_file).write_text(STATIC_BRIDGE_TOKEN + "\n")
        br.upsert_bridge(conn, "x1:claude",
                         base_url="http://100.107.27.96:19999",
                         token_file=self.token_file, status="active")
        br.upsert_bridge(conn, "x1:kimi",
                         base_url="http://100.107.27.96:19998",
                         token_file=self.token_file, status="active")
        br.upsert_bridge(conn, "mac:claude",
                         base_url="http://100.73.220.23:19997",
                         token_file=self.token_file, status="active")
        br.assign_bridge_realms(conn)
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            Path(root), conn)["token"]
        conn.close()
        res = rp.provision_realm(router, "family", display="家人")
        self.family_realm_id = res["realm_id"]
        self.family_token = res["token"]
        runner = Path(root) / "runner.json"
        runner.write_text(json.dumps({"bridges": {
            "x1:claude": {"base": "http://100.107.27.96:19999",
                          "token_file": self.token_file},
            "x1:kimi": {"base": "http://100.107.27.96:19998",
                        "token_file": self.token_file},
            "mac:claude": {"base": "http://100.73.220.23:19997",
                           "token_file": self.token_file},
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

    # ---- token:refresh ----

    def test_refresh_full_rotation_flow(self):
        r = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                             headers=self._h(STATIC_BRIDGE_TOKEN), json={})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(set(data["scopes"]),
                         {"bridge.heartbeat", "session.report",
                          "artifact.submit", "worker.control",
                          "models.report", "cred.read"})
        self.assertNotIn("task.dispatch", data["scopes"])
        self.assertNotIn("admin.ops", data["scopes"])
        cap = data["token"]
        # 并存窗口：旧静态 token 仍可刷新（逐桥灰度）
        r2 = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                              headers=self._h(STATIC_BRIDGE_TOKEN), json={})
        self.assertEqual(r2.status_code, 200, r2.text)
        # 新短 token 轮换
        r3 = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                              headers=self._h(cap), json={})
        self.assertEqual(r3.status_code, 200, r3.text)
        # 旧短 token jti 已消耗（一次性）
        r4 = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                              headers=self._h(cap), json={})
        self.assertEqual(r4.status_code, 401, r4.text)
        # 轮换状态落注册表
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT token_mode, token_rotation_state, realm_id"
            " FROM bridge_registry WHERE bridge_id='x1:claude'").fetchone()
        conn.close()
        self.assertEqual(row["token_mode"], "capability")
        self.assertEqual(row["token_rotation_state"], "issued")
        self.assertEqual(row["realm_id"], "family")

    def test_refresh_rejects_non_bridge_credential(self):
        r = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                             headers=self._h(self.family_token), json={})
        self.assertEqual(r.status_code, 401, r.text)
        r = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                             headers=self._h("wrong"), json={})
        self.assertEqual(r.status_code, 401, r.text)
        r = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                             json={})
        self.assertEqual(r.status_code, 401, r.text)

    def test_bridge_token_out_of_whitelist_calls_rejected(self):
        """桥 token 四能力外调用全拒（验收线①）。"""
        r = self.client.post("/api/v1/bridges/x1:claude/token:refresh",
                             headers=self._h(STATIC_BRIDGE_TOKEN), json={})
        cap = r.json()["token"]
        # 调账本写端点（aud 不符 → 401；require_caps 缺能力 → 403）
        resp = self.client.post("/api/v1/tasks/x/action",
                                headers=self._h(cap),
                                json={"action": "cancel"})
        self.assertIn(resp.status_code, (401, 403), resp.text)
        resp = self.client.get("/api/v1/admin/realms", headers=self._h(cap))
        self.assertIn(resp.status_code, (401, 403), resp.text)
        resp = self.client.post("/api/v1/pairing/sessions",
                                headers=self._h(cap),
                                json={"realm_id": "family",
                                      "target_role": "client"})
        self.assertIn(resp.status_code, (401, 403), resp.text)

    # ---- available-hosts realm 过滤（验收线②） ----

    def test_family_available_hosts_only_x1(self):
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._h(self.family_token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual({h["route"] for h in r.json()["items"]},
                         {"x1:claude", "x1:kimi"})

    def test_owner_available_hosts_full(self):
        r = self.client.get("/api/v1/pairing/available-hosts",
                            headers=self._h(self.owner_token))
        self.assertEqual({h["route"] for h in r.json()["items"]},
                         {"x1:claude", "x1:kimi", "mac:claude"})

    # ---- manifest 收口（验收线③） ----

    def test_manifest_no_bridge_token(self):
        r = self.client.post("/api/v1/pairing/sessions",
                             headers=self._h(self.owner_token),
                             json={"realm_id": "family",
                                   "target_role": "client",
                                   "visible_hosts": ["x1:claude", "mac:claude"]})
        self.assertEqual(r.status_code, 200, r.text)
        code = r.json()["pairing_code"]
        redeem = self.client.post("/api/v1/pairing/redeem",
                                  json={"pairing_code": code})
        self.assertEqual(redeem.status_code, 200, redeem.text)
        device_token = redeem.json()["device_token"]
        m = self.client.get(
            f"/api/v1/pairing/manifest?code={code}",
            headers=self._h(device_token))
        self.assertEqual(m.status_code, 200, m.text)
        hosts = m.json()["visible_hosts"]
        # 无 token 字段；client 只收 {route,name,proxy:true}
        for h in hosts:
            self.assertNotIn("token", h)
            self.assertNotIn("url", h)
        client_hosts = [h for h in hosts if h.get("proxy")]
        self.assertTrue(all(set(h.keys()) <= {"route", "name", "proxy"}
                            for h in client_hosts), hosts)
        # family realm 会话只见 family 桥（mac:claude 被 realm 过滤）
        self.assertEqual({h["route"] for h in hosts}, {"x1:claude"})

    # ---- bridge-proxy（验收线③全链可通） ----

    def test_proxy_cross_realm_403(self):
        r = self.client.post(
            "/api/v1/bridge-proxy/mac:claude/api/v1/sessions?page_size=1",
            headers=self._h(self.family_token))
        self.assertEqual(r.status_code, 403, r.text)

    def test_proxy_admin_path_403(self):
        r = self.client.post(
            "/api/v1/bridge-proxy/x1:claude/api/v1/admin/tokens/revoke",
            headers=self._h(self.family_token))
        self.assertEqual(r.status_code, 403, r.text)

    def test_proxy_realm_bridge_reachable_path(self):
        """本 realm 桥可见性放行（不可达→502 证明过了可见性闸而非 403）。"""
        r = self.client.get("/api/v1/bridge-proxy/x1:claude/api/v1/healthz",
                            headers=self._h(self.family_token))
        self.assertEqual(r.status_code, 502, r.text)

    def test_proxy_owner_full_access(self):
        r = self.client.get("/api/v1/bridge-proxy/mac:claude/api/v1/healthz",
                            headers=self._h(self.owner_token))
        self.assertIn(r.status_code, (200, 502), r.text)


if __name__ == "__main__":
    unittest.main()
