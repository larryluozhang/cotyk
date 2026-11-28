"""RC-09：Recovery 分诊端到端集成编排（ADR-RECOVERY-v1 阶段二 Assisted）。

把既有单件串成一条真实链路（本模块只编排，不重复实现语义）：

    失败证据 → create_decision（幂等键 task+attempt+trigger）
            → record_evidence + 证据快照（可快照时）
            → run_diagnosis（模型调用在事务外，RC-04 编排）
              —— 路由层 RC-07：降级链 + 全档失败 fail-closed → PENDING
            → gate.evaluate（RC-08 权限闸裁决，写回投影 + inbox 卡）
            → APPROVED（auto 或人工批）→ execute：动作落任务投影 +
              start_execution/record_execution_result 全程落 recovery_decisions。

红线（合同原文）：
- RECOVER/RETRY/SWITCH_* 一律人工确认卡（inbox）；ESCALATE_HUMAN 自动；
  直接合并（任何 merge 变体）一律 deny；直合动作在执行层同样拒绝（双闸）；
- 分诊模型 429/不可用/输出不可解析 ≠ 任务失败：一律 PENDING 挂起，
  绝不静默重派；审批/执行语义由既有函数承担，本层不旁路。
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ledger.recovery import backoff_delay
from ledger.recovery_auto_breaker import (
    GOVERNED_ACTIONS, AutoActionBreaker, AUTO_BREAKER_VERSION)
from ledger.recovery_limited_auto import (
    LIMITED_AUTO_VERSION, approve_limited_auto, check_graduation,
    decide_limited_auto, limited_auto_enabled)
from ledger.recovery_decisions import (
    ST_APPROVED, ST_AWAITING_HUMAN, ST_PENDING,
    create_decision, record_evidence, record_execution_result,
    record_human_approval, record_human_rejected, run_diagnosis,
    start_execution)
from ledger.recovery_policy_gate import evaluate

ORCHESTRATOR_VERSION = "recovery-orchestrator-v1"
PROMPT_VERSION = "recovery-triage-prompt-v2"
PROMPT_PATH = Path(__file__).with_name("prompts") / "recovery_triage_system.txt"
TRIAGE_SYSTEM = PROMPT_PATH.read_text(encoding="utf-8").strip()


class OrchestratorError(RuntimeError):
    """编排层配置/前置状态错误。"""


class ModelUnavailableError(RuntimeError):
    """分诊模型不可用/输出不可解析 → run_diagnosis 落 PENDING（不重派）。"""

    def __init__(self, message: str, advisory: dict | None = None):
        super().__init__(message)
        self.advisory = advisory


def build_triage_prompt(evidence: dict) -> str:
    """证据快照 → 分诊 prompt（只读序列化，绝不改写证据内容）。"""
    return ("失败证据如下（JSON）：\n" + json.dumps(evidence, ensure_ascii=False)
            + "\n请按系统指令输出唯一动作 JSON。")


def incident_summary(conn, task_id: str, evidence: dict) -> dict:
    """只读任务标题、失败分类与 attempt 历史，供 LLM 分诊使用。

    standard/high 不发送给模型：这些 tier 固定人工，绝不因为 advisory 降级。
    """
    row = conn.execute("SELECT title, contract FROM tasks WHERE task_id=?",
                       (task_id,)).fetchone()
    summary = {"task_id": task_id, "task_title": row["title"] if row else "",
               "failure_class": evidence.get("failure_class"),
               "attempt_history": evidence.get("attempt_history") or []}
    risk_tier = evidence.get("risk_tier")
    if risk_tier is None and row:
        try:
            contract = json.loads(row["contract"] or "{}")
            risk_tier = contract.get("risk_tier")
        except (json.JSONDecodeError, TypeError):
            risk_tier = None
    # 配置只有 low/high；standard/high 一律人工，不拿模型 risk 冒充 tier。
    # 旧合同未标 tier 时保持 RC-09 行为，由策略门继续处理。
    summary["manual_required"] = risk_tier in ("standard", "medium", "high",
                                                "critical")
    summary["risk_tier"] = "high" if summary["manual_required"] else "low"
    return summary


def parse_proposal(text: str) -> dict:
    """解析模型输出为提案 dict；不可解析抛 ModelUnavailableError（fail-closed）。"""
    raw = (text or "").strip()
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise ModelUnavailableError("model output not parseable: no JSON object")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise ModelUnavailableError(f"model output not parseable: {exc}") from exc
    if not isinstance(data.get("proposed_action"), str):
        raise ModelUnavailableError("model output missing proposed_action")
    risk = data.get("risk")
    if risk is not None and not isinstance(risk, str):
        risk = None
    try:
        confidence = float(data.get("confidence"))
    except (TypeError, ValueError):
        confidence = None
    return {"proposed_action": data["proposed_action"].strip(),
            "risk": risk, "diagnosis": data.get("diagnosis"),
            "confidence": confidence}


class RecoveryOrchestrator:
    """分诊编排器：一次调用完成 触发→诊断→裁决→（可执行时）执行。"""

    def __init__(self, ledger, router=None, notify=None, alert=None):
        self.L = ledger
        self.router = router
        self._owns_router = False
        self._queue_wait_s = 240.0
        self._adapter_pool: ThreadPoolExecutor | None = None
        self.notify = notify or (lambda msg: None)
        self.alert = alert or self.notify

    def _router(self):
        if self.router is None:
            from ledger.recovery_llm_router import RecoveryLLMRouter
            # FIX-LOCKSTORM：本路由的 route() 会被 RecoveryLLMQueue 提交到
            # recovery-llm-* 线程池执行（resolve_config/BudgetGuard 落库），
            # 绝不可共享调度器主线程的 self.L.conn（跨线程写 = BUSY 中毒）。
            # 线程内首次使用时经 per_thread_connection 取本线程独立连接。
            from ledger import db as _db
            db_path = self.L.db_path
            self.router = RecoveryLLMRouter(
                conn=lambda: _db.per_thread_connection(db_path))
            self._owns_router = True
        return self.router

    def close(self):
        """释放本编排器懒加载的真实路由队列；注入的测试路由不接管。"""
        if self._owns_router and self.router is not None:
            self.router.shutdown_queue()
        if self._adapter_pool is not None:
            self._adapter_pool.shutdown(wait=True)
            self._adapter_pool = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # ---------- 主入口 ----------
    def triage(self, *, task_id: str, task_version: int, evidence: dict,
               attempt_id: str | None = None,
               trigger_source: str = "failure") -> dict:
        """真实跑通一条分诊链路；幂等键命中时返回既有决策不重跑。

        返回 {decision_id, status, verdict, created}；verdict 仅在本轮
        产生提案时非 None（auto/confirm/approve_diff/deny）。
        """
        conn = self.L.conn
        mode = self._mode()
        idem = f"{task_id}:{attempt_id or 'na'}:{trigger_source}"
        decision_id, created = create_decision(
            conn, task_id=task_id, task_version=task_version,
            attempt_id=attempt_id, trigger_source=trigger_source,
            idempotency_key=idem, mode=mode, evidence=evidence)
        if not created:
            row = conn.execute(
                "SELECT status FROM recovery_decisions WHERE decision_id=?",
                (decision_id,)).fetchone()
            return {"decision_id": decision_id,
                    "status": row["status"] if row else ST_PENDING,
                    "verdict": None, "created": False}
        record_evidence(conn, decision_id, evidence)
        self._snapshot_if_wellformed(decision_id, evidence)
        summary = incident_summary(conn, task_id, evidence)
        if summary["manual_required"]:
            # tier 护栏先于 LLM：standard/high 不消耗模型，也不允许自动动作。
            from ledger.recovery_decisions import record_proposal
            record_proposal(conn, decision_id,
                            proposed_action="ESCALATE_HUMAN", risk="high",
                            diagnosis="standard+ tier 人工复核",
                            decision="manual_tier")
            proposal = {"proposed_action": "ESCALATE_HUMAN", "risk": "high"}
            status = "PROPOSED"
        else:
            status, proposal = run_diagnosis(
                conn, decision_id, self._model_call(summary),
                actor_id=ORCHESTRATOR_VERSION)
        if proposal is None:
            # PENDING（模型不可用/并发 stale）：绝不静默重派
            self.notify(f"⏸ recovery 分诊挂起: decision {decision_id[:8]} "
                        f"status={status}（模型不可用或并发冲突，不重派）")
            return {"decision_id": decision_id, "status": status,
                    "verdict": None, "created": True}

        verdict = self._gate(conn, decision_id, proposal)
        row = conn.execute(
            "SELECT status, approved_action FROM recovery_decisions"
            " WHERE decision_id=?", (decision_id,)).fetchone()
        if row["status"] == ST_APPROVED:
            self.execute(decision_id)
            row = conn.execute(
                "SELECT status FROM recovery_decisions"
                " WHERE decision_id=?", (decision_id,)).fetchone()
        return {"decision_id": decision_id, "status": row["status"],
                "verdict": verdict["verdict"], "created": True}

    def triage_pending(self) -> list[str]:
        """模型恢复后重放 PENDING 决策的分诊（仍走 run_diagnosis 幂等编排）。"""
        done = []
        for row in self.L.conn.execute(
                "SELECT decision_id FROM recovery_decisions WHERE status=?",
                (ST_PENDING,)):
            decision_id = row["decision_id"]
            status, proposal = run_diagnosis(
                self.L.conn, decision_id, self._model_call(),
                actor_id=ORCHESTRATOR_VERSION)
            if proposal is None:
                continue
            self._gate(self.L.conn, decision_id, proposal)
            if self.L.conn.execute(
                    "SELECT status FROM recovery_decisions WHERE decision_id=?",
                    (decision_id,)).fetchone()["status"] == ST_APPROVED:
                self.execute(decision_id)
            done.append(decision_id)
        return done

    # ---------- 裁决入口（RC-10 Limited Auto → RC-08 Assisted 回落） ----------
    def _mode(self) -> str:
        """决策模式：开关启用且 Shadow 毕业报 ready → auto，否则 assisted。"""
        return "auto" if (limited_auto_enabled()
                          and check_graduation()["ready"]) else "assisted"

    def _gate(self, conn, decision_id: str, proposal: dict) -> dict | None:
        """先试 Limited Auto（低风险自动+三护栏），不适用回落 Assisted 闸。"""
        action = proposal["proposed_action"]
        risk = proposal.get("risk")
        row = conn.execute(
            "SELECT task_id, evidence_json, decision FROM recovery_decisions"
            " WHERE decision_id=?", (decision_id,)).fetchone()
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except json.JSONDecodeError:
            evidence = {}
        # RC-11：auto 动作全量过熔断器（动作类型 scope，失败率口径）。
        # 熔断 OPEN/灰度未命中 → 不进 Limited Auto，回落 RC-08 人工确认
        # （降级卡走 inbox），状态经 inbox_auto_breaker_cards 可观测。
        breaker = AutoActionBreaker(conn, notify=self.notify)
        if row["decision"] == "manual_tier":
            la = None
        elif not breaker.allow_auto(action, seed=row["task_id"]):
            self.notify(f"⛔ recovery auto 熔断降级 {action}: decision "
                        f"{decision_id[:8]} 转人工确认（breaker="
                        f"{breaker.state(action)}）")
            la = None
        else:
            la = decide_limited_auto(
                conn, proposed_action=action, risk=risk, evidence=evidence,
                task_id=row["task_id"])
        if la is not None:
            _, reason = la
            status = approve_limited_auto(
                conn, decision_id, proposed_action=action, reason=reason,
                actor_id=ORCHESTRATOR_VERSION)
            self.notify(f"🤖 recovery limited auto: decision "
                        f"{decision_id[:8]} {action}（risk=low, {reason}）")
            return {"verdict": "auto", "reason": f"limited_auto:{reason}",
                    "approval_type": "auto", "status": status,
                    "policy_version": LIMITED_AUTO_VERSION}
        verdict = evaluate(
            conn, decision_id, proposed_action=action, risk=risk,
            notify=self.notify, alert=self.alert,
            actor_id=ORCHESTRATOR_VERSION)
        return verdict._asdict()

    # ---------- 模型调用包装（RC-07 路由 → RC-04 提案格式） ----------
    def _model_call(self, evidence: dict | None = None):
        def call(ev: dict) -> dict:
            router = self._router()
            summary = evidence
            if summary is None:
                task_id = ev.get("task_id")
                if task_id:
                    summary = incident_summary(self.L.conn, task_id, ev)
                else:
                    summary = ev
            prompt = build_triage_prompt(summary)
            risk_tier = summary.get("risk_tier")
            started = time.monotonic()
            try:
                # 所有真实调用都经 RecoveryLLMQueue；写事务已在 run_diagnosis
                # 快照后关闭，future 返回前不写共享连接。
                future = self._submit(router, prompt, risk_tier)
                result = future.result(timeout=self._queue_wait_s)
            except Exception as exc:
                audit = self._advisory(None, time.monotonic() - started,
                                       failure=str(exc))
                raise ModelUnavailableError("router queue unavailable",
                                            advisory=audit) from exc
            elapsed_ms = round((time.monotonic() - started) * 1000, 3)
            audit = self._advisory(result, elapsed_ms / 1000)
            if not result.ok:
                # 全档失败明确建议 ESCALATE_HUMAN，但不批准、不执行、不重派。
                raise ModelUnavailableError(
                    f"router fail-closed: {result.reason}", advisory=audit)
            try:
                proposal = parse_proposal(result.text)
            except ModelUnavailableError as exc:
                exc.advisory = audit
                raise
            proposal.update({
                "decision": "llm_triage", "model_id": result.model_id,
                "prompt_version": PROMPT_VERSION, "diagnosis": audit,
            })
            return proposal
        call.evidence = evidence
        return call


    def _submit(self, router, prompt: str, risk_tier: str | None):
        if hasattr(router, "submit"):
            return router.submit(prompt, system=TRIAGE_SYSTEM,
                                 risk_tier=risk_tier)
        # RC-12 ShadowProposalRouter 等只实现 route；用同类薄队列适配，
        # 不修改它的诊断语义，也不给模型额外权限。
        if self._adapter_pool is None:
            self._adapter_pool = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="recovery-llm-adapter")
        return self._adapter_pool.submit(
            router.route, prompt, system=TRIAGE_SYSTEM, risk_tier=risk_tier)

    @staticmethod
    def _advisory(result, elapsed_s: float, failure: str | None = None) -> dict:
        def scalar(value):
            return value if isinstance(value, (str, int, float, bool,
                                               type(None))) else None

        """统一 evidence：model/config/attempts/budget/耗时全程可审计。"""
        if result is None:
            return {"decision": "llm_triage", "advisory_only": True,
                    "suggested_action": "ESCALATE_HUMAN",
                    "status": "fail_closed", "reason": failure,
                    "model_id": None, "attempt_log": [],
                    "elapsed_ms": round(elapsed_s * 1000, 3),
                    "prompt_version": PROMPT_VERSION}
        cfg = getattr(result, "config", None) or {}
        return {
            "decision": "llm_triage", "advisory_only": True,
            "suggested_action": (result.suggested_action or "ESCALATE_HUMAN")
                                if not result.ok else None,
            "status": scalar(result.status), "reason": scalar(result.reason),
            "call_id": scalar(getattr(result, "call_id", None)),
            "model_id": scalar(result.model_id),
            "attempt_log": [
                {"model_id": scalar(a.model_id),
                 "error_class": scalar(a.error_class),
                 "detail": scalar(a.detail), "http_code": scalar(a.http_code),
                 "at": scalar(a.at)}
                for a in result.attempts],
            "budget": {"daily_spent_usd":
                       scalar(getattr(result, "daily_spent_usd", None))},
            "config_version": scalar(cfg.get("version")),
            "config_source": scalar(cfg.get("source")),
            "config_cache_hit": scalar(getattr(result, "config_cache_hit", None)),
            "elapsed_ms": round(elapsed_s * 1000, 3),
            "prompt_version": PROMPT_VERSION,
        }

    # ---------- 证据快照（RC-02 形状才入 artifacts；否则 inline 已够用） ----------
    def _snapshot_if_wellformed(self, decision_id: str, evidence: dict) -> None:
        required = ("task_id", "contract_version", "provenance",
                    "delivery_report", "gates", "git")
        if any(key not in evidence for key in required):
            return
        try:
            from ledger.recovery_evidence import snapshot_recovery_evidence
            snapshot_recovery_evidence(self.L.conn, decision_id, evidence,
                                       actor_id=ORCHESTRATOR_VERSION)
        except Exception as exc:  # 快照失败不阻断分诊主链（inline 证据已落账）
            self.alert(f"⚠️ recovery 证据快照失败 decision "
                       f"{decision_id[:8]}: {exc}")

    # ---------- 执行层（APPROVED → 实际动作，全程落账） ----------
    def execute(self, decision_id: str) -> str:
        """执行已批准动作；merge 类动作在执行层再次拒绝（双闸）。

        返回最终状态（EXECUTED / EXECUTION_FAILED）。
        """
        conn = self.L.conn
        row = conn.execute(
            "SELECT decision_id, task_id, approved_action, proposed_action,"
            " approval_type, status FROM recovery_decisions"
            " WHERE decision_id=?",
            (decision_id,)).fetchone()
        if not row:
            raise OrchestratorError(f"unknown decision {decision_id}")
        action = row["approved_action"] or ""
        if row["status"] not in (ST_APPROVED,):
            raise OrchestratorError(
                f"decision {decision_id[:8]} 不可执行: status={row['status']}")
        if "merge" in action.lower():
            # 双闸：merge 即便被（脏数据）批准，也走 EXECUTING→FAILED 落账
            start_execution(conn, decision_id, actor_id=ORCHESTRATOR_VERSION)
            record_execution_result(
                conn, decision_id, success=False,
                result={"error": "merge_never_authorized"},
                actor_id=ORCHESTRATOR_VERSION)
            self.alert(f"🚨 recovery 执行层拦截 merge 动作: "
                       f"decision {decision_id[:8]}")
            return "EXECUTION_FAILED"
        start_execution(conn, decision_id, actor_id=ORCHESTRATOR_VERSION)
        try:
            detail = self._perform(row["task_id"], action)
            record_execution_result(
                conn, decision_id, success=True, result=detail,
                actor_id=ORCHESTRATOR_VERSION)
            self._record_breaker_outcome(conn, row, action, True)
            self.notify(f"✅ recovery 执行完成: decision {decision_id[:8]} "
                        f"{action} task {row['task_id'][:8]}")
            return "EXECUTED"
        except Exception as exc:
            record_execution_result(
                conn, decision_id, success=False, result={"error": str(exc)},
                actor_id=ORCHESTRATOR_VERSION)
            self._record_breaker_outcome(conn, row, action, False)
            self.alert(f"🚨 recovery 执行失败: decision {decision_id[:8]} "
                       f"{action}: {exc}")
            return "EXECUTION_FAILED"

    def _record_breaker_outcome(self, conn, row, action: str,
                                success: bool) -> None:
        """RC-11：仅 auto 通道的受治理动作回写熔断器（人工执行不计量）。"""
        if row["approval_type"] != "auto" or action not in GOVERNED_ACTIONS:
            return
        try:
            AutoActionBreaker(conn, notify=self.notify).record_outcome(
                action, success=success, task_id=row["task_id"])
        except Exception as exc:  # 熔断回写失败不吞执行结果本身
            self.alert(f"⚠️ recovery auto 熔断回写失败 {action}: {exc} "
                       f"（policy_version={AUTO_BREAKER_VERSION}）")

    def _perform(self, task_id: str, action: str) -> dict:
        """动作落任务投影（与 ShadowRecoveryController 挂起语义一致：
        任务回 pending 不烧 attempt；hold_until 到期调度器自然重派）。"""
        conn = self.L.conn
        task = self.L.get_task(task_id)
        if not task:
            raise OrchestratorError(f"unknown task {task_id}")
        if action == "RECOVER_EXISTING_DELIVERY":
            if task["status"] in ("failed", "changes_requested"):
                self.L.transition_task(task_id, "pending",
                                       actor_type="recovery")
            return {"action": action, "task_status": "pending"}
        if action == "RETRY_AFTER_BACKOFF":
            retry_index = conn.execute(
                "SELECT COUNT(*) c FROM recovery_decisions WHERE task_id=?"
                " AND approved_action='RETRY_AFTER_BACKOFF' AND status IN"
                " ('EXECUTING','EXECUTED')", (task_id,)).fetchone()["c"]
            hold_s = backoff_delay(retry_index)
            hold_until = (datetime.now(timezone.utc)
                          + timedelta(seconds=hold_s)).isoformat()
            if task["status"] in ("failed", "changes_requested"):
                self.L.transition_task(task_id, "pending",
                                       actor_type="recovery")
            conn.execute(
                "UPDATE tasks SET hold_until=?, updated_at=datetime('now')"
                " WHERE task_id=?", (hold_until, task_id))
            return {"action": action, "hold_seconds": hold_s,
                    "task_status": "pending"}
        if action in ("SWITCH_LANE", "SWITCH_CLI"):
            if task["status"] in ("failed", "changes_requested"):
                self.L.transition_task(task_id, "pending",
                                       actor_type="recovery")
            return {"action": action, "switch_requested": True,
                    "task_status": "pending"}
        if action == "ESCALATE_HUMAN":
            self.alert(f"🆘 recovery 升级人工处理: task {task_id[:8]} "
                       f"（decision 已自动批准并通知）")
            return {"action": action, "escalated": True}
        if action == "NO_ACTION":
            return {"action": action, "noop": True}
        raise OrchestratorError(f"执行层未授权动作: {action}")

    # ---------- 人工审批入口（API 层调用；inbox 卡 → 批/驳） ----------
    def approve(self, decision_id: str, *, approved_action: str | None = None,
                actor_id: str = "owner") -> dict:
        """人工批准 AWAITING_HUMAN 决策并立即执行。"""
        conn = self.L.conn
        row = conn.execute(
            "SELECT proposed_action, status FROM recovery_decisions"
            " WHERE decision_id=?", (decision_id,)).fetchone()
        if not row:
            raise OrchestratorError(f"unknown decision {decision_id}")
        if row["status"] != ST_AWAITING_HUMAN:
            raise OrchestratorError(
                f"decision {decision_id[:8]} 不在人工确认态: {row['status']}")
        action = approved_action or row["proposed_action"]
        record_human_approval(conn, decision_id, approved_action=action,
                              actor_type="human", actor_id=actor_id)
        final = self.execute(decision_id)
        return {"decision_id": decision_id, "approved_action": action,
                "status": final}

    def reject(self, decision_id: str, *, reason: str = "human_rejected",
               actor_id: str = "owner") -> str:
        """人工驳回 AWAITING_HUMAN 决策（终态，不执行）。"""
        row = self.L.conn.execute(
            "SELECT status FROM recovery_decisions WHERE decision_id=?",
            (decision_id,)).fetchone()
        if not row:
            raise OrchestratorError(f"unknown decision {decision_id}")
        if row["status"] != ST_AWAITING_HUMAN:
            raise OrchestratorError(
                f"decision {decision_id[:8]} 不在人工确认态: {row['status']}")
        return record_human_rejected(self.L.conn, decision_id, reason=reason,
                                     actor_type="human", actor_id=actor_id)
