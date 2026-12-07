"""LOCK-CRASH-WAVE3（2026-11-30 第三波 crash-loop）回归测试。

病灶复现（任务背景实证）：调度器主连接在 SSH 慢操作（门禁跑测试数分钟）
前 SELECT 建立 WAL 读快照；SSH 期间进程内另一连接（g15 线程等）写推进
WAL；SSH 后第一笔写（touch_lease/record_validation）立即 BUSY_SNAPSHOT
（busy_timeout 不适用），v0.9.1 的单语句兜底重试不传 conn 无法 ROLLBACK
重置快照，同连接重试永不成功 → 40s+ 写不进 → tick error → exit42。

本文件断言修复后行为：
1. touch_lease 走 _tx（重试先 ROLLBACK 重置快照），持快照+慢操作场景
   下写最终成功、不抛 BUSY；
2. Ledger.reset_stale_tx 在慢操作前复位读快照，后续写零重试一次成功；
3. 进程级连接登记簿 dump_conn_states 列出所有连接的 in_transaction；
4. exec_with_lock_retry 重试时打 [lock-retry] 观测行（waited_ms/
   in_transaction/连接标识）；
5. 模拟"连接 A 持快照+慢操作，连接 B 高频写"端到端场景：A 的写最终
   成功、无 BUSY 上抛（不 exit42）。

stdlib unittest，裸跑可过；禁真 ssh/真桥。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import db as _db
from ledger.core import Ledger


def _mk_ledger(tmp: str) -> Ledger:
    return Ledger(os.path.join(tmp, "ledger.db"))


class TouchLeaseSnapshotRecoveryTest(unittest.TestCase):
    """修复 1：touch_lease 走 _tx——持旧读快照写入 BUSY_SNAPSHOT 时
    重试先 ROLLBACK 重置快照，写最终成功（旧路径直挂 conn.execute，
    兜底重试不传 conn，同连接重试永不成功 → exit42）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = _mk_ledger(self.tmp)
        tid = self.L.create_task("wave3-touch-lease", "{}", force_dup=True)
        self.L.transition_task(tid, "pending", actor_type="test")
        self.L.transition_task(tid, "dispatched", actor_type="test")
        self.L.transition_task(tid, "running", actor_type="test")
        self.aid = self.L.create_attempt(tid, backend="claude", actor="test")
        # 第二连接（模拟 g15 线程等进程内写者）
        self.other = _db.connect(self.L.db_path, isolation_level=None)

    def tearDown(self):
        for conn in (self.other,):
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                conn.close()
            except sqlite3.Error:
                pass
        self.L.close()

    def _poison_main_snapshot(self):
        """主连接持过期读快照：deferred BEGIN + SELECT，另一连接提交新写。"""
        self.L.conn.execute("BEGIN")
        self.L.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
        self.other.execute(
            "INSERT INTO dispatcher_meta (key, value, updated_at)"
            " VALUES ('wave3-probe', '1', 'now')")

    def test_touch_lease_survives_stale_snapshot(self):
        """核心断言：持快照 + 并发写下 touch_lease 不抛 BUSY、最终落库。"""
        self._poison_main_snapshot()
        # 旧代码路径（直挂 execute 且重试不传 conn）此处必炸；修复后
        # _tx 重试先 ROLLBACK 重置快照，第二次尝试即成功。
        self.L.touch_lease(self.aid, ttl_seconds=120)
        row = self.L.conn.execute(
            "SELECT lease_until FROM attempts WHERE attempt_id=?",
            (self.aid,)).fetchone()
        self.assertIsNotNone(row["lease_until"])
        self.assertGreater(row["lease_until"], "")

    def test_reset_stale_tx_clears_snapshot_before_slow_op(self):
        """修复 2：慢操作前 reset_stale_tx 复位快照，后续写零重试成功。"""
        self.L.conn.execute("BEGIN")
        self.L.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
        self.other.execute(
            "INSERT INTO dispatcher_meta (key, value, updated_at)"
            " VALUES ('wave3-probe2', '1', 'now')")
        self.assertTrue(self.L.conn.in_transaction)
        self.L.reset_stale_tx("test:pre_ssh")
        self.assertFalse(self.L.conn.in_transaction)
        # 复位后写一次成功（无 BUSY_SNAPSHOT）
        self.L.touch_lease(self.aid, ttl_seconds=60)
        row = self.L.conn.execute(
            "SELECT lease_until FROM attempts WHERE attempt_id=?",
            (self.aid,)).fetchone()
        self.assertTrue(row["lease_until"])

    def test_reset_stale_tx_noop_when_clean(self):
        """无残留事务时 reset_stale_tx 是零成本 no-op（不 ROLLBACK）。"""
        self.assertFalse(self.L.conn.in_transaction)
        self.L.reset_stale_tx("test:clean")   # 不抛、不改变状态
        self.assertFalse(self.L.conn.in_transaction)


