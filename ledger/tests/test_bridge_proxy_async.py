"""bridge_proxy 异步化回归测试（FIX-PROXY-BLOCK 2026-12-11）。

根因：bridge_proxy 在 async def 里用 urllib.request.urlopen 同步阻塞转发，
堵死账本 API 事件循环；每请求还重读 token 文件、新建库连接、无连接池。
修法：改用 httpx.AsyncClient（懒加载单例 + keep-alive 连接池 + 30s 超时），
桥记录与静态 token 加 30s TTL 内存缓存（key=route），语义零变化。

本测试（合同验收线）：mock 上游延迟 1s，并发两个代理请求，断言总耗时 < 1.6s
（若事件循环被同步阻塞，两个请求会串行 ≥2s，必然超 1.6s）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest tests/test_bridge_proxy_async.py -q
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth  # noqa: E402
from ledger import bridge_registry as br  # noqa: E402

BRIDGE_ROUTE = "146:claude"


class _FakeResp:
    """httpx.Response 简化替身：代理只读 status_code/json()/text。"""

    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeClient:
    """异步 mock 上游：每请求 await asyncio.sleep(1s)——不阻塞事件循环。"""

    def __init__(self, delay: float = 1.0):
        self.delay = delay

    async def request(self, method: str, url: str, **kwargs):
        await asyncio.sleep(self.delay)
        return _FakeResp(200, {"ok": True, "echo": url})


class _FakeUrl:
    def __init__(self, query: str = ""):
        self.query = query


class _FakeRequest:
    """bridge_proxy 用到的 Request 属性最小替身（GET，无 body/query）。"""

    def __init__(self, method: str = "GET", query: str = ""):
        self.method = method
        self.url = _FakeUrl(query)

    async def json(self):
        return {}


class BridgeProxyAsyncTest(unittest.IsolatedAsyncioTestCase):
    """合同验收：并发代理不阻塞事件循环（mock 上游延迟 1s，总耗时 < 1.6s）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-bridge-proxy-async-")
        root = self.tmp
        self._old = {k: __import__("os").environ.get(k) for k in
                     ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH")}
        os.environ.update(LEDGER_DATA_ROOT=root, LEDGER_API_AUTH="1")
        from ledger.realm_db import RealmDatabaseRouter
        router = RealmDatabaseRouter(root)
        router.ensure_default_migration()
        self.db = str(router.realm_db_path("default"))
        os.environ["LEDGER_DB"] = self.db
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(conn)
        br.migrate_up(conn)
        self.token_file = str(Path(root) / "bridge.token")
        Path(self.token_file).write_text("static-bridge-token\n")
        br.upsert_bridge(conn, BRIDGE_ROUTE,
                         base_url="http://100.111.255.71:9100",
                         token_file=self.token_file, status="active")
        conn.commit()
        conn.close()
        self.principal = {"principal_id": "dispatcher:test",
                          "capabilities": ["task.dispatch", "admin.ops"]}

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        # 清理模块级缓存，防跨用例污染
        from ledger import bridge_tokens_api as bta
        bta._bridge_cache.clear()
        bta._static_token_cache.clear()

    async def test_concurrent_proxy_does_not_block_event_loop(self):
        """mock 上游延迟 1s，并发两个代理请求总耗时 < 1.6s（证明不阻塞）。"""
        from ledger import bridge_tokens_api as bta
        fake = _FakeClient(delay=1.0)
        with mock.patch.object(bta, "_get_http_client", return_value=fake):
            start = time.monotonic()
            results = await asyncio.gather(
                bta.bridge_proxy(BRIDGE_ROUTE, "/api/v1/sessions",
                                 _FakeRequest(), self.principal),
                bta.bridge_proxy(BRIDGE_ROUTE, "/api/v1/sessions",
                                 _FakeRequest(), self.principal),
            )
            elapsed = time.monotonic() - start
        for r in results:
            self.assertTrue(r["ok"])
            self.assertEqual(r["status"], 200)
            self.assertIn("echo", r["data"])
            self.assertNotIn("token", r["data"])
        # 同步阻塞两请求会串行 ≥2s；异步并发 1s 延迟应 < 1.6s
        self.assertLess(elapsed, 1.6)

    async def test_upstream_4xx_passthrough_preserves_envelope(self):
        """上游 4xx → 代理原状态码透传 + 桥错误信封原样
        （FIX-PROXY-4XX-PASSTHROUGH：手机端据 body 里 code 判 MODEL_NOT_ALLOWED）。"""
        from ledger import bridge_tokens_api as bta

        envelope = {"code": 40001,
                    "msg": "model 不在本 realm 允许集（MODEL_NOT_ALLOWED）:"
                           " 'kimi-code/kimi-for-coding'",
                    "data": {"model": "kimi-code/kimi-for-coding"}}

        class _ErrClient(_FakeClient):
            async def request(self, method, url, **kwargs):
                return _FakeResp(400, envelope)

        with mock.patch.object(bta, "_get_http_client",
                               return_value=_ErrClient()):
            resp = await bta.bridge_proxy(
                BRIDGE_ROUTE, "/api/v1/sessions",
                _FakeRequest(), self.principal)
        # 返回 JSONResponse（不是抛 HTTPException）——HTTPException 的 detail
        # 会被 FastAPI 包成 {"detail": ...}，破坏桥信封
        self.assertEqual(resp.status_code, 400)
        body = json.loads(resp.body)
        self.assertEqual(body["code"], 40001)
        self.assertIn("MODEL_NOT_ALLOWED", body["msg"])
        self.assertEqual(body["data"]["model"], "kimi-code/kimi-for-coding")
        # 顶层不得出现 FastAPI 的 detail 包装
        self.assertNotIn("detail", body)

    async def test_upstream_4xx_non_json_body_still_readable(self):
        """上游 4xx 非 JSON 错误体 → 仍 4xx 透传，body 至少带原文与 code。"""
        from ledger import bridge_tokens_api as bta

        class _RawClient(_FakeClient):
            async def request(self, method, url, **kwargs):
                r = _FakeResp(403, {})
                r.text = "forbidden: host not allowed"
                def _boom():
                    raise ValueError("not json")
                r.json = _boom
                return r

        with mock.patch.object(bta, "_get_http_client",
                               return_value=_RawClient()):
            resp = await bta.bridge_proxy(
                BRIDGE_ROUTE, "/api/v1/sessions",
                _FakeRequest(), self.principal)
        self.assertEqual(resp.status_code, 403)
        body = json.loads(resp.body)
        self.assertEqual(body["code"], 403)
        self.assertIn("host not allowed", body["msg"])

    async def test_upstream_5xx_maps_to_502(self):
        """上游 5xx → 代理 502（网关上游出错，语义不变）。"""
        from ledger import bridge_tokens_api as bta

        class _ErrClient(_FakeClient):
            async def request(self, method, url, **kwargs):
                return _FakeResp(500, {"code": 50000, "msg": "internal"})

        with mock.patch.object(bta, "_get_http_client",
                               return_value=_ErrClient()):
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as cm:
                await bta.bridge_proxy(
                    BRIDGE_ROUTE, "/api/v1/sessions",
                    _FakeRequest(), self.principal)
        self.assertEqual(cm.exception.status_code, 502)
        self.assertIn("桥 146:claude 返回 500", cm.exception.detail)

    async def test_upstream_4xx_strips_credentials_in_error_body(self):
        """4xx 透传时仍剥凭证字段（桥凭证不出服务端）。"""
        from ledger import bridge_tokens_api as bta

        class _ErrClient(_FakeClient):
            async def request(self, method, url, **kwargs):
                return _FakeResp(400, {"code": 40001, "msg": "bad",
                                       "data": {"access_token": "leak"}})

        with mock.patch.object(bta, "_get_http_client",
                               return_value=_ErrClient()):
            resp = await bta.bridge_proxy(
                BRIDGE_ROUTE, "/api/v1/sessions",
                _FakeRequest(), self.principal)
        body = json.loads(resp.body)
        self.assertEqual(body["data"]["access_token"], "•••")

    def test_http_layer_4xx_body_is_raw_bridge_envelope(self):
        """HTTP 层端到端：代理返回 400，线上 body 就是桥信封原样
        （顶层 code/msg/data，无 FastAPI 的 {"detail": ...} 包装）。"""
        from fastapi.testclient import TestClient
        from ledger import bridge_tokens_api as bta
        from ledger.api import create_app

        envelope = {"code": 40001,
                    "msg": "model 不在本 realm 允许集（MODEL_NOT_ALLOWED）:"
                           " 'kimi-code/kimi-for-coding'",
                    "data": {}}

        class _ErrClient(_FakeClient):
            async def request(self, method, url, **kwargs):
                return _FakeResp(400, envelope)

        old = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"  # 端点鉴权让位（本用例只验响应形态）
        try:
            with mock.patch.object(bta, "_get_http_client",
                                   return_value=_ErrClient()):
                client = TestClient(create_app(), raise_server_exceptions=False)
                r = client.post(
                    f"/api/v1/bridge-proxy/{BRIDGE_ROUTE}/api/v1/sessions",
                    json={"title": "t"})
        finally:
            if old is None:
                os.environ.pop("LEDGER_API_AUTH", None)
            else:
                os.environ["LEDGER_API_AUTH"] = old
        self.assertEqual(r.status_code, 400)
        body = r.json()
        self.assertEqual(body["code"], 40001)
        self.assertIn("MODEL_NOT_ALLOWED", body["msg"])
        self.assertNotIn("detail", body)


if __name__ == "__main__":
    unittest.main()
