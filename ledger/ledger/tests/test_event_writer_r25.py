"""R2.5 统一事件写入协议测试（T5/T6/T7/T15 + 一致性守护）。

T5  CAS=8 / aggregate=9 → 下一事件版本 10（CAS 列与事件版本彻底分离）
T6  双进程独立 SQLite 连接并发写同一聚合，无重复版本（真实多进程）
T7  事件 INSERT 失败时 heads 随事务回滚（版本头不前进而事件缺失）
T15 heads==MAX(events) 启动自检在人为制造漂移后自动修复
G0  守护：生产代码不存在绕过 event_writer 的裸 INSERT INTO events
G1  守护：负版本段旁路不计入高水位（backfill/自检只看正版本段）
"""
from __future__ import annotations

import multiprocessing
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from ledger import event_writer  # noqa: E402


def _writer_process(db_path: str, aggregate_id: str, count: int,
                    start, results):
    """独立连接写 count 条事件；真实子进程（非线程模拟）。"""
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    versions = []
    try:
        start.wait(timeout=30)
        for _ in range(count):
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, v = event_writer.insert_event(
                    conn, "task", aggregate_id, "task.transition",
                    actor_type="system", occurred_at="t", recorded_at="t",
                    payload={})
                conn.execute("COMMIT")
                versions.append(v)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        results.put(versions)
    finally:
        conn.close()


