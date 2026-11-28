"""G15 v2 审计六组字段落 g15_events（追加式；Worker 禁改历史）。

六组字段（任务合同 §3）：
1. mr_snapshot        MR 身份与证据快照（mr_id/head/base/diff_hash/tier）
2. model_verdicts     两模型判断（一审 verdict/rejection_class + 二审 verdict）
3. authorization      授权依据（授权门逐项结果 + 七元组绑定 + epoch）
4. blocking_checks    异常阻断检查（anomaly_flags / blocking / 硬拒绝）
5. execution_result   执行结果（job 终态 / MR 状态 / merged sha）
6. human_review       后验人工复核（盲审标签 / owner 仲裁 / 复核结论）

追加式铁律：本模块只 INSERT，不 UPDATE/DELETE（Worker 禁改历史由
表级权限 + 本模块无更新 API 双重保证）。事件写 events 表（KPI 契约），
aggregate_type='g15_job'，aggregate_id=g15_job_id。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

EVENT_TYPE = "g15.audit_trail"
SIX_GROUPS = ("mr_snapshot", "model_verdicts", "authorization",
              "blocking_checks", "execution_result", "human_review")


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_g15_audit_schema(conn: sqlite3.Connection) -> None:
    """g15_events 审计物化表（events 之外的快速查询面；同为追加式）。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_events (
          event_id     TEXT PRIMARY KEY,
          g15_job_id   TEXT NOT NULL,
          group_name   TEXT NOT NULL CHECK (group_name IN
            ('mr_snapshot','model_verdicts','authorization',
             'blocking_checks','execution_result','human_review')),
          payload_json TEXT NOT NULL DEFAULT '{}',
          actor_type   TEXT NOT NULL,
          actor_id     TEXT,
          created_at   TEXT NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_events_job"
                 " ON g15_events(g15_job_id, group_name, created_at)")


def record_audit_group(conn: sqlite3.Connection, g15_job_id: str,
                       group_name: str, payload: dict, *,
                       actor_type: str = "system",
                       actor_id: str | None = None) -> str:
    """落一组审计字段（追加式；非法组名直接 ValueError，不落脏数据）。"""
    if group_name not in SIX_GROUPS:
        raise ValueError(f"非法审计组名: {group_name}（须为 {SIX_GROUPS} 之一）")
    ensure_g15_audit_schema(conn)
    import secrets
    event_id = f"g15ev-{secrets.token_hex(8)}"
    conn.execute(
        "INSERT INTO g15_events (event_id, g15_job_id, group_name,"
        " payload_json, actor_type, actor_id, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (event_id, g15_job_id, group_name,
         json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
         actor_type, actor_id, _iso()))
    return event_id


def record_full_trail(conn: sqlite3.Connection, g15_job_id: str, *,
                      mr_snapshot: dict | None = None,
                      model_verdicts: dict | None = None,
                      authorization: dict | None = None,
                      blocking_checks: dict | None = None,
                      execution_result: dict | None = None,
                      human_review: dict | None = None,
                      actor_type: str = "system",
                      actor_id: str | None = None) -> list[str]:
    """一次性落六组（None 组跳过）。返回 event_id 列表。"""
    ids = []
    for name, payload in (
            ("mr_snapshot", mr_snapshot), ("model_verdicts", model_verdicts),
            ("authorization", authorization),
            ("blocking_checks", blocking_checks),
            ("execution_result", execution_result),
            ("human_review", human_review)):
        if payload is None:
            continue
        ids.append(record_audit_group(conn, g15_job_id, name, payload,
                                      actor_type=actor_type,
                                      actor_id=actor_id))
    return ids


def get_trail(conn: sqlite3.Connection, g15_job_id: str) -> dict:
    """取某 job 的六组审计（管理台一屏视图数据源）。缺组返回 None。"""
    ensure_g15_audit_schema(conn)
    rows = conn.execute(
        "SELECT group_name, payload_json, actor_type, actor_id, created_at"
        " FROM g15_events WHERE g15_job_id=? ORDER BY created_at",
        (g15_job_id,)).fetchall()
    out = {name: None for name in SIX_GROUPS}
    for r in rows:
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        payload["_meta"] = {"actor_type": r["actor_type"],
                            "actor_id": r["actor_id"],
                            "created_at": r["created_at"]}
        out[r["group_name"]] = payload
    return out
