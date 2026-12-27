"""回归测试（v0.12.26）：
1. bridge-proxy 放行 PATCH /api/v1/sessions/{id}/title 并透传方法/body，其余 PATCH 仍拒绝 405；
2. gates.migrate_up 在 attempts 有生命周期触发器却缺 lifecycle_state 列的半迁移库上自举成功。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth  # noqa: E402
from ledger import bridge_registry as br  # noqa: E402

BRIDGE_ROUTE = "mac:kimi"


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _RecordingClient:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    async def request(self, method: str, url: str, **kwargs):
        body = None
        if kwargs.get("content") is not None:
            body = json.loads(kwargs["content"].decode("utf-8"))
        self.calls.append((method, url, body))
        return _FakeResp(200, {"code": 0, "data": {"title": (body or {}).get("title", "")}})


class _FakeUrl:
    def __init__(self, query: str = ""):
        self.query = query


class _FakeRequest:
    def __init__(self, method: str = "GET", body: dict | None = None, query: str = ""):
        self.method = method
        self.url = _FakeUrl(query)
        self._body = body

    async def json(self):
        return self._body if self._body is not None else {}


class BridgeProxyPatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-proxy-patch-")
        self._old = {k: os.environ.get(k) for k in
                     ("LEDGER_DATA_ROOT", "LEDGER_DB", "LEDGER_API_AUTH")}
        os.environ.update(LEDGER_DATA_ROOT=self.tmp, LEDGER_API_AUTH="1")
        from ledger.realm_db import RealmDatabaseRouter
        router = RealmDatabaseRouter(self.tmp)
        router.ensure_default_migration()
        self.db = str(router.realm_db_path("default"))
        os.environ["LEDGER_DB"] = self.db
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        ledger_auth.migrate_up(conn)
        br.migrate_up(conn)
        self.token_file = str(Path(self.tmp) / "bridge.token")
        Path(self.token_file).write_text("static-bridge-token\n")
        br.upsert_bridge(conn, BRIDGE_ROUTE,
                         base_url="http://100.73.220.23:9102",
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
        from ledger import bridge_tokens_api as bta
        bta._bridge_cache.clear()
        bta._static_token_cache.clear()

    async def test_patch_title_forwarded_and_allowed(self):
        from fastapi import HTTPException
        from ledger import bridge_tokens_api as bta
        rec = _RecordingClient()
        with mock.patch.object(bta, "_get_http_client", return_value=rec):
            r = await bta.bridge_proxy(
                BRIDGE_ROUTE, "api/v1/sessions/session_abc/title",
                _FakeRequest("PATCH", {"title": "新名字"}), self.principal)
        self.assertTrue(r["ok"])
        self.assertEqual(len(rec.calls), 1)
        method, url, body = rec.calls[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(url, "http://100.73.220.23:9102/api/v1/sessions/session_abc/title")
        self.assertEqual(body, {"title": "新名字"})

        # PATCH 到非 title 路径拒绝 405 且不打上游
        for path in ("api/v1/sessions/session_abc/profile", "api/v1/config",
                     "api/v1/sessions/session_abc/title/extra"):
            with mock.patch.object(bta, "_get_http_client", return_value=rec):
                with self.assertRaises(HTTPException) as cm:
                    await bta.bridge_proxy(
                        BRIDGE_ROUTE, path,
                        _FakeRequest("PATCH", {"title": "x"}), self.principal)
                self.assertEqual(cm.exception.status_code, 405)
        self.assertEqual(len(rec.calls), 1)

        # 未声明的 DELETE 仍 405
        with mock.patch.object(bta, "_get_http_client", return_value=rec):
            with self.assertRaises(HTTPException) as cm:
                await bta.bridge_proxy(
                    BRIDGE_ROUTE, "api/v1/sessions/session_abc/title",
                    _FakeRequest("DELETE"), self.principal)
            self.assertEqual(cm.exception.status_code, 405)
        self.assertEqual(len(rec.calls), 1)


class HalfMigratedDbBootstrapTest(unittest.TestCase):
    def test_gates_migrate_bootstraps_missing_lifecycle_column(self):
        from ledger.gates import migrate_up as _gates_migrate
        tmp = tempfile.mkdtemp(prefix="tl-half-migrate-")
        try:
            raw = sqlite3.connect(os.path.join(tmp, "half.db"), isolation_level=None)
            raw.execute("PRAGMA legacy_alter_table=OFF")
            raw.execute("CREATE TABLE attempts ("
                        " attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,"
                        " status TEXT NOT NULL, wait_kind TEXT)")
            raw.execute("INSERT INTO attempts VALUES ('a1','t1','running','WAIT_MACHINE')")
            raw.execute("CREATE TABLE validations ("
                        " id TEXT PRIMARY KEY, gate TEXT NOT NULL"
                        " CHECK (gate IN ('G0','G1')))")
            # 复刻 family 库病灶：触发器已建，但 lifecycle_state 列缺失
            raw.execute(
                "CREATE TRIGGER attempts_lifecycle_state_sync"
                " AFTER UPDATE OF status ON attempts FOR EACH ROW"
                " WHEN NEW.lifecycle_state IS NOT 'RUNNABLE'"
                " BEGIN UPDATE attempts SET lifecycle_state='RUNNABLE'"
                " WHERE attempt_id=NEW.attempt_id; END")
            with self.assertRaises(sqlite3.OperationalError):
                raw.execute("ALTER TABLE validations RENAME TO validations_pre_test")
            # 前置自举后应成功
            _gates_migrate(raw)
            cols = [r[1] for r in raw.execute("PRAGMA table_info(attempts)")]
            self.assertIn("lifecycle_state", cols)
            for c in ("current_task", "completed_tasks", "next_task", "waiting_for"):
                self.assertIn(c, cols)
            row = raw.execute(
                "SELECT lifecycle_state FROM attempts WHERE attempt_id='a1'").fetchone()
            self.assertEqual(row[0], "WAITING_MACHINE")
            ddl = raw.execute(
                "SELECT sql FROM sqlite_master WHERE type='table'"
                " AND name='validations'").fetchone()[0]
            self.assertIn("'G-accept'", ddl)
            # 幂等再跑一次不报错
            _gates_migrate(raw)
            raw.close()
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
