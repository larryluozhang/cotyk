#!/usr/bin/env python3
"""P3 Attempt 生命周期对账 + 迁移 + 回滚 一体化工具。

backlog/p3-attempt-statemachine.md 验收项：
1. 对账：对全部历史 attempts 行，比较持久化投影列 lifecycle_state 与
   实时投影 migrate_status(status, wait_kind)，任何不一致视为旁路值漂移，
   必须列出并解释（--fix 可就地纠正）。零未解释项 = 退出码 0。
2. 迁移（幂等 up）：新增 attempts.lifecycle_state + 结构化进度列，并把
   存量行 lifecycle_state 用 migrate_status 投影回填；重复跑不炸、不重写
   已迁移行。
3. 回滚（down）：删除 P3 新增列（警告：丢失这些列的数据）。幂等。

用法：
    python3 scripts/audit_lifecycle_parity.py                 # 只对账，漂移退出 1
    python3 scripts/audit_lifecycle_parity.py --fix           # 就地纠正漂移
    python3 scripts/audit_lifecycle_parity.py --migrate       # 幂等 up 迁移
    python3 scripts/audit_lifecycle_parity.py --rollback      # down 回滚
    python3 scripts/audit_lifecycle_parity.py --db /path/db.sqlite
    python3 scripts/audit_lifecycle_parity.py --realm r1
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger import db as _db  # noqa: E402
from ledger.attempt_lifecycle import migrate_status  # noqa: E402

NEW_COLS = ("lifecycle_state", "current_task", "completed_tasks",
            "next_task", "waiting_for")
COL_DEFAULTS = {
    "lifecycle_state": "'RUNNABLE'",
    "current_task": "''",
    "completed_tasks": "'[]'",
    "next_task": "''",
    "waiting_for": "''",
}

# 与 schema.sql 同款：任何写路径直改 attempts.status 都重算 lifecycle_state，
# 保证持久化投影列与读端实时投影一致（对账零漂移），不依赖各写点显式同步。
TRIGGER_SQL = (
    "CREATE TRIGGER IF NOT EXISTS attempts_lifecycle_state_sync"
    " AFTER UPDATE OF status ON attempts FOR EACH ROW"
    " WHEN NEW.lifecycle_state IS NOT"
    " (CASE"
    "   WHEN NEW.status IN ('created','launching') THEN 'RUNNABLE'"
    "   WHEN NEW.status='running' AND NEW.wait_kind='WAIT_MACHINE'"
    "     THEN 'WAITING_MACHINE'"
    "   WHEN NEW.status='running' AND NEW.wait_kind='WAIT_HUMAN'"
    "     THEN 'WAITING_HUMAN'"
    "   WHEN NEW.status='running' AND NEW.wait_kind='WAIT_EXTERNAL'"
    "     THEN 'WAITING_EXTERNAL'"
    "   WHEN NEW.status='running' THEN 'AGENT_RUNNING'"
    "   WHEN NEW.status IN ('suspected','lost',"
    "     'cancelled_with_recovery_required') THEN 'RECOVERY_PENDING'"
    "   WHEN NEW.status='completed' THEN 'COMPLETED'"
    "   WHEN NEW.status IN ('failed','stale') THEN 'FAILED'"
    "   WHEN NEW.status IN ('cancel_requested','cancelled') THEN 'CANCELLED'"
    "   ELSE 'RUNNABLE'"
    "  END)"
    " BEGIN"
    "  UPDATE attempts SET lifecycle_state = CASE"
    "   WHEN NEW.status IN ('created','launching') THEN 'RUNNABLE'"
    "   WHEN NEW.status='running' AND NEW.wait_kind='WAIT_MACHINE'"
    "     THEN 'WAITING_MACHINE'"
    "   WHEN NEW.status='running' AND NEW.wait_kind='WAIT_HUMAN'"
    "     THEN 'WAITING_HUMAN'"
    "   WHEN NEW.status='running' AND NEW.wait_kind='WAIT_EXTERNAL'"
    "     THEN 'WAITING_EXTERNAL'"
    "   WHEN NEW.status='running' THEN 'AGENT_RUNNING'"
    "   WHEN NEW.status IN ('suspected','lost',"
    "     'cancelled_with_recovery_required') THEN 'RECOVERY_PENDING'"
    "   WHEN NEW.status='completed' THEN 'COMPLETED'"
    "   WHEN NEW.status IN ('failed','stale') THEN 'FAILED'"
    "   WHEN NEW.status IN ('cancel_requested','cancelled') THEN 'CANCELLED'"
    "   ELSE 'RUNNABLE'"
    "  END WHERE attempt_id=NEW.attempt_id;"
    " END;"
)


def default_db(realm: str | None = None) -> Path:
    if realm:
        return ROOT / "data" / "realms" / realm / "task-ledger.db"
    return ROOT / "data" / "task-ledger.db"


def column_exists(conn, table: str, col: str) -> bool:
    for r in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if r["name"] == col:
            return True
    return False


def migrate(db_path: Path) -> int:
    """幂等 up：加列 + 回填 lifecycle_state。"""
    conn = _db.connect(str(db_path), isolation_level=None, component="p3-lc")
    conn.row_factory = sqlite3.Row
    added = 0
    before = {r["name"] for r in conn.execute(
        "PRAGMA table_info(attempts)").fetchall()}
    for col in NEW_COLS:
        if col in before:
            continue
        # 与 schema.sql NOT NULL DEFAULT 对齐：老库 ALTER 也带 DEFAULT，
        # 防新行 lifecycle_state=NULL 产生对账漂移。
        conn.execute(
            f"ALTER TABLE attempts ADD COLUMN {col} TEXT"
            f" NOT NULL DEFAULT {COL_DEFAULTS[col]}")
        added += 1
    # 老库迁移补建自愈触发器（幂等），覆盖 bind_attempt/plan_ops/
    # migrate_session_bindings 等直写 status 的写点。
    conn.execute(TRIGGER_SQL)
    # 注意：NOT NULL DEFAULT 会把存量行全填默认值 RUNNABLE。回填不能依赖
    # NULL/''（否则一条也选不中→全库漂移）。若 lifecycle_state 是本次新增，
    # 对全部存量行按 migrate_status(status, wait_kind) 重写一遍。
    rows = []
    if "lifecycle_state" not in before:
        rows = conn.execute(
            "SELECT attempt_id, status, wait_kind FROM attempts").fetchall()
        for r in rows:
            conn.execute(
                "UPDATE attempts SET lifecycle_state=?"
                " WHERE attempt_id=?",
                (migrate_status(r["status"], r["wait_kind"] or "UNKNOWN"),
                 r["attempt_id"]))
    conn.commit()
    print(f"迁移库: {db_path}  新增列={added}  回填 lifecycle_state={len(rows)}"
          f"（幂等，重复跑不重写）")
    conn.close()
    return 0


def rollback(db_path: Path) -> int:
    """down：删除 P3 新增列（丢失其数据）。幂等。"""
    conn = _db.connect(str(db_path), isolation_level=None, component="p3-lc")
    conn.row_factory = sqlite3.Row
    # 先删自愈触发器（引用 P3 列，否则 DROP COLUMN 报 error in trigger）
    conn.execute("DROP TRIGGER IF EXISTS attempts_lifecycle_state_sync")
    for col in NEW_COLS:
        if column_exists(conn, "attempts", col):
            conn.execute(f"ALTER TABLE attempts DROP COLUMN {col}")
    conn.commit()
    left = [c for c in NEW_COLS if column_exists(conn, "attempts", c)]
    print(f"回滚库: {db_path}  剩余 P3 列={left if left else '无（已回滚）'}")
    conn.close()
    return 0


def audit(db_path: Path, fix: bool = False) -> int:
    conn = _db.connect(str(db_path), isolation_level=None, component="p3-lc")
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT attempt_id, status, wait_kind, lifecycle_state FROM attempts"
        ).fetchall()
    except sqlite3.OperationalError:
        print(f"库尚未迁移 P3 列（lifecycle_state 不存在）: {db_path}")
        conn.close()
        return 2
    drifted = []
    for r in rows:
        expected = migrate_status(r["status"], r["wait_kind"] or "UNKNOWN")
        stored = r["lifecycle_state"]
        if stored != expected:
            drifted.append({
                "attempt_id": r["attempt_id"],
                "status": r["status"],
                "wait_kind": r["wait_kind"],
                "stored": stored,
                "expected": expected,
            })
            if fix:
                conn.execute(
                    "UPDATE attempts SET lifecycle_state=?"
                    " WHERE attempt_id=?",
                    (expected, r["attempt_id"]))
    if fix and drifted:
        conn.commit()
    print(f"对账库: {db_path}  attempts={len(rows)}  漂移={len(drifted)}")
    for d in drifted:
        print("  DRIFT %s status=%s wait_kind=%s stored=%s expected=%s"
              % (d["attempt_id"], d["status"], d["wait_kind"],
                 d["stored"], d["expected"]))
    conn.close()
    if drifted and not fix:
        print("存在未解释旁路值漂移（未 --fix），退出码 1")
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", help="数据库路径，缺省 data/task-ledger.db")
    ap.add_argument("--realm", help="realm 名（走 data/realms/<realm>/task-ledger.db）")
    ap.add_argument("--fix", action="store_true", help="对账时就地纠正漂移")
    ap.add_argument("--migrate", action="store_true", help="幂等 up 迁移")
    ap.add_argument("--rollback", action="store_true", help="down 回滚")
    args = ap.parse_args()
    db_path = Path(args.db) if args.db else default_db(args.realm)
    if not db_path.exists():
        print(f"数据库不存在: {db_path}")
        return 2
    if args.migrate:
        return migrate(db_path)
    if args.rollback:
        return rollback(db_path)
    return audit(db_path, fix=args.fix)


if __name__ == "__main__":
    sys.exit(main())