class ConnRegistryDumpTest(unittest.TestCase):
    """修复 3：进程级连接登记簿——锁错误时 dump 进程内全部连接的
    in_transaction（lsof 看不见进程内事务态，三波 crash-loop 的
    '外部 FREE 但写不进'悖论答案在这里）。"""

    def test_dump_lists_all_registered_conns(self):
        tmp = tempfile.mkdtemp()
        L = _mk_ledger(tmp)
        self.addCleanup(L.close)
        other = _db.connect(L.db_path, isolation_level=None,
                            component="g15-thread")
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")   # 持写事务
        try:
            dump = _db.dump_conn_states()
            self.assertIn("in_transaction=True", dump)
            self.assertIn("g15-thread", dump)
            self.assertIn("ledger", dump)   # Ledger 主连接组件名
        finally:
            other.execute("ROLLBACK")

    def test_closed_conn_unregistered(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "t.db")
        conn = _db.connect(path, component="ephemeral")
        cid = conn.conn_id
        conn.close()
        dump = _db.dump_conn_states()
        self.assertNotIn(cid, dump)


class LockRetryObservabilityTest(unittest.TestCase):
    """修复 4：锁重试观测行——每次重试打 [lock-retry]（waited_ms/
    attempt/in_transaction/连接标识），慢写者是谁从日志直接可读。"""

    def test_retry_emits_observability_line(self):
        import io
        from contextlib import redirect_stdout
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "t.db")
        conn = _db.connect(path, isolation_level=None, component="obs")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE t (x INTEGER)")
        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            if calls["n"] < 2:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        buf = io.StringIO()
        with redirect_stdout(buf):
            out = _db.exec_with_lock_retry(_fn, conn=conn,
                                           sleeper=lambda s: None)
        self.assertEqual(out, "ok")
        line = buf.getvalue()
        self.assertIn("[lock-retry]", line)
        self.assertIn("attempt=1/3", line)
        self.assertIn("waited_ms=", line)
        self.assertIn("in_transaction=", line)
        self.assertIn("obs#", line)   # 连接标识（组件名#id）


class EndToEndSnapshotPlusSlowOpTest(unittest.TestCase):
    """修复 5（任务合同第 5 条）：模拟'连接 A 持快照+慢操作，连接 B
    高频写'场景——A 的写最终成功、无 BUSY 上抛（不 exit42）。"""

    def test_snapshot_holder_write_survives_concurrent_writer(self):
        tmp = tempfile.mkdtemp()
        L = _mk_ledger(tmp)
        self.addCleanup(L.close)
        tid = L.create_task("wave3-e2e", "{}", force_dup=True)
        L.transition_task(tid, "pending", actor_type="test")
        L.transition_task(tid, "dispatched", actor_type="test")
        L.transition_task(tid, "running", actor_type="test")
        aid = L.create_attempt(tid, backend="claude", actor="test")

        stop = threading.Event()
        errors: list[BaseException] = []
        writer_ready = threading.Event()

        def high_freq_writer():
            """连接 B：模拟 g15 线程/monitor 高频写，持续推进 WAL。"""
            conn = _db.connect(L.db_path, isolation_level=None,
                               component="wave3-writer")
            try:
                writer_ready.set()
                i = 0
                while not stop.is_set():
                    try:
                        conn.execute(
                            "INSERT INTO dispatcher_meta (key, value,"
                            " updated_at) VALUES (?,?,?)"
                            " ON CONFLICT(key) DO UPDATE SET value=?",
                            (f"wave3-hf-{i % 8}", str(i), "now", str(i)))
                        i += 1
                        time.sleep(0.005)
                    except sqlite3.OperationalError:
                        time.sleep(0.01)   # 锁冲突退避，不炸线程
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        th = threading.Thread(target=high_freq_writer)
        th.start()
        self.assertTrue(writer_ready.wait(5), "高频写线程未就绪")
        try:
            # 连接 A（主连接）：SELECT 建立读快照 → 慢操作（模拟 ssh
            # 跑测试 0.5s）→ 写。修复前此处 BUSY_SNAPSHOT 重试永不成功。
            L.conn.execute("BEGIN")
            L.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
            time.sleep(0.5)   # 慢操作窗口：WAL 被高频写者持续推进
            L.touch_lease(aid, ttl_seconds=120)   # 必须最终成功
            row = L.conn.execute(
                "SELECT lease_until FROM attempts WHERE attempt_id=?",
                (aid,)).fetchone()
            self.assertTrue(row["lease_until"],
                            "持快照+慢操作后写必须最终落库（不 exit42）")
        finally:
            stop.set()
            th.join(10)
        self.assertEqual(errors, [], f"高频写线程异常: {errors}")


if __name__ == "__main__":
    unittest.main()
