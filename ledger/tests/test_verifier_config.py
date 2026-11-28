"""RC-07a 测试：验收器 LLM 显式配置面。

- 单元：三级覆盖解析优先级（tier > gate > global > 内置默认）、无配置行为不变；
- 集成：改配置后 G2 llm 评判实际使用新模型（mock 网关验证模型名）；
- 审计：两次变更产生两条 events，diff 完整；
- 权限：无 token 调 PUT 返回 401；capability token 缺 admin.ops 返回 403；
- 护栏：日预算超 realm cash_budget 档位拒绝保存；
- 目录：网关拉取 + 300s 缓存 + 失败降级。
纯 stdlib unittest，pytest 亦可收集。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger import verifier_config as vc
from ledger.core import Ledger


class _MockGateway(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(
            self.headers.get("Content-Length", 0))) or b"{}")
        _MockGateway.seen.append({
            "path": self.path,
            "model": body.get("model"),
            "auth": bool(self.headers.get("Authorization")),
        })
        payload = json.dumps({"id": "resp-1", "model": body.get("model"),
                              "output_text": "VERDICT: PASS\nok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/v1/models":
            payload = json.dumps({"data": [
                {"id": "glm-5.3-flash", "owned_by": "zai"},
                {"id": "claude-sonnet-4-5", "owned_by": "anthropic"},
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


class VerifierConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-vc07a-test-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = {k: os.environ.get(k) for k in
                         ("LEDGER_DB", "LEDGER_REALM", "FREELLMAPI_API_KEY")}
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ.pop("LEDGER_REALM", None)
        os.environ["FREELLMAPI_API_KEY"] = "test-key"
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        vc.migrate_up(self.led.conn)
        vc._resolve_cache.clear()
        self.server = HTTPServer(("127.0.0.1", 0), _MockGateway)
        self.gateway_port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        _MockGateway.seen.clear()
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self.server.shutdown()
        self.led.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        vc._resolve_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _conn(self):
        import sqlite3
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        return conn

    _NO_AUTH = object()

    def _put(self, body, scope_path="global", headers=_NO_AUTH, **kwargs):
        if headers is self._NO_AUTH:
            headers = self._auth()
        return self.client.put(
            f"/api/v1/admin/verifier/config/{scope_path}",
            json=body, headers=headers, **kwargs)

    # ---------- 单元：三级覆盖优先级 ----------

    def test_no_config_resolves_builtin(self):
        conn = self._conn()
        try:
            cfg = vc.resolve(conn, "g2_judge")
        finally:
            conn.close()
        self.assertEqual(cfg["source"], "builtin")
        self.assertIsNone(cfg["model_id"])

    def test_priority_tier_over_gate_over_global(self):
        conn = self._conn()
        try:
            vc.put_override(conn, "global", model_id="m-global")
            cfg = vc.resolve(conn, "g2_judge")
            self.assertEqual((cfg["model_id"], cfg["source"]),
                             ("m-global", "global"))
            vc.put_override(conn, "gate", gate="g2_judge", model_id="m-gate")
            cfg = vc.resolve(conn, "g2_judge")
            self.assertEqual(cfg["model_id"], "m-gate")
            self.assertEqual(cfg["source"], "gate")
            # 其他 gate 不受 gate 覆盖影响
            cfg_other = vc.resolve(conn, "recovery_triage")
            self.assertEqual(cfg_other["model_id"], "m-global")
            vc.put_override(conn, "tier", gate="g2_judge",
                            risk_tier="high", model_id="m-tier-high")
            cfg_high = vc.resolve(conn, "g2_judge", risk_tier="high")
            self.assertEqual(cfg_high["model_id"], "m-tier-high")
            self.assertEqual(cfg_high["source"], "tier")
            cfg_low = vc.resolve(conn, "g2_judge", risk_tier="low")
            self.assertEqual(cfg_low["model_id"], "m-gate")
            # 版本递增不覆盖
            vc.put_override(conn, "gate", gate="g2_judge", model_id="m-gate2")
            versions = [r["version"] for r in conn.execute(
                "SELECT version FROM verifier_llm_config WHERE scope='gate'")]
            self.assertEqual(versions, [1, 2])
        finally:
            conn.close()

    def test_clear_override_returns_to_default(self):
        conn = self._conn()
        try:
            vc.put_override(conn, "global", model_id="m-global")
            old = vc.clear_override(conn, "global")
            self.assertEqual(old["model_id"], "m-global")
            self.assertEqual(vc.resolve(conn, "g2_judge")["source"],
                             "builtin")
            self.assertEqual(vc.clear_override(conn, "global"), None)
        finally:
            conn.close()

    # ---------- 集成：judge 实际使用新模型 ----------

    def test_judge_uses_new_model_via_config(self):
        self._put({"model_id": "glm-5.3-flash",
                   "gateway_url": f"http://127.0.0.1:{self.gateway_port}",
                   "timeout_s": 10})
        from ledger.model_provider import ModelResponse
        captured = {}

        class _StubProvider:
            name = "unwalled"

            def __init__(self, base_url=None, model=None):
                captured["base_url"] = base_url
                captured["model"] = model

            def complete(self, request):
                captured["timeout_s"] = request.timeout_s
                return ModelResponse(text="VERDICT: PASS\nok",
                                     provider="unwalled",
                                     resolved_model=captured["model"],
                                     request_id="r1")

        import ledger.model_provider as mp
        orig = mp.UnwalledProvider
        mp.UnwalledProvider = _StubProvider
        try:
            from ledger.verifier_config import complete_for_verifier
            resp = complete_for_verifier("g2_judge", "prompt", "high")
        finally:
            mp.UnwalledProvider = orig
        self.assertEqual(captured["model"], "glm-5.3-flash")
        self.assertEqual(captured["base_url"],
                         f"http://127.0.0.1:{self.gateway_port}")
        self.assertEqual(captured["timeout_s"], 10)
        self.assertIn("VERDICT: PASS", resp.text)
        self.assertEqual(resp.raw.get("verifier_config_source"), "global")

    def test_g2_judge_end_to_end_with_mock_gateway(self):
        """judge_mode=llm 走 GateRunner._g2，mock 网关收到配置的模型名。"""
        self._put({"model_id": "glm-5.3-flash",
                   "gateway_url": f"http://127.0.0.1:{self.gateway_port}"})
        from ledger.gates import GateRunner
        runner = GateRunner.__new__(GateRunner)
        runner.bridges = {}
        contract = {"prompt": "p", "judge_mode": "llm", "host": "mac",
                    "risk_tier": "high", "allowed_paths": [],
                    "forbidden_paths": [], "required_checks": []}
        runner.ssh = lambda *a, **k: (0, "diff --git a b\n+change")
        att = {"task_id": "t1"}
        rc, reply = runner._g2(att, None, contract)
        self.assertEqual(rc, 0)
        self.assertEqual(_MockGateway.seen[-1]["model"], "glm-5.3-flash")
        self.assertTrue(_MockGateway.seen[-1]["auth"])
        self.assertEqual(runner._last_g2_model_meta["resolved_model"],
                         "glm-5.3-flash")

    # ---------- 审计 ----------

    def test_audit_events_with_diff(self):
        self._put({"model_id": "m1", "daily_budget_usd": 3.0})
        self._put({"model_id": "m2", "daily_budget_usd": 4.0})
        resp = self.client.get("/api/v1/admin/verifier/config/history",
                               headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        items = resp.json()["items"]
        self.assertEqual(len(items), 2)
        diff = items[0]["payload"]["diff"]
        self.assertEqual(diff["model_id"], {"old": "m1", "new": "m2"})
        self.assertEqual(diff["daily_budget_usd"],
                         {"old": 3.0, "new": 4.0})
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT aggregate_type, aggregate_id FROM events"
                " WHERE aggregate_type='verifier_config'").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["aggregate_id"].startswith("default:global"))

    # ---------- 权限 ----------

    def test_put_without_token_401(self):
        resp = self._put({"model_id": "m"}, headers={})
        self.assertEqual(resp.status_code, 401)

    def test_put_without_admin_ops_403(self):
        conn = self._conn()
        try:
            grant = ledger_auth.create_grant(
                conn, principal_id="op", principal_type="dispatcher",
                capability=["task.dispatch"], ttl_days=1)
            conn.commit()
        finally:
            conn.close()
        token = ledger_auth.issue_capability_token(self.led.conn,
                                                   grant["grant_id"])
        resp = self._put({"model_id": "m"},
                         headers={"Authorization": "Bearer " + token})
        self.assertEqual(resp.status_code, 403)

    def _auth(self):
        result = ledger_auth.ensure_dispatcher_token(Path(self.tmp),
                                                     self.led.conn)
        token = result.get("token") or (Path(self.tmp)
                                        / "dispatcher.token").read_text()
        return {"Authorization": "Bearer " + token.strip()}

    # ---------- 成本护栏 ----------

    def test_daily_budget_over_cash_budget_rejected(self):
        conn = self._conn()
        try:
            ledger_auth.create_grant(conn, principal_id="owner-x",
                                     principal_type="owner",
                                     capability=["admin.ops"], ttl_days=1,
                                     constraints={"cash_budget_usd": 5.0})
            conn.commit()
        finally:
            conn.close()
        resp = self._put({"model_id": "m", "daily_budget_usd": 10.0})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("cash_budget", resp.text)
        conn = self._conn()
        try:
            n = conn.execute("SELECT COUNT(*) c FROM verifier_llm_config"
                             ).fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(n, 0)

    # ---------- 模型目录 ----------

    def test_model_catalog_fetch_and_cache(self):
        resp = self.client.get(
            "/api/v1/admin/models"
            f"?gateway_url=http://127.0.0.1:{self.gateway_port}&force=true",
            headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        ids = [i["id"] for i in resp.json()["items"]]
        self.assertIn("glm-5.3-flash", ids)
        self.assertFalse(resp.json()["stale"])
        # 缓存命中：网关地址换坏值也返回缓存
        resp2 = self.client.get(
            "/api/v1/admin/models?gateway_url=http://127.0.0.1:1",
            headers=self._auth())
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json()["cached"])
        self.assertFalse(resp2.json()["stale"])

    def test_model_catalog_degrades_to_last_cache(self):
        resp = self.client.get(
            "/api/v1/admin/models"
            f"?gateway_url=http://127.0.0.1:{self.gateway_port}&force=true",
            headers=self._auth())
        self.assertTrue(resp.json()["items"])
        vc._catalog_cache["fetched_at"] = 0.0  # 缓存过期
        resp2 = self.client.get(
            "/api/v1/admin/models?gateway_url=http://127.0.0.1:1",
            headers=self._auth())
        self.assertTrue(resp2.json()["stale"])
        self.assertEqual(len(resp2.json()["items"]),
                         len(resp.json()["items"]))

    # ---------- API 三级展开 / DELETE ----------

    def test_get_config_expansion_and_delete(self):
        self._put({"model_id": "m-global"})
        self._put({"model_id": "m-gate", "gateway_url": "http://g"},
                  scope_path="gate/g2_judge")
        self._put({"model_id": "m-high"}, scope_path="tier/g2_judge/high")
        resp = self.client.get("/api/v1/admin/verifier/config",
                               headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["layers"]["global"]["model_id"], "m-global")
        self.assertEqual(data["layers"]["gate"]["g2_judge"]["model_id"],
                         "m-gate")
        self.assertEqual(
            data["layers"]["tier"]["g2_judge"]["high"]["model_id"], "m-high")
        self.assertEqual(data["resolved"]["g2_judge"]["tier"]["high"]
                         ["model_id"], "m-high")
        self.assertEqual(data["resolved"]["g2_judge"]["tier"]["low"]
                         ["model_id"], "m-gate")
        resp = self.client.delete("/api/v1/admin/verifier/config/tier"
                                  "/g2_judge/high", headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["cleared"])
        conn = self._conn()
        try:
            cfg = vc.resolve(conn, "g2_judge", "high")
        finally:
            conn.close()
        self.assertEqual(cfg["model_id"], "m-gate")

    def test_invalid_gate_400(self):
        resp = self._put({"model_id": "m"}, scope_path="gate/nope")
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
