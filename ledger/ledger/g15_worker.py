"""G15 v2 异步二审 Worker（独立进程；ADR docs/g15-v2-adr.md）。

merge_gate.tick 只入队/收结果，绝不同步调 LLM；本进程轮询 g15_jobs：

- 租约认领（lease + 过期接管；失败清扫 sweep_expired_leases）；
- RecoveryLLMRouter 调用（软超时 25s 看门 / 硬期限 60s DB 兜底）；
- 只写 g15_jobs llm_* 列与终态，不碰 MR 状态/合并（INV-05）。

DB 路径取 LEDGER_DB 环境变量（与 ledger.api._db_path 同约定）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

WORKER_ID = f"worker-{os.getpid()}"
POLL_INTERVAL_S = float(os.environ.get("G15_WORKER_POLL_S", "2"))
RUN_ONCE_LIMIT = 8           # 每轮最多认领 8 个 job（防单轮拖死）


def _db_path() -> str:
    return os.environ.get("LEDGER_DB") or os.path.join(
        os.path.expanduser("~"), ".task-ledger", "ledger.db")


def _connect() -> sqlite3.Connection:
    # FIX-LOCKSTORM：统一走 ledger.db.connect（WAL + busy_timeout≥30s +
    # synchronous=NORMAL + 跨线程守卫），不再各自手写 PRAGMA。
    from ledger import db as _db
    conn = _db.connect(_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def worker_tick(conn: sqlite3.Connection, router=None, worker_id: str = WORKER_ID,
                poll_limit: int = RUN_ONCE_LIMIT) -> int:
    """跑一轮：认领 ≤poll_limit 个 PENDING job 并执行。返回本轮处理数。"""
    from ledger import g15_jobs
    g15_jobs.ensure_g15_jobs_schema(conn)
    g15_jobs.sweep_expired_leases(conn)
    n = 0
    for _ in range(poll_limit):
        out = g15_jobs.run_job_once(conn, worker_id, router=router)
        conn.commit()
        if out is None:
            break
        n += 1
    return n


def main(argv=None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    once = "--once" in argv
    if once:
        conn = _connect()
        try:
            n = worker_tick(conn)
            print(f"g15-worker(once): processed={n}")
            return 0
        finally:
            conn.close()
    print(f"g15-worker start id={WORKER_ID} db={_db_path()} poll={POLL_INTERVAL_S}s")
    while True:
        try:
            conn = _connect()
            try:
                n = worker_tick(conn)
                if n:
                    print(f"g15-worker: processed={n}", flush=True)
            finally:
                conn.close()
        except Exception as e:               # 单轮失败不退出进程
            print(f"g15-worker tick error: {type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)
        time.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    raise SystemExit(main())
