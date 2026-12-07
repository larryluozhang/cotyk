"""Authoritative session bindings; every mutation and event commit together."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .core import ATTEMPT_TRANSITIONS, IllegalTransition, LedgerError, VersionConflict, _now
from .session_policy import (ACTIVE_ATTEMPT_STATES, ATTEMPT_TERMINAL_STATES,
                             CreateReason, OCCUPIED_STATES, POLICY_VERSION,
                             SESSION_TRANSITIONS, TERMINAL_REASON_TO_CREATE_REASON,
                             UNMAPPED_TERMINAL_FALLBACK, SessionState, canonical_json,
                             creation_key, target_fingerprint, turn_key, validate_create_reason)

# allocator-harden-02：唯一来源收敛到 session_policy.ATTEMPT_TERMINAL_STATES，
# 此处保留别名仅为兼容既有引用，禁止再维护副本。
TERMINAL_ATTEMPT_STATES = ATTEMPT_TERMINAL_STATES

SCHEMA = (Path(__file__).parent / "session_schema.sql").read_text()
INDEXES = (Path(__file__).parent / "session_indexes.sql").read_text()
OPERATIONS = (Path(__file__).parent / "session_operations.sql").read_text()
LEASE_SCOPE = "session-control-plane"


class SessionConflict(LedgerError):
    pass


class SchedulerFenced(SessionConflict):
    pass


class IdempotencyConflict(SessionConflict):
    pass


class SessionMigrationConflict(SessionConflict):
    def __init__(self, conflicts: dict):
        self.conflicts = conflicts
        super().__init__("session migration requires confirmed reconciliation: "
                         + canonical_json(conflicts))


def _is_busy_error(error: BaseException) -> bool:
    return isinstance(error, sqlite3.OperationalError) and any(
        word in str(error).lower() for word in ("locked", "busy"))


@contextmanager
def immediate_transaction(conn):
    # R8  flake 根治：首建路径十路并发下 3×20ms 重试预算过短（总 ~60ms），
    # 一忙即炸；改指数退避+抖动，仍有限不致死等。
    # LOCK-SNAP-HEAL（2026-11-30）：总预算 ~2s → ~10s，与 db.py
    # exec_with_lock_retry / busy_timeout 30s 同量级——旧 2s 预算是全仓最薄
    # 引信，任何进程持写锁 >2s（API 慢 IO、WAL checkpoint 抖动）即把调度器
    # 状态转换打崩（tick error → exit42 crash-loop，2026-11-30 晨实证）；
    # 且重试前先 ROLLBACK 重置连接读快照（WAL BUSY_SNAPSHOT 同连接不重
    # 回滚永不成功）。
    import random as _random
    budget_s, delay, spent = 10.0, 0.02, 0.0
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as error:
            if not _is_busy_error(error) or spent >= budget_s:
                raise
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            started = time.monotonic()
            time.sleep(min(delay, budget_s - spent)
                       + _random.uniform(0, 0.02))
            spent += time.monotonic() - started
            delay = min(delay * 2, 1.0)
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def migration_conflicts(conn) -> dict:
    conflicts = {}
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "attempts" in tables:
        placeholders = ",".join("?" for status in ACTIVE_ATTEMPT_STATES)
        rows = conn.execute(
            f"SELECT task_id, COUNT(*) FROM attempts WHERE status IN ({placeholders})"
            " GROUP BY task_id HAVING COUNT(*) > 1", ACTIVE_ATTEMPT_STATES).fetchall()
        if rows:
            conflicts["active_attempts"] = [{"task_id": row[0], "count": row[1]} for row in rows]
    if "task_sessions" in tables:
        rows = conn.execute(
            "SELECT task_id, COUNT(*) FROM task_sessions WHERE state != 'RELEASED'"
            " GROUP BY task_id HAVING COUNT(*) > 1").fetchall()
        if rows:
            conflicts["active_sessions"] = [{"task_id": row[0], "count": row[1]} for row in rows]
        rows = conn.execute(
            "SELECT backend, host_id, session_id, COUNT(*) FROM task_sessions"
            " WHERE state != 'RELEASED' AND session_id IS NOT NULL"
            " GROUP BY backend, host_id, session_id HAVING COUNT(*) > 1").fetchall()
        if rows:
            conflicts["external_owners"] = [
                {"backend": row[0], "host_id": row[1], "session_id": row[2], "count": row[3]}
                for row in rows]
    return conflicts


def _run_indexes(conn) -> None:
    statement = ""
    for line in INDEXES.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""


def migrate_up(conn) -> None:
    # R8  flake 根治：session 迁移的 BEGIN IMMEDIATE 在 10 连接并发下
    # 偶发瞬时 OperationalError（非 locked/busy 文案）/row_factory 竞态，
    # 有限重试整体重跑（幂等），防单点挂起全测试。
    import random as _random
    for attempt_index in range(4):
        try:
            _migrate_up_once(conn)
            return
        except Exception:
            if attempt_index == 3:
                raise
            time.sleep(min(0.5, 0.05 * (2 ** attempt_index))
                       + _random.uniform(0, 0.05))


def _migrate_up_once(conn) -> None:
    with immediate_transaction(conn):
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(attempts)")}
        if "session_binding_id" not in columns:
            conn.execute("ALTER TABLE attempts ADD COLUMN session_binding_id TEXT"
                         " REFERENCES task_sessions(id)")
        # R4 三态分流：launching 超时的判定依据必须是"交付请求是否确已发出"，
        # 而非 updated_at（任何触碰都刷新它，无法表达语义；2026-11-24 ac2d0474
        # launching 僵尸数小时实证）。launch_started_at=attempt 进入 launching
        # （会话确认创建）的时刻；delivery_submitted_at=turn 交付请求成功发出
        # （send_prompt 无异常返回）的时刻。
        for name in ("launch_started_at", "delivery_submitted_at"):
            if name not in columns:
                conn.execute(f"ALTER TABLE attempts ADD COLUMN {name} TEXT")
        # 交付幂等：一次逻辑派发固定 delivery_id（attempt 首次交付生成后终身
        # 复用；新 turn 走 attempts.delivery_id 或兜底 f"{attempt_id}:d1"）
        if "delivery_id" not in columns:
            conn.execute("ALTER TABLE attempts ADD COLUMN delivery_id TEXT NOT NULL DEFAULT ''")
        # allocator-harden-02：stale 终态不可逆，抢救新建 recovery attempt——
        # parent_attempt_id 审计链 + recovery_reason 原因码（新库由
        # schema.sql 直接建列，此处补存量老库）。
        if "parent_attempt_id" not in columns:
            conn.execute("ALTER TABLE attempts ADD COLUMN parent_attempt_id TEXT")
        if "recovery_reason" not in columns:
            conn.execute("ALTER TABLE attempts ADD COLUMN recovery_reason TEXT NOT NULL DEFAULT ''")
        session_columns = {row[1] for row in conn.execute("PRAGMA table_info(task_sessions)")}
        for name, definition in (("alt_session_ids", "TEXT"),
                                 ("create_request_json", "TEXT"), ("create_owner", "TEXT"),
                                 ("create_fencing_token", "INTEGER NOT NULL DEFAULT 0"),
                                 ("create_lease_until", "TEXT")):
            if name not in session_columns:
                conn.execute(f"ALTER TABLE task_sessions ADD COLUMN {name} {definition}")
        conflicts = migration_conflicts(conn)
        if conflicts:
            raise SessionMigrationConflict(conflicts)
        _run_indexes(conn)
        for statement in OPERATIONS.split(";"):
            if statement.strip():
                conn.execute(statement)
        # session_turns 由 OPERATIONS 建表（新表已含 delivery_id 列）；这里只
        # 补老库的列 + 幂等回填（存量 turn 的 delivery_id 按兜底规则生成）
        turn_columns = {row[1] for row in conn.execute("PRAGMA table_info(session_turns)")}
        if "delivery_id" not in turn_columns:
            conn.execute("ALTER TABLE session_turns ADD COLUMN delivery_id TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "UPDATE session_turns SET delivery_id = attempt_id || ':d1'"
                " WHERE delivery_id = ''")
        # R1 孤儿 turn 根治（allocator-harden-02）：CHECK 约束扩 ABANDONED。
        # SQLite 不支持 ALTER CHECK——老库按 12 步重建法换表（数据全保留，
        # UNKNOWN 对账能力不受损；绝不伪造 COMPLETED）。
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='session_turns'").fetchone()
        if table_sql and "ABANDONED" not in (table_sql[0] or ""):
            # HOTFIX 2026-11-25：新表 DDL 去 REFERENCES——旧表历史上无 FK 约束，
            # 库内存在历史孤儿 turn 行（人工清障残留等），带 REFERENCES 的
            # INSERT 即 FOREIGN KEY 失败 → 一切新连接 Ledger() 初始化炸
            # （146 实证，inbox/调度器重启即崩）。去 FK 与旧表实际行为一致。
            conn.execute(
                "CREATE TABLE session_turns_new ("
                " idempotency_key TEXT PRIMARY KEY,"
                # REFERENCES 已移除（见上 HOTFIX 说明）：旧表无 FK 约束，
                # 历史孤儿行须可保留
                " binding_id      TEXT NOT NULL,"
                " attempt_id      TEXT NOT NULL,"
                " delivery_id     TEXT NOT NULL DEFAULT '',"
                " turn_sequence   INTEGER NOT NULL CHECK (turn_sequence > 0),"
                " request_hash    TEXT NOT NULL,"
                " state           TEXT NOT NULL CHECK (state IN"
                "   ('REQUESTED','SUBMITTED','UNKNOWN','COMPLETED','ABANDONED')),"
                " fencing_token   INTEGER NOT NULL,"
                " created_at      TEXT NOT NULL,"
                " updated_at      TEXT NOT NULL,"
                " UNIQUE (binding_id, attempt_id, turn_sequence))")
            conn.execute(
                "INSERT INTO session_turns_new"
                " (idempotency_key, binding_id, attempt_id, delivery_id,"
                "  turn_sequence, request_hash, state, fencing_token,"
                "  created_at, updated_at)"
                " SELECT idempotency_key, binding_id, attempt_id, delivery_id,"
                "        turn_sequence, request_hash, state, fencing_token,"
                "        created_at, updated_at FROM session_turns")
            conn.execute("DROP TABLE session_turns")
            conn.execute("ALTER TABLE session_turns_new RENAME TO session_turns")
            # 部分唯一索引随表重建（DROP TABLE 连带删索引）
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_binding_active_turn"
                " ON session_turns(binding_id)"
                " WHERE state IN ('REQUESTED','SUBMITTED','UNKNOWN')")



class SessionRepository:
    def __init__(self, ledger):
        self.ledger = ledger
        self.conn = ledger.conn

    def get(self, binding_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM task_sessions WHERE id=?",
                                (binding_id,)).fetchone()
        return dict(row) if row else {}

    def acquire_scheduler(self, scheduler_id: str, *, ttl_seconds: int = 120,
                          now: datetime | None = None) -> int:
        instant = now or datetime.now(timezone.utc)
        until = (instant + timedelta(seconds=ttl_seconds)).isoformat()
        timestamp = instant.isoformat()
        with immediate_transaction(self.conn):
            row = self.conn.execute("SELECT * FROM session_scheduler_leases WHERE scope=?",
                                    (LEASE_SCOPE,)).fetchone()
            if row and row["lease_until"] > timestamp and row["scheduler_id"] != scheduler_id:
                raise SchedulerFenced("another scheduler holds the session lease")
            epoch = 1 if not row else row["leader_epoch"] + int(
                row["scheduler_id"] != scheduler_id or row["lease_until"] <= timestamp)
            self.conn.execute(
                "INSERT INTO session_scheduler_leases VALUES (?,?,?,?,?)"
                " ON CONFLICT(scope) DO UPDATE SET scheduler_id=excluded.scheduler_id,"
                "leader_epoch=excluded.leader_epoch,lease_until=excluded.lease_until,"
                "heartbeat_at=excluded.heartbeat_at",
                (LEASE_SCOPE, scheduler_id, epoch, until, timestamp))
            return epoch

    def assert_scheduler(self, scheduler_id: str, epoch: int) -> None:
        row = self.conn.execute("SELECT * FROM session_scheduler_leases WHERE scope=?",
                                (LEASE_SCOPE,)).fetchone()
        if (not row or row["scheduler_id"] != scheduler_id or row["leader_epoch"] != epoch
                or row["lease_until"] <= _now()):
            raise SchedulerFenced("scheduler identity/epoch/lease is stale")

    def renew_scheduler(self, scheduler_id: str, epoch: int, ttl_seconds: int = 120) -> int:
        with immediate_transaction(self.conn):
            row = self.conn.execute("SELECT * FROM session_scheduler_leases WHERE scope=?",
                                    (LEASE_SCOPE,)).fetchone()
            if not row or row["scheduler_id"] != scheduler_id or row["leader_epoch"] != epoch:
                raise SchedulerFenced("scheduler ownership changed")
            next_epoch = epoch + int(row["lease_until"] <= _now())
            until = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
            self.conn.execute(
                "UPDATE session_scheduler_leases SET lease_until=?,heartbeat_at=?,leader_epoch=?"
                " WHERE scope=? AND scheduler_id=? AND leader_epoch=?",
                (until, _now(), next_epoch, LEASE_SCOPE, scheduler_id, epoch))
            return next_epoch

    def active(self, task_id: str) -> dict:
        placeholders = ",".join("?" for state in OCCUPIED_STATES)
        rows = self.conn.execute(
            f"SELECT * FROM task_sessions WHERE task_id=? AND state IN ({placeholders})",
            (task_id, *OCCUPIED_STATES)).fetchall()
        if len(rows) > 1:
            raise SessionConflict(f"multiple occupied bindings: {task_id}")
        return dict(rows[0]) if rows else {}

    def latest(self, task_id: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM task_sessions WHERE task_id=? ORDER BY generation DESC LIMIT 1",
            (task_id,)).fetchone()
        return dict(row) if row else {}

    def resolve_legacy_target(self, binding_id: str, target: dict, evidence: dict) -> dict:
        if not evidence.get("backend_actual") or evidence["backend_actual"] != target["cli_adapter"]:
            raise SessionConflict("legacy backend requires bridge evidence, not a contract alias")
        with immediate_transaction(self.conn):
            binding = self.get(binding_id)
            if (binding["backend"] != "unresolved" or binding["state"] != SessionState.UNKNOWN.value
                    or binding["create_reason_code"] != CreateReason.LEGACY_MIGRATION.value):
                raise SessionConflict("only unverified legacy identities may be resolved")
            return self._event(binding, "session.legacy_target_reconciled", {"evidence": evidence},
                               updates={"backend": target["cli_adapter"],
                                        "resolved_target_json": canonical_json(target),
                                        "target_fingerprint": target_fingerprint(target)})

    def _event(self, binding: dict, event_type: str, payload: dict, *,
               idempotency_key: str | None = None, updates: dict | None = None) -> dict:
        changes = dict(updates or {})
        changes.update(version=binding["version"] + 1, updated_at=_now())
        assignments = ",".join(f"{name}=?" for name in changes)
        cursor = self.conn.execute(
            f"UPDATE task_sessions SET {assignments} WHERE id=? AND state=? AND version=?",
            (*changes.values(), binding["id"], binding["state"], binding["version"]))
        if cursor.rowcount != 1:
            raise VersionConflict(f"session {binding['id']}: CAS failed")
        self.ledger._kill_point("after_update")
        current = {**binding, **changes}
        # HOTFIX 2026-11-24：session 事件版本改走统一 event_writer 协议
        # （R2 未收尾点：此处原借 task_sessions.version 当事件版本，与新
        # aggregate_heads 协议双轨并存 → 每 tick UNIQUE 撞车。版本语义自此
        # 彻底分离，CAS 版本只在 task_sessions 行内发挥作用。）
        from ledger import event_writer
        event_writer.insert_event(
            self.conn, "session", binding["id"], event_type,
            actor_type="dispatcher", actor_id="session_allocator",
            idempotency_key=idempotency_key,
            occurred_at=_now(), recorded_at=_now(),
            payload={**payload, "task_id": binding["task_id"], "binding_id": binding["id"],
                     "state": current["state"], "policy_version": POLICY_VERSION})
        self.ledger._kill_point("after_event")
        return current

    def record_event(self, binding_id: str, event_type: str, payload: dict, *,
                     idempotency_key: str | None = None,
                     expected_version: int | None = None) -> dict:
        with immediate_transaction(self.conn):
            binding = self.get(binding_id)
            if expected_version is not None and binding["version"] != expected_version:
                raise VersionConflict("probe snapshot was superseded")
            if idempotency_key and self.conn.execute(
                    "SELECT 1 FROM events WHERE idempotency_key=?",
                    (idempotency_key,)).fetchone():
                return self.get(binding_id)
            return self._event(binding, event_type, payload,
                               idempotency_key=idempotency_key)

    def reserve(self, task: dict, attempt: dict, target: dict,
                reason_code: str | CreateReason, evidence: dict, *,
                legacy_session_id: str | None = None,
                legacy_state: SessionState = SessionState.UNKNOWN) -> tuple[dict, bool]:
        reason = validate_create_reason(reason_code, legacy=bool(legacy_session_id))
        with immediate_transaction(self.conn):
            active = self.active(task["task_id"])
            if active:
                return active, False
            previous = self.latest(task["task_id"])
            if previous and previous["state"] != SessionState.RELEASED.value:
                raise SessionConflict("previous binding has not released its slot")
            if not legacy_session_id:
                if previous and reason == CreateReason.FIRST_SESSION:
                    raise SessionConflict("FIRST_SESSION cannot rotate a generation")
                if not previous and reason != CreateReason.FIRST_SESSION:
                    raise SessionConflict("replacement requires a released previous binding")
                if previous:
                    # FIX-DUAL-WHITELIST：与 allocator 共用 session_policy 单一映射；
                    # 未知终止码回退 ROUTE_ROTATION（放行，与 allocator 审计策略一致）。
                    expected = TERMINAL_REASON_TO_CREATE_REASON.get(
                        previous["terminal_reason_code"], UNMAPPED_TERMINAL_FALLBACK)
                    if reason != expected:
                        raise SessionConflict("creation reason does not match termination evidence")
            generation = previous["generation"] + 1 if previous else 1
            binding_id = uuid.uuid4().hex
            fingerprint = target_fingerprint(target)
            request_hash = hashlib.sha256(canonical_json({
                "task_id": task["task_id"], "generation": generation,
                "resolved_target": target, "contract_hash": task["contract_hash"],
            }).encode()).hexdigest()
            now = _now()
            self.conn.execute(
                "INSERT INTO task_sessions (id,task_id,session_id,generation,state,backend,"
                "host_id,idempotency_key,create_reason_code,create_evidence_json,"
                "resolved_target_json,target_fingerprint,request_hash,created_for_attempt_id,"
                "create_dispatch_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (binding_id, task["task_id"], legacy_session_id, generation,
                 legacy_state.value if legacy_session_id else SessionState.ALLOCATING.value,
                 target["cli_adapter"], target["host_id"], creation_key(task["task_id"], generation),
                 reason.value, canonical_json(evidence), canonical_json(target), fingerprint,
                 request_hash, attempt["attempt_id"], attempt.get("dispatch_id"), now, now))
            binding = self.get(binding_id)
            payload = {"decision": "CREATE", "reason_code": reason.value,
                       "attempt_id": attempt["attempt_id"], "new_generation": generation,
                       "old_binding_id": previous.get("id"),
                       "old_generation": previous.get("generation"),
                       "resolved_target": target, "idempotency_key": binding["idempotency_key"],
                       "request_hash": request_hash, "evidence": evidence}
            if legacy_session_id:
                binding = self._event(binding, "session.legacy_binding_reconciled", payload)
                if legacy_state != SessionState.QUARANTINED:
                    self.conn.execute(
                        "UPDATE attempts SET session_binding_id=? WHERE task_id=?"
                        " AND session_key=? AND session_binding_id IS NULL",
                        (binding_id, task["task_id"], legacy_session_id))
            else:
                binding = self._event(binding, "session.create_decided", payload)
                binding = self._event(binding, "session.create_requested", payload)
            return binding, True

    def transition(self, binding_id: str, to: str | SessionState, *,
                   expected_state: str, expected_version: int, event_type: str,
                   payload: dict | None = None, updates: dict | None = None) -> dict:
        destination = SessionState(to).value
        allowed_updates = {"session_id", "last_seen_at", "last_progress_at", "terminal_reason_code"}
        if set(updates or {}) - allowed_updates:
            raise SessionConflict("session identity fields cannot change through a state transition")
        with immediate_transaction(self.conn):
            binding = self.get(binding_id)
            if (binding.get("state") != expected_state
                    or binding.get("version") != expected_version):
                raise VersionConflict(f"session {binding_id}: stale state/version")
            if destination not in SESSION_TRANSITIONS.get(expected_state, set()):
                raise IllegalTransition(f"session {expected_state} -> {destination}")
            if destination == SessionState.RELEASED.value:
                raise IllegalTransition("release requires confirmed termination")
            changes = dict(updates or {})
            if (changes.get("session_id") and binding["session_id"]
                    and changes["session_id"] != binding["session_id"]):
                raise SessionConflict("external identity cannot be overwritten")
            changes["state"] = destination
            return self._event(binding, event_type, payload or {}, updates=changes)

    def start_creation(self, binding_id: str, expected_version: int, *,
                       request: dict, scheduler_id: str, epoch: int) -> dict:
        with immediate_transaction(self.conn):
            self.assert_scheduler(scheduler_id, epoch)
            binding = self.get(binding_id)
            if (binding["state"] != SessionState.ALLOCATING.value
                    or binding["version"] != expected_version
                    or binding["create_started_at"]):
                raise VersionConflict("creation has already been claimed")
            if (request["idempotency_key"] != binding["idempotency_key"]
                    or request["request_hash"] != binding["request_hash"]):
                raise IdempotencyConflict("creation key/hash differs from the persistent intent")
            until = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
            return self._event(binding, "session.create_started", {"fencing_token": epoch},
                               updates={"create_started_at": _now(),
                                        "create_request_json": canonical_json(request),
                                        "create_owner": scheduler_id,
                                        "create_fencing_token": epoch, "create_lease_until": until})

    def assert_creation(self, binding_id: str, scheduler_id: str, epoch: int) -> None:
        self.assert_scheduler(scheduler_id, epoch)
        binding = self.get(binding_id)
        if (binding["state"] != SessionState.ALLOCATING.value
                or binding["create_owner"] != scheduler_id
                or binding["create_fencing_token"] != epoch
                or not binding["create_lease_until"] or binding["create_lease_until"] <= _now()):
            raise SchedulerFenced("creation owner/token/lease is stale")

    def pending_turn(self, binding_id: str) -> dict:
        # 不变量（allocator-harden-02 R1）：一个 turn 只有在其 owner attempt 仍具
        # 执行资格（非终态）时才能阻止 session 复用。终态 attempt 的 SUBMITTED/
        # REQUESTED 孤儿不再卡 TURN_RESULT_UNCONFIRMED；UNKNOWN 仍占槽（对账
        # 未完成前不得复用——但终态 owner 的 UNKNOWN 已由 abandon 清扫标记为
        # 可对账终态 ABANDONED，不再进本查询）。
        placeholders = ",".join("?" for _ in TERMINAL_ATTEMPT_STATES)
        row = self.conn.execute(
            "SELECT t.* FROM session_turns t JOIN attempts a ON a.attempt_id = t.attempt_id"
            " WHERE t.binding_id=? AND t.state != 'COMPLETED'"
            f" AND a.status NOT IN ({placeholders})",
            (binding_id, *TERMINAL_ATTEMPT_STATES)).fetchone()
        return dict(row) if row else {}

    def abandon_terminal_turns(self, attempt_id: str, *, reason: str,
                               actor_id: str = "session_repository") -> int:
        """R1 根治：attempt 落终态（stale/failed/cancelled 等）的同一事务内，
        其未确认 turn（REQUESTED/SUBMITTED）协调转 ABANDONED——释放执行槽，
        不再每 tick TURN_RESULT_UNCONFIRMED 静默挂起（X-ALIGN ios 卡 16h 元凶）。

        红线：UNKNOWN turn 不在此无条件清（对账优先，reconciler 定性后再处置）；
        绝不伪造 COMPLETED（丢对账机会，ChatGPT 评审否决）。调用方必须已持有
        BEGIN IMMEDIATE 写事务（与 attempt 终态转换同事务，防"终态已落、turn
        未清"的中间态被并发 REUSE 读到）。
        """
        rows = self.conn.execute(
            "SELECT idempotency_key, binding_id, state FROM session_turns"
            " WHERE attempt_id=? AND state IN ('REQUESTED','SUBMITTED')",
            (attempt_id,)).fetchall()
        for row in rows:
            cursor = self.conn.execute(
                "UPDATE session_turns SET state='ABANDONED', updated_at=?"
                " WHERE idempotency_key=? AND state=?",
                (_now(), row["idempotency_key"], row["state"]))
            if cursor.rowcount != 1:
                raise VersionConflict("turn abandon CAS failed")
            binding = self.get(row["binding_id"])
            if binding:
                self._event(binding, "session.turn_abandoned", {
                    "turn_idempotency_key": row["idempotency_key"],
                    "attempt_id": attempt_id,
                    "from_state": row["state"], "reason": reason,
                    "actor_id": actor_id,
                })
        return len(rows)

    def attempt_has_turn(self, attempt_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM session_turns WHERE attempt_id=?",
                                 (attempt_id,)).fetchone() is not None

    def record_continue_nudge(self, attempt_id: str, number: int) -> None:
        key = f"session:nudge:{attempt_id}:{number}"
        with immediate_transaction(self.conn):
            if self.conn.execute("SELECT 1 FROM events WHERE idempotency_key=?", (key,)).fetchone():
                return
            attempt = self.ledger.get_attempt(attempt_id)
            # 负版本段旁路（R2.5 登记例外，理由见 docs/allocator-exceptions.md）：
            # continue_nudge 是旁路观测信号（催促次数），不参与 attempt
            # 状态机重放；占正版本段会让纯催促改变聚合版本序列，破坏
            # 重放确定性。版本向下生长：min(0, 现有最小) - 1。
            from ledger import event_writer as _event_writer
            _event_writer.insert_negative_version_event(
                self.conn, "attempt", attempt_id, "attempt.continue_nudge",
                actor_type="dispatcher", actor_id="session_allocator",
                idempotency_key=key, occurred_at=_now(), recorded_at=_now(),
                payload={"nudge_no": number,
                         "session_binding_id": attempt["session_binding_id"]})

    def reserve_turn(self, binding_id: str, attempt_id: str, sequence: int,
                     prompt: str, *, scheduler_id: str, epoch: int,
                     permission_mode: str = "auto") -> tuple[dict, bool]:
        key = turn_key(binding_id, attempt_id, sequence)
        request_hash = hashlib.sha256(canonical_json({
            "prompt": prompt, "permission_mode": permission_mode,
        }).encode()).hexdigest()
        conflict = False
        with immediate_transaction(self.conn):
            self.assert_scheduler(scheduler_id, epoch)
            binding = self.get(binding_id)
            attempt = self.ledger.get_attempt(attempt_id)
            if (attempt.get("session_binding_id") != binding_id
                    or attempt["task_id"] != binding["task_id"]):
                raise SessionConflict("turn ownership mismatch")
            existing = self.conn.execute("SELECT * FROM session_turns WHERE idempotency_key=?", (key,)).fetchone()
            if existing:
                conflict = existing["request_hash"] != request_hash
                self._event(binding, "session.idempotency_conflict" if conflict else
                            "session.idempotency_replayed", {"turn_idempotency_key": key})
                turn = dict(existing)
            else:
                if binding["state"] != SessionState.ACTIVE.value:
                    raise SessionConflict("turn requires an active binding")
                # 执行资格原子校验（allocator-harden-02 任务3）：BEGIN IMMEDIATE 内
                # 条件 UPDATE——仅 launching/running 允许提交 turn，影响行数=0 即拒绝。
                # 这把"attempt 是否仍有效"的判定与 turn 写入串行化到同一事务：
                # 并发终态转换要么先落（此处 rowcount=0 拒绝），要么后落（其清扫
                # 会 ABANDONED 掉本 turn）——协议上杜绝"终态 attempt 持有效 turn"
                # 与"误杀在途 turn"两种撕裂。语义占位 UPDATE（version/updated_at
                # 自赋值），不推进状态机、不产生事件。
                eligible = self.conn.execute(
                    "UPDATE attempts SET version=version, updated_at=updated_at"
                    " WHERE attempt_id=? AND status IN ('launching','running')",
                    (attempt_id,))
                if eligible.rowcount != 1:
                    raise SessionConflict(
                        "turn submission requires an execution-eligible attempt"
                        f" (launching/running), got {attempt['status']}")
                if self.pending_turn(binding_id):
                    raise SessionConflict("a previous turn still holds the execution slot")
                now = _now()
                # 交付幂等（任务书 #3）：一次逻辑派发固定 delivery_id，首次交付
                # 生成后该 attempt 终身复用（重试/续跑/nudge 全部同 id 重发）。
                delivery_id = attempt.get("delivery_id") or f"{attempt_id}:d1"
                self.conn.execute("INSERT INTO session_turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  (key, binding_id, attempt_id, delivery_id, sequence,
                                   request_hash, "REQUESTED", epoch, now, now))
                self._event(binding, "session.turn_requested", {
                    "turn_idempotency_key": key, "attempt_id": attempt_id,
                    "turn_sequence": sequence, "request_hash": request_hash,
                })
                # R4 幂等：首次交付后固定写回，重试/续跑/nudge 全部复用同一 id
                if not attempt.get("delivery_id"):
                    self.conn.execute(
                        "UPDATE attempts SET delivery_id=? WHERE attempt_id=?",
                        (delivery_id, attempt_id))
                turn = dict(self.conn.execute("SELECT * FROM session_turns WHERE idempotency_key=?", (key,)).fetchone())
        if conflict:
            raise IdempotencyConflict("same turn key was submitted with different content")
        return turn, existing is None

    def complete_turn(self, key: str, to: str, *, evidence: dict | None = None) -> dict:
        if to not in ("SUBMITTED", "UNKNOWN", "COMPLETED"):
            raise ValueError("invalid turn state")
        with immediate_transaction(self.conn):
            row = self.conn.execute("SELECT * FROM session_turns WHERE idempotency_key=?", (key,)).fetchone()
            if not row:
                raise SessionConflict("turn does not exist")
            turn = dict(row)
            # ABANDONED 是终态：owner attempt 已落终态的 turn 不得再被任何
            # "完成证据"复活成 COMPLETED（伪造完成 = 丢对账机会）。迟到的真实
            # 交付由 reconciler 对账另行记录，不改写本 turn 的废弃定性。
            if turn["state"] == to or turn["state"] in ("COMPLETED", "ABANDONED"):
                return turn
            cursor = self.conn.execute("UPDATE session_turns SET state=?,updated_at=?"
                                       " WHERE idempotency_key=? AND state=?",
                                       (to, _now(), key, turn["state"]))
            if cursor.rowcount != 1:
                raise VersionConflict("turn state CAS failed")
            binding = self.get(turn["binding_id"])
            self._event(binding, f"session.turn_{to.lower()}", {
                "turn_idempotency_key": key, "evidence": evidence or {},
            })
            return {**turn, "state": to}

    def record_workspace(self, binding_id: str, workspace: dict) -> dict:
        with immediate_transaction(self.conn):
            binding = self.get(binding_id)
            target = json.loads(binding["resolved_target_json"])
            identity = workspace.get("ws_id") or workspace.get("path")
            if not identity or not workspace.get("path"):
                raise SessionConflict("workspace identity/path is unconfirmed")
            target["workspace_identity"] = identity
            return self._event(binding, "session.workspace_bound", workspace,
                               updates={"workspace_id": workspace.get("ws_id") or "",
                                        "workspace_path": workspace["path"],
                                        "resolved_target_json": canonical_json(target),
                                        "target_fingerprint": target_fingerprint(target)})

    def release(self, binding_id: str, *, expected_version: int,
                terminal_reason_code: str, evidence: dict) -> dict:
        if evidence.get("worker_confirmed_stopped") is not True:
            raise SessionConflict("termination has not been confirmed by the bridge")
        with immediate_transaction(self.conn):
            binding = self.get(binding_id)
            if (binding["state"] != SessionState.TERMINATING.value
                    or binding["version"] != expected_version):
                raise VersionConflict("termination state/version changed")
            self.conn.execute(
                "UPDATE session_turns SET state='COMPLETED',updated_at=? WHERE binding_id=?"
                " AND state != 'COMPLETED'", (_now(), binding_id))
            placeholders = ",".join("?" for status in ACTIVE_ATTEMPT_STATES)
            attempts = self.conn.execute(
                f"SELECT * FROM attempts WHERE session_binding_id=? AND status IN ({placeholders})",
                (binding_id, *ACTIVE_ATTEMPT_STATES)).fetchall()
            for row in attempts:
                attempt = dict(row)
                # 已是终态语义的 attempt（lost/failed/completed 等）不被降级：
                # lost 虽占活跃位（等 stale 抢救）但已是"会话确认死亡"的终态
                # 判定，release 把它转 stale 会覆盖 recover 的 orphan_lost 语义。
                from .session_policy import ATTEMPT_TERMINAL_STATES
                if attempt["status"] in ATTEMPT_TERMINAL_STATES:
                    continue
                if "stale" not in ATTEMPT_TRANSITIONS.get(attempt["status"], set()):
                    raise SessionConflict("attempt cancellation/recovery must finish before release")
                # R1：走统一 _transition（in_transaction）——attempt 终态与未确认
                # turn 的 ABANDONED 清扫在同一事务落点（见 core._transition），
                # 不再用裸 SQL 绕过（旧实现会漏清扫 + 借行版本写事件双轨）。
                self.ledger.transition_attempt(
                    attempt["attempt_id"], "stale",
                    actor_type="dispatcher", actor_id="session_repository",
                    event_type="attempt.session_terminated",
                    payload={"session_binding_id": binding_id,
                             "terminal_reason_code": terminal_reason_code,
                             "worker_confirmed_stopped": True},
                    extra_set=", finished_at=?, exit_reason=?",
                    extra_args=(_now(), terminal_reason_code),
                    in_transaction=True)
            binding = self._event(binding, "session.terminated", {
                "terminal_reason_code": terminal_reason_code, "evidence": evidence,
            }, updates={"state": SessionState.RELEASED.value, "released_at": _now(),
                        "terminal_reason_code": terminal_reason_code})
            return self._event(binding, "session.tombstoned", {
                "session_id": binding["session_id"],
                "terminal_reason_code": terminal_reason_code,
            })

    def bind_attempt(self, binding_id: str, attempt_id: str, *,
                     deadline_at: str | None = None, reused: bool = False) -> bool:
        with immediate_transaction(self.conn):
            binding = self.get(binding_id)
            attempt = self.ledger.get_attempt(attempt_id)
            if binding["task_id"] != attempt["task_id"]:
                raise SessionConflict("attempt and binding belong to different tasks")
            if binding["state"] != SessionState.ACTIVE.value or not binding["session_id"]:
                raise SessionConflict("binding is not active")
            if attempt.get("session_binding_id") not in (None, "", binding_id):
                raise SessionConflict("attempt already owns a different binding")
            target = json.loads(binding["resolved_target_json"])
            if (attempt["status"] == "running"
                    and attempt.get("session_key") == binding["session_id"]
                    and attempt.get("session_binding_id") == binding_id):
                return False
            statuses = ["launching", "running"] if attempt["status"] == "created" else ["running"]
            for status in statuses:
                previous_status = attempt["status"]
                if (status != previous_status
                        and status not in ATTEMPT_TRANSITIONS.get(previous_status, set())):
                    raise IllegalTransition(f"attempt {previous_status} -> {status}")
                cursor = self.conn.execute(
                    "UPDATE attempts SET status=?,version=version+1,updated_at=?,"
                    "session_binding_id=?,session_key=?,workspace_id=?,host_id=?,"
                    "backend=?,started_at=COALESCE(started_at,?),deadline_at=COALESCE(deadline_at,?)"
                    # R4：进入 launching 记 launch_started_at（三态分流判定依据，
                    # 禁用 updated_at 兼任——任何触碰都刷新它）
                    ",launch_started_at=COALESCE(launch_started_at,?)"
                    " WHERE attempt_id=? AND status=? AND version=?",
                    (status, _now(), binding_id, binding["session_id"], binding["workspace_id"] or "",
                     target["route_key"], binding["backend"], _now(), deadline_at,
                     _now() if status == "launching" else None,
                     attempt_id, previous_status, attempt["version"]))
                if cursor.rowcount != 1:
                    raise VersionConflict("attempt binding CAS failed")
                from ledger import event_writer
                event_writer.insert_event(
                    self.conn, "attempt", attempt_id,
                    "attempt.dispatched" if status == "running" else "attempt.launching",
                    actor_type="dispatcher", occurred_at=_now(), recorded_at=_now(),
                    payload={"session_binding_id": binding_id,
                             "session_key": binding["session_id"],
                             "workspace_id": binding["workspace_id"],
                             "reused_session": reused,
                             "dispatch_id": attempt.get("dispatch_id")})
                attempt = self.ledger.get_attempt(attempt_id)
            return True
