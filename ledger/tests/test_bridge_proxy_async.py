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

    async def test_upstream_4xx_maps_to_502_preserving_shape(self):
        """上游 4xx → 代理 502 "桥 {route} 返回 {code}: {detail}"（语义不变）。"""
        from ledger import bridge_tokens_api as bta

        class _ErrClient(_FakeClient):
            async def request(self, method, url, **kwargs):
                return _FakeResp(404, {"error": "no session"})

        with mock.patch.object(bta, "_get_http_client",
                               return_value=_ErrClient()):
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as cm:
                await bta.bridge_proxy(
                    BRIDGE_ROUTE, "/api/v1/sessions",
                    _FakeRequest(), self.principal)
            self.assertEqual(cm.exception.status_code, 502)
            self.assertIn("桥 146:claude 返回 404", cm.exception.detail)


if __name__ == "__main__":
    unittest.main()
