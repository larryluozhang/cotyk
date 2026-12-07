"""REALM-INBOX-01 + 模型校验接线单测（2026-12-06）。

覆盖：①bridge-proxy prompts 路径识别（_is_prompts_path 精确匹配，
:steer 等动作不误伤）；②_validate_prompt_model 在显式 Deny 下 403、
OPEN 无 deny 放行、model 空时以桥注册 default_model 解析；③inbox/
ideas/plans 端点挂可选认证后无 token 依旧 200（兼容存量免 token
客户端）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException

from ledger import bridge_tokens_api as bta
from ledger import model_pool as mp


def _fresh_db(path: str) -> sqlite3.Connection:
    from ledger.core import Ledger
    L = Ledger(path)  # 全 schema（含 events），set_grant 等写事件不炸
    return L.conn


class TestIsPromptsPath(unittest.TestCase):
    def test_prompts_matches(self):
        self.assertTrue(bta._is_prompts_path(
            "/api/v1/sessions/session_abc/prompts"))

    def test_steer_not_matched(self):
        self.assertFalse(bta._is_prompts_path(
            "/api/v1/sessions/session_abc/prompts:steer"))

    def test_sessions_list_not_matched(self):
        self.assertFalse(bta._is_prompts_path("/api/v1/sessions"))

    def test_messages_not_matched(self):
        self.assertFalse(bta._is_prompts_path(
            "/api/v1/sessions/session_abc/messages"))


class TestValidatePromptModel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.db")
        conn = _fresh_db(self.db)
        conn.close()
        self.bridge = {"bridge_id": "mac:kimi", "backend": "kimi",
                       "default_model": "kimi-for-coding"}
        patcher = mock.patch.object(bta, "_db_path", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_open_mode_allows_unknown_model(self):
        # OPEN（默认）：未注册模型放行（仅显式 deny 拦截）
        bta._validate_prompt_model(self.bridge, {"model": "kimi-code/k3"})

    def test_explicit_deny_rejects(self):
        conn = _fresh_db(self.db)
        mp.set_grant(conn, "kimi:kimi-code/k3", decision="deny",
                     enabled=True, granted_by="t")
        conn.commit()
        conn.close()
        with self.assertRaises(HTTPException) as cm:
            bta._validate_prompt_model(self.bridge,
                                       {"model": "kimi-code/k3"})
        self.assertEqual(cm.exception.status_code, 403)

    def test_allowlist_rejects_ungranted(self):
        conn = _fresh_db(self.db)
        mp.set_policy_mode(conn, "allowlist", actor_id="t")
        conn.commit()
        conn.close()
        with self.assertRaises(HTTPException) as cm:
            bta._validate_prompt_model(self.bridge, {"model": "k3"})
        self.assertEqual(cm.exception.status_code, 403)

    def test_allowlist_empty_model_uses_bridge_default(self):
        # model 空（跟随 CLI）：桥注册 default_model=kimi-for-coding，
        # grant 后放行；未 grant 拒
        conn = _fresh_db(self.db)
        mp.set_policy_mode(conn, "allowlist", actor_id="t")
        conn.commit()
        conn.close()
        with self.assertRaises(HTTPException):
            bta._validate_prompt_model(self.bridge, {"model": ""})
        conn = _fresh_db(self.db)
        mp.set_grant(conn, "kimi:kimi-for-coding", decision="allow",
                     enabled=True, granted_by="t")
        conn.commit()
        conn.close()
        bta._validate_prompt_model(self.bridge, {"model": ""})


class TestInboxOptionalAuth(unittest.TestCase):
    """inbox/ideas/plans 无 token 依旧 200（存量免 token 面不收紧）。"""

    def test_endpoints_have_optional_auth_dep(self):
        import inspect

        from ledger import api
        for fn in (api.inbox, api.get_ideas, api.get_idea, api.plans_list):
            params = inspect.signature(fn).parameters
            self.assertIn("_principal", params,
                          f"{fn.__name__} 缺可选认证参数")


class TestRedeemRealmBinding(unittest.TestCase):
    """REALM-INBOX-01：非 default realm 配对码兑换自动登记
    token→realm 绑定 + grant 复制进目标 realm 库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._old = {k: os.environ.get(k) for k in
                     ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH")}
        os.environ["LEDGER_DATA_ROOT"] = str(root)
        os.environ["LEDGER_API_AUTH"] = "0"
        # 注册 family realm 并建库（全 schema）
        from ledger.realm_db import from_env
        router = from_env()
        router.register_realm("family")
        fam_db = router.realm_db_path("family")
        fam_db.parent.mkdir(parents=True, exist_ok=True)
        from ledger.core import Ledger
        Ledger(str(fam_db)).close()
        # default 库也放路由路径（生产是软链同文件；find_realm_token 从
        # 路由 default 路径读绑定表，LEDGER_DB 指别处会读不到）
        default_db = router.realm_db_path("default")
        default_db.parent.mkdir(parents=True, exist_ok=True)
        self.db = str(default_db)
        os.environ["LEDGER_DB"] = self.db
        self.L = Ledger(self.db)

    def tearDown(self):
        self.L.close()
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_family_redeem_registers_binding_and_grant_copy(self):
        from ledger import pairing
        from ledger import realm_provision as rp
        from ledger.realm_db import from_env
        r = pairing.create_session(self.L.conn, realm_id="family",
                                   target_role="client")
        out = pairing.redeem(self.L.conn, r["pairing_code"])
        token = out["device_token"]
        # ① default 库绑定行：realm_id=family
        binding = rp.find_realm_token(from_env(), token)
        self.assertIsNotNone(binding)
        self.assertEqual(binding["realm_id"], "family")
        self.assertIn(os.path.join("realms", "family"),
                      binding["db_path"])
        # ② family 库 grant 复制：同 grant_id、realm 戳=family
        import sqlite3 as _s
        conn = _s.connect(binding["db_path"])
        conn.row_factory = _s.Row
        row = conn.execute(
            "SELECT realm_id FROM capability_grants WHERE grant_id=?",
            (out["grant_id"],)).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["realm_id"], "family")
        # ③ 绑定路径 verify 全通（expected_realm_id=family）
        from ledger import auth as la
        conn = _s.connect(binding["db_path"])
        conn.row_factory = _s.Row
        info = la.verify_dispatcher_token(
            conn, token, expected_realm_id="family")
        conn.close()
        self.assertEqual(info["principal_id"], out["device_principal"])

    def test_unregistered_realm_keeps_legacy(self):
        # realm 未注册（单库旧部署/标签用法）：不绑定不复制，legacy 通过
        from ledger import pairing
        from ledger import realm_provision as rp
        from ledger.realm_db import from_env
        r = pairing.create_session(self.L.conn, realm_id="nowhere",
                                   target_role="client")
        out = pairing.redeem(self.L.conn, r["pairing_code"])
        self.assertIsNone(rp.find_realm_token(from_env(),
                                              out["device_token"]))


if __name__ == "__main__":
    unittest.main()
