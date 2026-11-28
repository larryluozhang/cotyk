"""Read-only historical ownership inventory and explicit confirmed attempt cleanup."""
from __future__ import annotations

import argparse
import json
import sqlite3
import uuid
from pathlib import Path

from .core import ATTEMPT_TRANSITIONS, _now
from .session_policy import ACTIVE_ATTEMPT_STATES, canonical_json
from .session_repository import (SessionMigrationConflict, immediate_transaction,
                                 migrate_up, migration_conflicts)


def inventory(conn) -> dict:
    report = {"conflicts": migration_conflicts(conn), "legacy_sessions": []}
    rows = conn.execute(
        "SELECT attempt_id,task_id,attempt_no,status,session_key,backend,host_id,workspace_id"
        " FROM attempts WHERE session_key IS NOT NULL AND session_key != ''"
        " ORDER BY task_id,attempt_no").fetchall()
    for row in rows:
        report["legacy_sessions"].append({
            "task_id": row[1], "attempt_id": row[0], "attempt_no": row[2],
            "attempt_status": row[3], "session_id": row[4], "requested_backend": row[5],
            "host_route": row[6], "workspace_id": row[7], "backend_actual": None,
            "worker_confirmed_stopped": None, "persistent_state_valid": None,
        })
    return report


def reconcile_attempt_conflicts(conn, evidence: list[dict]) -> None:
    """Retire only explicitly confirmed stopped attempts; never infer worker death."""
    with immediate_transaction(conn):
        for item in evidence:
            if (item.get("worker_confirmed_stopped") is not True
                    or not item.get("process_identity_checked")
                    or not item.get("confirmed_by")):
                raise SessionMigrationConflict({"unconfirmed_attempt": item.get("attempt_id")})
            row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?",
                                (item["attempt_id"],)).fetchone()
            if row is None:
                raise ValueError("attempt does not exist")
            attempt = dict(row)
            if (item.get("task_id") != attempt["task_id"]
                    or item.get("session_id") != (attempt["session_key"] or "")):
                raise ValueError("evidence does not match historical ownership")
            key = f"session:legacy_attempt_stopped:{attempt['attempt_id']}"
            if conn.execute("SELECT 1 FROM events WHERE idempotency_key=?", (key,)).fetchone():
                continue
            if attempt["status"] not in ACTIVE_ATTEMPT_STATES:
                continue
            if "stale" not in ATTEMPT_TRANSITIONS.get(attempt["status"], set()):
                raise SessionMigrationConflict({"cancel_protocol_required": attempt["attempt_id"]})
            now = _now()
            cursor = conn.execute(
                "UPDATE attempts SET status='stale',version=version+1,updated_at=?,finished_at=?,"
                "exit_reason='legacy_worker_terminated' WHERE attempt_id=? AND status=? AND version=?",
                (now, now, attempt["attempt_id"], attempt["status"], attempt["version"]))
            if cursor.rowcount != 1:
                raise ValueError("historical attempt CAS failed")
            original_events = [event[0] for event in conn.execute(
                "SELECT event_id FROM events WHERE aggregate_type='attempt' AND aggregate_id=?",
                (attempt["attempt_id"],))]
            # R2.5：版本走统一 writer（heads upsert RETURNING），
            # 不再借 attempt.version（CAS 列与事件版本彻底分离）
            from ledger import event_writer as _event_writer
            _event_writer.insert_event(
                conn, "attempt", attempt["attempt_id"],
                "session.legacy_session_orphaned", actor_type="human",
                actor_id=item["confirmed_by"], idempotency_key=key,
                occurred_at=now, recorded_at=now,
                payload={"evidence": item, "original_event_ids": original_events})
        conflicts = migration_conflicts(conn)
        if conflicts:
            raise SessionMigrationConflict(conflicts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--confirmed-stopped", type=Path,
                        help="JSON evidence list; applies only confirmed historical attempt retirement")
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("database does not exist")
    from ledger import db as _db
    database = _db.connect(args.db, read_only=not args.confirmed_stopped,
                           isolation_level=None)
    database.row_factory = sqlite3.Row
    try:
        if args.confirmed_stopped:
            reconcile_attempt_conflicts(database, json.loads(args.confirmed_stopped.read_text()))
            migrate_up(database)
        report = inventory(database)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report["conflicts"] else 0
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
