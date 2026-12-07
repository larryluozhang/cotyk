"""BRIDGE-REG-P2：撤桥对称生命周期（Drain→Retire，禁止 Delete）单测。

覆盖（合同 §4）：
1. drain 阻断新派单：active→draining 后 Registry 门禁拒普通派单、
   调度侧派生视图仍含 draining（在途任务用旧 client 跑完）；
2. 在途不受影响：draining 桥的在跑 attempt 不被打断，drain 判定列出
   在途引用；drain 幂等（重复 drain 返回进度不重复迁移）；
3. drain 完成判定各项：六项检查逐项构造不满足场景→complete=False，
   全部满足→complete=True；
4. 强制隔离二次确认：confirmed=False 拒绝；confirmed=True 才隔离且
   标注可能中断在途任务（审计事件落账）；
5. token 轮换旧任务可用旧版：签发 v2 后 Registry 引用切新版，旧任务
   持有的旧 client 实例 token 不变；旧版文件保留至 drain 完成；
6. retired 不消失：finalize_retire 后记录仍在（retired_at+reason 落账），
   list_bridges 默认含 retired；retired 不进派生视图；
7. bridge_id 复用被拒：retired 后 upsert 同 id 拒绝；import_legacy_configs
   对已 retired 记录跳过不复活；reactivate 显式流程 retired→disabled。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest tests/test_bridge_retire_p2.py -q
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import bridge_registry as br
from ledger import config_reload as cr
from ledger.dispatch import _registry_gate


def fresh_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    return conn


class _FakeClient:
    def __init__(self, base, token, host_id="", backend="",
                 default_model=""):
        self.base = base.rstrip("/")
        self.token = token
        self.host_id = host_id
        self.backend = backend
        self.default_model = default_model


class _FakeDispatcher:
    def __init__(self, bridges):
        self.bridges = bridges
        self._cp_lease_epoch = None


class _FakeSessionsClient:
    """drain 判定的桥 API 替身：可注入活跃会话列表或异常。"""
    def __init__(self, sessions=None, exc=None):
        self._sessions = sessions if sessions is not None else []
        self._exc = exc

    def sessions(self):
        if self._exc is not None:
            raise self._exc
        return self._sessions


def _mk_tasks_attempts_tables(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY,"
        " status TEXT, title TEXT, contract TEXT)")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)")}
    if not cols:
        conn.execute(
            "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY,"
            " task_id TEXT, status TEXT, host_id TEXT,"
            " wait_kind TEXT NOT NULL DEFAULT 'UNKNOWN',"
            " dispatch_bridge_id TEXT)")


def _mk_attempt(conn, aid, route, status, task_id="t-1",
                task_status="running", wait_kind="UNKNOWN"):
    _mk_tasks_attempts_tables(conn)
    conn.execute(
        "INSERT OR REPLACE INTO tasks VALUES (?,?,?,?)",
        (task_id, task_status, "t", "{}"))
    conn.execute(
        "INSERT INTO attempts (attempt_id, task_id, status, host_id,"
        " wait_kind) VALUES (?,?,?,?,?)",
        (aid, task_id, status, route, wait_kind))
    conn.commit()


class _P2Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="br-p2-"))
        self.conn = fresh_db()
        br.migrate_up(self.conn)
        cr.reset_state_for_tests()
        (self.tmp / "tok-a").write_text("token-a-v1")
        br.upsert_bridge(self.conn, "mac:a", base_url="http://mac:9100",
                         token_file=str(self.tmp / "tok-a"),
                         status="active")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _apply_latest(self, dispatcher=None):
        dispatcher = dispatcher or _FakeDispatcher({})
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        gen = br.bump_generation(conn, actor="test")
        conn.execute("COMMIT")
        br.publish_generation(conn, gen, data_root=self.tmp)
        cr.apply_generation(conn, dispatcher, gen, root=self.tmp)
        return gen, dispatcher

    def _drain(self, dispatcher=None, client=None):
        return br.start_drain(self.conn, "mac:a", data_root=self.tmp,
                              dispatcher=dispatcher, actor="test")

    def _mark_drain_applied(self, dispatcher=None):
        """把 drain 代次 reload 事件消费掉（模拟调度器确认应用）。"""
        dispatcher = dispatcher or _FakeDispatcher({})
        result = self._drain(dispatcher)
        gen = result["generation"]
        cr.apply_generation(self.conn, dispatcher, gen, root=self.tmp)
        return gen, dispatcher


class TestDrainBlocksDispatch(_P2Base):
    """合同 §4-1：drain 阻断新派单（门禁+调度双侧生效）。"""

    def test_draining_blocks_normal_dispatch_at_gate(self):
        self._mark_drain_applied()
        reason = _registry_gate(self.conn, "mac:a", {})
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith("bridge_status_draining:"))

    def test_draining_stays_in_derived_views_for_inflight(self):
        self._mark_drain_applied()
        runner = json.loads((self.tmp / "runner.json").read_text())
        registry = json.loads(
            (self.tmp / "resource_registry.json").read_text())
        # 调度侧：draining 仍在派生视图（在途任务继续用旧 client 跑完）
        self.assertIn("mac:a", runner["bridges"])
        self.assertIn(["mac", "a"], registry["valid_pairs"])
        # 但调度器内存配置里该桥不再是"新派单目标"——门禁在 dispatch 层
        self.assertIn("mac:a", {b for b in json.loads(
            (self.tmp / "runner.json").read_text())["bridges"]})

    def test_draining_not_dispatchable_route(self):
        self._mark_drain_applied()
        routes = br.dispatchable_routes(self.conn)
        self.assertNotIn("mac:a", routes)


class TestInflightUnaffected(_P2Base):
    """合同 §4-2：在途任务不受影响；drain 幂等。"""

    def test_inflight_attempt_keeps_running_and_listed(self):
        _mk_attempt(self.conn, "att-run", "mac:a", "running",
                    wait_kind="WAIT_MACHINE")
        dispatcher = _FakeDispatcher({})
        result = self._drain(dispatcher)
        # 在跑 attempt 未被打断（状态仍 running）
        row = self.conn.execute(
            "SELECT status FROM attempts WHERE attempt_id='att-run'"
        ).fetchone()
        self.assertEqual(row["status"], "running")
        # drain 判定列出在途引用
        drain = result["drain"]
        self.assertFalse(drain["complete"])
        self.assertIn("no_inflight_attempts", drain["blockers"])
        ids = [a["attempt_id"]
               for a in drain["checks"]["no_inflight_attempts"]["attempts"]]
        self.assertIn("att-run", ids)
        # 在跑引用持旧 client：reload 不强行替换
        self.assertIn("mac:a", dispatcher.bridges)

    def test_drain_idempotent_returns_progress(self):
        self._drain(_FakeDispatcher({}))
        again = self._drain(_FakeDispatcher({}))
        self.assertTrue(again["already_draining"])
        self.assertIn("drain", again)

    def test_drain_requires_active(self):
        br.transition_status(self.conn, "mac:a", "disabled")
        with self.assertRaises(br.IllegalBridgeTransition):
            self._drain()


class TestDrainCompletionChecks(_P2Base):
    """合同 §4-3：drain 完成判定六项，逐项不满足即拒退役。"""

    def _complete_setup(self, client=None):
        """构造六项全过的现场：无在途、无回传挂起、无等待、无恢复、
        无孤儿会话、调度器已确认应用。"""
        self._mark_drain_applied()
        return client or _FakeSessionsClient(sessions=[])

    def test_complete_when_all_clear(self):
        client = self._complete_setup()
        report = br.evaluate_drain(self.conn, "mac:a", client=client)
        self.assertTrue(report["complete"],
                        f"blockers={report['blockers']}")
        self.assertEqual(report["blockers"], [])

    def test_block_inflight_attempt(self):
        client = self._complete_setup()
        _mk_attempt(self.conn, "att-1", "mac:a", "launching")
        report = br.evaluate_drain(self.conn, "mac:a", client=client)
        self.assertFalse(report["complete"])
        self.assertIn("no_inflight_attempts", report["blockers"])
        with self.assertRaises(br.BridgeRegistryError):
            br.finalize_retire(self.conn, "mac:a", reason="x", actor="t")

    def test_block_pending_result_backfill(self):
        client = self._complete_setup()
        # 任务 dispatched 但桥侧无在跑 attempt → 回传挂起
        _mk_attempt(self.conn, "att-done", "mac:a", "completed",
                    task_id="t-backfill", task_status="dispatched")
        report = br.evaluate_drain(self.conn, "mac:a", client=client)
        self.assertFalse(report["complete"])
        self.assertIn("no_pending_result_backfill", report["blockers"])

    def test_block_waiting_response(self):
        client = self._complete_setup()
        # 等待 worker/session 响应的在途 attempt（WAIT_MACHINE）
        _mk_attempt(self.conn, "att-wait", "mac:a", "running",
                    wait_kind="WAIT_MACHINE")
        report = br.evaluate_drain(self.conn, "mac:a", client=client)
        self.assertFalse(report["complete"])
        self.assertIn("no_waiting_response", report["blockers"])

    def test_block_open_recovery(self):
        client = self._complete_setup()
        _mk_attempt(self.conn, "att-r", "mac:a", "completed",
                    task_id="t-rec", task_status="failed")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS recovery_decisions ("
            " decision_id TEXT PRIMARY KEY, task_id TEXT, attempt_id TEXT,"
            " status TEXT)")
        self.conn.execute(
            "INSERT INTO recovery_decisions VALUES ('d-1','t-rec','att-r',"
            " 'EXECUTING')")
        self.conn.commit()
        report = br.evaluate_drain(self.conn, "mac:a", client=client)
        self.assertFalse(report["complete"])
        self.assertIn("no_open_recovery", report["blockers"])

    def test_block_orphan_sessions_and_unreachable(self):
        self._mark_drain_applied()
        # 桥上有活跃会话（孤儿 CLI 进程）→ 不算完成
        report = br.evaluate_drain(
            self.conn, "mac:a",
            client=_FakeSessionsClient(sessions=[{"id": "s-1",
                                                  "busy": False}]))
        self.assertFalse(report["complete"])
        self.assertIn("no_orphan_sessions", report["blockers"])
        # 桥不可达 → fail closed（无法证明无孤儿）
        report = br.evaluate_drain(
            self.conn, "mac:a",
            client=_FakeSessionsClient(exc=ConnectionError("down")))
        self.assertFalse(report["complete"])
        self.assertIn("no_orphan_sessions", report["blockers"])

    def test_block_applied_not_confirmed_fail_closed(self):
        # Registry 已 draining 但调度器未确认应用 → applied_confirmed 不过，
        # 不得显示撤桥成功（fail closed）
        self._drain(dispatcher=None)   # 跨进程形态：只登记，不应用
        report = br.evaluate_drain(
            self.conn, "mac:a", client=_FakeSessionsClient(sessions=[]))
        self.assertFalse(report["complete"])
        self.assertIn("applied_confirmed", report["blockers"])
        with self.assertRaises(br.BridgeRegistryError):
            br.finalize_retire(self.conn, "mac:a", reason="x", actor="t")

    def test_disabled_can_retire_directly(self):
        br.transition_status(self.conn, "mac:a", "disabled")
        result = br.finalize_retire(self.conn, "mac:a",
                                    reason="长期停用", actor="t")
        self.assertEqual(result["bridge"]["status"], "retired")

    def test_retire_reason_required(self):
        self._complete_setup()
        with self.assertRaises(br.BridgeRegistryError):
            br.finalize_retire(self.conn, "mac:a", reason="", actor="t")


class TestForceIsolate(_P2Base):
    """合同 §4-4：强制隔离二次确认。"""

    def test_force_isolate_requires_confirmation(self):
        with self.assertRaises(br.BridgeRegistryError):
            br.force_isolate(self.conn, "mac:a", confirmed=False,
                             data_root=self.tmp, actor="t")
        # 未确认时状态不变
        self.assertEqual(br.get_bridge(self.conn, "mac:a")["status"],
                         "active")

    def test_force_isolate_confirmed_marks_interrupt_risk(self):
        # 用生产 schema 建 events 表，断言审计事件真实落账
        schema = (Path(__file__).resolve().parent.parent
                  / "ledger" / "schema.sql").read_text()
        events_ddl = schema[schema.index("CREATE TABLE IF NOT EXISTS events"):]
        events_ddl = events_ddl[:events_ddl.index(");") + 2]
        self.conn.executescript(events_ddl)
        _mk_attempt(self.conn, "att-x", "mac:a", "running")
        result = br.force_isolate(self.conn, "mac:a", confirmed=True,
                                  data_root=self.tmp,
                                  dispatcher=_FakeDispatcher({}),
                                  actor="t", reason="桥失控")
        self.assertTrue(result["force_isolated"])
        self.assertTrue(result["may_interrupt_inflight"])
        self.assertEqual(result["inflight_at_isolation"], 1)
        self.assertEqual(br.get_bridge(self.conn, "mac:a")["status"],
                         "draining")
        # 审计事件落账（含"可能中断在途"标注）
        events = self.conn.execute(
            "SELECT event_type, payload_json FROM events"
            " WHERE event_type='bridge_admin.force_isolated'").fetchall()
        self.assertEqual(len(events), 1)
        payload = json.loads(events[0]["payload_json"])
        self.assertTrue(payload["may_interrupt_inflight"])
        self.assertTrue(payload["confirmed"])


class TestTokenVersioning(_P2Base):
    """合同 §4-5：token 轮换旧任务可用旧版。"""

    def setUp(self):
        super().setUp()
        self.tokens = self.tmp / "tokens"

    def test_rotate_issues_v1_then_v2_and_old_task_keeps_old(self):
        # 首次签发 v1 并设为引用
        r1 = br.issue_token_version(self.conn, "mac:a",
                                    token_dir=self.tokens,
                                    token="token-a-v1", actor="t")
        self.assertEqual(r1["version"], 1)
        self.assertEqual(r1["token_file"],
                         str(br.token_version_path(self.tokens, "mac:a", 1)))
        self.assertEqual(br.get_bridge(self.conn, "mac:a")["token_file"],
                         r1["token_file"])
        # 初始应用：调度器持 v1 client
        dispatcher = _FakeDispatcher({})
        self._apply_latest(dispatcher)
        old_client = dispatcher.bridges["mac:a"]
        self.assertEqual(old_client.token, "token-a-v1")
        # 在跑任务引用该桥；轮换 v2
        _mk_attempt(self.conn, "att-old", "mac:a", "running")
        r2 = br.issue_token_version(self.conn, "mac:a",
                                    token_dir=self.tokens,
                                    token="token-a-v2", actor="t")
        self.assertEqual(r2["version"], 2)
        # 旧任务继续用旧版：在跑 attempt 引用旧 client 实例（token 不变）
        cr.apply_generation(self.conn, dispatcher,
                            br.current_generation(self.conn)["generation"],
                            root=self.tmp)
        self.assertIs(dispatcher.bridges["mac:a"], old_client)
        self.assertEqual(dispatcher.bridges["mac:a"].token, "token-a-v1")
        # 旧版文件保留（drain 完成前绝不删）
        self.assertTrue(Path(r1["token_file"]).exists())
        self.assertEqual(Path(r1["token_file"]).read_text().strip(),
                         "token-a-v1")

    def test_version_path_convention(self):
        p = br.token_version_path(self.tokens, "mac:a", 3)
        self.assertEqual(p.name, "mac:a-v3.token")
        self.tokens.mkdir()
        (self.tokens / "mac:a-v1.token").write_text("x")
        (self.tokens / "mac:a-v2.token").write_text("y")
        (self.tokens / "other-v9.token").write_text("z")
        self.assertEqual(br.latest_token_version(self.tokens, "mac:a"), 2)

    def test_revoke_requires_retired_fail_closed(self):
        br.issue_token_version(self.conn, "mac:a", token_dir=self.tokens,
                               token="token-a-v1", actor="t")
        # 未 retired 禁止吊销（提前吊销=中断在途）
        with self.assertRaises(br.BridgeRegistryError):
            br.revoke_token_version(self.conn, "mac:a", 1,
                                    token_dir=self.tokens, actor="t")

    def test_revoke_is_remote_deny_not_local_delete(self):
        br.issue_token_version(self.conn, "mac:a", token_dir=self.tokens,
                               token="token-a-v1", actor="t")
        # 走 retired（disabled 直退路径）
        br.transition_status(self.conn, "mac:a", "disabled")
        br.finalize_retire(self.conn, "mac:a", reason="下线", actor="t")
        # 远端吊销不可用：明示 manual_required，绝不只删本地文件
        result = br.revoke_token_version(self.conn, "mac:a", 1,
                                         token_dir=self.tokens,
                                         remote_revoker=None, actor="t")
        self.assertFalse(result["remote_revoked"])
        self.assertTrue(result["manual_required"])
        self.assertTrue(Path(result["token_file"]
                             .replace("tokens", "tokens")).exists()
                        if False else
                        br.token_version_path(self.tokens, "mac:a", 1)
                        .exists())
        # 远端吊销失败：fail closed 抛错，文件保留
        def bad_revoker(bridge, version, path):
            raise ConnectionError("bridge down")
        with self.assertRaises(br.BridgeRegistryError):
            br.revoke_token_version(self.conn, "mac:a", 1,
                                    token_dir=self.tokens,
                                    remote_revoker=bad_revoker, actor="t")
        self.assertTrue(br.token_version_path(self.tokens, "mac:a", 1)
                        .exists())
        # 远端吊销成功：文件才清扫
        result = br.revoke_token_version(
            self.conn, "mac:a", 1, token_dir=self.tokens,
            remote_revoker=lambda b, v, p: None, actor="t")
        self.assertTrue(result["remote_revoked"])
        self.assertTrue(result["local_file_removed"])
        self.assertFalse(br.token_version_path(self.tokens, "mac:a", 1)
                         .exists())


class TestRetiredSemantics(_P2Base):
    """合同 §4-6/7：retired 不消失；bridge_id 复用被拒。"""

    def _retire(self):
        br.transition_status(self.conn, "mac:a", "disabled")
        return br.finalize_retire(self.conn, "mac:a", reason="退役",
                                  actor="t")

    def test_retired_record_persists_with_audit_fields(self):
        result = self._retire()
        self.assertEqual(result["bridge"]["status"], "retired")
        self.assertIsNotNone(result["bridge"]["retired_at"])
        self.assertEqual(result["bridge"]["retirement_reason"], "退役")
        # 记录不消失：list_bridges 默认含 retired
        ids = [b["bridge_id"] for b in br.list_bridges(self.conn)]
        self.assertIn("mac:a", ids)
        # 重复 retire 幂等
        again = br.finalize_retire(self.conn, "mac:a", reason="x", actor="t")
        self.assertTrue(again["already_retired"])

    def test_retired_excluded_from_derived_views(self):
        self._retire()
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        gen = br.bump_generation(conn, actor="t")
        conn.execute("COMMIT")
        br.publish_generation(conn, gen, data_root=self.tmp)
        runner = json.loads((self.tmp / "runner.json").read_text())
        registry = json.loads(
            (self.tmp / "resource_registry.json").read_text())
        self.assertNotIn("mac:a", runner["bridges"])
        self.assertNotIn(["mac", "a"], registry["valid_pairs"])

    def test_bridge_id_reuse_rejected_upsert(self):
        self._retire()
        with self.assertRaises(br.BridgeRegistryError):
            br.upsert_bridge(self.conn, "mac:a", base_url="http://mac:9200")

    def test_bridge_id_reuse_rejected_legacy_import(self):
        self._retire()
        # 旧文件里仍有该桥（手工时代残留）——导入不得复活 retired 记录
        (self.tmp / "runner.json").write_text(json.dumps({
            "bridges": {"mac:a": {"base": "http://mac:9100",
                                  "token_file": str(self.tmp / "tok-a")}}}))
        (self.tmp / "resource_registry.json").write_text(json.dumps({
            "valid_pairs": [["mac", "a"]]}))
        result = br.import_legacy_configs(
            self.conn, runner_path=self.tmp / "runner.json",
            registry_path=self.tmp / "resource_registry.json")
        self.assertNotIn("mac:a", result["imported"])
        self.assertEqual(br.get_bridge(self.conn, "mac:a")["status"],
                         "retired")

    def test_reactivate_explicit_flow(self):
        self._retire()
        result = br.reactivate_bridge(self.conn, "mac:a",
                                      reason="重新装机", actor="t")
        bridge = result["bridge"]
        self.assertEqual(bridge["status"], "disabled")
        # 退役审计字段保留（历史不抹除）
        self.assertIsNotNone(bridge["retired_at"])
        self.assertEqual(bridge["retirement_reason"], "退役")
        # 激活后需重新走 G 链（disabled→registered→validating→active）
        br.transition_status(self.conn, "mac:a", "registered")
        br.transition_status(self.conn, "mac:a", "validating")
        br.transition_status(self.conn, "mac:a", "active")
        self.assertEqual(br.get_bridge(self.conn, "mac:a")["status"],
                         "active")
        # 非 retired 不可走激活
        with self.assertRaises(br.IllegalBridgeTransition):
            br.reactivate_bridge(self.conn, "mac:a", reason="x", actor="t")

    def test_bare_transition_to_retired_refused(self):
        br.transition_status(self.conn, "mac:a", "disabled")
        with self.assertRaises(br.BridgeRegistryError):
            br.transition_status(self.conn, "mac:a", "retired")


if __name__ == "__main__":
    unittest.main()


class TestAdminApiEndpoints(unittest.TestCase):
    """管理台端点级：二次确认强制 + 生命周期面板数据源（HTTP 层）。"""

    def setUp(self):
        import os
        from unittest.mock import patch
        from ledger import auth as ledger_auth
        from ledger.core import Ledger
        self.tmp = Path(tempfile.mkdtemp(prefix="br-p2-api-"))
        self.db = self.tmp / "ledger.db"
        self._old_env = {k: os.environ.get(k)
                         for k in ("LEDGER_DB", "LEDGER_RUNNER_CONFIG")}
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ["LEDGER_RUNNER_CONFIG"] = str(self.tmp / "runner.json")
        (self.tmp / "runner.json").write_text(json.dumps({"bridges": {}}))
        (self.tmp / "data").mkdir()
        self.ledger = Ledger(self.db)
        ledger_auth.migrate_up(self.ledger.conn)
        result = ledger_auth.ensure_dispatcher_token(self.tmp,
                                                     self.ledger.conn)
        self.token = result.get("token") or \
            (self.tmp / "dispatcher.token").read_text().strip()
        br.migrate_up(self.ledger.conn)
        br.upsert_bridge(self.ledger.conn, "mac:a", base_url="http://mac:9100",
                         status="active")
        self.ledger.conn.commit()
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        import os
        self.ledger.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def auth(self):
        return {"Authorization": "Bearer " + self.token}

    def _patch_data_root(self):
        from unittest.mock import patch
        import ledger.admin_api as aa
        return patch.object(aa, "_data_root", return_value=self.tmp / "data")

    def test_lifecycle_list_shows_status(self):
        r = self.client.get("/api/v1/admin/bridges-lifecycle",
                            headers=self.auth())
        self.assertEqual(r.status_code, 200)
        items = r.json()["items"]
        self.assertEqual(items[0]["bridge_id"], "mac:a")
        self.assertEqual(items[0]["status"], "active")

    def test_retire_requires_route_confirmation(self):
        r = self.client.post("/api/v1/admin/bridges/mac:a/retire",
                             headers=self.auth(),
                             json={"reason": "x", "confirm_route": "mac:other"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["code"],
                         "route_confirmation_required")

    def test_force_isolate_requires_double_confirmation(self):
        # confirm=false → 400
        r = self.client.post("/api/v1/admin/bridges/mac:a/force-isolate",
                             headers=self.auth(),
                             json={"confirm": False,
                                   "confirm_route": "mac:a"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["code"],
                         "confirmation_required")
        # confirm_route 不匹配 → 400
        r = self.client.post("/api/v1/admin/bridges/mac:a/force-isolate",
                             headers=self.auth(),
                             json={"confirm": True,
                                   "confirm_route": "mac:wrong"})
        self.assertEqual(r.status_code, 400)
        # 状态未被改动
        self.assertEqual(br.get_bridge(self.ledger.conn, "mac:a")["status"],
                         "active")

    def test_retire_blocked_when_drain_incomplete(self):
        with self._patch_data_root():
            r = self.client.post("/api/v1/admin/bridges/mac:a/drain",
                                 headers=self.auth(), json={"reason": "x"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["bridge"]["status"], "draining")
            # drain 六项未全过（调度器未确认应用+桥不可达）→ 退役 409
            r = self.client.post("/api/v1/admin/bridges/mac:a/retire",
                                 headers=self.auth(),
                                 json={"reason": "x",
                                       "confirm_route": "mac:a"})
            self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(br.get_bridge(self.ledger.conn, "mac:a")["status"],
                         "draining")

    def test_token_rotate_and_revoke_fail_closed(self):
        with self._patch_data_root():
            r = self.client.post("/api/v1/admin/bridges/mac:a/token/rotate",
                                 headers=self.auth(),
                                 json={"token": "new-secret-token"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["version"], 1)
            # token 明文不落响应（只有 hint）
            self.assertNotIn("new-secret-token", r.text)
            # 未 retired 吊销 → 409（fail closed）
            r = self.client.post("/api/v1/admin/bridges/mac:a/token/revoke",
                                 headers=self.auth(), json={"version": 1})
            self.assertEqual(r.status_code, 409, r.text)

    def test_reactivate_requires_retired(self):
        r = self.client.post("/api/v1/admin/bridges/mac:a/reactivate",
                             headers=self.auth(), json={"reason": "x"})
        self.assertEqual(r.status_code, 409)

    def test_auth_required(self):
        r = self.client.get("/api/v1/admin/bridges-lifecycle")
        self.assertIn(r.status_code, (401, 403))
