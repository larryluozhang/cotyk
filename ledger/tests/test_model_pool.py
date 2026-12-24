"""模型池三层分离单测（2026-11-30 产品化设计定稿验收项）。

覆盖：三层 schema 迁移+存量平移幂等、策略三态（OPEN 零 grant 放行 /
ALLOWLIST 白名单 / 显式 Deny 拒）、Deny 不被能力上报复活、
validate_model_request 全参数（合同 backend/桥能力/CLI 默认
解析）、model_key 组合只在服务端、requested/resolved 记录、管理端点、
family realm 隔离。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _auth_off(tc):
    """测试开关：auth-disabled 全放行（用例级，tearDown 恢复，不污染会话）。"""
    old = os.environ.get("LEDGER_API_AUTH")
    os.environ["LEDGER_API_AUTH"] = "0"
    def _restore():
        if old is None:
            os.environ.pop("LEDGER_API_AUTH", None)
        else:
            os.environ["LEDGER_API_AUTH"] = old
    tc.addCleanup(_restore)


def _ledger(db_path):
    from ledger.core import Ledger
    return Ledger(db_path)


class ModelPoolV2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["LEDGER_DATA_ROOT"] = self.tmp
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["LEDGER_DB"] = self.db_path
        from ledger import model_pool as mp
        self.mp = mp
        self.L = _ledger(self.db_path)
        self.conn = self.L.conn
        _auth_off(self)

    def tearDown(self):
        try:
            self.L.close()
        except Exception:
            pass
        os.environ.pop("LEDGER_DATA_ROOT", None)
        os.environ.pop("LEDGER_DB", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 三层 schema：新装零种子 ----------

    def test_migrate_creates_tables_no_seed(self):
        for table in ("model_catalog", "realm_model_policies",
                      "realm_model_grants", "runner_model_capabilities"):
            row = self.conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name=?",
                (table,)).fetchone()
            self.assertEqual(row[0], 1, table)
        # 新装零种子：catalog 空
        n = self.conn.execute("SELECT COUNT(*) c FROM model_catalog"
                              ).fetchone()["c"]
        self.assertEqual(n, 0)
        # 策略默认 open
        self.assertEqual(self.mp.get_policy(self.conn)["mode"], "open")

    def test_model_key_composition_server_side(self):
        key = self.mp.make_model_key("claude", "sonnet")
        self.assertEqual(key, "claude:sonnet")
        self.assertEqual(self.mp.split_model_key(key), ("claude", "sonnet"))

    # ---------- 策略三态 ----------

    def test_open_mode_zero_grants_allows_any_model(self):
        # OPEN 零 grant：显式模型放行
        self.assertEqual(self.mp.validate_model_request(
            self.conn, task_contract={"backend": "claude"},
            requested_model="sonnet"), "sonnet")

    def test_allowlist_mode_whitelist_enforced(self):
        self.mp.set_policy_mode(self.conn, "allowlist", actor_id="t")
        self.mp.upsert_catalog(self.conn, "claude:sonnet")
        # 未授权 → 拒
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="sonnet")
        # 授权后放行
        self.mp.set_grant(self.conn, "claude:sonnet", decision="allow",
                          enabled=True, granted_by="t")
        self.assertEqual(self.mp.validate_model_request(
            self.conn, task_contract={"backend": "claude"},
            requested_model="sonnet"), "sonnet")

    def test_allowlist_zero_enabled_denies_all(self):
        self.mp.set_policy_mode(self.conn, "allowlist", actor_id="t")
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="sonnet")

    def test_explicit_deny_beats_open_mode(self):
        # OPEN 模式下显式 Deny 仍拒（优先级：Deny > Allow > Default）
        self.mp.upsert_catalog(self.conn, "claude:opus")
        self.mp.set_grant(self.conn, "claude:opus", decision="deny",
                          enabled=True, granted_by="t")
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="opus")

    def test_admin_regrant_overrides_deny(self):
        self.mp.upsert_catalog(self.conn, "claude:opus")
        self.mp.set_grant(self.conn, "claude:opus", decision="deny",
                          enabled=True, granted_by="t")
        # 管理员再授权可覆盖 Deny
        self.mp.set_grant(self.conn, "claude:opus", decision="allow",
                          enabled=True, granted_by="admin")
        self.assertEqual(self.mp.validate_model_request(
            self.conn, task_contract={"backend": "claude"},
            requested_model="opus"), "opus")

    # ---------- Deny 不被能力上报复活 ----------

    def test_capability_report_never_revives_deny(self):
        self.mp.upsert_catalog(self.conn, "claude:opus")
        self.mp.set_grant(self.conn, "claude:opus", decision="deny",
                          enabled=True, granted_by="t")
        # 桥上报同模型：只写能力表+catalog，grants 不动
        self.mp.record_runner_capabilities(
            self.conn, "mac:claude",
            [{"model_id": "opus", "available": True, "source": "declared"}])
        row = self.conn.execute(
            "SELECT decision FROM realm_model_grants WHERE model_key=?",
            ("claude:opus",)).fetchone()
        self.assertEqual(row["decision"], "deny")
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="opus")

    def test_capability_report_writes_catalog_not_grants(self):
        self.mp.record_runner_capabilities(
            self.conn, "mac:codex",
            [{"model_id": "gpt-x", "available": True, "source": "declared"}])
        cat = self.conn.execute(
            "SELECT model_key, source FROM model_catalog").fetchall()
        self.assertEqual([dict(r) for r in cat],
                         [{"model_key": "codex:gpt-x", "source": "declared"}])
        grants = self.conn.execute(
            "SELECT COUNT(*) c FROM realm_model_grants").fetchone()["c"]
        self.assertEqual(grants, 0)  # 能力发现 ≠ 权限授予

    # ---------- 统一校验全参数 ----------

    def test_backend_comes_from_contract_not_client(self):
        # 客户端传 model="codex:gpt-x" 也无法跨 backend：key 按合同 backend 组合
        self.mp.set_policy_mode(self.conn, "allowlist", actor_id="t")
        self.mp.upsert_catalog(self.conn, "claude:gpt-x")
        self.mp.set_grant(self.conn, "claude:gpt-x", decision="allow",
                          enabled=True, granted_by="t")
        # 合同 backend=codex：claude:gpt-x 的授权不适用
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "codex"},
                requested_model="gpt-x")

    def test_bridge_capability_unknown_allows(self):
        # 能力未知=放行（宽松期保留）
        self.assertEqual(self.mp.validate_model_request(
            self.conn, task_contract={"backend": "claude"},
            requested_model="sonnet", execution_target="mac:claude"),
            "sonnet")

    def test_bridge_capability_reported_unavailable_denies(self):
        self.mp.record_runner_capabilities(
            self.conn, "mac:claude",
            [{"model_id": "sonnet", "available": False, "source": "probed"}])
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="sonnet", execution_target="mac:claude")

    def test_null_model_open_mode_allows(self):
        # model=null（CLI Default）：OPEN 放行
        self.assertEqual(self.mp.validate_model_request(
            self.conn, task_contract={"backend": "claude"},
            requested_model=""), "")

    def test_null_model_allowlist_unresolvable_default_denied(self):
        # ALLOWLIST 下 CLI 默认解析不出 = UNKNOWN 不默认放行（评审 P1-3）
        self.mp.set_policy_mode(self.conn, "allowlist", actor_id="t")
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="", cli_default_model="")

    def test_null_model_allowlist_default_not_whitelisted_denied(self):
        self.mp.set_policy_mode(self.conn, "allowlist", actor_id="t")
        self.mp.upsert_catalog(self.conn, "claude:sonnet")
        self.mp.set_grant(self.conn, "claude:sonnet", decision="allow",
                          enabled=True, granted_by="t")
        # CLI 默认解析为 opus（不在白名单）→ 拒
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="", cli_default_model="opus")
        # CLI 默认解析为 sonnet（在白名单）→ 放行
        self.assertEqual(self.mp.validate_model_request(
            self.conn, task_contract={"backend": "claude"},
            requested_model="", cli_default_model="sonnet"), "sonnet")

    # ---------- 存量迁移（显式映射，幂等可重跑） ----------

    def _make_legacy_db(self, path):
        """构造 v0.9.0 旧 schema 存量库。"""
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("""
        CREATE TABLE model_catalog (
          model_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
          cost_tier TEXT NOT NULL DEFAULT 'unknown',
          status TEXT NOT NULL DEFAULT 'active',
          replacement_model_id TEXT, created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL)""")
        conn.execute("""
        CREATE TABLE realm_model_grants (
          realm_id TEXT NOT NULL, model_id TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1,
          granted_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
          PRIMARY KEY (realm_id, model_id))""")
        now = "2026-11-30T00:00:00+00:00"
        for mid in ("auto:codex", "auto:claude", "glm-5.3-flash",
                    "kimi-for-coding", "mystery-route"):
            conn.execute(
                "INSERT INTO model_catalog VALUES (?,?,?,'active',NULL,?,?)",
                (mid, mid, "high", now, now))
        for mid in ("auto:codex", "auto:claude", "glm-5.3-flash",
                    "kimi-for-coding"):
            conn.execute(
                "INSERT INTO realm_model_grants VALUES ('default',?,1,'seed',?)",
                (mid, now))
        conn.commit()
        conn.close()

    def test_legacy_migration_explicit_mapping_idempotent(self):
        legacy_db = os.path.join(self.tmp, "legacy.db")
        self._make_legacy_db(legacy_db)
        # 第一次迁移
        L1 = _ledger(legacy_db)
        rows = {r["model_key"]: r["source"] for r in L1.conn.execute(
            "SELECT model_key, source FROM model_catalog").fetchall()}
        # 4 条 unwalled 路由显式映射
        self.assertEqual(rows.get("codex:auto:codex"), "legacy-migrated")
        self.assertEqual(rows.get("claude:auto:claude"), "legacy-migrated")
        self.assertEqual(rows.get("codex:glm-5.3-flash"), "legacy-migrated")
        self.assertEqual(rows.get("kimi:kimi-for-coding"), "legacy-migrated")
        # 语义不明旧行标 legacy 不自动转授权
        self.assertEqual(rows.get("legacy:mystery-route"), "legacy")
        self.assertIsNone(L1.conn.execute(
            "SELECT 1 FROM realm_model_grants"
            " WHERE model_key LIKE 'legacy:%'", ()).fetchone())
        # grants 平移到新 model_key
        granted = {r["model_key"] for r in L1.conn.execute(
            "SELECT model_key FROM realm_model_grants"
            " WHERE decision='allow'").fetchall()}
        self.assertEqual(granted, {"codex:auto:codex", "claude:auto:claude",
                                   "codex:glm-5.3-flash",
                                   "kimi:kimi-for-coding"})
        # 第二次迁移幂等：不重复、不重置
        L1.close()
        L2 = _ledger(legacy_db)
        n = L2.conn.execute("SELECT COUNT(*) c FROM model_catalog"
                            ).fetchone()["c"]
        self.assertEqual(n, 5)
        g = L2.conn.execute("SELECT COUNT(*) c FROM realm_model_grants"
                            ).fetchone()["c"]
        self.assertEqual(g, 4)
        L2.close()

    # ---------- requested/resolved 记录 ----------

    def test_attempt_records_requested_and_resolved_model(self):
        tid = self.L.create_task(
            "t", json.dumps({"repo": "/r", "prompt": "p",
                             "backend": "claude", "model": "sonnet"}))
        aid = self.L.create_attempt(tid, backend="claude",
                                    requested_model="sonnet",
                                    resolved_model="sonnet")
        att = self.L.get_attempt(aid)
        self.assertEqual(att["requested_model"], "sonnet")
        self.assertEqual(att["resolved_model"], "sonnet")
        # 历史任务不重写：旧 attempt 两列为 NULL
        self.L.transition_attempt(aid, "launching", actor_type="test")
        self.L.transition_attempt(aid, "running", actor_type="test")
        self.L.transition_attempt(aid, "completed", actor_type="test")
        aid2 = self.L.create_attempt(tid, backend="claude")
        att2 = self.L.get_attempt(aid2)
        self.assertIsNone(att2["requested_model"])

    # ---------- GET /model-pool 响应扩展 ----------

    def _client(self):
        from fastapi.testclient import TestClient
        from ledger.api import create_app
        return TestClient(create_app())

    def test_model_pool_endpoint_dual_envelope(self):
        self.mp.upsert_catalog(self.conn, "claude:sonnet",
                               display_name="Sonnet", cost_tier="high")
        self.conn.commit()
        resp = self._client().get("/api/v1/model-pool")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # 旧格式保留（backend 为 2026-12-02 增量字段；routable_scope 为
        # 2026-12-07 增量字段：客户端旧版忽略，新版区分网关别名/原生真名）
        self.assertEqual(data["models"],
                         [{"model_id": "sonnet", "display_name": "Sonnet",
                           "cost_tier": "high", "backend": "claude",
                           "routable_scope": "both",
                           "template_available": False}])
        # models[] 每条 backend 与 model_keys[]（model_key 前缀）同源一致
        self.assertEqual(
            [m["backend"] for m in data["models"]],
            [k["backend"] for k in data["model_keys"]])
        # 新格式：policy + grants + model_keys
        self.assertEqual(data["policy_mode"], "open")
        self.assertIn("policy_version", data)
        self.assertEqual(data["model_keys"][0]["model_key"], "claude:sonnet")
        self.assertIn("grants", data)
        # realm_id 声明与库不符 → 403
        bad = self._client().get("/api/v1/model-pool?realm_id=other")
        self.assertEqual(bad.status_code, 403)

    def test_model_pool_legacy_row_backend_unknown(self):
        """无 model_key 前缀的旧行（legacy 平移残留）backend 落
        "unknown"，端点不崩、不混显其它后端。"""
        self.conn.execute(
            "INSERT INTO model_catalog"
            " (model_key, backend, model_id, display_name, cost_tier,"
            "  source, created_at) VALUES ('legacy-nokey', '',"
            " 'legacy-nokey', 'Legacy', 'unknown', 'legacy', '2026-01-01')")
        self.conn.commit()
        resp = self._client().get("/api/v1/model-pool")
        self.assertEqual(resp.status_code, 200)
        models = {m["model_id"]: m for m in resp.json()["models"]}
        self.assertEqual(models["legacy-nokey"]["backend"], "unknown")
        # model_keys[] 新格式行为不变（既有 split_model_key 语义：空前缀）
        keys = {k["model_key"]: k for k in resp.json()["model_keys"]}
        self.assertEqual(keys["legacy-nokey"]["backend"], "")

    # ---------- 管理端点 ----------

    def test_admin_policy_and_grant_flow(self):
        c = self._client()
        # 切策略
        resp = c.post("/api/v1/admin/model-policy",
                      json={"realm_id": "default", "mode": "allowlist"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["policy"]["mode"], "allowlist")
        # 入池 + 授权
        c.post("/api/v1/admin/model-catalog",
               json={"model_key": "claude:sonnet", "display_name": "Sonnet"})
        grant = c.post("/api/v1/admin/model-grants", json={
            "realm_id": "default", "model_key": "claude:sonnet",
            "decision": "allow", "enabled": True})
        self.assertEqual(grant.status_code, 200, grant.text)
        keys = {m["model_key"] for m in c.get(
            "/api/v1/model-pool").json()["model_keys"]}
        self.assertIn("claude:sonnet", keys)
        # Deny 后从选择器消失
        c.post("/api/v1/admin/model-grants", json={
            "realm_id": "default", "model_key": "claude:sonnet",
            "decision": "deny", "enabled": True})
        keys = {m["model_key"] for m in c.get(
            "/api/v1/model-pool").json()["model_keys"]}
        self.assertNotIn("claude:sonnet", keys)
        # 审计事件
        types = {r["event_type"] for r in self.conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='model_pool'"
            ).fetchall()}
        self.assertIn("MODEL_POLICY_MODE", types)
        self.assertIn("MODEL_GRANTED", types)

    def test_realm_admin_toggle_cannot_add_rows(self):
        self.mp.upsert_catalog(self.conn, "claude:sonnet")
        self.mp.set_grant(self.conn, "claude:sonnet", decision="allow",
                          enabled=True, granted_by="t")
        self.conn.commit()
        c = self._client()
        ok = c.post("/api/v1/model-grants/claude:sonnet/toggle",
                    json={"enabled": False})
        self.assertEqual(ok.status_code, 200)
        # 未授予行：404（不能新增行——委托不扩权）
        missing = c.post("/api/v1/model-grants/claude:absent/toggle",
                         json={"enabled": True})
        self.assertEqual(missing.status_code, 404)

    def test_runner_capabilities_endpoint_writes_no_grants(self):
        resp = self._client().post(
            "/api/v1/runners/mac:codex/model-capabilities", json={
                "models": [{"model_id": "gpt-x", "available": True,
                            "source": "declared"}]})
        self.assertEqual(resp.status_code, 200, resp.text)
        caps = self.mp.runner_capabilities(self.conn, "mac:codex")
        self.assertEqual(caps[0]["model_id"], "gpt-x")
        grants = self.conn.execute(
            "SELECT COUNT(*) c FROM realm_model_grants").fetchone()["c"]
        self.assertEqual(grants, 0)

    def test_discovered_routes_sync_not_auto_pooled(self):
        c = self._client()
        fake = {"items": [{"id": "new-gw-route"}],
                "cached": False, "stale": False, "fetched_at": 1.0}
        with mock.patch("ledger.verifier_config.fetch_model_catalog",
                        return_value=fake):
            resp = c.post("/api/v1/admin/model-routes/sync")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("new-gw-route", resp.json()["discovered"])
        # discovered 不自动入池
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM model_catalog WHERE model_key LIKE '%new-gw-route%'"
            ).fetchone())

    # ---------- family realm 隔离 ----------

    def test_family_realm_isolated_policy(self):
        fam = os.path.join(self.tmp, "family.db")
        fam_conn = sqlite3.connect(fam)
        fam_conn.row_factory = sqlite3.Row
        fam_conn.execute(
            "CREATE TABLE realm_state (realm_id TEXT, realm_epoch INTEGER)")
        fam_conn.execute("INSERT INTO realm_state VALUES ('family', 1)")
        fam_conn.commit()
        fam_conn.close()
        fam_ledger = _ledger(fam)
        try:
            # family 库独立：default 库的授权不影响 family
            self.mp.set_policy_mode(self.conn, "allowlist", actor_id="t")
            self.mp.upsert_catalog(self.conn, "claude:sonnet")
            self.mp.set_grant(self.conn, "claude:sonnet", decision="allow",
                              enabled=True, granted_by="t")
            # family 默认 open（互不影响）
            self.assertEqual(
                self.mp.get_policy(fam_ledger.conn)["mode"], "open")
            self.assertEqual(
                self.mp.validate_model_request(
                    fam_ledger.conn,
                    task_contract={"backend": "claude"},
                    requested_model="anything"), "anything")
        finally:
            fam_ledger.close()


class AdminPoolViewsTest(unittest.TestCase):
    """管理台模型池四视图端点（2026-11-30 ChatGPT 评审：目录/能力/授权
    三视图 + 策略模式）：policy 读写、catalog 按 realm 读、capabilities
    全量只读、grants 决策矩阵三态写/清。全部 global_admin_only。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["LEDGER_DATA_ROOT"] = self.tmp
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["LEDGER_DB"] = self.db_path
        from ledger import model_pool as mp
        self.mp = mp
        self.L = _ledger(self.db_path)
        self.conn = self.L.conn
        _auth_off(self)

    def tearDown(self):
        try:
            self.L.close()
        except Exception:
            pass
        os.environ.pop("LEDGER_DATA_ROOT", None)
        os.environ.pop("LEDGER_DB", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _client(self):
        from fastapi.testclient import TestClient
        from ledger.api import create_app
        return TestClient(create_app())

    # ---------- Policy 视图 ----------

    def test_policy_read_default_then_version_bump(self):
        c = self._client()
        resp = c.get("/api/v1/admin/model-policy")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["policy"]["mode"], "open")
        self.assertEqual(resp.json()["policy"]["version"], 0)  # 未初始化哨兵
        c.post("/api/v1/admin/model-policy",
               json={"realm_id": "default", "mode": "allowlist"})
        policy = c.get("/api/v1/admin/model-policy").json()["policy"]
        self.assertEqual(policy["mode"], "allowlist")
        self.assertEqual(policy["version"], 1)  # 版本从 1 起
        c.post("/api/v1/admin/model-policy",
               json={"realm_id": "default", "mode": "open"})
        policy = c.get("/api/v1/admin/model-policy").json()["policy"]
        self.assertEqual(policy["mode"], "open")
        self.assertEqual(policy["version"], 2)

    def test_policy_read_realm_unregistered_404(self):
        resp = self._client().get(
            "/api/v1/admin/model-policy?realm_id=nope")
        self.assertEqual(resp.status_code, 404)

    def _provision_family_db(self):
        """注册 family realm 并建库（realm_state 写真值，对齐
        realm_provision 开通路径）。"""
        from ledger.realm_db import from_env as router_from_env
        router = router_from_env()
        router.register_realm("family")
        fam_path = router.realm_db_path("family")
        fam_path.parent.mkdir(parents=True, exist_ok=True)
        fam_ledger = _ledger(str(fam_path))
        fam_ledger.conn.execute(
            "UPDATE realm_state SET realm_id='family'")
        fam_ledger.conn.commit()
        fam_ledger.close()
        return str(fam_path)

    def test_policy_read_write_other_realm_db(self):
        # 注册 family realm：读写都落在 family 库，default 库不受影响
        self._provision_family_db()
        c = self._client()
        resp = c.post("/api/v1/admin/model-policy",
                      json={"realm_id": "family", "mode": "allowlist"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["policy"]["realm_id"], "family")
        fam_policy = c.get(
            "/api/v1/admin/model-policy?realm_id=family").json()["policy"]
        self.assertEqual(fam_policy["mode"], "allowlist")
        self.assertEqual(fam_policy["version"], 1)
        # default 库策略不受影响
        self.assertEqual(
            c.get("/api/v1/admin/model-policy").json()["policy"]["mode"],
            "open")

    # ---------- Catalog 视图（realm 参数） ----------

    def test_catalog_list_realm_param(self):
        c = self._client()
        c.post("/api/v1/admin/model-catalog",
               json={"model_key": "kimi:kimi-for-coding",
                     "display_name": "Kimi", "source": "manual"})
        resp = c.get("/api/v1/admin/model-catalog?realm_id=default")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["realm_id"], "default")
        self.assertEqual(body["models"][0]["model_key"],
                         "kimi:kimi-for-coding")
        self.assertEqual(body["models"][0]["source"], "manual")
        missing = c.get("/api/v1/admin/model-catalog?realm_id=nope")
        self.assertEqual(missing.status_code, 404)

    def test_catalog_writes_respect_realm_selector(self):
        """模型池 realm 选择器：目录增/改/删都落到所选 realm 库（default 不串）。"""
        self._provision_family_db()
        c = self._client()
        # POST 到 family
        resp = c.post("/api/v1/admin/model-catalog",
                      json={"realm_id": "family",
                            "model_key": "kimi:unwalled/k3.1-pro",
                            "display_name": "K3.1 Pro", "source": "manual"})
        self.assertEqual(resp.status_code, 200, resp.text)
        fam_keys = [m["model_key"] for m in
                    c.get("/api/v1/admin/model-catalog?realm_id=family").json()["models"]]
        self.assertIn("kimi:unwalled/k3.1-pro", fam_keys)
        default_keys = [m["model_key"] for m in
                        c.get("/api/v1/admin/model-catalog").json()["models"]]
        self.assertNotIn("kimi:unwalled/k3.1-pro", default_keys,
                         "写 family 不得落到 default 库")
        # PATCH 到 family（带 realm_id 查询参数）
        resp = c.patch(
            "/api/v1/admin/model-catalog/kimi:unwalled/k3.1-pro?realm_id=family",
            json={"display_name": "改名"})
        self.assertEqual(resp.status_code, 200, resp.text)
        fam_rows = {m["model_key"]: m for m in
                    c.get("/api/v1/admin/model-catalog?realm_id=family").json()["models"]}
        self.assertEqual(fam_rows["kimi:unwalled/k3.1-pro"]["display_name"], "改名")
        # DELETE 到 family（带 realm_id 查询参数）
        resp = c.delete(
            "/api/v1/admin/model-catalog/kimi:unwalled/k3.1-pro?realm_id=family")
        self.assertEqual(resp.status_code, 200, resp.text)
        fam_keys = [m["model_key"] for m in
                    c.get("/api/v1/admin/model-catalog?realm_id=family").json()["models"]]
        self.assertNotIn("kimi:unwalled/k3.1-pro", fam_keys)
        # 未注册 realm 拒绝
        bad = c.post("/api/v1/admin/model-catalog",
                     json={"realm_id": "nope", "model_key": "kimi:x"})
        self.assertEqual(bad.status_code, 404)

    # ---------- Capabilities 视图（全量只读） ----------

    def test_capabilities_list_realm_param(self):
        """Capabilities 视图也随 realm 选择器切库：family 库与 default 库隔离。"""
        self._provision_family_db()
        c = self._client()
        c.post("/api/v1/runners/mac:codex/model-capabilities", json={
            "models": [{"model_id": "gpt-x", "available": True,
                        "source": "declared"}]})
        resp = c.get("/api/v1/admin/model-capabilities?realm_id=default")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["realm_id"], "default")
        self.assertEqual(len(resp.json()["capabilities"]), 1)
        resp_fam = c.get("/api/v1/admin/model-capabilities?realm_id=family")
        self.assertEqual(resp_fam.status_code, 200, resp_fam.text)
        self.assertEqual(resp_fam.json()["realm_id"], "family")
        self.assertEqual(resp_fam.json()["capabilities"], [],
                         "family 库不应看到 default 的能力行")
        self.assertEqual(
            c.get("/api/v1/admin/model-capabilities?realm_id=nope").status_code, 404)

    def test_capabilities_list_all_runners(self):
        c = self._client()
        c.post("/api/v1/runners/mac:codex/model-capabilities", json={
            "models": [{"model_id": "gpt-x", "available": True,
                        "source": "declared"}]})
        c.post("/api/v1/runners/mac:kimi/model-capabilities", json={
            "models": [{"model_id": "kimi-k2", "available": True,
                        "source": "declared"}]})
        resp = c.get("/api/v1/admin/model-capabilities")
        self.assertEqual(resp.status_code, 200, resp.text)
        caps = resp.json()["capabilities"]
        self.assertEqual(len(caps), 2)
        by_runner = {cap["runner_id"]: cap for cap in caps}
        self.assertEqual(by_runner["mac:codex"]["backend"], "codex")
        self.assertEqual(by_runner["mac:kimi"]["backend"], "kimi")
        for cap in caps:
            self.assertEqual(cap["status"], "active")
            self.assertIn("last_seen_at", cap)

    def test_capabilities_list_reconciles_stale(self):
        self.mp.record_runner_capabilities(
            self.conn, "mac:codex",
            [{"model_id": "gpt-x", "available": True,
              "source": "declared"}])
        # 超 TTL：把 last_seen_at 改到 25h 前
        old_ts = (datetime.now(timezone.utc)
                  - timedelta(hours=25)).isoformat()
        self.conn.execute(
            "UPDATE runner_model_capabilities SET last_seen_at=?",
            (old_ts,))
        self.conn.commit()
        caps = self._client().get(
            "/api/v1/admin/model-capabilities").json()["capabilities"]
        self.assertEqual(caps[0]["status"], "stale")

    # ---------- Grants 决策矩阵 ----------

    def test_grants_matrix_three_states(self):
        c = self._client()
        for key in ("claude:sonnet", "codex:gpt-x", "kimi:kimi-k2"):
            c.post("/api/v1/admin/model-catalog",
                   json={"model_key": key})
        c.post("/api/v1/admin/model-grants", json={
            "realm_id": "default", "model_key": "claude:sonnet",
            "decision": "allow", "enabled": True})
        c.post("/api/v1/admin/model-grants", json={
            "realm_id": "default", "model_key": "codex:gpt-x",
            "decision": "deny", "enabled": True})
        resp = c.get("/api/v1/admin/model-grants/matrix")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["realm_id"], "default")
        self.assertEqual(body["policy"]["mode"], "open")
        rows = {r["model_key"]: r for r in body["rows"]}
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows["claude:sonnet"]["decision"], "allow")
        self.assertTrue(rows["claude:sonnet"]["enabled"])
        self.assertEqual(rows["codex:gpt-x"]["decision"], "deny")
        self.assertIsNone(rows["kimi:kimi-k2"]["decision"])  # 未设置
        self.assertIsNone(rows["kimi:kimi-k2"]["enabled"])

    def test_grants_decision_clear_back_to_unset(self):
        c = self._client()
        c.post("/api/v1/admin/model-catalog",
               json={"model_key": "claude:sonnet"})
        c.post("/api/v1/admin/model-grants", json={
            "realm_id": "default", "model_key": "claude:sonnet",
            "decision": "deny", "enabled": True})
        resp = c.delete(
            "/api/v1/admin/model-grant-decision/default/claude:sonnet")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["cleared"])
        rows = c.get("/api/v1/admin/model-grants/matrix").json()["rows"]
        self.assertIsNone(rows[0]["decision"])
        # 幂等：再清一次仍 200，cleared=False
        again = c.delete(
            "/api/v1/admin/model-grant-decision/default/claude:sonnet")
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["cleared"])
        # MODEL_REVOKED 审计事件
        types = {r["event_type"] for r in self.conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='model_pool'"
            ).fetchall()}
        self.assertIn("MODEL_REVOKED", types)

    def test_grants_matrix_other_realm(self):
        self._provision_family_db()
        c = self._client()
        c.post("/api/v1/admin/model-catalog",
               json={"model_key": "claude:sonnet"})
        c.post("/api/v1/admin/model-grants", json={
            "realm_id": "family", "model_key": "claude:sonnet",
            "decision": "allow", "enabled": True})
        fam_rows = c.get(
            "/api/v1/admin/model-grants/matrix?realm_id=family"
            ).json()["rows"]
        self.assertEqual(fam_rows[0]["decision"], "allow")
        # default 库矩阵同 key 未设置（realm 隔离）
        default_rows = c.get(
            "/api/v1/admin/model-grants/matrix").json()["rows"]
        self.assertIsNone(default_rows[0]["decision"])

    # ---------- 端点 fence：global_admin_only ----------

    def test_admin_pool_views_reject_realm_bound_token(self):
        # M5 fence：realm 绑定 token 一律 403（global_admin_only 语义，
        # 与 catalog/policy 既有端点一致——这里抽查新端点）
        from ledger.api import _request_realm_binding
        token = _request_realm_binding.set(
            {"realm_id": "family", "db_path": self.db_path})
        try:
            c = self._client()
            for method, url in (
                    ("GET", "/api/v1/admin/model-policy"),
                    ("GET", "/api/v1/admin/model-grants/matrix"),
                    ("GET", "/api/v1/admin/model-capabilities"),
                    ("DELETE",
                     "/api/v1/admin/model-grant-decision/family/claude:sonnet")):
                resp = getattr(c, method.lower())(url)
                self.assertEqual(resp.status_code, 403, url)
        finally:
            _request_realm_binding.reset(token)


