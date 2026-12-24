"""Plan Compiler（T2）：把批准的 Plan JSON 物化为 tasks + task_dependencies。

铁律（定稿设计决策）：
- backend/host/allowed_paths/prompt 只来自 stage，绝不继承 plan.defaults；
- judge/gates/repo/branch_base/g0_command：stage.contract_overrides 优先，
  否则 plan.defaults，都缺=编译错误；
- 全程单事务（BEGIN IMMEDIATE）：plans 行 + 逐 stage 建任务 + 依赖边 +
  dependency_snapshot + events，任何一步失败整体回滚；
- 幂等：同一 (plan_id, revision) 重复物化返回已有映射
  （idx_tasks_plan_stage 唯一索引兜底，冲突后查回）；
- 本模块不接线 dispatch/scheduler。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ledger import plan_layer
from ledger.core import Ledger

CONTRACT_KEYS = ("judge", "gates", "repo", "branch_base", "g0_command")


class PlanCompileError(Exception):
    """编译错误：合同字段缺失/依赖引用不存在等（不触碰数据库）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _snapshot_hash(snapshot_text: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(snapshot_text.encode()).hexdigest()


def _require(value, what: str, where: str):
    if value is None or value == "" or value == []:
        raise PlanCompileError(f"{where} 缺少 {what}")
    return value


def compile_task_contract(plan: dict, stage: dict) -> dict:
    """stage → dispatch 合同（产物结构与 dispatch 合同一致）。纯函数，不碰库。"""
    key = stage.get("key") or "<no-key>"
    where = f"stage[{key}]"
    overrides = stage.get("contract_overrides") or {}
    defaults = plan.get("defaults") or {}
    contract: dict = {}
    # 只来自 stage（最小权限；defaults 里即使放了也一律忽略）
    contract["backend"] = _require(stage.get("backend"), "backend", where)
    contract["host"] = _require(stage.get("host"), "host", where)
    contract["allowed_paths"] = _require(stage.get("allowed_paths"),
                                         "allowed_paths", where)
    contract["prompt"] = _require(stage.get("prompt"), "prompt", where)
    for k in CONTRACT_KEYS:
        value = overrides[k] if overrides.get(k) not in (None, "") else defaults.get(k)
        if k == "branch_base" and value in (None, ""):
            # TARGET-BRANCH-HEAL-20261222：目标分支不再强制缺省 main。仓库
            # 默认分支不是 main 时（unwalled-api=che、skill-library=master）
            # 写死 main 会让门禁/合并拿不到 ref，把真交付误判 empty_delivery。
            # 这里允许留空，由运行时按远端实际默认分支解析。
            contract[k] = ""
            continue
        contract[k] = _require(value, k, where)
    # FIX-26：CONTRACT_KEYS 之外的运行时键（judge_backend/target_branch/
    # deadline_minutes 等）原样透传，保证物化合同与直派合同逐字段一致
    for k, v in overrides.items():
        if k not in contract and v not in (None, ""):
            contract[k] = v
    return contract


def resolve_stage_task(db, plan_id: str, revision: int, stage_key: str) -> str | None:
    """查 (plan_id, revision, stage_key) 对应 task_id；不存在返回 None。"""
    from ledger import db as _db
    if isinstance(db, (sqlite3.Connection, _db.GuardedConnection)):
        conn = db
    else:
        conn = _db.connect(str(db), read_only=True)
    try:
        row = conn.execute(
            "SELECT task_id FROM tasks WHERE plan_id=? AND plan_revision=?"
            " AND stage_key=?", (plan_id, revision, stage_key)).fetchone()
        return row[0] if row else None
    finally:
        if conn is not db:
            conn.close()


def _resolve_existing(conn: sqlite3.Connection, plan_id: str, revision: int,
                      stage_keys: list[str]) -> dict[str, str] | None:
    """已物化则返回 stage→task 映射（以 tasks 表为准），否则 None。"""
    mapping: dict[str, str] = {}
    for k in stage_keys:
        tid = resolve_stage_task(conn, plan_id, revision, k)
        if tid is None:
            return None
        mapping[k] = tid
    return mapping


def _event(c: sqlite3.Connection, plan_id: str, event_type: str,
           payload: dict, now: str, actor: str = "plan_compiler") -> None:
    """Append without renumbering: submission events must survive approval."""
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1
    from ledger import event_writer as _event_writer
    _event_writer.insert_event(
        c, "plan", plan_id, event_type, actor_type=actor,
        occurred_at=now, recorded_at=now, payload=payload)


def _contract_target(contract: dict) -> str:
    """合同目标桥 route（host:backend），与 dispatch 路径同源。"""
    host = (contract.get("host") or "").strip()
    backend = (contract.get("backend") or "").strip()
    return f"{host}:{backend}" if host and backend else host


def _bridge_default_model(conn: sqlite3.Connection, contract: dict) -> str:
    """从 bridge_registry 解析合同目标桥的 default_model。

    ALLOWLIST 模式下 model=null 的 stage 必须解析 CLI 默认模型过白名单
    （validate_model_request 入参 cli_default_model）；dispatch 路径由
    dispatcher 内存 bridges 提供（dispatch._bridge_default_model），物化
    路径无 dispatcher 上下文，改查 bridge_registry 表。2026-12-07 前未传
    该参，allowlist 收紧（2026-12-06 owner-tighten）后所有无显式 model
    的计划批准恒 ModelNotAllowed→500。
    """
    target = _contract_target(contract)
    if not target or ":" not in target:
        return ""
    try:
        row = conn.execute(
            "SELECT default_model FROM bridge_registry WHERE bridge_id = ?",
            (target,)).fetchone()
    except Exception:
        return ""
    return (row[0] if row else "") or ""


def materialize(plan: dict, db_path: str | Path | None = None, *,
                conn: sqlite3.Connection | None = None) -> dict:
    """物化 plans + tasks + dependencies + snapshot + events。

    Standalone 调用仍自持事务。传入 ``conn`` 时在调用方事务内使用
    SAVEPOINT，不 COMMIT 外层事务；已有 plans 占位行原地物化，不删行/事件。
    调用方必须在同一事务内取得写锁并校验占位行。
    """
    if conn is not None and not conn.in_transaction:
        raise ValueError("materialize(conn=...) requires an active transaction")
    plan_id = plan.get("plan_id")
    revision = plan.get("revision")
    if not plan_id or not isinstance(revision, int) or revision < 1:
        raise PlanCompileError("plan 缺少 plan_id 或 revision 非法")
    stages = plan.get("stages") or []
    if not stages:
        raise PlanCompileError("plan 缺少 stages")
    # 编译期：合同 + 依赖引用校验（先全部编译，错则不碰库）
    stage_map = {s.get("key"): s for s in stages}
    contracts: dict[str, dict] = {}
    for s in stages:
        contracts[s["key"]] = compile_task_contract(plan, s)
    # 模型池三层分离（2026-11-30）：plan 物化入口统一校验——stage 显式
    # model 按合同 backend 过 Realm Policy（backend 只信合同不信客户端）。
    # 校验连接：调用方 conn 或物化目标库；db_path 为空（内存库独立调用）
    # 时跳过——物化主链路本就用同一 conn，校验不缺失。
    _model_check_conn = conn
    _own_check = False
    if _model_check_conn is None and db_path and Path(str(db_path)).exists():
        # 库文件不存在（首次物化即建库）时跳过预校验——新库必为 OPEN
        # 默认策略，校验无对象；建库后派发入口仍逐一校验。
        from ledger import db as _db_mod
        _model_check_conn = _db_mod.connect(str(db_path), read_only=True)
        _own_check = True
    if _model_check_conn is not None:
        try:
            from ledger import model_pool as _model_pool
            for key, contract in contracts.items():
                _model_pool.validate_model_request(
                    _model_check_conn,
                    task_contract=contract,
                    requested_model=contract.get("model") or "",
                    execution_target=_contract_target(contract),
                    cli_default_model=_bridge_default_model(
                        _model_check_conn, contract))
        finally:
            if _own_check:
                _model_check_conn.close()
    edges: list[tuple[str, dict]] = []  # (successor_key, dep)
    for s in stages:
        for dep in s.get("depends_on") or []:
            if not isinstance(dep, dict):
                raise PlanCompileError(
                    f"stage[{s['key']}] 依赖项必须是 dict"
                    f"（{{'stage': ..., 'condition': ...}}），"
                    f"收到 {type(dep).__name__}: {dep!r}")
            dep_stage = dep.get("stage")
            if dep_stage not in stage_map:
                raise PlanCompileError(
                    f"stage[{s['key']}] 依赖未知 stage: {dep_stage!r}")
            if dep.get("condition") not in plan_layer.DEPENDENCY_CONDITIONS:
                raise PlanCompileError(
                    f"stage[{s['key']}] 依赖 {dep_stage} condition 非法: "
                    f"{dep.get('condition')!r}")
            edges.append((s["key"], dep))

    led = None if conn is not None else Ledger(db_path)
    c = conn if conn is not None else led.conn
    savepoint = f"plan_materialize_{uuid.uuid4().hex}" if conn is not None else None
    try:
        existing = _resolve_existing(c, plan_id, revision,
                                     [s["key"] for s in stages])
        if existing is not None:
            return {"plan_id": plan_id, "revision": revision,
                    "stage_tasks": existing}
        now = _now()
        if savepoint:
            c.execute(f"SAVEPOINT {savepoint}")
        else:
            c.execute("BEGIN IMMEDIATE")
        try:
            placeholder = c.execute(
                "SELECT 1 FROM plans WHERE plan_id=? AND revision=?",
                (plan_id, revision)).fetchone()
            if placeholder is None:
                c.execute(
                    "INSERT INTO plans (plan_id, revision, schema_version,"
                    " objective, mode, risk, status, plan_json, plan_hash,"
                    " created_by, created_at, run_mode)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (plan_id, revision, plan_layer.PLAN_SCHEMA_VERSION,
                     plan.get("objective", ""), plan.get("mode", "M1"),
                     plan.get("risk", "low"), "proposed",
                     json.dumps(plan, ensure_ascii=False),
                     plan_layer.plan_hash(plan), "plan_compiler", now,
                     # FIX-26：run_mode 随 plan JSON 走（auto→批准后调度器自动启动）
                     plan.get("run_mode") if plan.get("run_mode")
                     in plan_layer.RUN_MODES else "manual"))
                _event(c, plan_id, "plan_proposed", {"revision": revision}, now)
            stage_tasks: dict[str, str] = {}
            # FIX-39/SESSION-ANNOT：任务标题用计划 objective（真标题），
            # 不再用"disp-xxx#N/key"占位符；多阶段计划加 stage 后缀区分
            objective = plan.get("objective") or ""
            multi = len(stages) > 1
            for s in stages:
                key = s["key"]
                contract = contracts[key]
                tid = uuid.uuid4().hex
                title = (f"{objective} [{key}]" if multi else objective) \
                    or f"{plan_id}#{revision}/{key}"
                # DEP-GATE-EXEMPT: 计划内部 stage 物化——兄弟任务由同一计划的
                # depends_on 结构表达依赖（plan_gate H1 已校验），非"他人同仓
                # 并行"；外部跨计划依赖走 task_dependencies / --deps，不在此挂闸。
                try:
                    Ledger._create_task_row(
                        c, tid, title,
                        json.dumps(contract, ensure_ascii=False),
                        actor="plan_compiler", now=now,
                        plan_id=plan_id, plan_revision=revision,
                        stage_key=key)
                except sqlite3.IntegrityError:
                    # 并发兜底：idx_tasks_plan_stage 冲突 → 查回已有 task
                    tid = resolve_stage_task(c, plan_id, revision, key)
                    if tid is None:
                        raise
                stage_tasks[key] = tid
            snapshot_edges = []
            for succ_key, dep in edges:
                pre_tid, succ_tid = stage_tasks[dep["stage"]], stage_tasks[succ_key]
                on_failure = dep.get("on_failure", "block")
                if on_failure not in plan_layer.ON_FAILURE_POLICIES:
                    raise PlanCompileError(
                        f"stage[{succ_key}] on_failure 非法: {on_failure!r}")
                required_gates = json.dumps(dep.get("required_gates") or [],
                                            ensure_ascii=False)
                c.execute(
                    "INSERT INTO task_dependencies (dependency_id, plan_id,"
                    " plan_revision, predecessor_task_id, successor_task_id,"
                    " condition, required_gates, on_failure, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, plan_id, revision, pre_tid, succ_tid,
                     dep["condition"], required_gates, on_failure, now))
                snapshot_edges.append({"predecessor": pre_tid,
                                       "successor": succ_tid,
                                       "condition": dep["condition"],
                                       "required_gates": dep.get("required_gates") or [],
                                       "on_failure": on_failure})
            snapshot_text = _canonical({
                "stage_task_map": stage_tasks, "edges": snapshot_edges})
            c.execute(
                "UPDATE plans SET status='materialized', materialized_at=?,"
                " dependency_snapshot=?, dependency_snapshot_hash=?"
                " WHERE plan_id=? AND revision=?",
                (now, snapshot_text, _snapshot_hash(snapshot_text),
                 plan_id, revision))
            _event(c, plan_id, "plan_materialized",
                   {"revision": revision, "stage_tasks": stage_tasks}, now)
            if savepoint:
                c.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                c.execute("COMMIT")
        except BaseException:
            if savepoint:
                c.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                c.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                c.execute("ROLLBACK")
            raise
        return {"plan_id": plan_id, "revision": revision,
                "stage_tasks": stage_tasks}
    finally:
        if led is not None:
            led.close()
