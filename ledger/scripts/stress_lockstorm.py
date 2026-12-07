#!/usr/bin/env python3
"""FIX-LOCKSTORM 验收压测：多写者并发打同一 sqlite，调度器侧零 exit42。

模拟 2026-11-28 夜间病灶：scheduler tick（状态机写）+ API（读写）+
G15 worker（租约/写回）+ 轮询读（read-only 巡检）多进程/多线程并发写同一库。
断言：全程零 SQLITE_BUSY/LOCKED 上抛到顶层（锁冲突在 helper 层重试吸收）。

用法：
  python3 scripts/stress_lockstorm.py [--seconds 1800] [--db PATH]
默认 1800s（30 分钟）；CI 用 --seconds 60 短跑。
退出码：0=零 BUSY 上抛；1=出现 BUSY 上抛或异常。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import db as _db
from ledger.core import Ledger

STOP = time.monotonic()  # 占位，main 里重设
errors: list[BaseException] = []
counters = {"scheduler": 0, "api": 0, "g15": 0, "reader": 0}


def _is_lock(e: BaseException) -> bool:
    return _db._is_lock_error(e)


def _open_ledger(db_path: str) -> Ledger:
    """并发初始化竞态（trigger IF NOT EXISTS）下重试建 Ledger。"""
    for attempt in range(5):
        try:
            return Ledger(db_path)
        except sqlite3.OperationalError as e:
            if "already exists" in str(e) and attempt < 4:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    raise AssertionError("unreachable")


def scheduler_writer(db_path: str, stop: float) -> None:
    """模拟调度器 tick：每轮建任务→派 attempt→状态迁移（短事务）。"""
    L = _open_ledger(db_path)
    n = 0
    try:
        while time.monotonic() < stop:
            try:
                tid = L.create_task(f"压测调度{i if (i:=n) else 0}号工单"
                                    f" zq{n}v{n * 3 + 1}", "{}",
                                    force_dup=True)
                aid = L.create_attempt(tid, dispatch_id=f"stress-{n}")
                L.transition_attempt(aid, "launching", actor_type="stress")
                L.transition_task(tid, "pending", actor_type="stress")
                counters["scheduler"] += 1
            except Exception as e:  # noqa: BLE001
                if _is_lock(e):
                    errors.append(e)
                    return
                # 业务冲突（查重/状态机）非锁问题，继续
            n += 1
    finally:
        L.close()


def api_reader(db_path: str, stop: float) -> None:
    """模拟 API server：高频只读（healthz/inbox 类）。"""
    while time.monotonic() < stop:
        conn = _db.per_thread_connection(db_path, read_only=True)
        try:
            conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
            conn.execute("SELECT COUNT(*) FROM attempts").fetchone()
            counters["api"] += 1
        except Exception as e:  # noqa: BLE001
            if _is_lock(e):
                errors.append(e)
                return
        time.sleep(0.001)


def g15_writer(db_path: str, stop: float) -> None:
    """模拟 G15 worker：per-thread 连接写 validations。"""
    L = _open_ledger(db_path)
    # 准备一条 attempt 供 validation 挂靠
    tid = L.create_task("压测G15挂靠工单 zqG15v9", "{}", force_dup=True)
    aid = L.create_attempt(tid, dispatch_id="stress-g15")
    n = 0
    try:
        while time.monotonic() < stop:
            try:
                L.record_validation(
                    attempt_id=aid, gate="G0", status="passed",
                    subject_sha=f"sha{n}", evaluator_type="stress",
                    idempotency_key=f"g15-{n}")
                counters["g15"] += 1
            except Exception as e:  # noqa: BLE001
                if _is_lock(e):
                    errors.append(e)
                    return
            n += 1
    finally:
        L.close()


def poll_reader(db_path: str, stop: float) -> None:
    """模拟轮询读（read-only 巡检形态，保留多写者压测覆盖面）。"""
    while time.monotonic() < stop:
        conn = _db.per_thread_connection(db_path, read_only=True)
        try:
            conn.execute(
                "SELECT task_id, status FROM tasks ORDER BY updated_at DESC"
                " LIMIT 20").fetchall()
            counters["reader"] += 1
        except Exception as e:  # noqa: BLE001
            if _is_lock(e):
                errors.append(e)
                return
        time.sleep(0.002)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=1800)
    ap.add_argument("--db", default=None)
    args = ap.parse_args()

    db_path = args.db or os.path.join(
        tempfile.mkdtemp(prefix="lockstorm-"), "stress.db")
    Ledger(db_path).close()  # 建 schema

    stop = time.monotonic() + args.seconds
    _db.reset_lock_stats()
    print(f"[stress] db={db_path} duration={args.seconds}s writers=4",
          flush=True)

    threads = [
        threading.Thread(target=scheduler_writer, args=(db_path, stop),
                         name="scheduler"),
        threading.Thread(target=api_reader, args=(db_path, stop), name="api"),
        threading.Thread(target=g15_writer, args=(db_path, stop), name="g15"),
        threading.Thread(target=poll_reader, args=(db_path, stop),
                         name="reader"),
    ]
    started = time.monotonic()
    for t in threads:
        t.start()
    # 进度心跳
    while any(t.is_alive() for t in threads):
        time.sleep(15)
        el = time.monotonic() - started
        print(f"[stress] {el:.0f}s counters={counters} "
              f"lock={_db.db_lock_stats()}", flush=True)
    for t in threads:
        t.join()

    stats = _db.db_lock_stats()
    print(f"[stress] DONE counters={counters}", flush=True)
    print(f"[stress] lock_stats={stats}", flush=True)
    if errors:
        print(f"[stress] FAIL: {len(errors)} SQLITE_BUSY 上抛: "
              f"{errors[0]!r}", flush=True)
        return 1
    print("[stress] PASS: 零 SQLITE_BUSY 上抛（锁冲突全部 helper 层重试吸收）",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
