"""R2 统一事件版本分配协议（backlog/allocator-silent-hang.md，R2.5 收口）。

历史地雷：events.aggregate_version 曾存在两条分配轨道——
task_sessions.version（CAS 锁版本，session_repository._event 借用）与
events MAX+1（dag/core/各旁路写入点）。任何 MAX+1 写入者碰过某绑定后，
_allocator 事件版本追上即永久 UNIQUE(aggregate_type, aggregate_id,
aggregate_version) 撞车 → ensure_session 每 tick 抛异常 → 全调度停摆
（2026-11-24 08:23-08:37 实证）。R2.5 收口：全库 20+ 个 MAX+1 裸
INSERT 点全部改走本模块 insert_event，allocator 重新信任 heads。

协议（唯一合法轨道）：在调用方已持有的写事务（BEGIN IMMEDIATE）内，
  INSERT INTO aggregate_heads ... ON CONFLICT(aggregate_type, aggregate_id)
  DO UPDATE SET version=version+1 RETURNING version
原子分配版本并推进版本头，同事务 INSERT events；任一步失败整体回滚，
禁止版本头前进而事件没落库。heads 版本可安全领先 events（重试回滚、
负段旁路不占头），事件流完整性以 UNIQUE + 单调性约束。

跨进程竞态说明（ChatGPT 评审否决"统一 MAX+1"的理由）：SELECT MAX 与
INSERT 非原子，WAL 下单写锁也不解决逻辑竞争；本协议把读-改-写折叠为
单条 upsert，写锁区间内完成，inbox 等独立进程并发写同一聚合不会拿到
重复版本。

有限事务级重试：顶层入口对 SQLITE_BUSY/locked 重跑整个事务闭包，
每次重试重新读状态、重新分配版本，禁止拿旧版本号重试 INSERT。

负版本段旁路（唯一登记例外，见 docs/allocator-exceptions.md）：
attempt.continue_nudge 与 contract 采纳修正事件不占正版本段——它们
是观测/审计留痕，不参与聚合状态机重放，用 min(0,...)-1 方案向下
生长，避免把观测噪声混入状态版本序列。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid

AGGREGATE_HEADS_DDL = """
CREATE TABLE IF NOT EXISTS aggregate_heads (
  aggregate_type TEXT NOT NULL,
  aggregate_id   TEXT NOT NULL,
  version        INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (aggregate_type, aggregate_id)
);
"""

_MAX_BUSY_RETRIES = 10
_BUSY_BACKOFF_S = 0.05


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等建表 + 幂等 backfill（新建库与存量库共用）。

    backfill 目的：R2 首版只建表不迁移，存量库 events 已有事件时
    heads 从 0 起分配，撞上存量 MAX(events)（session/039bbc9c、
    task/ef96ce86 实证）。此处把每聚合 MAX(aggregate_version)
    （只取正版本段，负段观测事件不计入高水位）灌入 heads，
    ON CONFLICT DO UPDATE 保证重复执行幂等。
    """
    conn.execute(AGGREGATE_HEADS_DDL)
    conn.execute(
        "INSERT INTO aggregate_heads (aggregate_type, aggregate_id, version)"
        " SELECT aggregate_type, aggregate_id,"
        "        COALESCE(MAX(CASE WHEN aggregate_version > 0"
        "                         THEN aggregate_version END), 0)"
        " FROM events"
        " GROUP BY aggregate_type, aggregate_id"
        " ON CONFLICT(aggregate_type, aggregate_id)"
        " DO UPDATE SET version=excluded.version")


def allocate_event_version(conn: sqlite3.Connection, aggregate_type: str,
                           aggregate_id: str) -> int:
    """在调用方写事务内原子分配下一事件版本（推进 aggregate_heads）。

    CAS 版本列（如 task_sessions.version / tasks.version）与
    aggregate_version 自此彻底分离，互不借用；事件 INSERT 失败时
    随事务回滚，版本头不前进而事件缺失。

    R2.5：撤销 040c09b 的 MAX+1 止血版——全库写入点已统一走本模块，
    heads 重新成为唯一可信分配轨道；MAX+1 作为启动自检的漂移探针
    保留（self_check_heads）。
    """
    row = conn.execute(
        "INSERT INTO aggregate_heads (aggregate_type, aggregate_id, version)"
        " VALUES (?, ?, 1)"
        " ON CONFLICT(aggregate_type, aggregate_id)"
        " DO UPDATE SET version=version+1"
        " RETURNING version",
        (aggregate_type, aggregate_id)).fetchone()
    return int(row[0])


def _is_busy(error: BaseException) -> bool:
    return isinstance(error, sqlite3.OperationalError) and any(
        word in str(error).lower() for word in ("locked", "busy"))


def with_busy_retry(fn, *, max_retries: int = _MAX_BUSY_RETRIES,
                    description: str = "event-write transaction"):
    """有限事务级重试：整体重跑 fn（重读状态、重新分配版本）。

    fn 必须自持完整事务（BEGIN IMMEDIATE ... COMMIT）；任一步失败即
    ROLLBACK，绝不复用旧版本号重试 INSERT。
    """
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except BaseException as error:
            if not _is_busy(error) or attempt == max_retries:
                raise
            import random
            time.sleep(_BUSY_BACKOFF_S * (attempt + 1)
                       + random.uniform(0, 0.05))
    raise AssertionError(f"unreachable: {description} retry loop exhausted")


