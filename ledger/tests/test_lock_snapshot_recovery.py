"""LOCK-SNAP-HEAL（2026-11-30）并发回归测试：BUSY_SNAPSHOT 可恢复 +
慢 IO 不持写锁 + 并发写下 tick 写路径不炸（146 crash-loop 实证根治）。

覆盖合同四条：
1. exec_with_lock_retry 传 conn 时重试前先 ROLLBACK 重置读快照——
   WAL BUSY_SNAPSHOT（busy_timeout 不适用、同连接不回滚重试永不成功）
   由"进程内不可逆中毒 → exit42"降为一次退避重试即恢复；
2. immediate_transaction 重试预算 ~2s → ~10s，可熬过慢写者；
3. submit_plan 的 H2/H3 ssh 探测移出 BEGIN IMMEDIATE（探测期间外部
   写锁试探 FREE）；
4. idea 讨论 steering 轮询（最长 120s 桥 HTTP+sleep）期间不持写锁。

stdlib unittest，裸跑可过；禁真 ssh/真桥（全部 stub/mock）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import db as _db
from ledger.core import Ledger
from ledger.session_repository import immediate_transaction


def _mk_db(tmp: str) -> str:
    path = os.path.join(tmp, "t.db")
    conn = _db.connect(path, isolation_level=None)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.close()
    return path


class BusySnapshotRecoveryTest(unittest.TestCase):
    """WAL BUSY_SNAPSHOT：持旧读快照的连接写入立即 BUSY（busy_timeout
    不适用）。修复前同连接重试永不成功（exit42 病灶源头之一）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = _mk_db(self.tmp)
        self.setup_conn = _db.connect(self.path, isolation_level=None)
        self.setup_conn.execute("INSERT INTO t VALUES (1)")
        self.a = _db.connect(self.path)                    # isolation_level=""
        self.b = _db.connect(self.path, isolation_level=None)

    def tearDown(self):
        for conn in (self.a, self.b, self.setup_conn):
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                conn.close()
            except sqlite3.Error:
                pass

    def _poison_snapshot(self):
        """让 a 持过期读快照：显式 deferred BEGIN + SELECT，b 随后提交新写。"""
        self.a.execute("BEGIN")
        self.a.execute("SELECT * FROM t").fetchall()
        self.b.execute("INSERT INTO t VALUES (2)")

    def test_stale_snapshot_write_fails_fast(self):
        """病灶复现：快照过期后写入立即 BUSY（不经过 busy_timeout 等待）。"""
        self._poison_snapshot()
        started = time.monotonic()
        with self.assertRaises(sqlite3.OperationalError):
            self.a.execute("INSERT INTO t VALUES (3)")
        self.assertLess(time.monotonic() - started, 1.0,
                        "BUSY_SNAPSHOT 应立即返回（busy_timeout 不适用）")

    def test_retry_with_conn_rolls_back_and_recovers(self):
        """修复：exec_with_lock_retry 传 conn，重试前 ROLLBACK 重置快照
        → 第二次尝试即成功，写最终落库，无 BUSY 上抛。"""
        self._poison_snapshot()
        calls = {"n": 0}

        def write():
            calls["n"] += 1
            return self.a.execute("INSERT INTO t VALUES (3)")

        _db.exec_with_lock_retry(write, conn=self.a)
        self.assertEqual(calls["n"], 2, "回滚重置后第二次尝试应成功")
        self.a.commit()  # isolation_level="" 隐式事务由调用方提交（同 API 路径）
        n = self.setup_conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        self.assertEqual(n, 3)

    def test_retry_without_conn_never_recovers(self):
        """对照：不传 conn（旧行为）同连接重试永不成功，预算耗尽上抛——
        正是 runner.py LOCK-HEAL v2 实证的'连接级中毒进程内不可逆'。"""
        self._poison_snapshot()

        def write():
            return self.a.execute("INSERT INTO t VALUES (3)")

        with self.assertRaises(sqlite3.OperationalError):
            _db.exec_with_lock_retry(write, attempts=2, sleeper=lambda s: None)


