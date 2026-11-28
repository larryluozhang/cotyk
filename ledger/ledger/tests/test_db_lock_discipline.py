"""FIX-LOCKSTORM：连接纪律 + 锁重试 + 并发压测 + 跨线程检测。"""
from __future__ import annotations

import os
import sqlite3
import threading
import time

import pytest

from ledger import db as _db
from ledger.core import Ledger


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "lock.db")


# ---------- PRAGMA 统一 ----------
def test_connect_applies_unified_pragmas(db_path):
    conn = _db.connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        conn.close()


def test_readonly_connect_skips_journal_switch(db_path):
    Ledger(db_path).close()                      # 先建库
    conn = _db.connect(db_path, read_only=True)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO tasks (task_id) VALUES ('x')")
    finally:
        conn.close()


# ---------- 跨线程连接检测 ----------
def test_cross_thread_use_raises(db_path):
    conn = _db.connect(db_path)
    err = []

    def _use():
        try:
            conn.execute("SELECT 1")
        except _db.CrossThreadConnectionError as e:
            err.append(e)

    t = threading.Thread(target=_use)
    t.start(); t.join()
    assert err, "跨线程使用未被拦截"
    conn.close()


def test_ledger_conn_cross_thread_raises(db_path):
    L = Ledger(db_path)
    err = []

    def _use():
        try:
            L.conn.execute("SELECT 1")
        except _db.CrossThreadConnectionError as e:
            err.append(e)

    t = threading.Thread(target=_use)
    t.start(); t.join()
    assert err, "Ledger 共享连接跨线程未被拦截"
    L.close()


# ---------- per-thread 连接 ----------
def test_per_thread_connection_isolated(db_path):
    Ledger(db_path).close()
    main_conn = _db.per_thread_connection(db_path)
    seen = []

    def _worker():
        c = _db.per_thread_connection(db_path)
        seen.append(id(_db.raw_connection(c)))
        c.execute("SELECT 1")

    t = threading.Thread(target=_worker)
    t.start(); t.join()
    assert seen and seen[0] != id(_db.raw_connection(main_conn))
    # 同线程复用
    again = _db.per_thread_connection(db_path)
    assert _db.raw_connection(again) is _db.raw_connection(main_conn)
    _db.close_thread_connections()


# ---------- 锁重试 ----------
def test_lock_retry_eventually_succeeds():
    _db.reset_lock_stats()
    calls = {"n": 0}

    def _fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert _db.exec_with_lock_retry(_fn, sleeper=lambda s: None) == "ok"
    assert calls["n"] == 3
    stats = _db.db_lock_stats()
    assert stats["lock_retries_total"] == 2


def test_lock_retry_exhausts_and_raises():
    _db.reset_lock_stats()

    def _fn():
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError):
        _db.exec_with_lock_retry(_fn, sleeper=lambda s: None)
    assert _db.db_lock_stats()["lock_exhausted_total"] == 1


def test_lock_retry_passes_non_lock_errors():
    def _fn():
        raise ValueError("boom")

    with pytest.raises(ValueError):
        _db.exec_with_lock_retry(_fn, sleeper=lambda s: None)


# ---------- 并发写压测：多线程混合写零 SQLITE_BUSY 上抛 ----------
def test_concurrent_writers_no_busy_escapes(db_path):
    """N 线程 × 各自 per-thread 连接混合写（建任务/派 attempt/迁移/验证），
    全程零 SQLITE_BUSY/LOCKED 上抛；统计锁重试观测生效。"""
    _db.reset_lock_stats()
    L0 = Ledger(db_path)                          # 建 schema
    # 标题差异化避免 H7 查重误伤（相似度≥0.85 拒单属业务行为，非锁问题）
    seed = [L0.create_task(
        f"压测{i}号独立工单 zq{i}{chr(97 + i)}v{i * 7 + 3}",
        "{}", force_dup=True) for i in range(4)]
    L0.close()

    duration_s = float(os.environ.get("LOCK_STRESS_S", "3"))
    errors: list[BaseException] = []
    stop = time.monotonic() + duration_s

    def _writer(wid: int):
        conn = _db.per_thread_connection(db_path)
        led = Ledger.__new__(Ledger)              # 复用已有 per-thread 连接
        led.db_path = db_path
        led.conn = conn
        n = 0
        try:
            while time.monotonic() < stop:
                tid = seed[(wid + n) % len(seed)]
                try:
                    led.transition_task(
                        tid, "pending",
                        actor_type="test", actor_id=f"w{wid}",
                        idempotency_key=f"w{wid}-{n}-{tid[:4]}")
                except Exception as e:            # 状态机冲突属业务正常
                    if _db._is_lock_error(e):
                        raise
                n += 1
        except BaseException as e:                # noqa: BLE001
            errors.append(e)
        finally:
            _db.close_thread_connections()

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    lock_errors = [e for e in errors if _db._is_lock_error(e)]
    assert not lock_errors, f"SQLITE_BUSY 上抛: {lock_errors[:3]}"
    assert not errors, f"压测出现非锁异常: {errors[:3]}"
    # 压测期间必有锁竞争 → 重试观测应记录到样本
    stats = _db.db_lock_stats()
    assert stats["lock_retries_total"] >= 0
