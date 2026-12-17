"""Task Ledger 核心（E2.1）：SQLite + CAS 状态机 + 事务性事件 + 幂等 + 启动对账。

铁律（SPEC.md §4）：
- 状态 UPDATE 与 event INSERT 同一事务（BEGIN IMMEDIATE），CAS 影响行数=0 即回滚；
- 一切写入口幂等（idempotency_key 命中已存事件则返回首次结果）；
- 测试可用 env LEDGER_KILL_POINT=after_update|after_event 在事务内注入 SIGKILL。
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()

TASK_TRANSITIONS = {
    "draft": {"pending", "cancelled", "superseded"},
    "pending": {"dispatched", "cancelled", "blocked", "superseded"},
    "dispatched": {"running", "failed", "blocked", "cancel_requested"},
    "running": {"reviewing", "failed", "blocked", "cancel_requested"},
    "reviewing": {"changes_requested", "awaiting_merge", "failed", "blocked", "cancel_requested"},
    "changes_requested": {"dispatched", "pending", "cancelled", "blocked"},  # blocked=返工/attempt 耗尽；pending=人工重派
    "awaiting_merge": {"merged", "changes_requested", "cancelled", "reviewing", "blocked"},  # reviewing=批准撤销重验；blocked=合并冲突等人工
    "blocked": {"pending", "awaiting_merge", "cancelled", "superseded"},  # awaiting_merge=FIX-CONFLICT-RECHECK 假冲突自动解除回管道（仅 dispatcher 代码路径触发）
    "failed": {"pending", "cancelled", "superseded", "blocked"},  # blocked=attempt 耗尽等人工
    "cancelled": {"pending"},  # 人工 redispatch 重开（app 待处理区唯一复活通道）
    "cancel_requested": {"cancelled", "failed"},
    "merged": set(), "superseded": set(),
}

ATTEMPT_TRANSITIONS = {
    "created": {"launching", "stale"},
    "launching": {"running", "suspected", "failed", "stale"},
    "running": {"completed", "failed", "suspected", "cancel_requested", "stale"},
    "suspected": {"running", "lost", "cancel_requested", "stale"},
    "cancel_requested": {"cancelled", "cancelled_with_recovery_required", "failed"},
    "completed": set(), "failed": set(), "lost": {"stale"},
    "cancelled": set(), "cancelled_with_recovery_required": set(),
    # G15-LLM-A stale-delivery 复活：调度器重启窗口内工人照常交付，attempt
    # 被标 stale 后分支确证有新提交时，唯一合法出口是转 launching 续窗口
    # 收卷（dispatch.recover 专用；会话已被回收的场景由活跃位互斥与
    # rescued_head 幂等兜底，禁止其他调用方复活旧身份）。
    "stale": {"launching"},
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class LedgerError(Exception):
    pass


class IllegalTransition(LedgerError):
    pass


class VersionConflict(LedgerError):
    pass


class ActiveAttemptConflict(LedgerError):
    pass


class CycleError(LedgerError):
    pass


# attempt 终态（allocator-harden-02 R1）：任何入口把 attempt 转进这些状态，
# 其未确认 turn（REQUESTED/SUBMITTED）都必须同事务清扫为 ABANDONED——孤儿
# turn 会每 tick 把 REUSE 卡死在 TURN_RESULT_UNCONFIRMED（X-ALIGN ios 卡 16h
# 元凶）。UNKNOWN 不无条件清（对账优先），绝不伪造 COMPLETED。统一在
# _transition 落点执行，调度器代理路径（transition_*_guarded）自动覆盖。
# allocator-harden-02：终态集合唯一来源收敛到 session_policy
# （ATTEMPT_TERMINAL_STATES），此处仅做 frozenset 适配，禁止维护副本。
from .session_policy import ATTEMPT_TERMINAL_STATES as _TERMINAL_TUPLE
_ATTEMPT_TERMINAL_STATES = frozenset(_TERMINAL_TUPLE)
from .attempt_lifecycle import RUNNABLE as _LC_RUNNABLE


class PreflightRejected(LedgerError):
    """FIX-19：入账前 preflight 硬校验未过（拒单，不建任务）。"""

    def __init__(self, summary: str):
        super().__init__(summary)
        self.summary = summary


class Ledger:
    def __init__(self, path: str | Path):
        self.db_path = str(path)
        # FIX-LOCKSTORM：统一走 ledger.db.connect——WAL + busy_timeout≥30s +
        # synchronous=NORMAL + 跨线程守卫（替代裸 check_same_thread=False：
        # 旧写法把"跨线程共享连接"从显式崩溃变成静默中毒，4490c3d 病灶）。
        from ledger import db as _db
        self.conn = _db.connect(self.db_path, isolation_level=None,
                                component="ledger")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("PRAGMA wal_autocheckpoint=1000")
        from ledger.plan_layer import migrate_up as _plan_migrate
        _plan_migrate(self.conn)
        from ledger.recovery import migrate_up as _recovery_migrate
        _recovery_migrate(self.conn)
        from ledger.contract_preflight import migrate_up as _preflight_migrate
        _preflight_migrate(self.conn)
        from ledger.gates import migrate_up as _gates_migrate
        _gates_migrate(self.conn)
        from ledger.session_repository import migrate_up as _session_migrate
        try:
            _session_migrate(self.conn)
        except BaseException:
            self.conn.close()
            raise
        from ledger.push import migrate_up as _push_migrate
        _push_migrate(self.conn)
        from ledger.idea_context import migrate_up as _idea_context_migrate
        _idea_context_migrate(self.conn)
        from ledger.realm import migrate_up as _realm_migrate
        _realm_migrate(self.conn)
        from ledger.pairing import migrate_up as _pairing_migrate
        _pairing_migrate(self.conn)
        from ledger.recovery_decisions import migrate_up as _rc04_migrate
        _rc04_migrate(self.conn)
        # BRIDGE-REG-P1：权威桥注册表 + 派生视图发布 + 向导验收链（幂等建表）
        from ledger.bridge_registry import migrate_up as _bridge_reg_migrate
        _bridge_reg_migrate(self.conn)
        from ledger.bridge_acceptance import migrate_up as _bridge_acc_migrate
        _bridge_acc_migrate(self.conn)
        # 模型池三层分离（2026-11-30 产品化定稿）：catalog/policies/grants/
        # runner 能力，幂等迁移+存量平移；每 realm 库一套（一 Realm 一库）
        from ledger.model_pool import migrate_up as _model_pool_migrate
        _model_pool_migrate(self.conn)
        # 凭证控制面 B 期（2026-12-04）：LLM 凭证服务端存储+下发，
        # llm_credentials/llm_cred_grants 幂等建表；每 realm 库一套
        from ledger.llm_credentials import migrate_up as _llm_cred_migrate
        _llm_cred_migrate(self.conn)
        # 模型池三层分离（2026-11-30）：attempts 记录用户请求模型与
        # 实际执行目标（requested_model 原样保留，resolved_model 防 CLI
        # 默认漂移致追溯失真）；幂等 ALTER，历史行不重写
        for _col in ("requested_model", "resolved_model"):
            try:
                self.conn.execute(
                    f"ALTER TABLE attempts ADD COLUMN {_col} TEXT")
            except sqlite3.OperationalError:
                pass  # 列已存在（重复迁移幂等）
        # P3 Attempt 生命周期状态机升级（backlog/p3-attempt-statemachine）：
        # lifecycle_state=新生命周期视图列（RUNNABLE/AGENT_RUNNING/...）；
        # 结构化进度列（Devin 式）——current_task/completed_tasks/next_task/
        # waiting_for 外部可查，不靠最终自然语言回复判断进展。
        # 幂等 ALTER；新行带 DEFAULT（与 schema.sql NOT NULL DEFAULT 对齐，
        # 防 ALTER 老库漏 DEFAULT 致新行 lifecycle_state=NULL 产生对账漂移）。
        # 注意：NOT NULL DEFAULT 会把存量行全填默认值（RUNNABLE/''/[]），
        # 因此回填不能依赖 NULL/''（否则一条也选不中→全库漂移）。改法：
        # 记录本次实际新增的列；若 lifecycle_state 是本次新增，则对全部存量行
        # 按 migrate_status(status, wait_kind) 重写一遍（覆盖默认 RUNNABLE）。
        _before = {r["name"] for r in self.conn.execute(
            "PRAGMA table_info(attempts)").fetchall()}
        for _col, _default in (
                ("lifecycle_state", "'RUNNABLE'"),
                ("current_task", "''"),
                ("completed_tasks", "'[]'"),
                ("next_task", "''"),
                ("waiting_for", "''")):
            if _col in _before:
                continue
            self.conn.execute(
                f"ALTER TABLE attempts ADD COLUMN {_col} TEXT"
                f" NOT NULL DEFAULT {_default}")
        from ledger.attempt_lifecycle import migrate_status as _lc_migrate
        if "lifecycle_state" not in _before:
            _rows = self.conn.execute(
                "SELECT attempt_id, status, wait_kind FROM attempts").fetchall()
            for _r in _rows:
                self.conn.execute(
                    "UPDATE attempts SET lifecycle_state=?"
                    " WHERE attempt_id=?",
                    (_lc_migrate(_r["status"], _r["wait_kind"] or "UNKNOWN"),
                     _r["attempt_id"]))
        # P3 自愈触发器：任何写路径直改 attempts.status（bind_attempt /
        # plan_ops / migrate_session_bindings / 本模块 _transition 等）都用
        # NEW.status + NEW.wait_kind 重算 lifecycle_state，保证持久化投影列
        # 与读端实时投影一致（对账零漂移），不依赖各写点显式同步。
        # 与 schema.sql 同款；老库迁移补建（幂等）。
        self.conn.execute(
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
            " END;")
        # dispatcher_meta：调度器运行期键值存储（stale 扫描增量游标等），
        # 幂等建表，重复跑不炸
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS dispatcher_meta ("
            " key TEXT PRIMARY KEY, value TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)")
        # R2.5：heads 建表 + 幂等 backfill（存量库 MAX(events) 灌入，
        # 修复 R2 首版只建表不迁移导致的新 writer 从 1 起分配撞全库存量）。
        from ledger import event_writer as _event_writer
        _event_writer.migrate_up(self.conn)
        # R2.5 启动自检：heads==MAX(events) per 聚合，不符即说明有写入点
        # 绕过 writer 混入；自动 backfill 修复并告警（调度器侧据此打指标）。
        drifted = _event_writer.self_check_heads(self.conn)
        if drifted:
            print(f"[ledger] WARN aggregate_heads 漂移，已自动 backfill 修复:"
                  f" {len(drifted)} 个聚合: {'; '.join(drifted[:5])}")

    # ---------- 内部：事务性迁移 ----------
    def _tx(self, fn):
        """FIX-LOCKSTORM：单步写事务统一入口——SQLITE_BUSY/LOCKED 指数退避
        重试（ledger.db.exec_with_lock_retry，3 次 ≤10s），仍失败才上抛。
        fn 必须自带 BEGIN/COMMIT/ROLLBACK（失败后已回滚干净，可整体重入）。
        BUSY-SNAPSHOT-HEAL：传 conn，重试前先 ROLLBACK 重置读快照。"""
        from ledger import db as _db
        return _db.exec_with_lock_retry(fn, conn=self.conn)

    def _kill_point(self, name: str) -> None:
        """故障注入（测试组 B）：事务内 SIGKILL，验证原子性。"""
        if os.environ.get("LEDGER_KILL_POINT") == name:
            os.kill(os.getpid(), signal.SIGKILL)

    def _transition(self, table: str, key_col: str, key: str,
                    transitions: dict, to: str, *,
                    actor_type: str, actor_id: str | None = None,
                    event_type: str | None = None,
                    idempotency_key: str | None = None,
                    payload: dict | None = None,
                    extra_set: str = "", extra_args: tuple = (),
                    in_transaction: bool = False) -> int:
        agg = {"tasks": "task", "attempts": "attempt"}[table]
        event_type = event_type or f"{agg}.{to}"
        # 幂等短路：同一 key 已生效则返回首次版本
        if idempotency_key:
            row = self.conn.execute(
                "SELECT aggregate_version FROM events WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            if row:
                return row["aggregate_version"]
        c = self.conn

        def _do():
            if not in_transaction:
                c.execute("BEGIN IMMEDIATE")
            try:
                _sel_cols = "status, version" + (", wait_kind" if agg == "attempt" else "")
                row = c.execute(f"SELECT {_sel_cols} FROM {table} "
                                f"WHERE {key_col}=?", (key,)).fetchone()
                if row is None:
                    raise LedgerError(f"{agg} 不存在: {key}")
                frm = row["status"]
                if to not in transitions.get(frm, set()):
                    raise IllegalTransition(f"{agg} {key}: {frm} → {to} 非法")
                cur = c.execute(
                    f"UPDATE {table} SET status=?, version=version+1, updated_at=?"
                    f"{extra_set} WHERE {key_col}=? AND status=? AND version=?",
                    (to, _now()) + extra_args + (key, frm, row["version"]))
                if cur.rowcount != 1:
                    raise VersionConflict(f"{agg} {key}: CAS 失败（并发修改）")
                self._kill_point("after_update")
                # P3 生命周期投影同步：attempt 落新 status 时，把 lifecycle_state
                # 投影列一并更新为 migrate_status(status, wait_kind)——与读端
                # get_attempt_progress 的实时投影保持一致，避免持久化列长期停留在
                # 初始化回填值（attempt 从 RUNNABLE 走到 completed 后仍停在初始态）。
                # 与状态 UPDATE 同事务，任一失败整体回滚。
                if agg == "attempt":
                    from ledger.attempt_lifecycle import migrate_status as _lc_migrate
                    c.execute(
                        "UPDATE attempts SET lifecycle_state=?"
                        " WHERE attempt_id=?",
                        (_lc_migrate(to, row["wait_kind"] or "UNKNOWN"), key))
                # R2：事件版本走 aggregate_heads 统一协议（INSERT...ON CONFLICT
                # DO UPDATE RETURNING），与 CAS version 列彻底分离；旧 MAX+1
                # 双轨制曾致 allocator 撞 UNIQUE 全调度停摆（2026-11-24 实证）。
                # 版本头与事件 INSERT 同事务，任一失败整体回滚。
                from ledger import event_writer as _event_writer
                _, ev_ver = _event_writer.insert_event(
                    c, agg, key, event_type, actor_type=actor_type,
                    actor_id=actor_id, idempotency_key=idempotency_key,
                    occurred_at=_now(), recorded_at=_now(),
                    payload=payload or {})
                self._kill_point("after_event")
                # R1 同事务清扫：attempt 落终态，其未确认 turn 立即 ABANDONED。
                # 与状态转换同一事务——并发 REUSE 要么读到"在途+有效 turn"（正常
                # 等待确认），要么读到"终态+已清扫"（放行复用），绝无中间撕裂。
                if agg == "attempt" and to in _ATTEMPT_TERMINAL_STATES:
                    from ledger.session_repository import SessionRepository
                    SessionRepository(self).abandon_terminal_turns(
                        key, reason=f"attempt_terminal:{to}", actor_id=actor_id or "core")
                if not in_transaction:
                    c.execute("COMMIT")
                return ev_ver
            except BaseException:
                if not in_transaction:
                    c.execute("ROLLBACK")
                raise

        # FIX-LOCKSTORM：参与外层事务时不可整体重试（会破坏调用方事务），
        # 仅自治事务走锁重试。
        return self._tx(_do) if not in_transaction else _do()

    # ---------- tasks ----------
    def create_task(self, title: str, contract: str, *,
                    task_id: str | None = None, priority: int = 100,
                    actor: str = "dispatcher", in_transaction: bool = False,
                    force_dup: bool = False) -> str:
        """Create a task; callers with a write lock can own the outer transaction.

        H7 任务级查重（2026-11-23 三重复派事故根治）：open 状态任务按
        objective/title 归一化相似度 ≥0.85 拒单并指向已有任务；force_dup=True
        旁路并写 task.dedup_forced 审计（与 plan 级 force_dup 对齐）。
        与建单同事务查重，防并发穿透。
        """
        tid = task_id or uuid.uuid4().hex
        now = _now()
        contract, sealed_status = self._entry_preflight(contract, title=title)
        def _do():
            if not in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            try:
                from ledger.plan_dedup import find_duplicate_task
                duplicate = find_duplicate_task(self.conn, title)
                if duplicate:
                    if not force_dup:
                        raise LedgerError(
                            "H7 重复任务：task_id=%s status=%s similarity=%.4f；"
                            "确认需要并行重复执行才使用 force_dup"
                            % (duplicate["id"], duplicate["status"],
                               duplicate["similarity"]))
                    from ledger.observability import write_event
                    write_event(self.conn, event_type="task.dedup_forced",
                                aggregate_type="task", aggregate_id=tid,
                                actor_type="agent", actor_id=actor,
                                payload={"title": title,
                                         "force_dup_actor": actor,
                                         "duplicate": duplicate})
                self._create_task_row(self.conn, tid, title, contract,
                                      priority=priority, actor=actor, now=now)
                if sealed_status is not None:
                    # FIX-19：结构化合同落库（sealed=过闸；draft=显式豁免并已记审计）
                    from ledger.contract_preflight import register_contract
                    register_contract(self.conn, tid, json.loads(contract),
                                      sealed=sealed_status == "valid",
                                      validation_status=sealed_status)
                if not in_transaction:
                    self.conn.execute("COMMIT")
            except BaseException:
                if not in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            return tid
        self._tx(_do) if not in_transaction else _do()
        return tid

    def _entry_preflight(self, contract: str,
                         title: str = "") -> tuple[str, str | None]:
        """FIX-19 入口硬闸（账本侧，任何派工入口共用，零脚本改动）。

        启用：env LEDGER_CONTRACT_PREFLIGHT=1（部署层在跑 dispatch 脚本的
        service/env 里开启）。合同级 skip_preflight=true 显式豁免：记审计事件，
        只入 Draft 不 sealed。非派工合同（无 repo/host）与未启用时原样放行。
        返回 (入账合同文本, dispatch_contracts 状态或 None)。
        """
        import os
        if os.environ.get("LEDGER_CONTRACT_PREFLIGHT") != "1":
            return contract, None
        try:
            parsed = json.loads(contract)
        except json.JSONDecodeError:
            return contract, None
        if not isinstance(parsed, dict) or not parsed.get("repo") or not parsed.get("host"):
            return contract, None
        from ledger.contract_preflight import (PreflightReport,  # noqa: F401
                                               default_ssh, run_preflight)
        if parsed.get("skip_preflight"):
            from ledger.observability import write_event
            write_event(self.conn, event_type="contract.preflight_skipped",
                        aggregate_type="contract", aggregate_id="pending",
                        actor_type="agent", actor_id="ledger.entry_gate",
                        payload={"repo": parsed.get("repo"),
                                 "host": parsed.get("host"),
                                 "backend": parsed.get("backend")})
            return contract, "draft"
        report = run_preflight(parsed, ssh=default_ssh,
                               repo_root=parsed["repo"], task_id=title)
        if not report.ok:
            # FIX-19b KPI：preflight_rejections（拒单总数，入观测契约）
            from ledger.observability import write_event
            write_event(self.conn, event_type="contract.preflight_rejected",
                        aggregate_type="contract", aggregate_id="pending",
                        actor_type="agent", actor_id="ledger.entry_gate",
                        payload={"repo": parsed.get("repo"),
                                 "host": parsed.get("host"),
                                 "backend": parsed.get("backend"),
                                 "domains": sorted({i.get("domain", "CONTRACT")
                                                    for i in report.issues})})
            raise PreflightRejected(
                "❌ preflight 未过，拒单（不入账不建任务）。\n" + report.summary())
        if report.l0_notes:
            contract = json.dumps(report.contract, ensure_ascii=False)
        return contract, "valid"

    @staticmethod
    def _create_task_row(c, tid: str, title: str, contract: str, *,
                         priority: int = 100, actor: str = "dispatcher",
                         now: str, plan_id: str | None = None,
                         plan_revision: int = 1, stage_key: str | None = None) -> None:
        """事务内版本：调用方必须已持有打开的事务（create_task / plan_compiler 用）。"""
        c.execute(
            "INSERT INTO tasks (task_id, title, contract, contract_hash,"
            " plan_id, plan_revision, stage_key, priority, version,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,1,?,?)",
            (tid, title, contract, _hash(contract), plan_id, plan_revision,
             stage_key, priority, now, now))
        # R2.5：版本走统一 writer（heads upsert RETURNING），不再手写 v=1
        from ledger import event_writer as _event_writer
        _event_writer.insert_event(
            c, "task", tid, "task.created", actor_type=actor,
            occurred_at=now, recorded_at=now, payload={"title": title})

    def get_task(self, task_id: str) -> dict:
        r = self.conn.execute("SELECT * FROM tasks WHERE task_id=?",
                              (task_id,)).fetchone()
        return dict(r) if r else {}

    def transition_task(self, task_id: str, to: str, **kw) -> int:
        in_transaction = kw.pop("in_transaction", False)
        extra_set, extra_args = "", ()
        if to == "blocked":
            reason = (kw.get("payload") or {}).get("blocked_reason", "")
            extra_set = ", blocked_reason=?"
            extra_args = (reason,)
        if to == "cancelled" and kw.get("payload", {}).get("cancel_reason"):
            extra_set = ", cancel_reason=?"
            extra_args = (kw["payload"]["cancel_reason"],)
        return self._transition("tasks", "task_id", task_id,
                                TASK_TRANSITIONS, to, in_transaction=in_transaction,
                                extra_set=extra_set, extra_args=extra_args, **kw)

    def request_changes(self, task_id: str, reason: str, evidence: dict, *,
                        actor_type: str = "reviewer", actor_id: str | None = None,
                        forced: bool = False) -> int:
        """FIX-EVIDENCE-CHAIN：所有进入 changes_requested 的路径（人工 API /
        门禁 runner / 巡逻脚本）统一走此函数。三源 evidence 缺任一源抛
        EvidenceChainError 拒绝流转；forced=True 紧急放行但事件落 forced 标记。
        evidence 快照（含采集时刻）随事件落 events payload 供事后复核。"""
        from .evidence_chain import validate_evidence
        validate_evidence(evidence, forced=forced)
        return self.transition_task(
            task_id, "changes_requested",
            actor_type=actor_type, actor_id=actor_id,
            payload={"reason": reason, "evidence": evidence,
                     "forced": bool(forced),
                     "evidence_collected_at": evidence.get("collected_at")})

    def set_dependencies(self, task_id: str, deps: list[str], *,
                         actor: str = "dispatcher",
                         in_transaction: bool = False) -> int:
        """写新 plan_revision 的依赖边（校验自依赖/无环/存在性）。"""
        if task_id in deps:
            raise CycleError("自依赖不允许")
        now = _now()
        c = self.conn

        def _do():
            if not in_transaction:
                c.execute("BEGIN IMMEDIATE")
            try:
                t = c.execute("SELECT plan_revision FROM tasks WHERE task_id=?",
                              (task_id,)).fetchone()
                if t is None:
                    raise LedgerError(f"task 不存在: {task_id}")
                for d in deps:
                    if c.execute("SELECT 1 FROM tasks WHERE task_id=?",
                                 (d,)).fetchone() is None:
                        raise LedgerError(f"依赖任务不存在: {d}")
                # 无环校验：新边集 = 旧有效边（最新 revision 每对取最新）∪ 新边
                new_rev = t["plan_revision"] + 1
                all_edges = {}
                for r in c.execute(
                        "SELECT task_id t, depends_on_task_id d, plan_revision r"
                        " FROM task_dependencies_legacy"):
                    k = (r["t"], r["d"])
                    if k not in all_edges or r["r"] > all_edges[k]:
                        all_edges[k] = r["r"]
                for d in deps:
                    all_edges[(task_id, d)] = new_rev
                self._check_acyclic(all_edges)
                for d in deps:
                    c.execute(
                        "INSERT OR IGNORE INTO task_dependencies_legacy VALUES (?,?,?,?,?,?)",
                        (task_id, d, new_rev, "required", "block", now))
                c.execute(
                    "UPDATE tasks SET plan_revision=?, version=version+1,"
                    " updated_at=? WHERE task_id=?",
                    (new_rev, now, task_id))
                from ledger import event_writer as _event_writer
                _event_writer.insert_event(
                    c, "task", task_id, "task.plan_revision", actor_type=actor,
                    occurred_at=now, recorded_at=now,
                    payload={"plan_revision": new_rev, "deps": deps})
                if not in_transaction:
                    c.execute("COMMIT")
                return new_rev
            except BaseException:
                if not in_transaction:
                    c.execute("ROLLBACK")
                raise
        return self._tx(_do) if not in_transaction else _do()

    @staticmethod
    def _check_acyclic(edges: dict) -> None:
        children: dict[str, list[str]] = {}
        for (t, d) in edges:
            children.setdefault(d, []).append(t)  # d → t（t 依赖 d）
        WHITE, GRAY, BLACK = 0, 1, 2
        color: dict[str, int] = {}

        def dfs(n: str) -> None:
            color[n] = GRAY
            for m in children.get(n, []):
                if color.get(m, WHITE) == GRAY:
                    raise CycleError(f"依赖环: {n} → {m}")
                if color.get(m, WHITE) == WHITE:
                    dfs(m)
            color[n] = BLACK

        for n in list(children):
            if color.get(n, WHITE) == WHITE:
                dfs(n)

    def current_deps(self, task_id: str) -> list[str]:
        """取该任务最新 plan_revision 的有效依赖（成对取最新）。"""
        rows = self.conn.execute(
            "SELECT depends_on_task_id d, plan_revision r"
            " FROM task_dependencies_legacy WHERE task_id=?", (task_id,)).fetchall()
        latest: dict[str, int] = {}
        for r in rows:
            if r["d"] not in latest or r["r"] > latest[r["d"]]:
                latest[r["d"]] = r["r"]
        return sorted(latest)

    def ready_tasks(self) -> list[str]:
        """依赖全 merged 的 pending 任务（可派单集；v1 仅 required+block）。"""
        out = []
        for r in self.conn.execute(
                "SELECT task_id FROM tasks WHERE status='pending'"):
            tid = r["task_id"]
            deps = self.current_deps(tid)
            ok = True
            for d in deps:
                dr = self.conn.execute(
                    "SELECT status FROM tasks WHERE task_id=?", (d,)).fetchone()
                if dr is None or dr["status"] != "merged":
                    ok = False
                    break
            if ok:
                out.append(tid)
        return out

    # ---------- attempts ----------
    def create_attempt(self, task_id: str, *, backend: str | None = None,
                       dispatch_id: str | None = None,
                       supersedes_attempt_id: str | None = None,
                       requested_model: str | None = None,
                       resolved_model: str | None = None,
                       actor: str = "dispatcher") -> str:
        """创建执行尝试：冻结合同/依赖快照；dispatch_id 幂等（重放返回旧 attempt）。"""
        now = _now()
        c = self.conn

        def _do():
            c.execute("BEGIN IMMEDIATE")
            try:
                if dispatch_id:
                    row = c.execute(
                        "SELECT attempt_id, task_id FROM attempts WHERE dispatch_id=?",
                        (dispatch_id,)).fetchone()
                    if row:
                        if row["task_id"] != task_id:
                            raise ActiveAttemptConflict("dispatch_id belongs to another task")
                        c.execute("COMMIT")
                        return row["attempt_id"]
                from .session_policy import ACTIVE_ATTEMPT_STATES
                placeholders = ",".join("?" for status in ACTIVE_ATTEMPT_STATES)
                active = c.execute(
                    f"SELECT attempt_id FROM attempts WHERE task_id=? AND status IN ({placeholders})",
                    (task_id, *ACTIVE_ATTEMPT_STATES)).fetchone()
                if active:
                    raise ActiveAttemptConflict(f"task {task_id} already holds attempt {active['attempt_id']}")
                t = c.execute("SELECT contract_hash, plan_revision, status FROM tasks"
                              " WHERE task_id=?", (task_id,)).fetchone()
                if t is None:
                    raise LedgerError(f"task 不存在: {task_id}")
                if t["status"] in ("reviewing", "awaiting_merge"):
                    raise ActiveAttemptConflict("verification must finish before another attempt")
                no = c.execute(
                    "SELECT COALESCE(MAX(attempt_no),0)+1 n FROM attempts"
                    " WHERE task_id=?", (task_id,)).fetchone()["n"]
                snap = json.dumps({"plan_revision": t["plan_revision"],
                                   "deps": self.current_deps(task_id)},
                                  ensure_ascii=False)
                aid = uuid.uuid4().hex
                c.execute(
                    "INSERT INTO attempts (attempt_id, task_id, attempt_no,"
                    " supersedes_attempt_id, backend, contract_hash,"
                    " dependency_snapshot, dispatch_id, version, created_at,"
                    " updated_at, requested_model, resolved_model, lifecycle_state)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (aid, task_id, no, supersedes_attempt_id, backend,
                     t["contract_hash"], snap, dispatch_id, 1, now, now,
                     requested_model, resolved_model, _LC_RUNNABLE))
                # R2.5：版本走统一 writer（heads upsert RETURNING）
                from ledger import event_writer as _event_writer
                _event_writer.insert_event(
                    c, "attempt", aid, "attempt.created", actor_type=actor,
                    occurred_at=now, recorded_at=now,
                    payload={"task_id": task_id, "attempt_no": no,
                             "supersedes": supersedes_attempt_id,
                             "dispatch_id": dispatch_id})
                c.execute("COMMIT")
                return aid
            except BaseException:
                c.execute("ROLLBACK")
                raise

        return self._tx(_do)

    # ---------- stale 重交付抢救（allocator-harden-02） ----------
    def create_recovery_attempt(self, parent_attempt_id: str, *,
                                recovery_reason: str,
                                actor: str = "dispatcher") -> str:
        """抢救入口（任务书 #1/#2）：为 stale attempt 新建 recovery attempt。

        单条 BEGIN IMMEDIATE 事务内的守卫链（任一不满足即抛
        ActiveAttemptConflict，调用方按预期竞争结果捕获，不得冒泡成
        tick 异常）：
        1. 父 attempt 仍是 stale（终态，绝不复活旧身份）；
        2. 任务状态在 STALE_RESCUE_TASK_STATES 白名单内
           （cancelled/merged/superseded 等终态任务永不捞）；
        3. NOT EXISTS 其它活跃 attempt（活跃位唯一）。
        uq_task_active_attempt 部分唯一索引仍是最终并发防线——并发 INSERT
        撞索引时 sqlite3.IntegrityError 同样被翻译成 ActiveAttemptConflict。
        新 attempt 带 parent_attempt_id + recovery_reason 落账（审计链）。
        """
        from .session_policy import (ACTIVE_ATTEMPT_STATES,
                                     STALE_RESCUE_TASK_STATES)
        now = _now()
        c = self.conn

        def _do():
            c.execute("BEGIN IMMEDIATE")
            try:
                parent = c.execute(
                    "SELECT attempt_id, task_id, backend, status FROM attempts"
                    " WHERE attempt_id=?", (parent_attempt_id,)).fetchone()
                if parent is None:
                    raise ActiveAttemptConflict(
                        f"parent attempt 不存在: {parent_attempt_id}")
                if parent["status"] != "stale":
                    raise ActiveAttemptConflict(
                        f"parent attempt {parent_attempt_id} 非 stale: "
                        f"{parent['status']}（stale 终态不可逆，只有 stale 才允许抢救）")
                tid = parent["task_id"]
                t_placeholders = ",".join("?" for _ in STALE_RESCUE_TASK_STATES)
                # 单条条件 UPDATE 抢占抢救资格（任务书 #1）：任务状态白名单 +
                # 父 attempt 仍 stale + 无其它活跃 attempt，rowcount=1 才继续。
                # 语义占位 UPDATE（version/updated_at 自赋值）——不推进状态机、
                # 不产生事件，只把"检查+互斥"串行化到同一事务；真正的状态推进
                # 由后续 create/launching 走状态机完成。
                guard = c.execute(
                    "UPDATE tasks SET version=version, updated_at=updated_at"
                    " WHERE task_id=? AND status IN (%s)"
                    " AND EXISTS (SELECT 1 FROM attempts WHERE attempt_id=?"
                    "             AND status='stale')"
                    " AND NOT EXISTS (SELECT 1 FROM attempts WHERE task_id=?"
                    "                 AND status IN (%s))"
                    % (t_placeholders, ",".join("?" for _ in ACTIVE_ATTEMPT_STATES)),
                    (tid, *STALE_RESCUE_TASK_STATES, parent_attempt_id,
                     tid, *ACTIVE_ATTEMPT_STATES))
                if guard.rowcount != 1:
                    raise ActiveAttemptConflict(
                        f"task {tid} 不满足抢救条件（任务状态非白名单 /"
                        f" 父 attempt 非 stale / 已有活跃 attempt 占位）")
                t = c.execute("SELECT contract_hash, plan_revision, status FROM"
                              " tasks WHERE task_id=?", (tid,)).fetchone()
                no = c.execute(
                    "SELECT COALESCE(MAX(attempt_no),0)+1 n FROM attempts"
                    " WHERE task_id=?", (tid,)).fetchone()["n"]
                snap = json.dumps({"plan_revision": t["plan_revision"],
                                   "deps": self.current_deps(tid),
                                   "recovery_reason": recovery_reason,
                                   "parent_attempt_id": parent_attempt_id},
                                  ensure_ascii=False)
                aid = uuid.uuid4().hex
                try:
                    c.execute(
                        "INSERT INTO attempts (attempt_id, task_id, attempt_no,"
                        " supersedes_attempt_id, parent_attempt_id,"
                        " recovery_reason, backend, contract_hash,"
                        " dependency_snapshot, dispatch_id, version, created_at,"
                        " updated_at, lifecycle_state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, tid, no, parent_attempt_id, parent_attempt_id,
                         recovery_reason, parent["backend"], t["contract_hash"],
                         snap, f"{tid}:r{no}", 1, now, now, _LC_RUNNABLE))
                except sqlite3.IntegrityError as error:
                    # uq_task_active_attempt / dispatch_id UNIQUE 撞车 =
                    # 预期并发竞争结果，翻译成 ActiveAttemptConflict（不冒泡
                    # IntegrityError 成 tick 异常）
                    raise ActiveAttemptConflict(
                        f"recovery attempt 并发撞唯一索引: {error}") from error
                from ledger import event_writer as _event_writer
                _event_writer.insert_event(
                    c, "attempt", aid, "attempt.recovery_created",
                    actor_type=actor, occurred_at=now, recorded_at=now,
                    payload={"task_id": tid, "attempt_no": no,
                             "parent_attempt_id": parent_attempt_id,
                             "recovery_reason": recovery_reason})
                c.execute("COMMIT")
                return aid
            except BaseException:
                c.execute("ROLLBACK")
                raise

        return self._tx(_do)

    def get_attempt(self, attempt_id: str) -> dict:
        r = self.conn.execute("SELECT * FROM attempts WHERE attempt_id=?",
                              (attempt_id,)).fetchone()
        return dict(r) if r else {}

    def latest_attempt(self, task_id: str) -> dict:
        r = self.conn.execute(
            "SELECT * FROM attempts WHERE task_id=? ORDER BY attempt_no DESC"
            " LIMIT 1", (task_id,)).fetchone()
        return dict(r) if r else {}

    def set_attempt_progress(self, attempt_id: str, *,
                             current_task: str = "",
                             completed_tasks: list | None = None,
                             next_task: str = "",
                             waiting_for: str = "",
                             actor: str = "dispatcher") -> bool:
        """P3 结构化进度写入方（Devin 式）。

        派发/交付时更新 current_task/completed_tasks/next_task/waiting_for，
        completed_tasks 以 JSON 数组落库。attempt 不存在则抛错。
        """
        self.conn.execute(
            "UPDATE attempts SET current_task=?, completed_tasks=?,"
            " next_task=?, waiting_for=?, updated_at=?"
            " WHERE attempt_id=?",
            (current_task, json.dumps(completed_tasks or [], ensure_ascii=False),
             next_task, waiting_for, _now(), attempt_id))
        from ledger import event_writer as _event_writer
        _event_writer.insert_event(
            self.conn, "attempt", attempt_id, "attempt.progress",
            actor_type=actor, occurred_at=_now(), recorded_at=_now(),
            payload={"current_task": current_task,
                     "completed_tasks": completed_tasks or [],
                     "next_task": next_task, "waiting_for": waiting_for})
        return True

    def get_attempt_progress(self, attempt_id: str) -> dict:
        """P3 Attempt 结构化进度（Devin 式）。

        返回 status/current_task/completed_tasks/next_task/waiting_for +
        生命周期视图 lifecycle_state。lifecycle_state 用实时投影
        （migrate_status(status, wait_kind)），不依赖持久化投影列，保证
        外部看到的状态始终与底层 status/wait_kind 一致。
        """
        from ledger.attempt_lifecycle import migrate_status
        r = self.conn.execute("SELECT * FROM attempts WHERE attempt_id=?",
                              (attempt_id,)).fetchone()
        if r is None:
            return {}
        row = dict(r)
        completed = row.get("completed_tasks") or "[]"
        if isinstance(completed, str):
            try:
                completed = json.loads(completed)
            except Exception:
                completed = []
        return {
            "attempt_id": attempt_id,
            "status": row.get("status"),
            "lifecycle_state": migrate_status(row.get("status") or "",
                                              row.get("wait_kind") or "UNKNOWN"),
            "current_task": row.get("current_task") or "",
            "completed_tasks": completed,
            "next_task": row.get("next_task") or "",
            "waiting_for": row.get("waiting_for") or "",
        }

    def transition_attempt(self, attempt_id: str, to: str, **kw) -> int:
        return self._transition("attempts", "attempt_id", attempt_id,
                                ATTEMPT_TRANSITIONS, to, **kw)

    def touch_lease(self, attempt_id: str, ttl_seconds: int = 120) -> None:
        # LOCK-CRASH-WAVE3（2026-11-30 第三波 crash-loop 病灶点）：
        # 本语句曾直挂 self.conn.execute——isolation_level=None 下它是
        # 自治单语句写，但 GuardedConnection 的单语句锁重试（db.py
        # execute 兜底）不传 conn，无法 ROLLBACK 重置旧读快照：WAL 下
        # 连接持过期快照写入立即 BUSY_SNAPSHOT（busy_timeout 不适用），
        # 同连接重试永不成功 → 40s+ 写不进 → tick error → exit42。
        # 改走 _tx 统一入口：重试前先 ROLLBACK 重置读快照，一次退避即恢复。
        until = datetime.fromtimestamp(time.time() + ttl_seconds,
                                       timezone.utc).isoformat()

        def _do():
            self.conn.execute(
                "UPDATE attempts SET lease_until=?, updated_at=?"
                " WHERE attempt_id=?",
                (until, _now(), attempt_id))

        self._tx(_do)

    # ---------- validations ----------
    def record_validation(self, *, attempt_id: str, gate: str, status: str,
                          subject_sha: str, evaluator_type: str,
                          idempotency_key: str,
                          evaluator_id: str | None = None,
                          evidence: dict | None = None,
                          workspace_id: str | None = None,
                          validation_run_id: str | None = None,
                          actor: str = "dispatcher") -> str:
        """幂等入账；非当前最新 attempt 的结果自动标 stale（不参与门禁）。"""
        c = self.conn
        row = c.execute("SELECT validation_id FROM validations WHERE"
                        " idempotency_key=?", (idempotency_key,)).fetchone()
        if row:
            return row["validation_id"]  # 重试重复上报：返回首次结果
        a = c.execute("SELECT task_id FROM attempts WHERE attempt_id=?",
                      (attempt_id,)).fetchone()
        if a is None:
            raise LedgerError(f"attempt 不存在: {attempt_id}")
        latest = self.latest_attempt(a["task_id"])
        stale = 0 if latest and latest["attempt_id"] == attempt_id else 1
        vid = uuid.uuid4().hex
        now = _now()
        c.execute(
            "INSERT INTO validations (validation_id, validation_run_id,"
            " attempt_id, workspace_id, gate, status, subject_sha,"
            " evaluator_type, evaluator_id, idempotency_key, evidence_json,"
            " stale, completed_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (vid, validation_run_id or uuid.uuid4().hex, attempt_id,
             workspace_id, gate, status, subject_sha, evaluator_type,
             evaluator_id, idempotency_key,
             json.dumps(evidence or {}, ensure_ascii=False), stale, now, now))
        # R2.5：版本走统一 writer（heads upsert RETURNING）
        from ledger import event_writer as _event_writer
        _event_writer.insert_event(
            c, "validation", vid, "validation.recorded", actor_type=actor,
            occurred_at=now, recorded_at=now,
            payload={"attempt_id": attempt_id, "gate": gate, "status": status,
                     "subject_sha": subject_sha, "stale": stale})
        return vid

    # ---------- 启动对账（E2.1 最小版：只落点，不重派） ----------
    def reconcile(self, now: float | None = None) -> list[str]:
        """调度器启动恢复：未知→明确异常态；安全停下=成功。绝不自动重派。"""
        now = now or time.time()
        now_s = datetime.fromtimestamp(now, timezone.utc).isoformat()
        report: list[str] = []
        c = self.conn
        for r in c.execute(
                "SELECT attempt_id, task_id, lease_until FROM attempts"
                " WHERE status IN ('launching','running')"):
            lease = r["lease_until"]
            expired = lease is None or lease < now_s
            if expired:
                self.transition_attempt(
                    r["attempt_id"], "suspected",
                    actor_type="system", actor_id="reconcile",
                    event_type="attempt.suspected",
                    payload={"reason": "lease_expired_on_startup"})
                report.append(f"{r['attempt_id'][:8]} suspected(lease)")
                c.execute(
                    "UPDATE tasks SET status='blocked', blocked_reason=?,"
                    " version=version+1, updated_at=? WHERE task_id=?"
                    " AND status IN ('dispatched','running')",
                    ("attempt_unconfirmed", now_s, r["task_id"]))
        return report

    # ---------- 审计/重建（数据库级测试用） ----------
    def rebuild_projection(self) -> list[str]:
        """从 events 折叠 task 状态，与 tasks 表比对；返回差异描述（不自动修）。

        状态来源：迁移事件的 event_type 形如 task.<status>（transition_task 生成）。
        """
        known = set(TASK_TRANSITIONS)
        latest: dict[str, tuple[str, int]] = {}
        for r in self.conn.execute(
                "SELECT aggregate_id, event_type, aggregate_version FROM events"
                " WHERE aggregate_type='task' ORDER BY recorded_at, rowid"):
            status = r["event_type"].removeprefix("task.")
            if r["event_type"].startswith("task.") and status in known:
                latest[r["aggregate_id"]] = (status, r["aggregate_version"])
        diffs = []
        for r in self.conn.execute("SELECT task_id, status, version FROM tasks"):
            want = latest.get(r["task_id"])
            if want and (want[0] != r["status"] or want[1] != r["version"]):
                diffs.append(f"{r['task_id'][:8]}: 表({r['status']},v{r['version']})"
                             f" ≠ 投影({want[0]},v{want[1]})")
        return diffs

    def close(self) -> None:
        self.conn.close()

    # ---------- 锁卫生（LOCK-CRASH-WAVE3 2026-11-30） ----------
    def reset_stale_tx(self, where: str = "") -> None:
        """长驻连接卫生：慢操作前/每阶段边界复位残留事务与读快照。

        WAL 下连接持打开事务 = 持写锁（BEGIN IMMEDIATE 后）或持旧读
        快照（deferred SELECT 后写入触发 BUSY_SNAPSHOT，busy_timeout
        不适用，同连接不回滚重试永不成功）。调度器 tick 内 SSH 跑测试
        数分钟（216s 实证），期间本进程其它连接（g15 线程等）写推进
        WAL 即把主连接快照顶过期——SSH 后第一笔写必炸。慢操作前复位
        快照即免疫；无残留时零成本 no-op。
        """
        try:
            if self.conn.in_transaction:
                print(f"[lock-hygiene] {where}: 发现残留事务/读快照，"
                      "ROLLBACK 复位", flush=True)
                self.conn.execute("ROLLBACK")
        except sqlite3.Error as e:
            print(f"[lock-hygiene] {where}: 复位失败: {e}", flush=True)

    def lock_diag(self, err: BaseException, where: str = "") -> None:
        """锁错误观测三件套+进程内连接态（只读诊断，永不抛出）。

        ①本连接事务态 ②进程内全部已登记连接的 in_transaction
        （db.dump_conn_states——lsof 看不见进程内事务态，三波
        crash-loop 的'外部 FREE 但写不进'悖论答案常在这里）
        ③同库其他进程 ④立即写锁试探。
        """
        try:
            from ledger import db as _db
            print(f"[lock-diag] where={where} err={type(err).__name__}: {err}",
                  flush=True)
            print(f"[lock-diag] 本连接 in_transaction="
                  f"{self.conn.in_transaction}", flush=True)
            print("[lock-diag] 进程内连接态:\n" + _db.dump_conn_states(),
                  flush=True)
        except Exception as e:
            print(f"[lock-diag] 连接态 dump 失败: {e}", flush=True)
        try:
            import subprocess as _sp
            _o = _sp.run(["lsof", "--", str(self.db_path)],
                         capture_output=True, text=True, timeout=5)
            print("[lock-diag] lsof:\n" + _o.stdout[-600:], flush=True)
        except Exception as e:
            print(f"[lock-diag] lsof 失败: {e}", flush=True)
        try:
            import sqlite3 as _sq
            _c = _sq.connect(str(self.db_path), timeout=1,
                             isolation_level=None)
            try:
                _c.execute("BEGIN IMMEDIATE")
                _c.execute("ROLLBACK")
                print("[lock-diag] 外部写锁试探: FREE", flush=True)
            except Exception as e2:
                print(f"[lock-diag] 外部写锁试探: LOCKED ({e2})", flush=True)
            finally:
                _c.close()
        except Exception as e:
            print(f"[lock-diag] 写锁试探失败: {e}", flush=True)
