"""模型池 routable_scope API 面单测（2026-12-07 auto:kimi 事故闭环第一环）。

G0 门禁字面路径 tests/test_model_pool_api.py：GET /model-pool 响应含
routable_scope 字段与 admin catalog POST/PATCH 读写校验。
schema/迁移幂等用例在 tests/test_model_pool.py::RoutableScopeTest。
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


class RoutableScopeApiTest(unittest.TestCase):
    """routable_scope API 面（2026-12-07 auto:kimi 事故闭环第一环）：
    GET /model-pool 输出含字段（kimi-code/k3=both、auto:kimi=gateway）
    与 admin catalog POST/PATCH 读写校验（非法值 400）。schema/迁移
    层用例见 tests/test_model_pool.py::RoutableScopeTest。"""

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

    # ---------- API：GET /model-pool 输出含字段 ----------

    def test_model_pool_endpoint_exposes_routable_scope(self):
        # 验收对照：kimi-code/k3 routable_scope=both、auto:kimi gateway
        # （池别名 model_key 带 backend 前缀——与 legacy 平移
        # codex:auto:codex 同形态；model_id 仍是 auto:kimi）
        self.mp.upsert_catalog(self.conn, "kimi:kimi-code")
        self.mp.upsert_catalog(self.conn, "kimi:k3")
        self.mp.upsert_catalog(self.conn, "kimi:auto:kimi")
        self.conn.commit()
        data = self._client().get("/api/v1/model-pool").json()
        models = {m["model_id"]: m for m in data["models"]}
        keys = {m["model_id"]: m for m in data["model_keys"]}
        self.assertEqual(models["kimi-code"]["routable_scope"], "both")
        self.assertEqual(models["k3"]["routable_scope"], "both")
        self.assertEqual(models["auto:kimi"]["routable_scope"], "gateway")
        self.assertEqual(keys["auto:kimi"]["routable_scope"], "gateway")
        self.assertEqual(
            [k for k in data["model_keys"]
             if k["model_id"] == "auto:kimi"][0]["model_key"],
            "kimi:auto:kimi")

    # ---------- admin catalog POST/PATCH 读写 + 校验 ----------

    def test_admin_catalog_post_and_patch_routable_scope(self):
        c = self._client()
        # POST 缺省：不传 scope → auto: 自动 gateway，真名 both
        c.post("/api/v1/admin/model-catalog",
               json={"model_key": "kimi:auto:kimi"})
        c.post("/api/v1/admin/model-catalog",
               json={"model_key": "kimi:k3"})
        # POST 显式值
        resp = c.post("/api/v1/admin/model-catalog", json={
            "model_key": "kimi:real-name", "routable_scope": "native"})
        self.assertEqual(resp.status_code, 200, resp.text)
        # POST 非法值 → 400
        bad = c.post("/api/v1/admin/model-catalog", json={
            "model_key": "kimi:bad", "routable_scope": "everywhere"})
        self.assertEqual(bad.status_code, 400)
        rows = {r["model_key"]: r["routable_scope"] for r in self.conn.execute(
            "SELECT model_key, routable_scope FROM model_catalog").fetchall()}
        self.assertEqual(rows["kimi:auto:kimi"], "gateway")
        self.assertEqual(rows["kimi:k3"], "both")
        self.assertEqual(rows["kimi:real-name"], "native")
        # PATCH 改 scope
        resp = c.patch("/api/v1/admin/model-catalog/kimi:k3",
                       json={"routable_scope": "gateway"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(rows and self.conn.execute(
            "SELECT routable_scope FROM model_catalog"
            " WHERE model_key='kimi:k3'").fetchone()["routable_scope"],
            "gateway")
        # PATCH 不改 scope（None 透传=保持原值）
        c.patch("/api/v1/admin/model-catalog/kimi:k3",
                json={"display_name": "K3"})
        self.assertEqual(self.conn.execute(
            "SELECT routable_scope FROM model_catalog"
            " WHERE model_key='kimi:k3'").fetchone()["routable_scope"],
            "gateway")
        # PATCH 非法值 → 400
        bad = c.patch("/api/v1/admin/model-catalog/kimi:k3",
                      json={"routable_scope": "bogus"})
        self.assertEqual(bad.status_code, 400)
        # upsert_catalog 层同样拒非法值
        with self.assertRaises(ValueError):
            self.mp.upsert_catalog(self.conn, "kimi:k3",
                                   routable_scope="bogus")

if __name__ == "__main__":
    unittest.main()
