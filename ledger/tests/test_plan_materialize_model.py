"""物化期模型校验补 bridge default_model 解析（2026-12-07 hotfix 回归）。

背景：allowlist 收紧（2026-12-06 owner-tighten）后，无显式 model 的
stage（model=null）必须解析目标桥 CLI 默认模型过白名单。dispatch 路径
由 dispatcher 内存 bridges 提供（dispatch._bridge_default_model），物化
路径（plan_compiler.materialize）此前漏传 cli_default_model/execution_target
→ 所有此类计划批准恒 ModelNotAllowed→api 500（owner 批准 disp-cd2d6892
实测）。修法：物化路径查 bridge_registry 表解析默认值；api.plan_action
补 ModelNotAllowed→409。

纯 stdlib unittest 裸跑：python3 tests/test_plan_materialize_model.py
"""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger
from ledger.model_pool import ModelNotAllowed
from ledger.plan_compiler import materialize


class MaterializeModelAllowlistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-mat-model-")
        self.db = Path(self.tmp) / "ledger.db"
        L = Ledger(self.db)
        from ledger import model_pool as mp
        mp.set_policy_mode(L.conn, "allowlist", actor_id="t")
        L.conn.execute(
            "INSERT INTO bridge_registry (bridge_id, host, backend, base_url,"
            " token_file, default_model, status, created_at, updated_at)"
            " VALUES ('mac:codex','mac','codex','http://x','',"
            "          'auto:codex','active','t','t')")
        L.conn.commit()
        L.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plan(self):
        return {
            "plan_id": "plan-mat-model", "revision": 1,
            "objective": "model allowlist 物化校验", "mode": "M1",
            "risk": "low",
            "defaults": {"judge": "glm", "gates": ["G0"],
                         "repo": "/tmp/x", "branch_base": "main",
                         "g0_command": "true"},
            "stages": [{"key": "main", "objective": "s", "backend": "codex",
                        "host": "mac", "allowed_paths": ["./"],
                        "prompt": "p"}],
        }

    def test_materialize_resolves_bridge_default_model_allowlisted(self):
        """model=null + 默认模型在 allowlist → 物化通过（修复前恒拒）。"""
        from ledger import model_pool as mp
        L = Ledger(self.db)
        mp.upsert_catalog(L.conn, "codex:auto:codex")
        mp.set_grant(L.conn, "codex:auto:codex", decision="allow",
                     enabled=True, granted_by="t")
        L.conn.commit()
        # 与 plan_flow.approve_plan 同构：共享带 row_factory 的连接 +
        # BEGIN IMMEDIATE 事务（materialize 在调用方事务内物化）
        conn = L.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = materialize(self._plan(), self.db, conn=conn)
            conn.execute("COMMIT")
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            L.close()
        self.assertEqual(result["revision"], 1)

    def test_materialize_default_model_not_allowlisted_rejected(self):
        """model=null + 默认模型不在 allowlist → ModelNotAllowed（负例）。"""
        L = Ledger(self.db)
        conn = L.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ModelNotAllowed):
                materialize(self._plan(), self.db, conn=conn)
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            L.close()


if __name__ == "__main__":
    unittest.main()