class ImmediateTransactionBudgetTest(unittest.TestCase):
    """immediate_transaction 重试预算 ~2s → ~10s：可熬过慢写者
    （旧预算在 busy_timeout 收紧时 2s+ 即崩，调度器状态转换直接上抛）。"""

    def test_outwaits_slow_writer(self):
        tmp = tempfile.mkdtemp()
        path = _mk_db(tmp)
        hold_s = 3.0
        started = threading.Event()
        errors: list[BaseException] = []

        def holder():
            conn = _db.connect(path, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                started.set()
                time.sleep(hold_s)
                conn.execute("INSERT INTO t VALUES (99)")
                conn.execute("COMMIT")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        th = threading.Thread(target=holder)
        th.start()
        self.assertTrue(started.wait(5), "持锁线程未就绪")
        a = _db.connect(path)
        try:
            # 收紧单语句 busy 等待，逼出重试循环（生产 30s 下由 C 层死等，
            # 重试预算是 busy_timeout 被打爆后的第二道防线）
            a.execute("PRAGMA busy_timeout = 100")
            with immediate_transaction(a):
                a.execute("INSERT INTO t VALUES (1)")
        finally:
            th.join(10)
            a.close()
        self.assertEqual(errors, [])
        check = _db.connect(path, isolation_level=None)
        try:
            n = check.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        finally:
            check.close()
        self.assertEqual(n, 2, "慢写者释放后调度器侧事务应最终成功")


class LedgerWriteUnderContentionTest(unittest.TestCase):
    """并发写压回归：另一连接持写锁期间，Ledger tick 写路径
    （create_task → _tx → exec_with_lock_retry）不抛 BUSY、写最终成功
    ——即 tick 不会以 database is locked 走进 exit42。"""

    def test_create_task_survives_concurrent_writer(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "ledger.db")
        led = Ledger(path)
        self.addCleanup(led.close)
        started = threading.Event()
        errors: list[BaseException] = []

        def holder():
            conn = _db.connect(path, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                started.set()
                time.sleep(2.0)
                conn.execute(
                    "INSERT INTO dispatcher_meta (key, value, updated_at)"
                    " VALUES ('probe', '1', 'now')")
                conn.execute("COMMIT")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        th = threading.Thread(target=holder)
        th.start()
        self.assertTrue(started.wait(5), "持锁线程未就绪")
        tid = led.create_task("锁压回归", "{}")
        th.join(10)
        self.assertEqual(errors, [])
        row = led.conn.execute("SELECT task_id FROM tasks WHERE task_id=?",
                               (tid,)).fetchone()
        self.assertIsNotNone(row, "并发写压下任务必须最终落库")


class _ProbeWriteBridge:
    """x1 式慢桥 stub：session_info 前 hold_s 秒报 busy（steering 轮询），
    首次调用置事件供并发写线程对表。"""

    def __init__(self, hold_s: float):
        self.hold_s = hold_s
        self.first_info = threading.Event()
        self._t0: float | None = None
        self.prompts: list[tuple] = []

    def session_info(self, session_id):
        if self._t0 is None:
            self._t0 = time.monotonic()
            self.first_info.set()
        return {"busy": (time.monotonic() - self._t0) < self.hold_s}

    def send_prompt(self, session_id, text, **kw):
        self.prompts.append((session_id, text, kw))


class IdeaDiscussionLockTest(unittest.TestCase):
    """idea 讨论 steering 轮询（桥 HTTP + sleep，生产最长 120s）期间
    不得持有写锁——修复前 API 进程隐式事务从首个写语句持锁到路由结束，
    调度器全量写被堵死（2026-11-30 晨 146 crash-loop 病灶 1）。"""

    def test_steering_wait_holds_no_write_lock(self):
        from ledger.idea_context import SessionView, start_discussion, \
            update_anchor
        from ledger.ideas import create_idea
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "ledger.db")
        Ledger(path).close()
        # 与 api._connect_rw 同形：隐式事务连接（病灶形态）
        conn = _db.connect(path)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        idea = create_idea(conn, "讨论锁回归", "test")
        update_anchor(conn, idea["id"], conversation_lineage_id="lin-1")
        conn.commit()
        idea_row = conn.execute("SELECT * FROM ideas WHERE id=?",
                                (idea["id"],)).fetchone()

        def provider(c, row, lineage_id):
            return SessionView(session_id="sess-1", state="ACTIVE",
                               project_id=None, generation=1, busy=True,
                               messages_readable=True)

        bridge = _ProbeWriteBridge(hold_s=1.2)
        write_ok: list[bool] = []

        def concurrent_writer():
            if not bridge.first_info.wait(5):
                write_ok.append(False)
                return
            w = _db.connect(path)
            try:
                w.execute("PRAGMA busy_timeout = 300")
                w.execute("INSERT INTO dispatcher_meta (key, value,"
                          " updated_at) VALUES ('steer-probe', '1', 'now')")
                write_ok.append(True)
            except sqlite3.OperationalError:
                write_ok.append(False)
            finally:
                w.close()

        th = threading.Thread(target=concurrent_writer)
        th.start()
        result = start_discussion(
            conn, idea_row, bridge=bridge,
            steering_wait_seconds=10, poll_interval_seconds=0.05,
            session_view_provider=provider)
        th.join(10)
        self.assertEqual(write_ok, [True],
                         "steering 轮询期间外部写必须立即成功（锁已释放）")
        self.assertEqual(result["session_id"], "sess-1")
        self.assertTrue(bridge.prompts, "turn 空闲后应注入讨论 prompt")


class SubmitPlanProbeLockTest(unittest.TestCase):
    """submit_plan 的 H2/H3 ssh 探测必须在 BEGIN IMMEDIATE 之前
    （病灶 2：旧实现事务体内逐 host/stage ssh，单探 15s，写锁分钟级）。"""

    def test_ssh_probe_runs_outside_write_transaction(self):
        from ledger import plan_flow
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "ledger.db")
        Ledger(path).close()
        registry_path = os.path.join(tmp, "registry.json")
        with open(registry_path, "w", encoding="utf-8") as f:
            json.dump({
                "hosts": {"machost": {"ssh": "machost"}},
                "backends": ["claude"],
                "valid_pairs": [["machost", "claude"]],
                "repos": {"machost": ["/tmp/x-repo"]},
                "windows": {},
            }, f)
        plan = {
            "plan_id": "P-LOCK01", "revision": 1,
            "objective": "ssh 探测移出写事务回归",
            "mode": "M2", "risk": "low",
            "stages": [{
                "key": "s1", "stage_id": "s1", "backend": "claude",
                "host": "machost", "repo": "/tmp/x-repo",
                "allowed_paths": ["ledger/"], "prompt": "do",
                "depends_on": [],
            }],
            "defaults": {"judge": "kimi", "gates": ["G0"],
                         "branch_base": "main", "g0_command": "true"},
        }
        probe_calls: list[str] = []
        write_during_probe: list[bool] = []

        def fake_probe(host, host_cfg, repo):
            probe_calls.append(host)
            # 探测发生瞬间从独立连接抢写锁：若 submit_plan 持锁则 300ms
            # 内必 BUSY；修复后锁未拿，必成功。
            w = _db.connect(path)
            try:
                w.execute("PRAGMA busy_timeout = 300")
                w.execute("INSERT INTO dispatcher_meta (key, value,"
                          " updated_at) VALUES (?, '1', 'now')",
                          (f"probe-{len(probe_calls)}",))
                write_during_probe.append(True)
            except sqlite3.OperationalError:
                write_during_probe.append(False)
            finally:
                w.close()
            return True, True

        def review_ok(prompt):
            return json.dumps({"verdict": "pass", "summary": "ok",
                               "findings": []}, ensure_ascii=False)

        with mock.patch("ledger.plan_gate._ssh_probe_repo",
                        side_effect=fake_probe):
            result = plan_flow.submit_plan(
                plan, actor="test", db=path, registry_path=registry_path,
                review_llm=review_ok, notify=lambda text: None)
        self.assertTrue(probe_calls, "H2/H3 应发生 host 探测")
        self.assertEqual(write_during_probe,
                         [True] * len(probe_calls),
                         "ssh 探测期间不得持有写锁（先探后锁）")
        self.assertEqual(result["status"], "awaiting_approval")


if __name__ == "__main__":
    unittest.main()
