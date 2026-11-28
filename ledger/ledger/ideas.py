"""创意箱：原文留档、分诊，以及从创意生成待派任务。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from ledger.core import SCHEMA, Ledger

SCHEMA += """
CREATE TABLE IF NOT EXISTS ideas (
  id              TEXT PRIMARY KEY,
  content         TEXT NOT NULL,
  source          TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'inbox' CHECK (status IN
    ('inbox','triaged','discussing','planned','rejected')),
  linked_task_id  TEXT REFERENCES tasks(task_id),
  note            TEXT,
  context_anchor            TEXT,
  anchor_version            INTEGER NOT NULL DEFAULT 0,
  active_discussion_id      TEXT,
  discussion_session_id     TEXT,
  latest_context_package_id TEXT,
  latest_dossier_artifact_id TEXT,
  linked_plan_id            TEXT
);
CREATE INDEX IF NOT EXISTS idx_ideas_status_created
  ON ideas(status, created_at);
"""
TRIAGE_ACTIONS = ("keep", "merge", "plan", "reject")

# IDEA-CORE-01：ideas 的合法状态清单——schema.sql、本文件与重建迁移共用，
# 防止 FIX-32 式的 CHECK 漂移（迁移后的表与声明各自为政）。
IDEA_STATUSES = ("inbox", "triaged", "discussing", "planned", "rejected")

_ANCHOR_COLUMNS = (
    ("context_anchor", "TEXT"),
    ("anchor_version", "INTEGER NOT NULL DEFAULT 0"),
    ("active_discussion_id", "TEXT"),
    ("discussion_session_id", "TEXT"),
    ("latest_context_package_id", "TEXT"),
    ("latest_dossier_artifact_id", "TEXT"),
    ("linked_plan_id", "TEXT"),
)


def _table_sql(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    return row[0] if row else ""


def _needs_rebuild(conn: sqlite3.Connection) -> bool:
    sql = _table_sql(conn, "ideas")
    if not sql:
        return False
    existing = {row[1] for row in conn.execute("PRAGMA table_info(ideas)")}
    if any(name not in existing for name, _ in _ANCHOR_COLUMNS):
        return True
    # 老表 CHECK 缺 discussing（SQLite 无法 ALTER CHECK，只能重建）。
    return "discussing" not in sql


def _rebuild_ideas(conn: sqlite3.Connection) -> None:
    """重建 ideas 表：放宽 status CHECK、补锚列；单事务、保留全部行与外键。"""
    cols = [row[1] for row in conn.execute("PRAGMA table_info(ideas)")]
    keep = [c for c in cols if c != "context_anchor"]
    anchor_defs = ",\n  ".join(f"{name} {ddl}" for name, ddl in _ANCHOR_COLUMNS)
    conn.execute(f"""
