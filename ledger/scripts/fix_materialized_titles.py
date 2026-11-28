#!/usr/bin/env python3
"""SESSION-ANNOT 存量订正：把 draft/pending 任务上遗留的
"disp-xxx#N/key" 物化占位标题改成计划 objective（FIX-39 吸收）。

用法：python3 scripts/fix_materialized_titles.py [--db PATH] [--dry-run]
默认 db 取 LEDGER_DB 环境变量；--dry-run 只打印不动库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

PLACEHOLDER = re.compile(r"^disp-[0-9a-f]{8}#\d+/.+$")


def fix(db_path: str, dry_run: bool = False) -> list[dict]:
    from ledger import db as _db
    conn = _db.connect(db_path)
    conn.row_factory = sqlite3.Row
    fixes = []
    try:
        rows = conn.execute(
            "SELECT task_id, title, plan_id, stage_key FROM tasks"
            " WHERE status IN ('draft','pending')").fetchall()
        for row in rows:
            if not PLACEHOLDER.match(row["title"] or ""):
                continue
            plan = conn.execute(
                "SELECT objective FROM plans WHERE plan_id=?"
                " ORDER BY revision DESC LIMIT 1",
                (row["plan_id"],)).fetchone()
            if not plan or not plan["objective"]:
                continue
            objective = plan["objective"]
            stage_count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE plan_id=? AND plan_revision="
                " (SELECT plan_revision FROM tasks WHERE task_id=?)",
                (row["plan_id"], row["task_id"])).fetchone()[0]
            new_title = (f"{objective} [{row['stage_key']}]"
                         if stage_count > 1 else objective)
            fixes.append({"task_id": row["task_id"], "old": row["title"],
                          "new": new_title})
            if not dry_run:
                # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1
                from ledger import event_writer as _event_writer
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE tasks SET title=?, updated_at=datetime('now')"
                    " WHERE task_id=?", (new_title, row["task_id"]))
                _event_writer.insert_event(
                    conn, "task", row["task_id"], "task.title_corrected",
                    actor_type="session_annot",
                    occurred_at=now, recorded_at=now,
                    payload={"old": row["title"], "new": new_title})
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    return fixes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("LEDGER_DB"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.db:
        print("缺少 --db 或 LEDGER_DB", file=sys.stderr)
        return 2
    fixes = fix(args.db, args.dry_run)
    for f in fixes:
        print(f"{f['task_id']}: {f['old']!r} -> {f['new']!r}")
    print(f"{'(dry-run) ' if args.dry_run else ''}订正 {len(fixes)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
