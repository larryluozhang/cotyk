"""桥能力上报端点鉴权打通（2026-12-01 实证根因修复）回归测试。

根因：POST /api/v1/runners/{runner_id}/model-capabilities 走通用
_authenticate，只认 dispatcher token 与账本 audience capability token；
桥短 token（aud=cotyk-bridge）两边都过不了 → 全网桥从未上报成功，
24h TTL 后能力行全 stale，OPEN 模式下模型从选择器消失。

覆盖（合同验收线）：
1. 桥 token 正例：合法桥 token 上报本 runner → 200，last_seen_at 刷新、
   stale 行回 active、catalog declared 行写入；
2. 反例：桥 token 报别的 runner_id → 403；无 models.report scope 的旧
   4-scope 桥 token → 401（文案含 missing scope，不静默）；账本
   audience capability token 不再享受 _authenticate 旧 200 放行——
   走桥上报路径必须持桥 token（aud 隔离终态）或 dispatcher token；
3. dispatcher token 代报任意 runner → 200（回归，管理员可代报）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest tests/test_model_capabilities_bridge_auth.py -q
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None

from ledger import auth as ledger_auth  # noqa: E402
from ledger import bridge_registry as br  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402

BRIDGE_ROUTE = "mac:codex"
OTHER_ROUTE = "mac:kimi"
STATIC_BRIDGE_TOKEN = "brg_static_model_report_test"


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class BridgeCapabilityReportAuthTest(unittest.TestCase):
    """POST /runners/{runner_id}/model-capabilities 桥感知鉴权。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.old_env = {}
        for k in ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH",
                  "LEDGER_SIGNING_KEY", "LEDGER_DATA_DIR",
                  "LEDGER_BRIDGE_URL_PORTS"):
            self.old_env[k] = os.environ.get(k)
        os.environ.update(LEDGER_DATA_ROOT=root, LEDGER_API_AUTH="1",
                          LEDGER_SIGNING_KEY=str(Path(root) / "sign.key"),
                          LEDGER_DATA_DIR=root,
                          LEDGER_BRIDGE_URL_PORTS="19990-19999")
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
        br.upsert_bridge(conn, BRIDGE_ROUTE,
                         base_url="http://100.73.220.23:19997",
                         token_file=self.token_file, status="active")
        br.upsert_bridge(conn, OTHER_ROUTE,
                         base_url="http://100.73.220.23:19996",
                         token_file=self.token_file, status="active")
        self.owner_token = ledger_auth.ensure_dispatcher_token(
            Path(root), conn)["token"]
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

    @staticmethod
    def _h(token):
        return {"Authorization": "Bearer " + token}

    def _bridge_token(self, route=BRIDGE_ROUTE):
        """经 token:refresh 全链签桥短 token（含 grant 自动重签路径）。"""
        r = self.client.post(f"/api/v1/bridges/{route}/token:refresh",
                             headers=self._h(STATIC_BRIDGE_TOKEN), json={})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["token"]

    def _legacy_bridge_token(self, route=BRIDGE_ROUTE):
        """旧 4-scope 桥 token（未含 models.report，模拟未升级旧桥）。"""
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            grant = ledger_auth.create_grant(
                conn, principal_id=f"bridge:{route}",
                principal_type="bridge_host",
                capability=["bridge.heartbeat", "session.report",
                            "artifact.submit", "worker.control"],
                issuer_principal_id="owner",
                resource_scope={"bridge_id": route})
            return ledger_auth.issue_bridge_capability_token(
                conn, grant["grant_id"])
        finally:
            conn.close()

    def _cap_rows(self, runner_id):
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM runner_model_capabilities WHERE runner_id=?",
                (runner_id,)).fetchall()]
        finally:
            conn.close()

    # ---------- 正例：桥 token 上报本 runner ----------

    def test_bridge_token_reports_own_runner(self):
        token = self._bridge_token()
        r = self.client.post(
            f"/api/v1/runners/{BRIDGE_ROUTE}/model-capabilities",
            headers=self._h(token),
            json={"models": [{"model_id": "auto:codex", "available": True,
                              "source": "declared"}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        rows = self._cap_rows(BRIDGE_ROUTE)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "active")
        self.assertTrue(rows[0]["last_seen_at"])
        # catalog declared 行写入（能力发现 ≠ 权限授予）
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            cat = conn.execute(
                "SELECT source FROM model_catalog WHERE model_key=?",
                ("codex:auto:codex",)).fetchone()
            self.assertIsNotNone(cat)
            self.assertEqual(cat["source"], "declared")
            grants = conn.execute(
                "SELECT COUNT(*) c FROM realm_model_grants").fetchone()["c"]
            self.assertEqual(grants, 0, "能力上报永不写 grants")
        finally:
            conn.close()

    def test_bridge_token_report_refreshes_stale_back_to_active(self):
        token = self._bridge_token()
        r = self.client.post(
            f"/api/v1/runners/{BRIDGE_ROUTE}/model-capabilities",
            headers=self._h(token),
            json={"models": [{"model_id": "auto:codex", "available": True}]})
        self.assertEqual(r.status_code, 200, r.text)
        # 人工置 stale + 旧 last_seen_at（模拟 24h TTL 后桥下线态）
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        conn = sqlite3.connect(self.default_db)
        conn.execute(
            "UPDATE runner_model_capabilities SET status='stale',"
            " last_seen_at=? WHERE runner_id=?", (old, BRIDGE_ROUTE))
        conn.commit()
        conn.close()
        # 桥恢复上报 → 回 active，last_seen_at 刷新
        r2 = self.client.post(
            f"/api/v1/runners/{BRIDGE_ROUTE}/model-capabilities",
            headers=self._h(token),
            json={"models": [{"model_id": "auto:codex", "available": True}]})
        self.assertEqual(r2.status_code, 200, r2.text)
        rows = self._cap_rows(BRIDGE_ROUTE)
        self.assertEqual(rows[0]["status"], "active")
        self.assertGreater(rows[0]["last_seen_at"], old)

    # ---------- 反例 ----------

    def test_bridge_token_cannot_report_other_runner(self):
        token = self._bridge_token(BRIDGE_ROUTE)
        r = self.client.post(
            f"/api/v1/runners/{OTHER_ROUTE}/model-capabilities",
            headers=self._h(token),
            json={"models": [{"model_id": "kimi-k2", "available": True}]})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(self._cap_rows(OTHER_ROUTE), [])

    def test_legacy_four_scope_bridge_token_rejected_with_missing_scope(self):
        token = self._legacy_bridge_token()
        r = self.client.post(
            f"/api/v1/runners/{BRIDGE_ROUTE}/model-capabilities",
            headers=self._h(token),
            json={"models": [{"model_id": "auto:codex", "available": True}]})
        self.assertEqual(r.status_code, 401, r.text)
        self.assertIn("missing scope", r.json()["detail"])
        self.assertIn("models.report", r.json()["detail"])

    def test_ledger_audience_capability_token_rejected(self):
        # 账本 audience capability token 不能冒充桥凭证走桥路径：
        # _authenticate 通用路径通过后，端点要求 token_kind 为
        # dispatcher（代报）或 bridge_capability（自上报）——账本
        # capability token（token_kind='capability'）一律 401。
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            grant = ledger_auth.create_grant(
                conn, principal_id="dispatcher:test-ledger-token",
                principal_type="dispatcher",
                capability=["task.dispatch"], issuer_principal_id="owner")
            ledger_tok = ledger_auth.issue_capability_token(
                conn, grant["grant_id"])
        finally:
            conn.close()
        r = self.client.post(
            f"/api/v1/runners/{BRIDGE_ROUTE}/model-capabilities",
            headers=self._h(ledger_tok),
            json={"models": [{"model_id": "auto:codex", "available": True}]})
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(self._cap_rows(BRIDGE_ROUTE), [])

    def test_no_token_rejected(self):
        r = self.client.post(
            f"/api/v1/runners/{BRIDGE_ROUTE}/model-capabilities",
            json={"models": [{"model_id": "auto:codex"}]})
        self.assertEqual(r.status_code, 401, r.text)

    # ---------- 回归：dispatcher token 代报任意 runner ----------

    def test_dispatcher_token_reports_any_runner(self):
        for route in (BRIDGE_ROUTE, OTHER_ROUTE):
            r = self.client.post(
                f"/api/v1/runners/{route}/model-capabilities",
                headers=self._h(self.owner_token),
                json={"models": [{"model_id": "m-" + route,
                                  "available": True}]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(len(self._cap_rows(route)), 1)

    # ---------- grant 自动重签（4→5 scope 无迁移） ----------

    def test_refresh_resigns_five_scope_grant(self):
        self._legacy_bridge_token()  # 造旧 4-scope grant 存活场景
        token = self._bridge_token()
        body = json.loads(__import__("base64").urlsafe_b64decode(
            token.split(".")[1] + "=" * (-len(token.split(".")[1]) % 4)))
        self.assertIn("models.report", body["scopes"])
        self.assertEqual(set(body["scopes"]),
                         set(ledger_auth.BRIDGE_CAPABILITY_WHITELIST))

    # ---------- GET /model-pool 桥短 token 可读（2026-12-12 实证修复） ----------

    def test_bridge_token_can_read_model_pool(self):
        """桥发 turn 前要用本 realm 白名单校验模型；/model-pool 此前只认
        账本 audience token，桥短 token 一律 401 → 桥侧策略缓存永远为空，
        授予/Deny 在发送路径上形同虚设。"""
        from ledger import model_pool as mp
        backend = BRIDGE_ROUTE.split(":", 1)[1]
        conn = sqlite3.connect(self.default_db)
        conn.row_factory = sqlite3.Row
        try:
            mp.upsert_catalog(conn, f"{backend}:m-ok", source="manual")
            mp.upsert_catalog(conn, f"{backend}:m-bad", source="manual")
            mp.set_grant(conn, f"{backend}:m-ok",
                         decision="allow", enabled=True, granted_by="test")
            mp.set_grant(conn, f"{backend}:m-bad",
                         decision="deny", enabled=True, granted_by="test")
            conn.commit()
        finally:
            conn.close()
        token = self._bridge_token()
        r = self.client.get("/api/v1/model-pool?backend=" + backend,
                            headers=self._h(token))
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()["data"]
        keys = {g["model_key"] for g in data["grants"]}
        self.assertIn(f"{backend}:m-ok", keys)
        self.assertIn(f"{backend}:m-bad", keys)
        ids = {m["model_id"] for m in data["models"]}
        self.assertIn("m-ok", ids)
        self.assertNotIn("m-bad", ids, "Deny 项不应出现在可用清单")

    def test_model_pool_still_rejects_no_token(self):
        r = self.client.get("/api/v1/model-pool")
        self.assertEqual(r.status_code, 401, r.text)

    def test_model_pool_still_accepts_dispatcher_token(self):
        r = self.client.get("/api/v1/model-pool",
                            headers=self._h(self.owner_token))
        self.assertEqual(r.status_code, 200, r.text)


if __name__ == "__main__":
    unittest.main()
