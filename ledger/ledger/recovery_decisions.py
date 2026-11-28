"""Recovery Ledger Schema（ADR-RECOVERY-v1 §4；开发单 RC-04）。

Event + Artifact + Projection 三件套中的决策账务层：

- recovery_decisions：查询投影（Scheduler 免扫描 events）；DDL 幂等迁移；
- 14 个 RECOVERY_* 事件类型：事实源（events，append-only），
  覆盖触发/证据/诊断/提案/批准/拒绝/执行结果全生命周期；
- 投影与 event 同事务写入（BEGIN IMMEDIATE），崩溃不留半截状态；
- 决策三元分离：proposed(模型) / approved(策略) / executed(实际)——
  模型只能填 proposed_* 字段，approved/execution 由策略层与 Ledger API 填；
- 模型调用绝不在写事务内（run_diagnosis 编排：读快照→提交→调模型→
  乐观并发校验后另开写事务落账；并发冲突则丢弃模型输出）；
- 回放函数：从 events 重建决策状态，用于审计与投影漂移自愈。

幂等键 = task + attempt + failure_event（合同规定）；同键重复创建返回
已有 decision，不产生第二条事件。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone

RECOVERY_SCHEMA_VERSION = 1

# ---------- 14 个 RECOVERY_* 事件类型（ADR §4 生命周期一一对应） ----------
EVENT_TRIGGERED = "RECOVERY_TRIGGERED"
EVENT_EVIDENCE_READY = "RECOVERY_EVIDENCE_READY"
EVENT_EVIDENCE_SNAPSHOT = "RECOVERY_EVIDENCE_SNAPSHOT_STORED"
EVENT_DIAGNOSIS_STARTED = "RECOVERY_DIAGNOSIS_STARTED"
EVENT_MODEL_UNAVAILABLE = "RECOVERY_MODEL_UNAVAILABLE"
EVENT_PROPOSED = "RECOVERY_PROPOSED"
EVENT_POLICY_REJECTED = "RECOVERY_POLICY_REJECTED"
EVENT_AWAITING_HUMAN = "RECOVERY_AWAITING_HUMAN"
EVENT_HUMAN_APPROVED = "RECOVERY_HUMAN_APPROVED"
EVENT_HUMAN_REJECTED = "RECOVERY_HUMAN_REJECTED"
EVENT_EXECUTION_STARTED = "RECOVERY_EXECUTION_STARTED"
EVENT_EXECUTED = "RECOVERY_EXECUTED"
EVENT_EXECUTION_FAILED = "RECOVERY_EXECUTION_FAILED"
EVENT_CANCELLED = "RECOVERY_CANCELLED"

RECOVERY_EVENT_TYPES = (
    EVENT_TRIGGERED,
    EVENT_EVIDENCE_READY,
    EVENT_EVIDENCE_SNAPSHOT,
    EVENT_DIAGNOSIS_STARTED,
    EVENT_MODEL_UNAVAILABLE,
    EVENT_PROPOSED,
    EVENT_POLICY_REJECTED,
    EVENT_AWAITING_HUMAN,
    EVENT_HUMAN_APPROVED,
    EVENT_HUMAN_REJECTED,
    EVENT_EXECUTION_STARTED,
    EVENT_EXECUTED,
    EVENT_EXECUTION_FAILED,
    EVENT_CANCELLED,
)
assert len(RECOVERY_EVENT_TYPES) == 14

# ---------- 状态机（ADR §4 生命周期：CREATED→EVIDENCE_READY→PROPOSED 分叉） ----------
ST_CREATED = "CREATED"
ST_EVIDENCE_READY = "EVIDENCE_READY"
ST_PENDING = "PENDING"                # 分诊模型 429/不可用：挂起，绝不因此重派
ST_PROPOSED = "PROPOSED"
ST_POLICY_REJECTED = "POLICY_REJECTED"
ST_AWAITING_HUMAN = "AWAITING_HUMAN"
ST_APPROVED = "APPROVED"
ST_HUMAN_REJECTED = "HUMAN_REJECTED"
ST_EXECUTING = "EXECUTING"
ST_EXECUTED = "EXECUTED"
ST_EXECUTION_FAILED = "EXECUTION_FAILED"
ST_CANCELLED = "CANCELLED"

STATES = (
    ST_CREATED, ST_EVIDENCE_READY, ST_PENDING, ST_PROPOSED,
    ST_POLICY_REJECTED, ST_AWAITING_HUMAN, ST_APPROVED, ST_HUMAN_REJECTED,
    ST_EXECUTING, ST_EXECUTED, ST_EXECUTION_FAILED, ST_CANCELLED,
)
TERMINAL_STATES = (ST_POLICY_REJECTED, ST_HUMAN_REJECTED, ST_EXECUTED,
                   ST_EXECUTION_FAILED, ST_CANCELLED)

# event_type → 转移目标状态；事件与状态转移一一绑定，禁止裸转状态。
EVENT_TO_STATE = {
    EVENT_TRIGGERED: ST_CREATED,
    EVENT_EVIDENCE_READY: ST_EVIDENCE_READY,
    EVENT_DIAGNOSIS_STARTED: ST_EVIDENCE_READY,
    EVENT_MODEL_UNAVAILABLE: ST_PENDING,
    EVENT_PROPOSED: ST_PROPOSED,
    EVENT_POLICY_REJECTED: ST_POLICY_REJECTED,
    EVENT_AWAITING_HUMAN: ST_AWAITING_HUMAN,
    EVENT_HUMAN_APPROVED: ST_APPROVED,
    EVENT_HUMAN_REJECTED: ST_HUMAN_REJECTED,
    EVENT_EXECUTION_STARTED: ST_EXECUTING,
    EVENT_EXECUTED: ST_EXECUTED,
    EVENT_EXECUTION_FAILED: ST_EXECUTION_FAILED,
    EVENT_CANCELLED: ST_CANCELLED,
}

TRANSITIONS: dict[str, tuple[str, ...]] = {
    ST_CREATED: (ST_EVIDENCE_READY, ST_PENDING, ST_CANCELLED),
    ST_EVIDENCE_READY: (ST_PROPOSED, ST_PENDING, ST_CANCELLED),
    ST_PENDING: (ST_EVIDENCE_READY, ST_PROPOSED, ST_CANCELLED),
    ST_PROPOSED: (ST_POLICY_REJECTED, ST_AWAITING_HUMAN, ST_APPROVED,
                  ST_CANCELLED),
    ST_POLICY_REJECTED: (),
    ST_AWAITING_HUMAN: (ST_APPROVED, ST_HUMAN_REJECTED, ST_CANCELLED),
    ST_APPROVED: (ST_EXECUTING, ST_CANCELLED),
    ST_HUMAN_REJECTED: (),
    ST_EXECUTING: (ST_EXECUTED, ST_EXECUTION_FAILED),
    ST_EXECUTED: (),
    ST_EXECUTION_FAILED: (),
    ST_CANCELLED: (),
}

# ADR §1：LLM 输出仅限 7 枚举动作
ACTIONS = ("RECOVER_EXISTING_DELIVERY", "REVISE_CONTRACT",
           "RETRY_AFTER_BACKOFF", "SWITCH_LANE", "SWITCH_CLI",
           "ESCALATE_HUMAN", "NO_ACTION")

AGGREGATE_TYPE = "recovery_decision"

# ---------- DDL（schema.sql 同款；migrate_up 幂等，老库升级通道） ----------
DDL_DECISIONS = """
CREATE TABLE IF NOT EXISTS recovery_decisions (
  decision_id      TEXT PRIMARY KEY,
  task_id          TEXT NOT NULL,
  attempt_id       TEXT,
  task_version     INTEGER NOT NULL,
  trigger_source   TEXT NOT NULL,
  idempotency_key  TEXT NOT NULL UNIQUE,
  evidence_sha256  TEXT,
  evidence_json    TEXT,
  diagnosis_json   TEXT,
  -- RC-09：proposed/approved 不做 DB CHECK 枚举收口——§6 要求任何 merge
  -- 类提案都能落账并被 Policy Gate deny（含执行层双闸拦截），DB 层拒收
  -- 会让直合提案无处落账；枚举校验由 record_proposal/record_human_approval
  -- 的写入路径与 Policy Gate 裁决承担。
  proposed_action  TEXT,
  risk             TEXT,
  confidence_json  TEXT,
  approved_action  TEXT,
  approval_type    TEXT,
  model_id         TEXT,
  prompt_version   TEXT,
  -- RC-13：标记本行包含 LLM advisory；批准/执行仍走原状态机。
  decision         TEXT NOT NULL DEFAULT 'recovery_action',
  policy_version   TEXT,
  status           TEXT NOT NULL DEFAULT 'CREATED' CHECK (status IN
    ('CREATED','EVIDENCE_READY','PENDING','PROPOSED','POLICY_REJECTED',
     'AWAITING_HUMAN','APPROVED','HUMAN_REJECTED','EXECUTING','EXECUTED',
     'EXECUTION_FAILED','CANCELLED')),
  mode             TEXT NOT NULL DEFAULT 'shadow' CHECK (mode IN
    ('shadow','assisted','auto')),
  execution_result TEXT,
  schema_version   INTEGER NOT NULL DEFAULT 1,
  correlation_id   TEXT,
  causation_id     TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_decisions_task
  ON recovery_decisions(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_recovery_decisions_status
  ON recovery_decisions(status);
"""

# RC-03：快照是事实，不是可编辑的投影。旧快照永不 UPDATE/DELETE；
# 最新 evidence_* 指针可以前进，但每个 artifact 的内容永久冻结。
DDL_EVIDENCE_IMMUTABILITY = """
CREATE TRIGGER IF NOT EXISTS recovery_evidence_artifact_no_update
BEFORE UPDATE OF task_id, attempt_id, kind, uri, sha256, meta_json, owner_type,
  owner_id, artifact_type, version, content_hash, created_at ON artifacts
WHEN OLD.artifact_type='recovery_evidence_snapshot'
BEGIN SELECT RAISE(ABORT, 'recovery evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS recovery_evidence_artifact_no_delete
BEFORE DELETE ON artifacts
WHEN OLD.artifact_type='recovery_evidence_snapshot'
BEGIN SELECT RAISE(ABORT, 'recovery evidence is immutable'); END;
"""


class RecoveryDecisionError(Exception):
    pass


class ConcurrencyError(RecoveryDecisionError):
    """乐观并发校验失败：状态/版本与期望不符（另一写入者已推进）。"""


class InvalidTransition(RecoveryDecisionError):
    """状态机不允许的转移。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def migrate_up(conn) -> None:
    """幂等建表+索引+证据不可变触发器（老库同通道升级）。"""
    conn.executescript(DDL_DECISIONS)
    cols = {row[1] for row in conn.execute(
        "PRAGMA table_info(recovery_decisions)")}
    if "decision" not in cols:
        conn.execute("ALTER TABLE recovery_decisions ADD COLUMN decision TEXT"
                     " NOT NULL DEFAULT 'recovery_action'")
    # 独立 migrate_up 的轻量测试/工具库可能只有 recovery_decisions，没有 artifacts。
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name='artifacts'").fetchone():
        conn.executescript(DDL_EVIDENCE_IMMUTABILITY)


# ---------- 内部：事件版本号（决策聚合自身流，正版本段） ----------
def _insert_event(conn, decision_id: str, event_type: str, *,
                  actor_type: str = "system", actor_id: str | None = None,
                  payload: dict | None = None,
                  correlation_id: str | None = None,
                  causation_id: str | None = None,
                  idempotency_key: str | None = None) -> str:
    """同事务内追加事件；默认同类事件每决策至多一条，快照可按 artifact 区分。"""
    idem = idempotency_key or f"recovery:{decision_id}:{event_type}"
    row = conn.execute(
        "SELECT event_id FROM events WHERE idempotency_key=?", (idem,)).fetchone()
    if row:
        return row["event_id"]
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1
    from ledger import event_writer as _event_writer
    event_id, _ = _event_writer.insert_event(
        conn, AGGREGATE_TYPE, decision_id, event_type,
        actor_type=actor_type, actor_id=actor_id, idempotency_key=idem,
        correlation_id=correlation_id, causation_id=causation_id,
        schema_version=RECOVERY_SCHEMA_VERSION,
        occurred_at=_now(), recorded_at=_now(), payload=payload or {})
    return event_id


# ---------- 创建决策（幂等：同幂等键返回已有 decision） ----------
def create_decision(conn, *, task_id: str, task_version: int,
                    trigger_source: str, idempotency_key: str,
                    attempt_id: str | None = None, mode: str = "shadow",
                    evidence: dict | None = None,
                    correlation_id: str | None = None,
                    causation_id: str | None = None) -> tuple[str, bool]:
    """写 RECOVERY_TRIGGERED 事件 + CREATED 投影行；同事务。

    返回 (decision_id, created)；幂等键命中时 created=False 且不写任何行。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT decision_id FROM recovery_decisions WHERE idempotency_key=?",
            (idempotency_key,)).fetchone()
        if row:
            conn.execute("COMMIT")
            return row["decision_id"], False
        decision_id = uuid.uuid4().hex
        now = _now()
        evidence_json = (json.dumps(evidence, ensure_ascii=False)
                         if evidence is not None else None)
        conn.execute(
            "INSERT INTO recovery_decisions (decision_id, task_id, attempt_id,"
            " task_version, trigger_source, idempotency_key, evidence_sha256,"
            " evidence_json, status, mode, schema_version, correlation_id,"
            " causation_id, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (decision_id, task_id, attempt_id, task_version, trigger_source,
             idempotency_key,
             hashlib.sha256(evidence_json.encode()).hexdigest()
             if evidence_json else None,
             evidence_json, ST_CREATED, mode, RECOVERY_SCHEMA_VERSION,
             correlation_id, causation_id, now, now))
        _insert_event(conn, decision_id, EVENT_TRIGGERED,
                      payload={"task_id": task_id, "attempt_id": attempt_id,
                               "task_version": task_version,
                               "trigger_source": trigger_source},
                      correlation_id=correlation_id, causation_id=causation_id)
        conn.execute("COMMIT")
        return decision_id, True
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------- 状态转移（事件+投影同事务；乐观并发校验） ----------
def transition(conn, decision_id: str, event_type: str, *,
               expected_status: str | None = None,
               expected_task_version: int | None = None,
               patch: dict | None = None,
               payload: dict | None = None,
               actor_type: str = "system",
               actor_id: str | None = None) -> str:
    """单次状态转移：校验→写事件→更新投影，同一 BEGIN IMMEDIATE 事务。

    expected_status / expected_task_version 为乐观并发守卫（ADR §1：
    expected_attempt_id+task_version 原子校验；task_version 冻结在投影行上）。
    返回新状态；守卫不满足抛 ConcurrencyError；状态机不允许抛 InvalidTransition。
    """
    to_state = EVENT_TO_STATE[event_type]
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT status, task_version FROM recovery_decisions"
            " WHERE decision_id=?", (decision_id,)).fetchone()
        if not row:
            raise RecoveryDecisionError(f"unknown decision {decision_id}")
        current, task_version = row["status"], row["task_version"]
        if expected_status is not None and current != expected_status:
            raise ConcurrencyError(
                f"{decision_id}: status={current}, expected={expected_status}")
        if expected_task_version is not None \
                and task_version != expected_task_version:
            raise ConcurrencyError(
                f"{decision_id}: task_version={task_version},"
                f" expected={expected_task_version}")
        if to_state not in TRANSITIONS[current]:
            raise InvalidTransition(
                f"{decision_id}: {current} -> {to_state} 不允许")
        _insert_event(conn, decision_id, event_type,
                      actor_type=actor_type, actor_id=actor_id,
                      payload={"from": current, "to": to_state, **(payload or {})})
        sets = ["status=?", "updated_at=?"]
        vals: list = [to_state, _now()]
        for col in ("evidence_sha256", "evidence_json", "diagnosis_json",
                    "proposed_action", "risk", "confidence_json",
                    "approved_action", "approval_type", "model_id",
                    "prompt_version", "decision", "policy_version",
                    "execution_result"):
            if patch and col in patch:
                v = patch[col]
                if v is not None and not isinstance(v, str):
                    v = json.dumps(v, ensure_ascii=False)
                sets.append(f"{col}=?")
                vals.append(v)
        vals += [decision_id, current]
        cur = conn.execute(
            f"UPDATE recovery_decisions SET {', '.join(sets)}"
            " WHERE decision_id=? AND status=?", vals)
        if cur.rowcount != 1:
            raise ConcurrencyError(f"{decision_id}: 并发推进冲突")
        conn.execute("COMMIT")
        return to_state
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------- 生命周期便捷入口（三元分离：模型/策略/执行各管各的字段） ----------
def record_evidence(conn, decision_id: str, evidence: dict, **kw) -> str:
    return transition(conn, decision_id, EVENT_EVIDENCE_READY,
                      expected_status=ST_CREATED,
                      patch={"evidence_json": evidence,
                             "evidence_sha256": hashlib.sha256(
                                 json.dumps(evidence, ensure_ascii=False)
                                 .encode()).hexdigest()},
                      payload={"evidence_keys": sorted(evidence)}, **kw)


def record_model_unavailable(conn, decision_id: str, reason: str, **kw) -> str:
    patch = {"diagnosis_json": {"unavailable_reason": reason}}
    # RC-13：保留完整路由审计，即使 transport/parse 失败也落 advisory。
    advisory = kw.pop("advisory", None)
    if advisory is not None:
        patch["diagnosis_json"] = advisory
        patch["decision"] = "llm_triage"
        patch["proposed_action"] = "ESCALATE_HUMAN"
        patch["prompt_version"] = advisory.get("prompt_version")
        patch["model_id"] = advisory.get("model_id")
        kw["payload"] = {"reason": reason,
                         "suggested_action": "ESCALATE_HUMAN"}
    return transition(conn, decision_id, EVENT_MODEL_UNAVAILABLE,
                      patch=patch,
                      payload=kw.pop("payload", {"reason": reason}), **kw)


def record_proposal(conn, decision_id: str, *, proposed_action: str,
                    diagnosis: dict | None = None, risk: str | None = None,
                    confidence: dict | None = None, model_id: str | None = None,
                    prompt_version: str | None = None,
                    expected_status: str = ST_EVIDENCE_READY,
                    decision: str | None = None, **kw) -> str:
    if proposed_action not in ACTIONS:
        raise RecoveryDecisionError(f"非法动作枚举: {proposed_action}")
    patch = {"proposed_action": proposed_action, "risk": risk,
             "confidence_json": confidence, "diagnosis_json": diagnosis,
             "model_id": model_id, "prompt_version": prompt_version}
    if decision:
        patch["decision"] = decision
    return transition(conn, decision_id, EVENT_PROPOSED,
                      expected_status=expected_status, patch=patch,
                      payload={"proposed_action": proposed_action,
                               "risk": risk}, **kw)


def record_policy_rejected(conn, decision_id: str, reason: str, **kw) -> str:
    return transition(conn, decision_id, EVENT_POLICY_REJECTED,
                      expected_status=ST_PROPOSED,
                      patch={"policy_version": kw.pop("policy_version", None)},
                      payload={"reason": reason}, **kw)


def request_human_approval(conn, decision_id: str, **kw) -> str:
    return transition(conn, decision_id, EVENT_AWAITING_HUMAN,
                      expected_status=ST_PROPOSED, **kw)


def record_human_approval(conn, decision_id: str, *, approved_action: str,
                          approval_type: str = "manual_confirm", **kw) -> str:
    # 不做枚举收口：merge 类"批准"也要能落账，由执行层双闸拦截并留审计
    # （RC-09：§6 直接合并永不授权，含人工通道）。
    return transition(conn, decision_id, EVENT_HUMAN_APPROVED,
                      expected_status=ST_AWAITING_HUMAN,
                      patch={"approved_action": approved_action,
                             "approval_type": approval_type},
                      payload={"approved_action": approved_action}, **kw)


def record_human_rejected(conn, decision_id: str, reason: str, **kw) -> str:
    return transition(conn, decision_id, EVENT_HUMAN_REJECTED,
                      expected_status=ST_AWAITING_HUMAN,
                      payload={"reason": reason}, **kw)


def start_execution(conn, decision_id: str, **kw) -> str:
    return transition(conn, decision_id, EVENT_EXECUTION_STARTED,
                      expected_status=ST_APPROVED, **kw)


def record_execution_result(conn, decision_id: str, *, success: bool,
                            result: dict | None = None, **kw) -> str:
    event = EVENT_EXECUTED if success else EVENT_EXECUTION_FAILED
    return transition(conn, decision_id, event,
                      expected_status=ST_EXECUTING,
                      patch={"execution_result": result or {}},
                      payload={"success": success}, **kw)


def cancel(conn, decision_id: str, reason: str, **kw) -> str:
    return transition(conn, decision_id, EVENT_CANCELLED,
                      payload={"reason": reason}, **kw)


# ---------- 事务编排：模型调用绝不在写事务内（ADR v1.1 修正④） ----------
def run_diagnosis(conn, decision_id: str, model_call, *, actor_id: str | None = None):
    """诊断编排（分三段，写事务不含模型调用）：

    1. 读事务：快照 decision+evidence，提交（不持锁）；
    2. 调 model_call(evidence) —— 无事务打开；异常/不可用 → PENDING（
       分诊 429 ≠ 任务失败，绝不因此重派）；
    3. 写事务：以 expected_status=EVIDENCE_READY 乐观并发校验后落 PROPOSED。
       决策状态已被并发推进（返回 'stale'）时丢弃模型输出，不重试不覆盖。

    返回 (final_status, proposal)；proposal 仅在第 3 步成功时非 None。
    """
    conn.execute("BEGIN DEFERRED")
    try:
        row = conn.execute(
            "SELECT status, evidence_json FROM recovery_decisions"
            " WHERE decision_id=?", (decision_id,)).fetchone()
    finally:
        conn.execute("COMMIT")
    if not row:
        raise RecoveryDecisionError(f"unknown decision {decision_id}")
    status, evidence_json = row["status"], row["evidence_json"]
    if status not in (ST_CREATED, ST_EVIDENCE_READY, ST_PENDING):
        return status, None

    evidence = json.loads(evidence_json) if evidence_json else {}
    try:
        override = getattr(model_call, "evidence", None)
        proposal = model_call(evidence if override is None else override)
    except Exception as exc:  # 模型不可用/429/超时：挂起而非失败
        try:
            record_model_unavailable(conn, decision_id, str(exc),
                                     actor_id=actor_id,
                                     advisory=getattr(exc, "advisory", None))
        except (InvalidTransition, ConcurrencyError):
            pass  # 已在 PENDING：重复失败幂等，不重复转移（RC-09 重诊通道）
        return ST_PENDING, None

    patch = {"proposed_action": proposal["proposed_action"],
             "diagnosis_json": proposal.get("diagnosis"),
             "risk": proposal.get("risk"),
             "confidence_json": proposal.get("confidence"),
             "model_id": proposal.get("model_id"),
             "prompt_version": proposal.get("prompt_version")}
    if proposal.get("decision") == "llm_triage":
        patch["decision"] = "llm_triage"
    try:
        # RC-09：PENDING（模型恢复后重诊）→ PROPOSED 同样合法（§4 状态机
        # 允许 PENDING→PROPOSED）；乐观守卫按实际当前状态校验。
        expected = ST_PENDING if status == ST_PENDING else ST_EVIDENCE_READY
        new_status = transition(conn, decision_id, EVENT_PROPOSED,
                                expected_status=expected,
                                patch=patch, actor_id=actor_id,
                                payload={"proposed_action":
                                         proposal["proposed_action"]})
    except ConcurrencyError:
        return "stale", None
    return new_status, proposal



# ---------- 非转移事件：证据快照入 artifacts（ADR §4 三件套） ----------
def record_evidence_snapshot(conn, decision_id: str, *, artifact_id: str,
                             uri: str, sha256: str, meta: dict | None = None,
                             **kw) -> str:
    """证据快照存 artifacts 并在同事务写 RECOVERY_EVIDENCE_SNAPSHOT_STORED 事件。

    不转移状态（快照可在 EVIDENCE_READY 前后任意时刻补充）；快照不可变，
    证据变化须开新 decision（ADR §4）。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT task_id, attempt_id, schema_version FROM recovery_decisions"
            " WHERE decision_id=?", (decision_id,)).fetchone()
        if not row:
            raise RecoveryDecisionError(f"unknown decision {decision_id}")
        conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
            " uri, sha256, meta_json, owner_type, owner_id, artifact_type,"
            " created_at) VALUES (?,?,?,?,?,?,?, 'recovery_decision', ?,"
            " 'recovery_evidence_snapshot', ?)",
            (artifact_id, row["task_id"], row["attempt_id"],
             "recovery_evidence", uri, sha256,
             json.dumps({"provenance": "SYNTHETIC_RECONSTRUCTION"
                         if (meta or {}).get("synthetic") else "WORKER",
                         **(meta or {})}, ensure_ascii=False),
             decision_id, _now()))
        event_id = _insert_event(
            conn, decision_id, EVENT_EVIDENCE_SNAPSHOT,
            payload={"artifact_id": artifact_id, "uri": uri, "sha256": sha256},
            **kw)
        conn.execute("COMMIT")
        return event_id
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------- 回放：从 events 重建决策状态（事实源折叠） ----------
def replay_decisions(conn, task_id: str | None = None) -> dict:
    """折叠 RECOVERY_* 事件流 → {decision_id: 折叠状态}。

    只信 events（append-only 事实源）；投影表漂移时以此为准重建。
    """
    sql = ("SELECT aggregate_id, event_type, payload_json, occurred_at"
           " FROM events WHERE aggregate_type=?")
    args: list = [AGGREGATE_TYPE]
    if task_id:
        sql += " AND json_extract(payload_json,'$.task_id')=?"
        args.append(task_id)
    sql += " ORDER BY aggregate_id, aggregate_version"
    out: dict[str, dict] = {}
    for agg_id, event_type, payload_json, occurred_at in conn.execute(sql, args):
        if event_type not in EVENT_TO_STATE:
            continue
        d = out.setdefault(agg_id, {"decision_id": agg_id,
                                    "status": ST_CREATED,
                                    "events": [], "updated_at": occurred_at})
        d["status"] = EVENT_TO_STATE[event_type]
        d["updated_at"] = occurred_at
        d["events"].append(event_type)
    return out


def rebuild_projection(conn, decision_id: str) -> dict:
    """回放重建单决策状态并自愈投影漂移；返回 {status, drifted}。

    投影 status 与回放不一致时以 events 为准回写（幂等审计通道）。
    """
    replayed = replay_decisions(conn)
    d = replayed.get(decision_id)
    if not d:
        raise RecoveryDecisionError(f"no RECOVERY_* events for {decision_id}")
    row = conn.execute("SELECT status FROM recovery_decisions WHERE decision_id=?",
                       (decision_id,)).fetchone()
    drifted = bool(row) and row["status"] != d["status"]
    if drifted:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE recovery_decisions SET status=?, updated_at=?"
                " WHERE decision_id=?",
                (d["status"], _now(), decision_id))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return {"status": d["status"], "drifted": drifted}
