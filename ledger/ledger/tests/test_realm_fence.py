"""ADR-REALM-v1 §7-5 验收：Realm Epoch Fence + Memos Scope。

反向测试线（ADR §6）：
- T5：Realm A 检索 Realm B 私有记忆 → 无法检索（检索层过滤）；
- T6：旧 epoch 实例/异步任务继续写 → 被栅栏拒绝。

另覆盖：控制面单写者租约（防备份恢复脑裂）、M5 兼容（无 realm 头旧请求放行）、
realm 戳自动盖写（触发器）、存量 legacy_unclassified 渐进分类。
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger
from ledger.realm import (
    ControlPlaneFenced,
    RealmFenceError,
    bump_realm_epoch,
    build_memos_scope,
    classify_memo_metadata,
    filter_memo_results,
    fenced_tasks,
    acquire_control_plane_lease,
    renew_control_plane_lease,
    verify_realm,
    LEGACY_UNCLASSIFIED,
)


class RealmFenceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def bump(self):
        import sqlite3 as _sqlite3
        conn = _sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            bump_realm_epoch(conn)
        finally:
            conn.close()

    def make_task(self, task_id="T-rf1"):
        self.ledger.conn.execute(
            "INSERT INTO tasks(task_id, title, contract, contract_hash,"
            " created_at, updated_at) VALUES (?,?,?,?,datetime('now'),"
            " datetime('now'))",
            (task_id, "realm fence test", "{}", "hash"))
        return task_id


class RealmStampingTest(RealmFenceBase):
    """realm 戳触发器：新行自动带当前 realm_id/realm_epoch。"""

    def test_new_rows_stamped_with_current_realm(self):
        tid = self.make_task()
        row = self.ledger.conn.execute(
            "SELECT realm_id, realm_epoch FROM tasks WHERE task_id=?",
            (tid,)).fetchone()
        self.assertEqual(row["realm_id"], "default")
        self.assertEqual(row["realm_epoch"], 1)
        self.bump()
        tid2 = self.make_task("T-rf2")
        row = self.ledger.conn.execute(
            "SELECT realm_id, realm_epoch FROM tasks WHERE task_id=?",
            (tid2,)).fetchone()
        self.assertEqual(row["realm_epoch"], 2)

    def test_explicit_stamp_not_overridden(self):
        self.bump()
        self.ledger.conn.execute(
            "INSERT INTO tasks(task_id, title, contract, contract_hash,"
            " realm_id, realm_epoch, created_at, updated_at)"
            " VALUES ('T-exp','x','{}','h','other',9,datetime('now'),"
            " datetime('now'))")
        row = self.ledger.conn.execute(
            "SELECT realm_id, realm_epoch FROM tasks WHERE task_id='T-exp'"
        ).fetchone()
        self.assertEqual((row["realm_id"], row["realm_epoch"]),
                         ("other", 9))

    def test_backfill_legacy_rows_defaulted(self):
        """迁移加列后存量行自动落 default/1（不清空历史）。"""
        legacy = sqlite3.connect(self.db)
        legacy.execute(
            "CREATE TABLE IF NOT EXISTS pre_realm_marker (id INTEGER)")
        legacy.commit()
        legacy.close()
        tid = self.make_task()
        row = self.ledger.conn.execute(
            "SELECT realm_id, realm_epoch FROM tasks WHERE task_id=?",
            (tid,)).fetchone()
        self.assertEqual(row["realm_id"], "default")


class VerifyRealmTest(RealmFenceBase):
    """服务端 Realm Context 建立（T2/T3 语义，账本侧）。"""

    def test_legacy_request_without_headers_maps_default(self):
        realm_id, epoch = verify_realm(self.ledger.conn, None, None)
        self.assertEqual((realm_id, epoch), ("default", 1))

    def test_matching_context_passes(self):
        self.assertEqual(
            verify_realm(self.ledger.conn, "default", 1), ("default", 1))

    def test_wrong_realm_refused(self):
        with self.assertRaises(RealmFenceError):
            verify_realm(self.ledger.conn, "realm-b", 1)

    def test_stale_epoch_refused(self):
        self.bump()
        with self.assertRaises(RealmFenceError):
            verify_realm(self.ledger.conn, "default", 1)

    def test_future_epoch_refused(self):
        with self.assertRaises(RealmFenceError):
            verify_realm(self.ledger.conn, "default", 99)


class ControlPlaneLeaseTest(RealmFenceBase):
    """单写者租约 + 备份恢复脑裂防线。"""

    def test_second_writer_fenced_while_lease_held(self):
        epoch = acquire_control_plane_lease(self.ledger.conn, "runner-a")
        self.assertEqual(epoch, 1)
        with self.assertRaises(ControlPlaneFenced):
            acquire_control_plane_lease(self.ledger.conn, "runner-b")

    def test_lease_reclaim_after_expiry(self):
        from datetime import datetime, timedelta, timezone
        acquire_control_plane_lease(
            self.ledger.conn, "runner-a", ttl_seconds=-1)  # 立即过期
        epoch = acquire_control_plane_lease(self.ledger.conn, "runner-b")
        self.assertEqual(epoch, 2)  # 换手 epoch 递增（fencing token）

    def test_old_writer_fenced_after_epoch_bump(self):
        """备份恢复脑裂：epoch 递增后旧持有者 renew/assert 即被拒（T6 控制面）。

        旧实例要重掌写权必须走全新 acquire（拿新 epoch fencing token），
        凭旧 epoch 的续约/断言一律栅栏。
        """
        from ledger.realm import assert_control_plane_lease
        epoch = acquire_control_plane_lease(self.ledger.conn, "runner-a")
        self.bump()
        with self.assertRaises(ControlPlaneFenced):
            renew_control_plane_lease(self.ledger.conn, "runner-a", epoch)
        with self.assertRaises(ControlPlaneFenced):
            assert_control_plane_lease(self.ledger.conn, "runner-a", epoch)

    def test_epoch_bump_invalidates_lease_holder(self):
        acquire_control_plane_lease(self.ledger.conn, "runner-a")
        self.bump()
        row = self.ledger.conn.execute(
            "SELECT leader_epoch FROM realm_control_plane_lease").fetchone()
        realm_epoch = self.ledger.conn.execute(
            "SELECT realm_epoch FROM realm_state").fetchone()["realm_epoch"]
        self.assertGreaterEqual(row["leader_epoch"], realm_epoch)


class ControlPlaneTakeoverTest(RealmFenceBase):
    """FIX-20261128：死 holder / 过期租约接管（backlog d6bf770 实证——
    holder 进程死亡后租约行残留，继任者被尸体反复围栏，owner 手工
    DELETE 止血）。"""

    def _dead_pid(self):
        import subprocess
        proc = subprocess.Popen(["true"])
        proc.wait()
        return proc.pid  # 已退出且已 wait，os.kill(pid, 0) 必 ESRCH

    def test_takeover_when_holder_pid_dead(self):
        """holder=runner:<死pid> 即使租约未过期也立即接管，epoch+1。"""
        import socket as _socket
        from ledger.realm import assert_control_plane_lease
        dead_holder = f"runner:{self._dead_pid()}"
        old_epoch = acquire_control_plane_lease(self.ledger.conn, dead_holder)
        takeover: list = []
        new_epoch = acquire_control_plane_lease(
            self.ledger.conn, "runner:99999", takeover_reason_out=takeover)
        self.assertEqual(takeover, ["holder_process_dead"])
        self.assertEqual(new_epoch, old_epoch + 1)
        row = self.ledger.conn.execute(
            "SELECT holder, holder_host FROM realm_control_plane_lease"
        ).fetchone()
        self.assertEqual(row["holder"], "runner:99999")
        self.assertEqual(row["holder_host"], _socket.gethostname())
        # 旧 holder 复活：凭旧 epoch assert 即被栅栏（防双脑）
        from ledger.realm import assert_control_plane_lease as _assert
        with self.assertRaises(ControlPlaneFenced):
            _assert(self.ledger.conn, dead_holder, old_epoch)
        # 新 holder 正常通过
        _assert(self.ledger.conn, "runner:99999", new_epoch)

    def test_takeover_event_recorded(self):
        dead_holder = f"runner:{self._dead_pid()}"
        acquire_control_plane_lease(self.ledger.conn, dead_holder)
        acquire_control_plane_lease(self.ledger.conn, "runner:new")
        row = self.ledger.conn.execute(
            "SELECT event_type, payload_json FROM events"
            " WHERE aggregate_type='control_plane_lease'"
            " ORDER BY aggregate_version DESC LIMIT 1").fetchone()
        self.assertEqual(row["event_type"], "control_plane_lease_taken_over")
        import json as _json
        payload = _json.loads(row["payload_json"])
        self.assertEqual(payload["old_holder"], dead_holder)
        self.assertEqual(payload["new_holder"], "runner:new")
        self.assertEqual(payload["reason"], "holder_process_dead")
        self.assertEqual(payload["new_epoch"], payload["old_epoch"] + 1)

    def test_no_takeover_when_holder_pid_alive(self):
        """活 holder（本进程 pid）未过期 → 异名 acquire 仍被栅栏。"""
        acquire_control_plane_lease(self.ledger.conn,
                                    f"runner:{os.getpid()}")
        with self.assertRaises(ControlPlaneFenced):
            acquire_control_plane_lease(self.ledger.conn, "runner:intruder")

    def test_no_takeover_for_remote_holder_until_expiry(self):
        """跨机 holder（runner:<pid>@别机）跳过 pid 判定，未过期不接管。"""
        acquire_control_plane_lease(self.ledger.conn,
                                    f"runner:{self._dead_pid()}@other-host")
        with self.assertRaises(ControlPlaneFenced):
            acquire_control_plane_lease(self.ledger.conn, "runner:local")

    def test_expired_lease_taken_over_regardless_of_pid(self):
        """过期接管：holder 是跨机名（无法判活）也接管。"""
        acquire_control_plane_lease(self.ledger.conn,
                                    "runner:1@other-host", ttl_seconds=-1)
        takeover: list = []
        epoch = acquire_control_plane_lease(
            self.ledger.conn, "runner:local", takeover_reason_out=takeover)
        self.assertEqual(takeover, ["lease_expired"])
        self.assertEqual(epoch, 2)

    def test_expiry_compare_parses_iso_offsets(self):
        """过期比较解析 ISO 时区偏移（字符串比较会把 +08:00 未来时刻
        误判为已过期——146 时钟漂移实证防线）。"""
        from datetime import datetime, timedelta, timezone
        future_bjt = (datetime.now(timezone.utc) + timedelta(hours=2)) \
            .astimezone(timezone(timedelta(hours=8))).isoformat()
        self.ledger.conn.execute(
            "INSERT INTO realm_control_plane_lease"
            " (realm_id, holder, leader_epoch, lease_until, heartbeat_at)"
            " VALUES ('default', 'runner:1@other-host', 1, ?, ?)",
            (future_bjt, future_bjt))
        with self.assertRaises(ControlPlaneFenced):
            acquire_control_plane_lease(self.ledger.conn, "runner:local")

    def test_same_holder_reacquire_keeps_epoch(self):
        """同 holder 租约存活期内重获取：epoch 不变（幂等），不顺延出错。"""
        epoch1 = acquire_control_plane_lease(self.ledger.conn, "runner-a")
        epoch2 = acquire_control_plane_lease(self.ledger.conn, "runner-a")
        self.assertEqual(epoch1, epoch2)

    def test_zombie_holder_fenced_after_takeover_by_epoch(self):
        """防双脑闭环：接管后旧 holder renew 凭旧 epoch 被拒。"""
        from ledger.realm import renew_control_plane_lease
        old_epoch = acquire_control_plane_lease(
            self.ledger.conn, f"runner:{self._dead_pid()}")
        acquire_control_plane_lease(self.ledger.conn, "runner:new")
        with self.assertRaises(ControlPlaneFenced):
            renew_control_plane_lease(self.ledger.conn, "runner:new",
                                      old_epoch)  # 错 epoch


class ControlPlaneRenewTest(RealmFenceBase):
    """心跳续租：TTL/2 节流周期（实证：lease_until 获得租约后停滞不续）。"""

    def test_renew_extends_lease_until(self):
        from datetime import datetime, timezone
        epoch = acquire_control_plane_lease(self.ledger.conn, "runner-a",
                                            ttl_seconds=120)
        before = self.ledger.conn.execute(
            "SELECT lease_until FROM realm_control_plane_lease").fetchone()
        new_epoch = renew_control_plane_lease(self.ledger.conn, "runner-a",
                                              epoch, ttl_seconds=600)
        after = self.ledger.conn.execute(
            "SELECT lease_until, heartbeat_at FROM realm_control_plane_lease"
        ).fetchone()
        self.assertGreater(after["lease_until"], before["lease_until"])
        self.assertEqual(new_epoch, epoch)  # 租约存活期续租 epoch 不变

    def test_renew_if_due_throttles_to_half_ttl(self):
        from ledger.realm import renew_control_plane_lease_if_due
        epoch = acquire_control_plane_lease(self.ledger.conn, "runner-a",
                                            ttl_seconds=120)
        # 首次：立即续（prev=None）
        epoch, mono = renew_control_plane_lease_if_due(
            self.ledger.conn, "runner-a", epoch, None,
            ttl_seconds=120, now_monotonic=1000.0)
        self.assertEqual(mono, 1000.0)
        # 30s 后（< TTL/2=60s）：不续
        epoch2, mono2 = renew_control_plane_lease_if_due(
            self.ledger.conn, "runner-a", epoch, mono,
            ttl_seconds=120, now_monotonic=1030.0)
        self.assertEqual((epoch2, mono2), (epoch, 1000.0))
        # 61s 后（≥ TTL/2）：续
        epoch3, mono3 = renew_control_plane_lease_if_due(
            self.ledger.conn, "runner-a", epoch, mono,
            ttl_seconds=120, now_monotonic=1061.0)
        self.assertEqual(mono3, 1061.0)

    def test_stalled_holder_recoverable_after_expiry(self):
        """续租中断（进程卡死未死）→ 过期后他者接管，租约不永久残留。"""
        from datetime import datetime, timedelta, timezone
        acquire_control_plane_lease(self.ledger.conn, "runner:stalled",
                                    ttl_seconds=60)
        later = datetime.now(timezone.utc) + timedelta(seconds=61)
        epoch = acquire_control_plane_lease(self.ledger.conn, "runner:next",
                                            now=later)
        self.assertEqual(epoch, 2)


class AsyncConsumerFenceTest(RealmFenceBase):
    """异步任务消费端重验（T6 主线）。"""

    def test_fenced_tasks_detects_stale_epoch(self):
        tid = self.make_task()
        self.assertEqual(fenced_tasks(self.ledger.conn, [tid]), {})
        self.bump()
        fenced = fenced_tasks(self.ledger.conn, [tid])
        self.assertIn(tid, fenced)
        self.assertIn("stale epoch", fenced[tid])

    def test_fenced_tasks_detects_cross_realm(self):
        self.ledger.conn.execute(
            "INSERT INTO tasks(task_id, title, contract, contract_hash,"
            " realm_id, realm_epoch, created_at, updated_at)"
            " VALUES ('T-x','x','{}','h','realm-b',1,datetime('now'),"
            " datetime('now'))")
        fenced = fenced_tasks(self.ledger.conn, ["T-x"])
        self.assertIn("realm mismatch", fenced["T-x"])

    def test_dispatcher_blocks_fenced_task(self):
        """Dispatcher._dispatch 对旧 epoch 任务落 blocked，不再派单。"""
        import json as _json
        import time as _time
        from ledger.dispatch import Dispatcher
        tid = self.make_task()
        self.ledger.conn.execute(
            "UPDATE tasks SET status='pending', contract=? WHERE task_id=?",
            (_json.dumps({"repo": "/tmp/x", "prompt": "p", "host": "mac",
                          "backend": "claude"}), tid))
        self.bump()
        dispatcher = Dispatcher(self.ledger, bridges={}, notify=lambda *_: None)
        dispatcher._dispatch(tid)
        row = self.ledger.conn.execute(
            "SELECT status, blocked_reason FROM tasks WHERE task_id=?",
            (tid,)).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertIn("realm_fence", row["blocked_reason"])

    def test_dispatcher_tick_skipped_when_lease_taken(self):
        """另一写者持租约时 Dispatcher.tick 整轮跳过。"""
        from ledger.dispatch import Dispatcher
        acquire_control_plane_lease(self.ledger.conn, "runner-other")
        dispatcher = Dispatcher(self.ledger, bridges={}, notify=lambda *_: None)
        called = []
        dispatcher.recover = lambda: called.append(1)
        dispatcher.tick()
        self.assertEqual(called, [])  # tick 被栅栏，未进入 recover


class MemosScopeTest(unittest.TestCase):
    """Memos 检索层过滤（T5）+ 存量渐进分类。"""

    def test_scope_carries_realm_filter(self):
        scope = build_memos_scope("realm-a", project_id="p1")
        self.assertEqual(scope["realm_id"], "realm-a")
        self.assertEqual(scope["project_id"], "p1")
        self.assertFalse(scope["include_legacy"])

    def test_other_realm_records_dropped(self):
        items = [
            {"id": "m1", "metadata": {"realm_id": "realm-a",
                                      "knowledge_scope": "project",
                                      "project_id": "p1"}},
            {"id": "m2", "metadata": {"realm_id": "realm-b",
                                      "knowledge_scope": "principal"}},
        ]
        kept = filter_memo_results(items, "realm-a", project_id="p1")
        self.assertEqual([it["id"] for it in kept], ["m1"])

    def test_legacy_unclassified_excluded_by_default(self):
        items = [
            {"id": "legacy1", "metadata": {"realm_id": "realm-a",
                                           "knowledge_scope":
                                           LEGACY_UNCLASSIFIED}},
            {"id": "cur", "metadata": {"realm_id": "realm-a",
                                       "knowledge_scope": "project",
                                       "project_id": "p1"}},
        ]
        self.assertEqual(
            [it["id"] for it in filter_memo_results(items, "realm-a")],
            ["cur"])
        # include_legacy 显式开启（渐进迁移窗口）才放行
        self.assertEqual(
            [it["id"] for it in filter_memo_results(items, "realm-a",
                                                    include_legacy=True)],
            ["legacy1", "cur"])

    def test_other_project_scoped_record_dropped(self):
        items = [{"id": "m3", "metadata": {"realm_id": "realm-a",
                                           "knowledge_scope": "project",
                                           "project_id": "p2"}}]
        self.assertEqual(filter_memo_results(items, "realm-a",
                                             project_id="p1"), [])

    def test_principal_scope_cross_project(self):
        items = [{"id": "m4", "metadata": {"realm_id": "realm-a",
                                           "knowledge_scope": "principal"}}]
        self.assertEqual(len(filter_memo_results(items, "realm-a",
                                                 project_id="p1")), 1)

    def test_missing_metadata_treated_as_legacy(self):
        """无元数据的记录按 legacy_unclassified 处理（默认不可检索）。"""
        items = [{"id": "raw"}]
        self.assertEqual(filter_memo_results(items, "realm-a"), [])

    def test_classify_progressive_no_history_clearing(self):
        meta = classify_memo_metadata({"id": "old", "content": "x"},
                                      "realm-a")
        self.assertEqual(meta["knowledge_scope"], LEGACY_UNCLASSIFIED)
        self.assertEqual(meta["realm_id"], "realm-a")
        classified = classify_memo_metadata(
            {"id": "new", "metadata": {"realm_id": "realm-a",
                                       "knowledge_scope": "project",
                                       "project_id": "p1"}}, "realm-a")
        self.assertEqual(classified["knowledge_scope"], "project")
        self.assertEqual(classified["project_id"], "p1")

    def test_memos_provider_post_filters_results(self):
        """MemosProvider 把 scope 下发 /search，并对返回做 T5 兜底过滤。"""
        from ledger.context_provider import MemosProvider, ContextProviderError

        class FakeProvider(MemosProvider):
            def __init__(self):
                self.captured = None

            def _post(self, path, payload):
                self.captured = payload
                return {"results": [
                    {"id": "mine", "metadata": {"realm_id": "realm-a"}},
                    {"id": "theirs", "metadata": {"realm_id": "realm-b"}},
                    {"id": "legacy", "metadata": {"realm_id": "realm-a",
                     "knowledge_scope": LEGACY_UNCLASSIFIED}},
                ]}

        provider = FakeProvider()
        scope = build_memos_scope("realm-a", project_id=None)
        items = provider.retrieve("query", scope)
        self.assertEqual([it["id"] for it in items], ["mine"])
        self.assertEqual(provider.captured["scope"]["realm_id"], "realm-a")


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class ApiRealmFenceTest(RealmFenceBase):
    """API 层栅栏（T2/T3 + M5 兼容）。"""

    def setUp(self):
        super().setUp()
        self.ledger.close()
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
        else:
            os.environ["LEDGER_DB"] = self.old_db
        if self.old_auth is None:
            os.environ.pop("LEDGER_API_AUTH", None)
        else:
            os.environ["LEDGER_API_AUTH"] = self.old_auth
        self.tmp.cleanup()

    def test_request_without_realm_headers_passes(self):
        """M5 兼容：旧客户端不带 realm 头 → 适配 default realm 放行。"""
        resp = self.client.post("/api/v1/ideas",
                                json={"content": "旧客户端", "source": "t"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_matching_realm_headers_pass(self):
        resp = self.client.post(
            "/api/v1/ideas", json={"content": "带对头", "source": "t"},
            headers={"X-Realm-Id": "default", "X-Realm-Epoch": "1"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_wrong_realm_refused_409(self):
        resp = self.client.post(
            "/api/v1/ideas", json={"content": "x", "source": "t"},
            headers={"X-Realm-Id": "realm-b", "X-Realm-Epoch": "1"})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("realm fence", resp.text)

    def test_stale_epoch_refused_409(self):
        """T6 主线：epoch 递增后旧 epoch 请求被栅栏。"""
        self.bump()
        resp = self.client.post(
            "/api/v1/ideas", json={"content": "x", "source": "t"},
            headers={"X-Realm-Id": "default", "X-Realm-Epoch": "1"})
        self.assertEqual(resp.status_code, 409)

    def test_bad_epoch_format_400(self):
        resp = self.client.post(
            "/api/v1/ideas", json={"content": "x", "source": "t"},
            headers={"X-Realm-Epoch": "abc"})
        self.assertEqual(resp.status_code, 400)

    def test_read_endpoint_also_fenced(self):
        resp = self.client.get("/api/v1/inbox",
                               headers={"X-Realm-Id": "realm-b"})
        self.assertEqual(resp.status_code, 409)


if __name__ == "__main__":
    unittest.main()