class CapabilityLifecycleTest(unittest.TestCase):
    """能力可信度生命周期（评审 P1-2）：TTL stale 迁移 / 恢复 /
    桥健康检查失败下线 / 并发 UPSERT 幂等 / catalog 回流来源标记。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["LEDGER_DATA_ROOT"] = self.tmp
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["LEDGER_DB"] = self.db_path
        os.environ.pop("LEDGER_CAPABILITY_TTL_SECONDS", None)
        from ledger import model_pool as mp
        self.mp = mp
        self.L = _ledger(self.db_path)
        self.conn = self.L.conn
        _auth_off(self)

    def tearDown(self):
        try:
            self.L.close()
        except Exception:
            pass
        os.environ.pop("LEDGER_DATA_ROOT", None)
        os.environ.pop("LEDGER_DB", None)
        os.environ.pop("LEDGER_CAPABILITY_TTL_SECONDS", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _report(self, runner="mac:claude", model="sonnet", **kw):
        cap = {"model_id": model, "available": True, "source": "declared"}
        cap.update(kw)
        return self.mp.record_runner_capabilities(self.conn, runner, [cap])

    def _cap_row(self, runner="mac:claude", model="sonnet"):
        return self.conn.execute(
            "SELECT * FROM runner_model_capabilities"
            " WHERE runner_id=? AND model_id=?", (runner, model)).fetchone()

    # ---------- schema：生命周期列就位 ----------

    def test_lifecycle_columns_exist(self):
        cols = {r["name"] for r in self.conn.execute(
            "PRAGMA table_info(runner_model_capabilities)").fetchall()}
        for col in ("source", "status", "reported_at", "last_seen_at",
                    "verified_at"):
            self.assertIn(col, cols)

    def test_report_sets_lifecycle_fields(self):
        self._report()
        row = self._cap_row()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["source"], "declared")
        self.assertTrue(row["reported_at"])
        self.assertTrue(row["last_seen_at"])
        self.assertEqual(row["reported_at"], row["last_seen_at"])

    def test_rereport_refreshes_last_seen_keeps_reported_at(self):
        self._report()
        first = self._cap_row()
        # 模拟时间流逝：把 last_seen_at 改旧再上报
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.conn.execute(
            "UPDATE runner_model_capabilities SET last_seen_at=?,"
            " reported_at=? WHERE runner_id='mac:claude'",
            (old_ts, first["reported_at"]))
        self._report()
        row = self._cap_row()
        self.assertEqual(row["reported_at"], first["reported_at"])  # 首次保留
        self.assertGreater(row["last_seen_at"], old_ts)  # 刷新

    # ---------- TTL stale 迁移 / 恢复 ----------

    def test_ttl_migrates_to_stale(self):
        self._report()
        # 默认 24h TTL：23h 前仍 active
        r = self.mp.reconcile_capability_statuses(
            self.conn, now=datetime.now(timezone.utc) + timedelta(hours=23))
        self.assertEqual(r["stale_ttl"], 0)
        self.assertEqual(self._cap_row()["status"], "active")
        # 25h 后 → stale
        r = self.mp.reconcile_capability_statuses(
            self.conn, now=datetime.now(timezone.utc) + timedelta(hours=25))
        self.assertEqual(r["stale_ttl"], 1)
        self.assertEqual(self._cap_row()["status"], "stale")

    def test_ttl_env_override(self):
        os.environ["LEDGER_CAPABILITY_TTL_SECONDS"] = "60"
        self.assertEqual(self.mp.capability_ttl_seconds(), 60)
        self._report()
        r = self.mp.reconcile_capability_statuses(
            self.conn, now=datetime.now(timezone.utc) + timedelta(seconds=61))
        self.assertEqual(r["stale_ttl"], 1)

    def test_stale_recovers_on_rereport(self):
        self._report()
        self.mp.reconcile_capability_statuses(
            self.conn, now=datetime.now(timezone.utc) + timedelta(hours=25))
        self.assertEqual(self._cap_row()["status"], "stale")
        # 恢复上报自动回 active
        self._report()
        self.assertEqual(self._cap_row()["status"], "active")

    def test_stale_hidden_from_available_models(self):
        # 桥下线不显示可用：有能力行但全部 stale → 选择器滤掉
        self.mp.upsert_catalog(self.conn, "claude:sonnet")
        self._report()
        self.assertIn("claude:sonnet",
                      {m["model_key"] for m in
                       self.mp.available_models(self.conn)})
        self.mp.reconcile_capability_statuses(
            self.conn, now=datetime.now(timezone.utc) + timedelta(hours=25))
        keys = {m["model_key"] for m in self.mp.available_models(self.conn)}
        self.assertNotIn("claude:sonnet", keys)
        # include_stale=True 仍可查（管理面）
        keys_all = {m["model_key"] for m in self.mp.available_models(
            self.conn, include_stale=True)}
        self.assertIn("claude:sonnet", keys_all)

    def test_unknown_capability_stays_visible(self):
        # 无能力行（未知）≠ 不可用：宽松期保留，选择器不滤
        self.mp.upsert_catalog(self.conn, "claude:sonnet")
        keys = {m["model_key"] for m in self.mp.available_models(self.conn)}
        self.assertIn("claude:sonnet", keys)

    def test_partial_capability_rows_keep_unknown_models(self):
        # 混合场景（2026-12-24 k3.2-flash 实证）：库里有部分能力行时，
        # 零能力行模型仍是「未知」不能被当成目标桥下线——
        # 选择器口径（不传 runner_id）只按模型自身能力行滤
        self.mp.upsert_catalog(self.conn, "claude:sonnet")
        self.mp.upsert_catalog(self.conn, "claude:opus")
        self.mp.upsert_catalog(self.conn, "claude:haiku")
        self._report()                                   # sonnet active
        self._report(model="opus")                       # opus 上报后置 stale
        self.conn.execute(
            "UPDATE runner_model_capabilities SET status='stale'"
            " WHERE model_id='opus'")
        self.conn.commit()
        keys = {m["model_key"] for m in self.mp.available_models(self.conn)}
        self.assertIn("claude:sonnet", keys)
        self.assertIn("claude:haiku", keys)              # 零能力行 → 保留
        self.assertNotIn("claude:opus", keys)            # 自身全 stale → 滤
        # 显式 runner 语义不变：目标桥零能力行 → 回落 realm 全量视图（不滤 stale）
        self.assertEqual(
            {m["model_key"] for m in
             self.mp.available_models(self.conn, runner_id="old:claude")},
            {"claude:sonnet", "claude:opus", "claude:haiku"})
        # 显式 runner 语义不变：该桥有能力行时只留其本机 active 模型
        # （未上报到该桥的模型一律不显示，防跨机误选）
        self.assertEqual(
            {m["model_key"] for m in
             self.mp.available_models(self.conn, runner_id="mac:claude")},
            {"claude:sonnet"})

    def test_mark_runner_offline_health_check_failure(self):
        # 桥健康检查失败 → status=stale（桥下线不显示可用）
        self._report()
        n = self.mp.mark_runner_offline(self.conn, "mac:claude")
        self.assertEqual(n, 1)
        self.assertEqual(self._cap_row()["status"], "stale")
        # 恢复上报回 active
        self._report()
        self.assertEqual(self._cap_row()["status"], "active")

    # ---------- 不变量：上报 → grants 零变化 ----------

    def test_invariant_report_never_touches_grants(self):
        before = self.conn.execute(
            "SELECT COUNT(*) c FROM realm_model_grants").fetchone()["c"]
        self._report(model="gpt-x", runner="mac:codex")
        self._report(model="kimi-k2", runner="mac:kimi")
        self.mp.reconcile_capability_statuses(self.conn)
        self.mp.mark_runner_offline(self.conn, "mac:codex")
        after = self.conn.execute(
            "SELECT COUNT(*) c FROM realm_model_grants").fetchone()["c"]
        self.assertEqual(before, after)  # 上报/生命周期零授权副作用
        # catalog 进目录（source='declared'）
        rows = {r["model_key"]: r["source"] for r in self.conn.execute(
            "SELECT model_key, source FROM model_catalog").fetchall()}
        self.assertEqual(rows.get("codex:gpt-x"), "declared")
        self.assertEqual(rows.get("kimi:kimi-k2"), "declared")

    def test_invariant_deny_row_blocks_despite_catalog_and_capability(self):
        # Deny 行存在：catalog 可进、能力可报，执行校验仍拒
        self.mp.upsert_catalog(self.conn, "claude:opus")
        self.mp.set_grant(self.conn, "claude:opus", decision="deny",
                          enabled=True, granted_by="t")
        self._report(model="opus")
        cat = self.conn.execute(
            "SELECT 1 FROM model_catalog WHERE model_key='claude:opus'"
        ).fetchone()
        self.assertIsNotNone(cat)  # catalog 可进
        with self.assertRaises(self.mp.ModelNotAllowed):
            self.mp.validate_model_request(
                self.conn, task_contract={"backend": "claude"},
                requested_model="opus")

    # ---------- 并发 UPSERT 幂等 ----------

    def test_concurrent_upsert_idempotent(self):
        # 多桥同时报同模型不炸不重：PRIMARY KEY(runner_id, model_id)
        # + UPSERT 幂等。串行多连接模拟（SQLite 单写者，并发安全由
        # 主键冲突+UPSERT 保证）。
        errors = []

        def worker(runner):
            try:
                conn = sqlite3.connect(self.db_path, timeout=30)
                conn.row_factory = sqlite3.Row
                for _ in range(5):
                    self.mp.record_runner_capabilities(
                        conn, runner,
                        [{"model_id": "shared", "available": True,
                          "source": "declared"}])
                    conn.commit()
                conn.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(f"host{i}:codex",))
                   for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        rows = self.conn.execute(
            "SELECT runner_id, COUNT(*) c FROM runner_model_capabilities"
            " WHERE model_id='shared' GROUP BY runner_id").fetchall()
        self.assertEqual(len(rows), 3)  # 三桥各一行，不重
        for r in rows:
            self.assertEqual(r["c"], 1)
        # catalog 也只有一行（INSERT OR IGNORE）
        cat = self.conn.execute(
            "SELECT COUNT(*) c FROM model_catalog"
            " WHERE model_key='codex:shared'").fetchone()["c"]
        self.assertEqual(cat, 1)

    # ---------- catalog 回流来源标记 ----------

    def test_catalog_backflow_source_declared(self):
        self._report(model="new-model", runner="mac:codex")
        row = self.conn.execute(
            "SELECT model_key, backend, model_id, source FROM model_catalog"
            " WHERE model_key='codex:new-model'").fetchone()
        self.assertEqual(row["source"], "declared")
        self.assertEqual(row["backend"], "codex")
        self.assertEqual(row["model_id"], "new-model")

    def test_verified_source_field_reserved(self):
        # verified 源保留给未来实测探针：字段接受但本版不实现探针
        self._report(model="m", source="verified",
                     verified_at="2026-11-30T00:00:00+00:00")
        row = self._cap_row(model="m")
        self.assertEqual(row["source"], "verified")
        self.assertEqual(row["verified_at"], "2026-11-30T00:00:00+00:00")

    # ---------- 端点：能力查询含生命周期 ----------

    def _client(self):
        from fastapi.testclient import TestClient
        from ledger.api import create_app
        return TestClient(create_app())

    def test_capabilities_endpoint_returns_lifecycle(self):
        c = self._client()
        c.post("/api/v1/runners/mac:codex/model-capabilities", json={
            "models": [{"model_id": "gpt-x", "available": True,
                        "source": "declared"}]})
        resp = c.get("/api/v1/runners/mac:codex/model-capabilities")
        self.assertEqual(resp.status_code, 200, resp.text)
        caps = resp.json()["capabilities"]
        self.assertEqual(caps[0]["status"], "active")
        self.assertEqual(caps[0]["source"], "declared")
        self.assertIn("last_seen_at", caps[0])
        self.assertIn("reported_at", caps[0])


if __name__ == "__main__":
    unittest.main()

class RunnerScopedPoolTest(unittest.TestCase):
    """GET /model-pool 按目标桥过滤 + 凭证模板能力元数据。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["LEDGER_DATA_ROOT"] = self.tmp
        self.db_path = os.path.join(self.tmp, "test.db")
        os.environ["LEDGER_DB"] = self.db_path
        from ledger import model_pool as mp
        self.mp = mp
        from ledger.core import Ledger
        self.L = Ledger(self.db_path)
        self.conn = self.L.conn
        _auth_off(self)
        self.mp.upsert_catalog(self.conn, "kimi:native-a")
        self.mp.upsert_catalog(self.conn, "kimi:native-b")

    def tearDown(self):
        try:
            self.L.close()
        except Exception:
            pass
        os.environ.pop("LEDGER_DATA_ROOT", None)
        os.environ.pop("LEDGER_DB", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _report(self, runner, model_id, *, available=True,
                status="active"):
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR REPLACE INTO runner_model_capabilities"
            " (runner_id, model_id, available, source, status, reported_at,"
            "  last_seen_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (runner, model_id, 1 if available else 0, "declared", status,
             now, now, now))

    def _template(self, model_ids, *, bridge_id="mac:kimi", enabled=1,
                  decision="allow"):
        from ledger.llm_credentials import encrypt_token
        now = datetime.now(timezone.utc).isoformat()
        cred_id = f"cred-{len(model_ids)}-{bridge_id}-{decision}"
        self.conn.execute(
            "INSERT OR IGNORE INTO llm_credentials"
            " (cred_id,name,backend,base_url,auth_token_enc,models,"
            "  provider_key,extra,realm_id,enabled,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cred_id, "template", "kimi", "https://example.invalid/api",
             encrypt_token("test-token-secret"),
             json.dumps(model_ids), "template", None, "default", enabled,
             now, now))
        self.conn.execute(
            "INSERT OR IGNORE INTO llm_cred_grants"
            " (cred_id,bridge_id,decision,granted_by,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (cred_id, bridge_id, decision, "test", now, now))

    def test_runner_filter_hit_no_capability_rows_fallback_and_stale(self):
        self._report("beelink:kimi", "native-a")
        self._report("mac:kimi", "native-a", status="stale")
        self._report("mac:kimi", "native-b", available=False)

        hit = self.mp.available_models(self.conn, runner_id="beelink:kimi")
        self.assertEqual([m["model_id"] for m in hit], ["native-a"])
        self.assertIs(hit[0]["has_active_capability"], True)

        # 完全无能力行 → 旧桥宽松回落 realm 全量视图
        fallback = self.mp.available_models(self.conn, runner_id="old:kimi")
        self.assertEqual(
            [m["model_id"] for m in fallback], ["native-a", "native-b"])

        # 有行但全部 stale/不可用 → 目标桥返回空，不跨机误选
        empty = self.mp.available_models(self.conn, runner_id="mac:kimi")
        self.assertEqual(empty, [])

        # 不传 runner_id → 现有行为不变（仍按全部能力行的既有规则过滤）
        unchanged = self.mp.available_models(self.conn)
        self.assertEqual([m["model_id"] for m in unchanged], ["native-a"])

    def test_template_available_metadata_is_fail_closed(self):
        self._report("mac:kimi", "native-a")
        self._report("mac:kimi", "native-b")
        self._template(["native-a"], enabled=1, decision="allow")
        self._template(["native-b"], enabled=0)
        self._template(["native-b"], enabled=1, decision="deny")

        models = {
            m["model_id"]: m
            for m in self.mp.available_models(self.conn,
                                               runner_id="mac:kimi")}
        self.assertIs(models["native-a"]["template_available"], True)
        self.assertIs(models["native-b"]["template_available"], False)

    def test_runner_scoped_pool_api_metadata(self):
        self._report("mac:kimi", "native-a")
        self._template(["native-a"])
        self.conn.commit()
        from fastapi.testclient import TestClient
        from ledger.api import create_app
        data = TestClient(create_app()).get(
            "/api/v1/model-pool", params={"runner_id": "mac:kimi"}).json()
        self.assertEqual(data["runner_id"], "mac:kimi")
        self.assertIs(data["runner_capability_known"], True)
        self.assertEqual([m["model_id"] for m in data["models"]],
                         ["native-a"])
        self.assertIs(data["models"][0]["template_available"], True)
        self.assertIs(data["model_keys"][0]["template_available"], True)
        self.assertIs(data["model_keys"][0]["has_active_capability"], True)

    def test_runner_scoped_pool_api_unknown_runner_falls_back(self):
        from fastapi.testclient import TestClient
        from ledger.api import create_app
        data = TestClient(create_app()).get(
            "/api/v1/model-pool",
            params={"runner_id": "old:kimi"}).json()
        self.assertEqual(data["runner_id"], "old:kimi")
        self.assertIs(data["runner_capability_known"], False)
        self.assertEqual(
            {m["model_id"] for m in data["models"]},
            {"native-a", "native-b"})