CREATE TABLE ideas_migrating (
  id              TEXT PRIMARY KEY,
  content         TEXT NOT NULL,
  source          TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'inbox' CHECK (status IN
    ({", ".join(repr(s) for s in IDEA_STATUSES)})),
  linked_task_id  TEXT REFERENCES tasks(task_id),
  note            TEXT,
  {anchor_defs}
)""")
    # 老数据 status 全在旧 CHECK 集合内，必然兼容新集合，直接整行拷贝。
    conn.execute(
        f"INSERT INTO ideas_migrating ({', '.join(keep)}) "
        f"SELECT {', '.join(keep)} FROM ideas")
    conn.execute("DROP TABLE ideas")
    conn.execute("ALTER TABLE ideas_migrating RENAME TO ideas")


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等迁移，可单独用于裸 sqlite3 连接。"""
    conn.executescript(SCHEMA)
    if _needs_rebuild(conn):
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _rebuild_ideas(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
    else:
        conn.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def idea_dict(row: sqlite3.Row, *, bjt=lambda value: value) -> dict:
    idea = dict(row)
    idea["created_at"] = bjt(idea["created_at"])
    return idea


def create_idea(conn: sqlite3.Connection, content: str, source: str) -> dict:
    idea_id = uuid.uuid4().hex
    now = _now()
    conn.execute(
        "INSERT INTO ideas (id, content, source, created_at) VALUES (?,?,?,?)",
        (idea_id, content, source, now))
    conn.commit()
    return idea_dict(conn.execute(
        "SELECT * FROM ideas WHERE id=?", (idea_id,)).fetchone())


def list_ideas(conn: sqlite3.Connection, status: str | None = None,
               *, bjt=lambda value: value) -> list[dict]:
    sql, args = "SELECT * FROM ideas", []
    if status is not None:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC"
    return [idea_dict(row, bjt=bjt) for row in conn.execute(sql, args)]


def _task_contract(title: str, ideas: list[sqlite3.Row]) -> str:
    """dispatch_cli 同形骨架，run=pending 表示入队待派，而非启动进程。"""
    return json.dumps({
        "title": title,
        "repo": "task-ledger",
        "backend": "codex",
        "host": "mac",
        "run": "pending",
        "prompt": "\n\n".join(row["content"] for row in ideas),
        "idea_ids": [row["id"] for row in ideas],
    }, ensure_ascii=False)


def triage(conn: sqlite3.Connection, ids: list[str], action: str,
           task_title: str | None = None,
           *, db_path: str | None = None) -> tuple[list[dict], str | None]:
    """同一事务分诊全部条目；plan 走 FIX-26 计划草稿流程，绝不直接建 Task。
    db_path 用于 plan_flow.submit_plan 落库（与 ideas 同库时传同一路径）。"""
    placeholders = ",".join("?" for _ in ids)
    task_id = None
    status = {"keep": "triaged", "merge": "triaged",
              "plan": "planned", "reject": "rejected"}[action]
    # IDEA-CORE-01：plan 走 FIX-26（submit_plan 自持连接），必须在写锁外提交，
    # 否则与 triage 的 BEGIN IMMEDIATE 互锁；失败在改状态前抛出，不留半截。
    if action == "plan":
        from ledger.idea_context import (_draft_plan_from_dossier, _artifact_content,
                                         _record_event, anchor_of, assess_readiness)
        from ledger.plan_flow import submit_plan
        rows = conn.execute(
            f"SELECT * FROM ideas WHERE id IN ({placeholders}) ORDER BY created_at",
            ids).fetchall()
        found = {row["id"] for row in rows}
        missing = [idea_id for idea_id in ids if idea_id not in found]
        if missing:
            raise LookupError("创意不存在: " + ", ".join(missing))
        non_eligible = [row["id"] for row in rows
                        if row["status"] not in ("inbox", "discussing")]
        if non_eligible:
            raise ValueError("仅 inbox/discussing 状态可转 Plan: "
                             + ", ".join(non_eligible))
        plan_results = []
        for row in rows:
            dossier_id = anchor_of(row).get("latest_dossier_artifact_id")
            if not dossier_id:
                raise ValueError("转 Plan 需先完成讨论并发布 Dossier: " + row["id"])
            dossier_row = conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id=?",
                (dossier_id,)).fetchone()
            dossier = json.loads(_artifact_content(dossier_row))
            if assess_readiness(dossier)["readiness"] == "blocked":
                raise ValueError("Dossier 就绪评估为 blocked: " + row["id"])
            plan_id = f"idea-{row['id'][:8]}-plan"
            result = submit_plan(
                _draft_plan_from_dossier(row, dossier, plan_id, anchor_of(row)),
                actor="app", db=db_path or _plan_db())
            plan_results.append((row, result.get("plan_id", plan_id), dossier_id))
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row, linked_plan, dossier_id in plan_results:
                conn.execute("UPDATE ideas SET linked_plan_id=? WHERE id=?",
                             (linked_plan, row["id"]))
                _record_event(conn, row["id"], "idea.plan_requested",
                              {"plan_id": linked_plan,
                               "source_idea_id": row["id"],
                               "source_dossier_id": dossier_id,
                               "status": "proposed",
                               "via": "triage"})
            conn.execute(
                f"UPDATE ideas SET status=?, linked_task_id=? WHERE id IN ({placeholders})",
                [status, None, *ids])
            result_rows = [dict(row) for row in conn.execute(
                f"SELECT * FROM ideas WHERE id IN ({placeholders})"
                " ORDER BY created_at", ids)]
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return result_rows, None
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 在写锁内复核：并发重复 plan 不能各自创建一个任务。
        rows = conn.execute(
            f"SELECT * FROM ideas WHERE id IN ({placeholders}) ORDER BY created_at",
            ids).fetchall()
        found = {row["id"] for row in rows}
        missing = [idea_id for idea_id in ids if idea_id not in found]
        if missing:
            raise LookupError("创意不存在: " + ", ".join(missing))
        allowed = ("inbox", "discussing") if action == "plan" else ("inbox",)
        non_eligible = [row["id"] for row in rows if row["status"] not in allowed]
        if non_eligible:
            raise ValueError("仅 inbox 状态可分诊: " + ", ".join(non_eligible))
        conn.execute(
            f"UPDATE ideas SET status=?, linked_task_id=? WHERE id IN ({placeholders})",
            [status, None, *ids])
        result = [dict(row) for row in conn.execute(
            f"SELECT * FROM ideas WHERE id IN ({placeholders})"
            " ORDER BY created_at", ids)]
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return result, task_id


def _plan_db() -> str:
    import os
    return os.environ.get("LEDGER_DB", "data/task-ledger.db")


def stale_idea_count(conn: sqlite3.Connection, now: datetime) -> int:
    cutoff = (now - timedelta(days=7)).isoformat()
    return conn.execute(
        "SELECT COUNT(*) FROM ideas WHERE status='inbox' AND created_at < ?",
        (cutoff,)).fetchone()[0]