def _fresh_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS events (
            event_id TEXT PRIMARY KEY,
            aggregate_type TEXT NOT NULL,
            aggregate_id TEXT NOT NULL,
            aggregate_version INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            actor_type TEXT NOT NULL,
            actor_id TEXT,
            idempotency_key TEXT,
            correlation_id TEXT,
            causation_id TEXT,
            schema_version INTEGER NOT NULL DEFAULT 1,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_events_aggregate_version
            ON events(aggregate_type, aggregate_id, aggregate_version);
        CREATE TABLE IF NOT EXISTS tasks (
            task_id TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_events_idem ON events(idempotency_key);
    """)
    return conn


class R25WriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="r25-")
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.conn = _fresh_conn(self.db_path)
        event_writer.migrate_up(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # ---- T5 ----
    def test_t5_cas_column_separated_from_event_version(self):
        """CAS 行版本 8、事件版本已到 9 → 下一事件版本 10（不借行版本）。"""
        self.conn.execute(
            "INSERT INTO tasks (task_id, version) VALUES ('t1', 8)")
        for v in range(1, 10):
            self.conn.execute(
                "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
                " aggregate_version, event_type, actor_type, occurred_at,"
                " recorded_at, payload_json) VALUES"
                " ('e%d', 'task', 't1', %d, 'task.x', 'system', 't', 't', '{}')"
                % (v, v))
        event_writer.migrate_up(self.conn)  # backfill：heads(t1)=9
        got = event_writer.allocate_event_version(self.conn, "task", "t1")
        self.assertEqual(got, 10)

    def test_t5_insert_event_returns_10(self):
        self.conn.execute("INSERT INTO tasks (task_id, version) VALUES ('t1', 8)")
        for v in range(1, 10):
            self.conn.execute(
                "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
                " aggregate_version, event_type, actor_type, occurred_at,"
                " recorded_at, payload_json) VALUES"
                " ('e%d', 'task', 't1', %d, 'task.x', 'system', 't', 't', '{}')"
                % (v, v))
        event_writer.migrate_up(self.conn)
        _, v = event_writer.insert_event(
            self.conn, "task", "t1", "task.next", actor_type="system",
            occurred_at="t", recorded_at="t")
        self.assertEqual(v, 10)

    # ---- T6 ----
    def test_t6_two_processes_concurrent_no_duplicate_versions(self):
        """双进程各写 25 条同一聚合事件：版本集合 1..50 无重复无缺失。"""
        db_path, agg = self.db_path, "agg-conc"
        ctx = multiprocessing.get_context("fork")
        start = ctx.Event()
        results = ctx.Queue()
        procs = [ctx.Process(target=_writer_process,
                             args=(db_path, agg, 25, start, results))
                 for _ in range(2)]
        for p in procs:
            p.start()
        start.set()
        for p in procs:
            p.join(60)
            self.assertEqual(p.exitcode, 0, "writer process crashed")
        all_versions: list[int] = []
        while not results.empty():
            all_versions.extend(results.get())
        self.assertEqual(len(all_versions), 50)
        self.assertEqual(sorted(all_versions), list(range(1, 51)))
        head = self.conn.execute(
            "SELECT version FROM aggregate_heads"
            " WHERE aggregate_type='task' AND aggregate_id=?",
            (agg,)).fetchone()
        self.assertEqual(head["version"], 50)

    # ---- T7 ----
    def test_t7_event_insert_failure_rolls_back_head(self):
        """events INSERT 失败（UNIQUE 撞现存版本）→ heads 随事务回滚。"""
        self.conn.execute("BEGIN IMMEDIATE")
        with self.assertRaises(sqlite3.IntegrityError):
            event_writer.insert_event(
                self.conn, "task", "t7", "task.first", actor_type="system",
                occurred_at="t", recorded_at="t")
            # 人为制造冲突：同版本再插一条（模拟外部直写撞车）
            self.conn.execute(
                "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
                " aggregate_version, event_type, actor_type, occurred_at,"
                " recorded_at, payload_json) VALUES"
                " ('dup', 'task', 't7', 1, 'task.x', 'system', 't', 't', '{}')")
        self.conn.execute("ROLLBACK")
        head = self.conn.execute(
            "SELECT version FROM aggregate_heads"
            " WHERE aggregate_type='task' AND aggregate_id='t7'").fetchone()
        self.assertIsNone(head)  # 事务回滚：heads 未留任何痕迹
        n = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_id='t7'").fetchone()[0]
        self.assertEqual(n, 0)
        # 回滚后重试拿到同一版本 1，无空洞
        self.conn.execute("BEGIN IMMEDIATE")
        _, v = event_writer.insert_event(
            self.conn, "task", "t7", "task.first", actor_type="system",
            occurred_at="t", recorded_at="t")
        self.conn.execute("COMMIT")
        self.assertEqual(v, 1)

    # ---- T15 ----
    def test_t15_self_check_repairs_manufactured_drift(self):
        """人为制造 heads 漂移 → self_check_heads 检出并自动修复。"""
        _, v = event_writer.insert_event(
            self.conn, "task", "t15", "task.a", actor_type="system",
            occurred_at="t", recorded_at="t")
        self.assertEqual(v, 1)
        # 人为漂移：绕过 writer 直写 events（heads 停在 1，MAX 变 5）
        self.conn.execute(
            "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
            " aggregate_version, event_type, actor_type, occurred_at,"
            " recorded_at, payload_json) VALUES"
            " ('rogue', 'task', 't15', 5, 'task.rogue', 'system', 't', 't', '{}')")
        drifted = event_writer.self_check_heads(self.conn, repair=True)
        self.assertEqual(len(drifted), 1)
        self.assertIn("heads=1", drifted[0])
        self.assertIn("max(events)=5", drifted[0])
        head = self.conn.execute(
            "SELECT version FROM aggregate_heads"
            " WHERE aggregate_type='task' AND aggregate_id='t15'").fetchone()
        self.assertEqual(head["version"], 5)
        # 修复后分配续到 6，无撞车；heads==MAX 也允许 heads 安全领先
        #（分配后尚未落事件），领先不算漂移
        got = event_writer.allocate_event_version(self.conn, "task", "t15")
        self.assertEqual(got, 6)
        # 分配后 heads=6 安全领先 MAX=5：领先是协议允许的正常态，不告警
        self.assertEqual(event_writer.self_check_heads(self.conn), [])
        _, v = event_writer.insert_event(
            self.conn, "task", "t15", "task.after_repair", actor_type="system",
            occurred_at="t", recorded_at="t")
        self.assertEqual(v, 7)  # insert_event 内重新分配：6 已被上一行取走
        # 落库后再自检：零漂移
        self.assertEqual(event_writer.self_check_heads(self.conn), [])

    # ---- G1 ----
    def test_g1_negative_segment_not_in_high_water_mark(self):
        """负版本段旁路（观测/审计事件）不推进 heads、不影响 backfill/自检。"""
        for i in range(1, 4):
            event_writer.insert_event(
                self.conn, "task", "tneg", "task.ev%d" % i,
                actor_type="system", occurred_at="t", recorded_at="t")
        # KPI 旁路三条：-1, -2, -3
        for i in range(3):
            event_writer.insert_negative_version_event(
                self.conn, "task", "tneg", "kpi.obs", actor_type="system",
                occurred_at="t", recorded_at="t")
        min_v = self.conn.execute(
            "SELECT MIN(aggregate_version) FROM events"
            " WHERE aggregate_id='tneg'").fetchone()[0]
        self.assertEqual(min_v, -3)
        head = self.conn.execute(
            "SELECT version FROM aggregate_heads"
            " WHERE aggregate_type='task' AND aggregate_id='tneg'").fetchone()
        self.assertEqual(head["version"], 3)
        # 自检不告警（负段不算漂移）
        self.assertEqual(event_writer.self_check_heads(self.conn), [])
        # 正版本继续从 4 起
        got = event_writer.allocate_event_version(self.conn, "task", "tneg")
        self.assertEqual(got, 4)

    # ---- migrate_up 幂等 backfill ----
    def test_migrate_up_backfill_is_idempotent(self):
        for v in range(1, 6):
            self.conn.execute(
                "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
                " aggregate_version, event_type, actor_type, occurred_at,"
                " recorded_at, payload_json) VALUES"
                " ('b%d', 'plan', 'p1', %d, 'plan.x', 'system', 't', 't', '{}')"
                % (v, v))
        event_writer.migrate_up(self.conn)
        event_writer.migrate_up(self.conn)  # 幂等
        head = self.conn.execute(
            "SELECT version FROM aggregate_heads"
            " WHERE aggregate_type='plan' AND aggregate_id='p1'").fetchone()
        self.assertEqual(head["version"], 5)
        got = event_writer.allocate_event_version(self.conn, "plan", "p1")
        self.assertEqual(got, 6)


class R25GuardTests(unittest.TestCase):
    """G0 一致性守护：新增裸 INSERT INTO events 即测试红。"""

    def test_no_raw_event_insert_outside_event_writer(self):
        ledger_dir = REPO_ROOT / "ledger"
        scripts_dir = REPO_ROOT / "scripts"
        allowed_files = {"event_writer.py"}
        pattern = re.compile(r'INSERT\s+(?:OR\s+\w+\s+)?INTO\s+events',
                             re.IGNORECASE)
        violators: list[str] = []
        for base in (ledger_dir, scripts_dir):
            for path in sorted(base.rglob("*.py")):
                if path.name in allowed_files:
                    continue
                if "tests" in path.parts:
                    continue  # 测试夹具直写豁免（不经过生产路径）
                text = path.read_text(encoding="utf-8")
                for lineno, line in enumerate(text.splitlines(), 1):
                    if pattern.search(line):
                        violators.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
        self.assertEqual(
            violators, [],
            "发现绕过 event_writer 的裸 INSERT INTO events（R2.5 唯一合法"
            "写入点=event_writer.py；例外须登记 docs/allocator-exceptions.md"
            "并在本测试白名单注明）：\n" + "\n".join(violators))


if __name__ == "__main__":
    unittest.main()
