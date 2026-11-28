"""AND-RT-05A Push 通知基建骨架 G0 验收。

覆盖：设备注册/注销/查询；事件→outbox→mock send 全链路；
凭证缺失降级路径（FCM isAvailable=False → skipped）；重试退避；
白名单外的 token delta 类事件绝不生成 push。
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger import Ledger
from ledger.push import (
    FcmPushProvider,
    MockPushProvider,
    PushDispatcher,
    list_devices,
    migrate_up,
    outbox_sample,
    register_device,
    unregister_device,
)


class PushInfraTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        self.conn = sqlite3.connect(self.db)
        self.conn.row_factory = sqlite3.Row

    def tearDown(self):
        self.ledger.close()
        self.conn.close()
        self.tmp.cleanup()

    def register(self, device_id="dev-1", provider="mock", token="tok-1"):
        return register_device(self.conn, device_id=device_id,
                               push_provider=provider, push_token=token)

    def _make_events(self):
        """走真实状态机生成 push-worthy 与非 push-worthy 事件。"""
        tid = self.ledger.create_task("推送联调任务", "repo:demo")
        self.ledger.transition_task(tid, "pending", actor_type="human")
        self.ledger.transition_task(tid, "dispatched", actor_type="dispatcher")
        self.ledger.transition_task(tid, "running", actor_type="dispatcher")
        self.ledger.transition_task(tid, "reviewing", actor_type="agent")
        self.ledger.transition_task(tid, "awaiting_merge", actor_type="agent")
        return tid

    def test_device_register_upsert_and_unregister(self):
        dev = self.register()
        self.assertEqual(dev["push_provider"], "mock")
        # Upsert：同 device_id 刷新 token
        dev2 = self.register(token="tok-2")
        self.assertEqual(dev2["push_token"], "tok-2")
        self.assertEqual(len(list_devices(self.conn)), 1)
        # 非法 provider 拒绝
        with self.assertRaises(ValueError):
            register_device(self.conn, device_id="dev-x",
                            push_provider="apns", push_token="t")
        self.assertTrue(unregister_device(self.conn, "dev-1"))
        self.assertEqual(list_devices(self.conn), [])
        self.assertFalse(unregister_device(self.conn, "dev-1"))

    def test_event_to_outbox_to_mock_send_full_chain(self):
        self.register()
        self._make_events()
        dispatcher = PushDispatcher(self.conn)
        generated = dispatcher.scan_events()
        # 只推 awaiting_merge（approval_required），dispatched/running 不推
        self.assertEqual(len(generated), 1)
        rows = outbox_sample(self.conn)
        self.assertEqual(rows[0]["push_kind"], "approval_required")
        self.assertEqual(rows[0]["status"], "pending")
        result = dispatcher.flush_outbox()
        self.assertEqual(result, {"sent": 1, "failed": 0})
        rows = outbox_sample(self.conn)
        self.assertEqual(rows[0]["status"], "sent")
        self.assertIn("aggregate_id", rows[0]["payload"])
        # 敏感信息不进 payload：无 transcript 类字段
        self.assertNotIn("transcript", rows[0]["payload"])

    def test_token_delta_never_pushed(self):
        self.register()
        # 直接写入一个白名单外事件（模拟任何 token delta / 低值事件）
        self.conn.execute(
            "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
            " aggregate_version, event_type, actor_type, occurred_at,"
            " recorded_at, payload_json) VALUES (?,?,?,?,?,?,?,?,?)",
            ("e-delta", "attempt", "a-1", 1, "attempt.token_delta",
             "agent", "2026-11-19T15:00:00+00:00",
             "2026-11-19T15:00:00+00:00", "{}"))
        dispatcher = PushDispatcher(self.conn)
        self.assertEqual(dispatcher.scan_events(), [])
        self.assertEqual(outbox_sample(self.conn), [])

    def test_fcm_missing_credentials_degrades_to_skipped(self):
        self.register(device_id="dev-fcm", provider="fcm", token="fcm-tok")
        self._make_events()
        provider = FcmPushProvider()
        self.assertFalse(provider.is_available())
        dispatcher = PushDispatcher(self.conn)
        generated = dispatcher.scan_events()
        self.assertEqual(len(generated), 1)
        rows = outbox_sample(self.conn)
        self.assertEqual(rows[0]["status"], "skipped")
        # skipped 不参与发送，flush 无事发生
        self.assertEqual(dispatcher.flush_outbox(), {"sent": 0, "failed": 0})

    def test_retry_with_backoff_then_fail(self):
        self.register()
        self._make_events()
        sleeps: list[float] = []

        class FailingProvider(MockPushProvider):
            def send(self, push_token, payload):
                raise RuntimeError("模拟通道故障")

        dispatcher = PushDispatcher(
            self.conn,
            providers={"mock": FailingProvider()},
            sleep=sleeps.append)
        dispatcher.scan_events()
        result = dispatcher.flush_outbox()
        self.assertEqual(result, {"sent": 0, "failed": 1})
        self.assertEqual(sleeps, [1.0, 2.0])  # 指数退避：1s, 2s（共 3 次尝试）
        rows = outbox_sample(self.conn)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["attempts"], 3)
        self.assertIn("模拟通道故障", rows[0]["last_error"])

    def test_migration_idempotent_and_wired_into_ledger(self):
        migrate_up(self.conn)  # 重复跑不炸
        tables = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("device_push", tables)
        self.assertIn("push_outbox", tables)


if __name__ == "__main__":
    unittest.main()
