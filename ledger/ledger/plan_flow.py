"""计划审批流（T6a）：提交 → 硬门禁 → shadow reviewer → 待审批 → 批/拒/改。

- submit_plan：INSERT plans(proposed) → plan_gate.evaluate_plan（rule 校验逐条写
  plan_validations）→ reject 即止；否则 plan_reviewer.review_plan（shadow，可注入
  LLM）→ awaiting_approval + approval_token → 发审批卡通知（app 待审核区操作）；
- approve_plan：token+status 校验 → plan_compiler.materialize（共享连接与单事务）
  → materialized；
- reject_plan / revise_plan：终态 / 回 proposed（作废 token，等主控出新 revision）；
- 审批唯一入口在 app 待处理区（inbox 计划卡，见 api.py），共享同一
  approval_token（FEISHU-RETIRE：飞书三命令通道已退役）。

形状适配（不改 gate/compiler 本体）：gate 的 H0/H4/H5 把 depends_on 视为字符串
列表，而 compiler/plan-v1 schema 用 {stage, condition} 对象——evaluate 前用
_gate_view() 转成 gate 视图，落库与物化仍用 compiler 形状。

events 走 events 表 aggregate_type='plan'。notify 默认仅落 stdout，
可注入捕获（测试禁真发）。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ledger import plan_layer
from ledger.plan_compiler import PlanCompileError, materialize
from ledger.plan_gate import DEFAULT_REGISTRY_PATH, evaluate_plan

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "task-ledger.db"

# 硬门禁结果 → 计划级 gate（P0-P5）映射（定稿）
GATE_TO_P = {"H0": "P4", "H1": "P4", "H4": "P4", "H7": "P0",
             "H2": "P3", "H3": "P3", "H5": "P2"}


class PlanFlowError(Exception):
    """审批流错误。code: 400 参数 / 403 token / 404 不存在 / 409 歧义或状态。"""

    def __init__(self, detail: str, code: int = 409):
        super().__init__(detail)
        self.detail = detail
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(db: str | Path) -> sqlite3.Connection:
    from ledger import db as _db
    conn = _db.connect(str(db), isolation_level=None)
    conn.row_factory = sqlite3.Row
    plan_layer.migrate_up(conn)
    return conn


def _event(c, plan_id: str, event_type: str, actor: str,
           payload: dict | None = None) -> None:
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1
    from ledger import event_writer as _event_writer
    _event_writer.insert_event(
        c, "plan", plan_id, event_type,
        actor_type="human" if actor == "app" else "system",
        occurred_at=_now(), recorded_at=_now(), payload=payload or {})


def _gate_view(plan: dict) -> dict:
    """gate 视图：depends_on 的 {stage, condition} 对象 → 字符串（仅评估用）。"""
    view = json.loads(json.dumps(plan, ensure_ascii=False))
    for stage in view.get("stages") or []:
        deps = stage.get("depends_on")
        if isinstance(deps, list):
            stage["depends_on"] = [
                d.get("stage") if isinstance(d, dict) else d for d in deps]
    return view


def _default_notify(text: str) -> None:
    """默认通知：仅 stdout（FEISHU-RETIRE：飞书通道已退役，通知走 app/stdout）。"""
    print(f"[plan_flow notify] {text}", flush=True)


def _findings_counts(findings: list) -> dict:
    return {
        "total": len(findings),
        "critical": sum(1 for f in findings if f.get("severity") == "critical"),
        "high": sum(1 for f in findings if f.get("severity") == "high"),
    }


def approval_card(plan: dict, gate_overall: str, reviewer_verdict: str,
                  findings: list, token: str) -> str:
    """计划审批卡（纯文本，紧凑一屏内；app 待审核区操作指引）。"""
    stages = plan.get("stages") or []
    deps_stages = [s for s in stages if s.get("depends_on")]
    max_par = ((plan.get("global_constraints") or {}).get("max_parallelism")
               or len(stages))
    counts = _findings_counts(findings or [])
    objective = str(plan.get("objective") or "")[:40]
    lines = [
        "[Plan 待审批] %s · %s Rev%s · %s · 风险%s" % (
            plan.get("plan_id"), objective, plan.get("revision", 1),
            plan.get("mode"), plan.get("risk")),
        "子任务 %d 个，最大并行 %d，依赖组 %d 个" % (
            len(stages), max_par, len(deps_stages)),
        "硬门禁：%s｜Reviewer：%s（findings %d 条：critical %d/high %d）" % (
            gate_overall, reviewer_verdict, counts["total"],
            counts["critical"], counts["high"]),
    ]
    for s in stages:
        deps = s.get("depends_on") or []
        dep_names = [d.get("stage") if isinstance(d, dict) else str(d)
                     for d in deps]
        # FIX-26：派工 wrapped plan 的路由可见性（backend/host/repo/路径）
        route = " repo=%s" % s["repo"] if s.get("repo") else ""
        if s.get("allowed_paths"):
            route += " paths=%s" % json.dumps(
                s["allowed_paths"], ensure_ascii=False)
        lines.append("%s %s@%s 依赖%s%s" % (
            s.get("key") or s.get("stage_id"), s.get("backend"),
            s.get("host"), ",".join(dep_names) or "无", route))
    lines.append(
        "请在 app 待审核区批准/拒绝/要求修改本计划（app 就地审批）")
    return "\n".join(lines)


def _write_rule_validations(c, plan_id: str, revision: int, verdict: dict,
                            plan_hash_str: str, now: str) -> None:
    for gate in verdict["gates"]:
        c.execute(
            "INSERT INTO plan_validations (validation_id, plan_id,"
            " plan_revision, validator_type, validator_id, validator_version,"
            " gate, verdict, input_hash, result_json, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, plan_id, revision, "rule", "plan_gate",
             "plan-gate-v1", GATE_TO_P.get(gate["gate"], "P0"),
             gate["status"], plan_hash_str,
             json.dumps({"gate": gate["gate"], "checks": gate["checks"]},
                        ensure_ascii=False), now))


# FIX-29：终态 revision 不参与前缀解析——同 plan_id 的 rejected/cancelled/
# superseded/merged 旧行残留时解析到最新活跃 revision；全部命中行均为终态才报歧义。
PLAN_TERMINAL_STATUSES = ("rejected", "cancelled", "superseded", "merged")


def _resolve_plan(conn: sqlite3.Connection, prefix: str,
                  expect_status: str | None = None,
                  error_cls=PlanFlowError) -> sqlite3.Row:
    """前缀解析（LIKE prefix%）：活跃（非终态）revision 最大者优先；全终态才歧义。"""
    # HOTFIX 2026-11-25：放行点号——版本号计划 rel-1.1.16 批准 400 实证
    if not prefix or not all(ch.isalnum() or ch in "-_." for ch in prefix):
        raise error_cls("非法计划前缀", 400)
    rows = conn.execute(
        "SELECT * FROM plans WHERE plan_id LIKE ? ORDER BY revision DESC",
        (prefix + "%",)).fetchall()
    if not rows:
        raise error_cls(f"计划不存在: {prefix}", 404)
    if len(rows) > 1:
        active = [r for r in rows if r["status"] not in PLAN_TERMINAL_STATUSES]
        if len(active) != 1:
            reason = ("均为终态" if not active
                      else f"{len(rows)} 个匹配（活跃 {len(active)} 个）")
            raise error_cls(
                f"计划前缀歧义（{reason}），请用更长前缀", 409)
        rows = active
    if expect_status and rows[0]["status"] != expect_status:
        raise error_cls(
            f"计划状态为 {rows[0]['status']}，非 {expect_status}", 409)
    return rows[0]


def _check_token(row: sqlite3.Row, token: str) -> None:
    stored = row["approval_token"] if "approval_token" in row.keys() else None
    if not stored or not token or not secrets.compare_digest(token, stored):
        raise PlanFlowError("token 不匹配", 403)


def submit_plan(plan_json: dict | str, actor: str = "app",
                db: str | Path = DEFAULT_DB, registry_path: str | Path | None = None,
                review_llm=None, notify=None, force_dup: bool = False) -> dict:
    """提交计划：硬门禁 → shadow reviewer → awaiting_approval（或 rejected）。"""
    plan = json.loads(plan_json) if isinstance(plan_json, str) else plan_json
    plan_id = plan.get("plan_id")
    revision = plan.get("revision", 1)
    if not plan_id or not isinstance(revision, int) or revision < 1:
        raise PlanFlowError("plan 缺少 plan_id 或 revision 非法", 400)
    notify = notify or _default_notify
    conn = _connect(db)
    try:
        now = _now()
        # LOCK-SNAP-HEAL（2026-11-30）：H2/H3 的 ssh 探测移出写事务——先探
        # 后锁。旧实现在 BEGIN IMMEDIATE 内逐 host/stage ssh（每探最多 15s），
        # 写锁可被持有分钟级，调度器侧 busy/retry 预算全部耗尽 → tick error
        # → exit42 crash-loop。事务体内只余 H7 查重 + INSERT（纯 DB）。
        from ledger.plan_gate import precompute_host_probes
        probed_hosts, reachability = precompute_host_probes(
            plan, registry_path or DEFAULT_REGISTRY_PATH)
        conn.execute("BEGIN IMMEDIATE")
        try:
            # H7 查询与提交共用写锁，避免两个进程同时查空后双双过闸。
            gate = evaluate_plan(plan=plan,
                                 registry_path=registry_path or DEFAULT_REGISTRY_PATH,
                                 conn=conn, force_dup=force_dup,
                                 # 2026-11-24：传原始 plan（非 _gate_view），H0
                                 # strict 模式自会对 dict 依赖验 stage/condition、
                                 # 字符串项一律 reject（旧格式 ["desktop"] 不再
                                 # 全过到物化期才炸）；H4/H5 内部已容忍 dict。
                                 strict_depends_on=True,
                                 probed_hosts=probed_hosts,
                                 reachability=reachability)
            run_mode = (plan.get("run_mode")
                        if plan.get("run_mode") in plan_layer.RUN_MODES
                        else "manual")
            conn.execute(
                "INSERT INTO plans (plan_id, revision, schema_version,"
                " objective, mode, risk, status, plan_json, plan_hash,"
                " created_by, created_at, run_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (plan_id, revision, plan_layer.PLAN_SCHEMA_VERSION,
                 plan.get("objective", ""), plan.get("mode", "M1"),
                 plan.get("risk", "low"), "proposed",
                 json.dumps(plan, ensure_ascii=False),
                 plan_layer.plan_hash(plan), actor, now, run_mode))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

        # 插入后立即写 validation，使用上述锁内 H7 结果；force 审计保存被跳过项。
        from ledger.plan_dedup import find_duplicate_plan
        forced_duplicate = find_duplicate_plan(conn, plan) if force_dup else None
        c = conn
        c.execute("BEGIN IMMEDIATE")
        try:
            if force_dup:
                _event(c, plan_id, "plan_dedup_forced", actor,
                       {"revision": revision, "duplicate": forced_duplicate})
            _write_rule_validations(c, plan_id, revision, gate,
                                    plan_layer.plan_hash(plan), now)
            if gate["overall"] == "reject":
                conn.execute(
                    "UPDATE plans SET status='rejected' WHERE plan_id=?"
                    " AND revision=?", (plan_id, revision))
                _event(c, plan_id, "plan_proposed", actor,
                       {"revision": revision})
                _event(c, plan_id, "plan_rejected", actor,
                       {"revision": revision, "reason": "gate_reject"})
                conn.execute("COMMIT")
            else:
                conn.execute("COMMIT")
                review = _run_reviewer(plan, registry_path, review_llm)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    c.execute(
                        "INSERT INTO plan_validations (validation_id,"
                        " plan_id, plan_revision, validator_type,"
                        " validator_id, validator_version, gate, verdict,"
                        " input_hash, result_json, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, plan_id, revision, "llm_reviewer",
                         "plan-reviewer", "plan-review-v1", "P1",
                         review["verdict"], plan_layer.plan_hash(plan),
                         json.dumps({"summary": review["summary"],
                                     "findings": review["findings"],
                                     "recommendation":
                                         review["recommendation"]},
                                    ensure_ascii=False), now))
                    token = secrets.token_hex(16)
                    conn.execute(
                        "UPDATE plans SET status='awaiting_approval',"
                        " approval_token=? WHERE plan_id=? AND revision=?",
                        (token, plan_id, revision))
                    _event(c, plan_id, "plan_proposed", actor,
                           {"revision": revision})
                    _event(c, plan_id, "plan_reviewed", actor,
                           {"revision": revision,
                            "reviewer_verdict": review["verdict"]})
                    _event(c, plan_id, "plan_awaiting_approval", actor,
                           {"revision": revision})
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                card = approval_card(plan, gate["overall"],
                                     review["verdict"], review["findings"],
                                     token)
                try:
                    notify(card)
                except Exception as e:
                    print(f"[plan_flow] notify failed: {e}", flush=True)
                return {"plan_id": plan_id, "revision": revision,
                        "gate_overall": gate["overall"],
                        "reviewer_verdict": review["verdict"],
                        "status": "awaiting_approval",
                        "approval_token": token, "card": card}
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        details = [chk for g in gate["gates"] if g["status"] == "reject"
                   for chk in g["checks"]]
        try:
            notify("❌ 计划 %s 未过硬门禁（H 组 %s）：\n%s" % (
                plan_id, ",".join(g["gate"] for g in gate["gates"]
                                  if g["status"] == "reject"),
                "\n".join("%s: %s" % (d["id"], d["detail"]) for d in details)))
        except Exception as e:
            print(f"[plan_flow] notify failed: {e}", flush=True)
        return {"plan_id": plan_id, "revision": revision,
                "gate_overall": gate["overall"], "gate": gate,
                "reviewer_verdict": None, "status": "rejected"}
    finally:
        conn.close()


def _run_reviewer(plan: dict, registry_path, review_llm) -> dict:
    """shadow reviewer：LLM 失败不阻断流程（降级为 warning 记录错误）。"""
    from ledger.plan_reviewer import review_plan
    try:
        return review_plan(plan, objective=plan.get("objective"),
                           registry_path=registry_path, call_llm=review_llm)
    except Exception as e:
        return {"verdict": "warning", "summary": f"reviewer error: {e}",
                "findings": [{"severity": "medium", "gate": "P1",
                              "finding": f"reviewer error: {e}"}],
                "recommendation": "revise"}


def _stage_tasks_of(conn: sqlite3.Connection, plan_id: str,
                    revision: int) -> dict:
    rows = conn.execute(
        "SELECT task_id, stage_key FROM tasks WHERE plan_id=? AND"
        " plan_revision=?", (plan_id, revision)).fetchall()
    return {r["stage_key"]: r["task_id"] for r in rows}


def approve_plan(prefix: str, token: str, actor: str = "app",
                 db: str | Path = DEFAULT_DB, notify=None) -> dict:
    """批准并物化：同一事务保存审批、任务、依赖与事件；失败可原 token 重试。"""
    if not token:
        raise PlanFlowError("缺少 token", 400)
    notify = notify or _default_notify
    conn = _connect(db)
    try:
        # 在校验前取得写锁：token/status 校验和物化不能跨过提交边界。
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _resolve_plan(conn, prefix)
            _check_token(row, token)
            plan_id, revision = row["plan_id"], row["revision"]
            if row["status"] == "materialized":
                stage_tasks = _stage_tasks_of(conn, plan_id, revision)
                conn.execute("COMMIT")
                return {"plan_id": plan_id, "revision": revision,
                        "status": "materialized", "stage_tasks": stage_tasks,
                        "task_count": len(stage_tasks), "idempotent": True}
            if row["status"] != "awaiting_approval":
                raise PlanFlowError(
                    f"计划状态为 {row['status']}，非 awaiting_approval，无法批准", 409)
            plan = json.loads(row["plan_json"])
            # 原地物化占位行；编译器 SAVEPOINT 不提交本事务。
            # 不 DELETE events / plans，聚合版本统一按现有 MAX+1 追加。
            conn.execute(
                "UPDATE plans SET approved_by=?, approved_at=?,"
                " approval_token=? WHERE plan_id=? AND revision=?",
                (actor, _now(), token, plan_id, revision))
            _event(conn, plan_id, "plan_approved", actor, {"revision": revision})
            result = materialize(plan, db, conn=conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        try:
            notify("✅ 计划已批准并物化：%d 个任务入账（%s Rev%d）" % (
                len(result["stage_tasks"]), plan_id, revision))
        except Exception as e:
            print(f"[plan_flow] notify failed: {e}", flush=True)
        return {"plan_id": plan_id, "revision": revision,
                "status": "materialized",
                "stage_tasks": result["stage_tasks"],
                "task_count": len(result["stage_tasks"])}
    finally:
        conn.close()


def reject_plan(prefix: str, token: str, reason: str = "",
                actor: str = "app", db: str | Path = DEFAULT_DB,
                notify=None) -> dict:
    """拒绝计划：status='rejected' + 事件 + 群通知。"""
    if not token:
        raise PlanFlowError("缺少 token", 400)
    notify = notify or _default_notify
    conn = _connect(db)
    try:
        row = _resolve_plan(conn, prefix)
        _check_token(row, token)
        plan_id, revision = row["plan_id"], row["revision"]
        if row["status"] != "awaiting_approval":
            raise PlanFlowError(
                f"计划状态为 {row['status']}，非 awaiting_approval，无法拒绝", 409)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE plans SET status='rejected', approval_token=NULL"
                " WHERE plan_id=? AND revision=?", (plan_id, revision))
            _event(conn, plan_id, "plan_rejected", actor,
                   {"revision": revision, "reason": reason})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        try:
            notify("❌ 计划已拒绝：%s Rev%d%s" % (
                plan_id, revision, f"（原因：{reason}）" if reason else ""))
        except Exception as e:
            print(f"[plan_flow] notify failed: {e}", flush=True)
        return {"plan_id": plan_id, "revision": revision, "status": "rejected"}
    finally:
        conn.close()


def revise_plan(prefix: str, token: str, instruction: str = "",
                actor: str = "app", db: str | Path = DEFAULT_DB,
                notify=None) -> dict:
    """改计划：作废 token、status 回 proposed（等主控对话修订出新 revision）。"""
    if not token:
        raise PlanFlowError("缺少 token", 400)
    notify = notify or _default_notify
    conn = _connect(db)
    try:
        row = _resolve_plan(conn, prefix)
        _check_token(row, token)
        plan_id, revision = row["plan_id"], row["revision"]
        if row["status"] != "awaiting_approval":
            raise PlanFlowError(
                f"计划状态为 {row['status']}，非 awaiting_approval，无法要求修改", 409)
        conn.execute("BEGIN IMMEDIATE")
        try:
            # v1 例外：awaiting_approval → proposed（PLAN_TRANSITIONS 之外的定稿行为）
            conn.execute(
                "UPDATE plans SET status='proposed', approval_token=NULL"
                " WHERE plan_id=? AND revision=?", (plan_id, revision))
            _event(conn, plan_id, "plan_revise_requested", actor,
                   {"revision": revision, "instruction": instruction})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        try:
            notify("🔁 改计划请求已收到（%s Rev%d），等待主控对话修订出新 revision"
                   % (plan_id, revision))
        except Exception as e:
            print(f"[plan_flow] notify failed: {e}", flush=True)
        return {"plan_id": plan_id, "revision": revision, "status": "proposed"}
    finally:
        conn.close()


def inbox_plan_cards(conn: sqlite3.Connection) -> list[dict]:
    """inbox 计划卡：status='awaiting_approval' 的计划汇总（app 主入口）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
    if "approval_token" not in cols:
        return []
    items = []
    for row in conn.execute(
            "SELECT * FROM plans WHERE status='awaiting_approval'"
            " ORDER BY created_at"):
        plan_id, revision = row["plan_id"], row["revision"]
        plan = json.loads(row["plan_json"])
        rule = conn.execute(
            "SELECT gate, verdict FROM plan_validations WHERE plan_id=? AND"
            " plan_revision=? AND validator_type='rule'", (plan_id, revision)
        ).fetchall()
        rank = {"pass": 0, "warning": 1, "reject": 2}
        gate_overall = max((r["verdict"] for r in rule),
                           key=lambda v: rank.get(v, 0), default="pass")
        reviewer = conn.execute(
            "SELECT verdict, result_json FROM plan_validations WHERE"
            " plan_id=? AND plan_revision=? AND validator_type='llm_reviewer'"
            " ORDER BY created_at DESC LIMIT 1", (plan_id, revision)).fetchone()
        findings = (json.loads(reviewer["result_json"]).get("findings") or []
                    if reviewer else [])
        items.append({
            "kind": "plan_approval",
            "severity": "high",
            "plan_prefix": plan_id,
            "plan_id": plan_id,
            "revision": revision,
            "objective": row["objective"],
            "mode": row["mode"],
            "risk": row["risk"],
            "stage_count": len(plan.get("stages") or []),
            # FIX-26：stage 路由行（backend/host/repo/allowed_paths），
            # app 待处理区计划卡直接渲染
            "stages": [{
                "key": s.get("key") or s.get("stage_id"),
                "backend": s.get("backend"),
                "host": s.get("host"),
                "repo": s.get("repo"),
                "allowed_paths": s.get("allowed_paths") or [],
            } for s in plan.get("stages") or []],
            "gate_overall": gate_overall,
            "reviewer_verdict": reviewer["verdict"] if reviewer else None,
            "findings_counts": _findings_counts(findings),
            "approval_token": row["approval_token"],
        })
    return items