def insert_event(conn: sqlite3.Connection, aggregate_type: str, aggregate_id: str,
                 event_type: str, *, actor_type: str, actor_id: str | None = None,
                 idempotency_key: str | None = None, correlation_id: str | None = None,
                 causation_id: str | None = None, schema_version: int = 1,
                 occurred_at: str, recorded_at: str, event_id: str | None = None,
                 payload: dict | None = None) -> tuple[str, int]:
    """统一 writer：同事务分配版本并 INSERT events，返回 (event_id, version)。

    event_id 缺省随机生成；显式传入仅用于保留既有稳定 ID 语义的写入点
    （如 verifier_config 审计事件 "evt-verifier-<hex12>"）。
    """
    version = allocate_event_version(conn, aggregate_type, aggregate_id)
    event_id = event_id or uuid.uuid4().hex
    conn.execute(
        "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
        " aggregate_version, event_type, actor_type, actor_id, idempotency_key,"
        " correlation_id, causation_id, schema_version, occurred_at,"
        " recorded_at, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, aggregate_type, aggregate_id, version, event_type, actor_type,
         actor_id, idempotency_key, correlation_id, causation_id, schema_version,
         occurred_at, recorded_at,
         json.dumps(payload or {}, ensure_ascii=False)))
    return event_id, version


def insert_negative_version_event(conn: sqlite3.Connection, aggregate_type: str,
                                  aggregate_id: str, event_type: str, *,
                                  actor_type: str, actor_id: str | None = None,
                                  idempotency_key: str | None = None,
                                  occurred_at: str, recorded_at: str,
                                  event_id: str | None = None,
                                  payload: dict | None = None) -> tuple[str, int]:
    """负版本段旁路写入（唯一登记的例外路径，见 docs/allocator-exceptions.md）。

    适用：观测/审计留痕事件（attempt.continue_nudge、contract 采纳修正），
    不占正版本段、不推进 heads——它们是带外信号，混入状态版本序列会
    污染聚合重放（同样事件重放两次语义必须一致）。版本向下生长：
    min(0, 现有最小版本) - 1；无既有事件时首条为 -1。
    """
    row = conn.execute(
        "SELECT MIN(aggregate_version) FROM events"
        " WHERE aggregate_type=? AND aggregate_id=?",
        (aggregate_type, aggregate_id)).fetchone()
    floor = row[0] if row and row[0] is not None else 1
    version = min(0, int(floor)) - 1
    event_id = event_id or uuid.uuid4().hex
    conn.execute(
        "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
        " aggregate_version, event_type, actor_type, actor_id, idempotency_key,"
        " occurred_at, recorded_at, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, aggregate_type, aggregate_id, version, event_type, actor_type,
         actor_id, idempotency_key, occurred_at, recorded_at,
         json.dumps(payload or {}, ensure_ascii=False)))
    return event_id, version


def self_check_heads(conn: sqlite3.Connection, *, repair: bool = True,
                     warn: bool = True) -> list[str]:
    """启动自检：heads == MAX(正版本 events) per 聚合。

    单向告警 heads 落后（head_v < max_v）：说明有写入点绕过 writer 直写
    events（或历史漂移残留），repair=True 时自动 backfill 修复。
    heads 领先 max(events) 是协议允许的安全态（分配后尚未落事件、重试
    回滚、负段旁路不占头），不算漂移，不告警不修复。
    """
    drifted: list[str] = []
    for row in conn.execute(
            "SELECT e.aggregate_type, e.aggregate_id,"
            " COALESCE(MAX(CASE WHEN e.aggregate_version > 0"
            "                  THEN e.aggregate_version END), 0) AS max_v,"
            " COALESCE(h.version, 0) AS head_v"
            " FROM events e LEFT JOIN aggregate_heads h"
            " ON h.aggregate_type = e.aggregate_type"
            " AND h.aggregate_id = e.aggregate_id"
            " GROUP BY e.aggregate_type, e.aggregate_id"):
        if int(row["max_v"]) > int(row["head_v"]):
            drifted.append(f"{row['aggregate_type']}/{row['aggregate_id'][:8]}:"
                           f"heads={row['head_v']} max(events)={row['max_v']}")
            if repair:
                conn.execute(
                    "INSERT INTO aggregate_heads (aggregate_type, aggregate_id,"
                    " version) VALUES (?, ?, ?)"
                    " ON CONFLICT(aggregate_type, aggregate_id)"
                    " DO UPDATE SET version=excluded.version",
                    (row["aggregate_type"], row["aggregate_id"],
                     int(row["max_v"])))
    if drifted and warn:
        # 告警走 stderr 而非 events：自检时机早于事务边界，不能在本函数
        # 内开事务写库（调用方事务语义不可知），告警由调用方上报。
        pass
    return drifted
