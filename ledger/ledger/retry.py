"""E2.5 Plan/Retry：cancel 协议 + 失败分类 + 返工闭环。

设计落点（四轮评审）：
- Cancel 七步：阻止新指令→协议中断(bridge :abort)→确认前台停(busy 翻转/消失)
  →确认不再写入(worktree 快照稳定)→保护成果(快照入 artifacts)→才标 cancelled；
- 安全异常（index.lock/MID-MERGE/git 故障）→ cancelled_with_recovery_required
  + worktree 写 .ledger-quarantine 保现场，绝不 reset/clean，不自动重派；
- Attempt 取消 ≠ Task 取消 ≠ Attempt 替代，三语义分开；
- 失败分类：retryable（bridge/dispatch/orphan/timeout）→ 自动重派；
  changes_requested（G2 驳回）→ 新 attempt 附评审意见返工，自动返工封顶
  max_reworks（默认 2），超限转 blocked 等人工；attempts 超 max_attempts 同。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone

RETRYABLE_REASONS = {"bridge_error", "dispatch_failed_retryable", "attempt_orphan",
                     "attempt_timeout", "attempt_silent"}

# 返工意见投递上限（字符）。
# - owner_reject / task_reject：owner 亲手写的返工指令，全文投递。人类很难在
#   一次打回里写超过这个量级；设护栏只为挡住程序误写（整段日志/堆栈）把
#   prompt 撑爆。桥侧投递走 stdin / JSON，本身无长度限制。
# - llm_g15_judge：模型输出，无固定结构，维持小上限省 token。
REASON_HARD_LIMIT = 60000
LLM_JUDGE_REASON_LIMIT = 1200

# 终态 attempt：返工不依赖其旧会话仍活着——G 失败后旧会话探活返回
# BLOCK/RECONCILE（桥重启/QUARANTINE/STALE_SCHEDULER 等）只影响旧会话，
# 新 attempt 派单时会重新 ensure_session。曾因对终态 attempt 也探活并静默
# return，changes_requested 卡死不自动续派（2026-11-18 FIX-14/15 实证）。
TERMINAL_ATTEMPT_STATES = {"completed", "failed", "cancelled", "stale",
                           "superseded", "cancelled_with_recovery_required"}


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RetryManager:
    def __init__(self, ledger, bridges, notify=None, ssh=None, session_allocator=None,
                 recovery=None, budget=None):
        self.L = ledger
        self.bridges = bridges
        self.notify = notify or (lambda t: print(t))
        self.ssh = ssh
        self.recovery = recovery
        self.budget = budget
        if session_allocator is None:
            from .session_allocator import SessionAllocator
            session_allocator = SessionAllocator(ledger, bridges)
        self.session_allocator = session_allocator

    # ---------- 主循环 ----------
    def tick(self) -> None:
        for r in self.L.conn.execute(
                "SELECT task_id, contract FROM tasks"
                " WHERE status IN ('changes_requested','failed')"):
            self._maybe_rework(r["task_id"], r["contract"])

    # ---------- 返工/重派 ----------
    def _infra_exempt(self, task_id: str) -> bool:
        """FIX-19 归责分离：最新 attempt 被 gates 判 contract_infra_error
        （合同笔误非工人失败）→ 本轮返工豁免 retry 预算（recovery.py INFRA
        类先例的合同版）；豁免只覆盖带标记的这一轮。FIX-19b：ENVIRONMENT 域
        基础设施失败（工具链/runner 环境性）同样豁免，接入既有预算不另建系统。
        2026-12-06 诚实化：不再豁免 reworks 计数——不得先把环境失败计一次
        rework 再减一（否则 reworks 永远到不了 max_reworks，任务无限返工）。"""
        latest = self.L.latest_attempt(task_id)
        if not latest:
            return False
        return self.L.conn.execute(
            "SELECT 1 FROM artifacts WHERE task_id=? AND attempt_id=?"
            " AND kind IN ('contract_infra_error','environment_infra_error')"
            " LIMIT 1", (task_id, latest["attempt_id"])).fetchone() is not None

    def _task_failure_keys(self, task_id: str,
                           infra_ids: set[str]) -> dict[str, set]:
        """task 全部历史 validations 的失败指纹（infra 豁免 attempt 除外）。

        键优先用 evidence.failure_fingerprint（同指纹熔断）；取不到时退化
        (gate, failure_class) 组合作键，绝不跳过熔断。返回值 {attempt_id:
        set of keys}，供 _maybe_rework 判断「最新 attempt 指纹是否在更早
        attempt 已出现」。
        """
        rows = self.L.conn.execute(
            "SELECT v.attempt_id, v.gate, v.status, v.evidence_json"
            " FROM validations v JOIN attempts a ON a.attempt_id = v.attempt_id"
            " WHERE a.task_id=? AND v.status IN ('failed','error')",
            (task_id,)).fetchall()
        by_attempt: dict[str, set] = {}
        for r in rows:
            if r["attempt_id"] in infra_ids:
                continue
            ev = json.loads(r["evidence_json"] or "{}")
            fp = ev.get("failure_fingerprint")
            key = ("fp", fp) if fp else (r["gate"], ev.get("failure_class") or r["status"])
            by_attempt.setdefault(r["attempt_id"], set()).add(key)
        return by_attempt

    def _maybe_rework(self, task_id: str, contract_s: str) -> None:

        task = self.L.get_task(task_id)
        try:
            contract = json.loads(contract_s)
        except json.JSONDecodeError:
            return
        # Recovery 接管：挂起窗口（quota/provider）内的任务不自动返工，
        # 保持现场等 hold_until 到期由调度器复活
        if self.recovery is not None and self.recovery.hold_active(task_id):
            return
        # 上游已解决（2026-12-05 cancel-cascade-cleanup）：owner 直修直合 main
        # 后标记任务，自动返工循环立即停止——修复已入库，再派 attempt 只会
        # 产出过时 MR 无限循环（c0a5729f/f257edb4/8afdbefb 实证）。
        if self.upstream_resolved(task_id):
            return
        # Persist the concrete rejection before budget/cap gates.  Stopping the
        # retry loop must not leave a stale empty_delivery prompt as guidance.
        # Retry Budget 闸：重试份额耗尽 → 停止自动返工，保留现场转人工
        if (self.budget is not None and self.budget.exhausted("retry")
                and not self._infra_exempt(task_id)
                and task["status"] in ("failed", "changes_requested")):
            self.session_allocator.transition_task_guarded(task_id, "blocked", actor_type="dispatcher",
                                   payload={"blocked_reason":
                                            "retry_budget_exhausted"})
            self.notify(f"⛔ 任务 {task_id[:8]} 重试预算耗尽，停止自动返工"
                        f"转 blocked 等人工（现场保留）")
            return
        latest = self.L.latest_attempt(task_id)
        # Preserve this rejection before any cap check: otherwise a new G1
        # rejection never reaches the worker and stale empty_delivery text wins.
        if task["status"] == "changes_requested" and latest:
            latest_feedback = self.L.conn.execute(
                "SELECT 1 FROM artifacts WHERE task_id=? AND attempt_id=?"
                " AND kind='rework_feedback' LIMIT 1",
                (task_id, latest["attempt_id"])).fetchone()
            if not latest_feedback:
                self._record_rework_feedback(task_id, latest)
        if latest and latest["status"] not in TERMINAL_ATTEMPT_STATES:
            from .session_policy import Decision
            allocation = self.session_allocator.ensure_session(task, latest, operation="inspect")
            if allocation.decision in (Decision.BLOCK, Decision.RECONCILE):
                # 非终态 attempt 仍占着会话槽，暂不能返工；但必须可见——写一次
                # 事件（幂等去重防每 tick 刷屏）+ 通知，绝不静默吞掉
                self._record_rework_skip(task_id, latest, allocation.reason_code
                                         or allocation.decision.value)
                return
            if latest["status"] in ("created", "launching", "running", "suspected", "lost",
                                    "cancel_requested"):
                return
        # FIX-20261121-10：stale（人工召回/清障杀掉的尸体 attempt）不计入上限——
        # 否则昨夜churn产生的stale会把 n_attempts 顶穿 max_attempts，任务永久
        # 卡死无法重派（P0-2 9次attempt绝大多数stale实证）。
        # 2026-12-04：基础设施故障（额度耗尽/网关限流/桥不可达）的 attempt
        # 同样不计入上限——否则网关 429 一轮就能把 3 次预算烧光，任务永远
        # blocked，而"修额度分类"的任务本身也烧在其中（死锁实证）。
        from .recovery import infra_attempt_ids, execution_direction_attempt_ids
        _infra = infra_attempt_ids(self.L.conn)
        # DRIFT-CLASS-20261215：合同执行方向错误（dir_drift/origin_drift）不算
        # 能力/环境失败——烧 attempt 预算会形成「返工→又扣满→blocked」死循环。
        # 与 INFRA_CLASSES 语义不同：不进挂起/退避，只从 max_attempts 封顶排除；
        # reworks 上限（空交付返工次数）另行计算，仍封顶防无限循环。
        _exec_dir = execution_direction_attempt_ids(self.L.conn)
        # 总预算闸（2026-12-06 防无限自愈）：task 级真实执行次数（含 infra/
        # exec_dir 豁免的全部 attempt）封顶，到顶即 blocked 转人工，绝不无限重派。
        # 顺序：总预算闸 → 指纹熔断 → 原 max_attempts / max_reworks。
        from .observability import write_event
        # BUDGET-AMENDMENT (2026-12-18): total-dispatch budget = base
        # max_dispatches plus the step per valid task.budget_amended event
        # (an amendment counts only when its payload contract_hash equals the
        # task current contract_hash). Actual attempts are never deleted or
        # zeroed; breaking through the budget only happens via explicit,
        # auditable amendments.
        base = int(contract.get("max_dispatches", 8))
        step = int(contract.get("budget_amendment_step", 4))
        chash = task.get("contract_hash") or ""
        n_amend = 0
        for r in self.L.conn.execute(
                "SELECT payload_json FROM events WHERE aggregate_type='task'"
                " AND aggregate_id=? AND event_type='task.budget_amended'",
                (task_id,)).fetchall():
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            pch = payload.get("contract_hash") or ""
            if pch and pch == chash:
                n_amend += 1
        effective_max = base + n_amend * step
        n_all = self.L.conn.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=? AND status != 'stale'",
            (task_id,)).fetchone()["c"]
        if n_all >= effective_max:
            self.session_allocator.transition_task_guarded(
                task_id, "blocked", actor_type="dispatcher",
                payload={"blocked_reason": "dispatch_budget_exhausted",
                         "n_dispatches": n_all, "max_dispatches": base,
                         "effective_max": effective_max})
            write_event(self.L.conn, event_type="task.budget_exhausted",
                        aggregate_type="task", aggregate_id=task_id,
                        actor_type="dispatcher", actor_id="retry_manager",
                        idempotency_key=f"budget_exhausted:{task_id}",
                        payload={"n_dispatches": n_all,
                                 "max_dispatches": base,
                                 "effective_max": effective_max})
            self.notify(f"⛔ 任务 {task_id[:8]} 总派单预算达上限 {effective_max}"
                        f"（已执行 {n_all}），停止自动重派转 blocked 等人工")
            return
        # 同指纹熔断（2026-12-06）：最新 attempt 的失败指纹在更早 attempt 已
        # 出现 ≥1 次 → 同因反复，自动重派无意义，直接 blocked 转人工。infra
        # 豁免（quota/provider/bridge）attempt 不参与熔断——其由 recovery 挂起
        # 窗口处理，不是确定性反复。指纹取不到时退化 (gate, failure_class) 键，
        # 别跳过熔断。
        latest = self.L.latest_attempt(task_id) or {}
        keys_by_attempt = self._task_failure_keys(task_id, _infra)
        latest_keys = keys_by_attempt.get(latest.get("attempt_id"), set())
        seen_earlier = set()
        for aid, keys in keys_by_attempt.items():
            if aid != latest.get("attempt_id"):
                seen_earlier |= keys
        dup = latest_keys & seen_earlier
        if dup:
            dup_key = next(iter(dup))
            fp = next((k[1] for k in latest_keys if k[0] == "fp"),
                      dup_key[1])
            self.session_allocator.transition_task_guarded(
                task_id, "blocked", actor_type="dispatcher",
                payload={"blocked_reason": "repeated_failure_fingerprint",
                         "fingerprint": fp})
            write_event(self.L.conn, event_type="task.repeated_failure_blocked",
                        aggregate_type="task", aggregate_id=task_id,
                        actor_type="dispatcher", actor_id="retry_manager",
                        idempotency_key=f"repeated_failure:{task_id}:{fp}",
                        payload={"fingerprint": fp,
                                 "attempt_id": latest.get("attempt_id")})
            self.notify(f"⛔ 任务 {task_id[:8]} 失败指纹 {fp} 已重复出现"
                        f"（同因反复），停止自动重派转 blocked 等人工")
            return
        _rows = self.L.conn.execute(
            "SELECT attempt_id FROM attempts WHERE task_id=? AND status != 'stale'",
            (task_id,)).fetchall()
        n_attempts = sum(1 for r in _rows
                         if r["attempt_id"] not in _infra
                         and r["attempt_id"] not in _exec_dir)
        max_attempts = int(contract.get("max_attempts", 3))
        if n_attempts >= max_attempts:
            self.session_allocator.transition_task_guarded(task_id, "blocked", actor_type="dispatcher",
                                   payload={"blocked_reason": "attempts_exhausted"})
            self.notify(f"⛔ 任务 {task_id[:8]} attempt 达上限 {max_attempts}，"
                        f"转 blocked 等人工")
            return
        from .recovery import EXECUTION_DIRECTION_CLASSES
        _latest_att = self.L.latest_attempt(task_id)
        _latest_is_exec_dir = bool(_latest_att and self.L.conn.execute(
            "SELECT 1 FROM failure_records WHERE attempt_id=? AND failure_class IN"
            " (?,?)", (_latest_att["attempt_id"],) + EXECUTION_DIRECTION_CLASSES)
            .fetchone())
        # 返工上限：changes_requested（门禁/人工返工）与 dir_drift/origin_drift
        # （方向错返工）都计入 reworks 并封顶——方向错不烧 attempt 预算但返工
        # 次数仍封顶，防空交付死循环。
        if task["status"] == "changes_requested" or _latest_is_exec_dir:
            reworks = self.L.conn.execute(
                "SELECT COUNT(*) c FROM attempts WHERE task_id=? AND"
                " supersedes_attempt_id IS NOT NULL", (task_id,)).fetchone()["c"]
            max_reworks = int(contract.get("max_reworks", 2))
            if reworks >= max_reworks:
                self.session_allocator.transition_task_guarded(
                    task_id, "blocked", actor_type="dispatcher",
                    payload={"blocked_reason": "reworks_exhausted"})
                self.notify(f"⛔ 任务 {task_id[:8]} 自动返工达上限 {max_reworks}，"
                            f"转 blocked 等人工（附评审意见）")
                return
        # changes_requested → dispatched（状态机法定返工路径，派单器直接接）；
        # failed(retryable) → pending 走常规派单扫描
        st = self.L.get_task(task_id)["status"]
        if st == "changes_requested":
            self.session_allocator.transition_task_guarded(task_id, "dispatched", actor_type="dispatcher")
        elif st == "failed":
            self.session_allocator.transition_task_guarded(task_id, "pending", actor_type="dispatcher")

    def _record_rework_skip(self, task_id: str, latest: dict, reason: str) -> None:
        """返工被跳过的可见化：事件幂等键按 task+attempt 状态去重，首次写事件并通知一次。"""
        from .observability import write_event
        key = f"rework_skip:{task_id}:{latest['attempt_id']}:{latest['status']}"
        event_id = write_event(
            self.L.conn, event_type="task.rework_skipped",
            aggregate_type="task", aggregate_id=task_id,
            actor_type="dispatcher", actor_id="retry_manager",
            idempotency_key=key,
            payload={"attempt_id": latest["attempt_id"], "attempt_status": latest["status"],
                     "reason_code": reason})
        if event_id:
            self.notify(f"⏸ 任务 {task_id[:8]} 暂缓自动返工：attempt {latest['attempt_id'][:8]}"
                        f" 非终态（{latest['status']}）且会话分配 {reason}；"
                        f"等监控收敛后续派")

    def _record_rework_feedback(self, task_id: str, latest: dict) -> None:
        """上轮拒因 → artifacts（新 attempt 派单时注入 prompt）。

        来源三件套（2026-11-25 c0a5729f 三轮返工实证：工人从未收到 owner
        拒因，只因本函数原先只采集 gate 校验失败）：
        1) gate 校验失败（validations，既有行为）
        2) 本 attempt 关联 MR 的二审拒因（merge_decisions：owner_reject
           全收；llm_g15_judge 仅收 verdict=REJECT）
        3) 人工 task 打回拒因（最近一条 task.changes_requested 事件的
           payload.reason）"""
        comments = []
        for v in self.L.conn.execute(
                "SELECT gate, status, evidence_json FROM validations"
                " WHERE attempt_id=? AND status IN ('failed','error')"
                " ORDER BY created_at DESC", (latest["attempt_id"],)):
            ev = json.loads(v["evidence_json"] or "{}")
            comments.append(f"[{v['gate']} {v['status']}] "
                            + (ev.get("output_tail") or "")[-600:])
        try:
            decision_rows = self.L.conn.execute(
                "SELECT md.decision, md.evidence FROM merge_decisions md"
                " JOIN merge_requests mr ON mr.merge_request_id="
                "    md.merge_request_id"
                " WHERE mr.attempt_id=? AND md.decision IN"
                " ('owner_reject','llm_g15_judge')"
                " ORDER BY md.created_at DESC", (latest["attempt_id"],))
        except sqlite3.OperationalError:
            decision_rows = []  # 旧库无 merge 管道 schema（ensure_pipeline_schema 未跑）
        for d in decision_rows:
            ev = json.loads(d["evidence"] or "{}")
            if d["decision"] == "llm_g15_judge" and ev.get("verdict") != "REJECT":
                continue
            reason = (ev.get("reason") or "").strip()
            if reason:
                # REWORK-REASON-FULL（2026-12-10，owner 要求）：owner 的打回理由
                # 全文投递给工人，不再做 4000 字压缩。原 `reason[-1200:]` 只留尾部
                # （MR 8557eb5b 实测 3195 字理由里结论在头、返工路径在中段全丢）；
                # 改头尾保留后仍要截 4000，owner 明确反对。桥侧投递走 stdin/JSON，
                # 无长度限制，长理由只是多花 token——正确性优先。
                # 仅保留病态输入护栏：超过 REASON_HARD_LIMIT 才截断并显式标注。
                limit = (REASON_HARD_LIMIT if d["decision"] == "owner_reject"
                         else LLM_JUDGE_REASON_LIMIT)
                if len(reason) > limit:
                    reason = (reason[:limit]
                              + f"\n\n……（理由超过 {limit} 字符护栏，已截断；"
                              "完整版在 merge_decisions.decision=owner_reject）")
                comments.append(f"[{d['decision']}] " + reason)
        row = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.changes_requested'"
            " ORDER BY recorded_at DESC LIMIT 1", (task_id,)).fetchone()
        if row:
            reason = (json.loads(row["payload_json"] or "{}").get("reason")
                      or "").strip()
            if reason:
                # task.changes_requested 事件里的 reason 与 owner_reject 同源
                # （人工/接口写下的整段返工指令），同样全文投递。
                if len(reason) > REASON_HARD_LIMIT:
                    reason = reason[:REASON_HARD_LIMIT] + (
                        f"\n\n……（理由超过 {REASON_HARD_LIMIT} 字符护栏，"
                        "已截断）……")
                comments.append("[task_reject] " + reason)
        if not comments:
            return
        self.L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
            " uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, task_id, latest["attempt_id"], "rework_feedback",
             "", json.dumps({"comments": comments}, ensure_ascii=False), _iso()))

    def rework_prompt_extra(self, task_id: str) -> str:
        row = self.L.conn.execute(
            "SELECT meta_json FROM artifacts WHERE task_id=? AND"
            " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1",
            (task_id,)).fetchone()
        parts = []
        if row:
            comments = json.loads(row["meta_json"]).get("comments", [])
            parts.append("\n\n上轮验收未过，请按以下意见返工"
                         "（不要重复已通过的改动）：\n" + "\n".join(comments))
        # FIX-NOTE-REPLAY：把最近一次人工重派附言带回工人 prompt。
        # 只取最近一条：旧 note 描述的现场可能早已不成立，堆叠会误导。
        note = self.last_redispatch_note(task_id)
        if note:
            parts.append("\n\n【人工重派指令·优先执行】\n" + note)
        return "".join(parts)

    def last_redispatch_note(self, task_id: str) -> str:
        """最近一次人工 redispatch/takeover 附带的操作指令（无则空串）。"""
        row = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? AND"
            " event_type IN ('task.redispatched','task.takeover')"
            " ORDER BY occurred_at DESC, rowid DESC LIMIT 1",
            (task_id,)).fetchone()
        if row is None:
            return ""
        try:
            return (json.loads(row["payload_json"] or "{}").get("note") or "").strip()
        except (json.JSONDecodeError, TypeError):
            return ""

    # ---------- Cancel 协议 ----------
    def cancel_task(self, task_id: str, *, reason: str = "user_request",
                    actor: str = "human") -> str:
        """Task 取消：运行中先走 attempt cancel 协议，确认后才标 cancelled。"""
        task = self.L.get_task(task_id)
        if not task:
            raise KeyError(task_id)
        st = task["status"]
        if st in ("merged", "cancelled", "superseded"):
            return st
        if st in ("dispatched", "running", "reviewing"):
            # reviewing：attempt 多已完成，无活跃需中断，走同一确认路径
            self.session_allocator.transition_task_guarded(task_id, "cancel_requested",
                                   actor_type=actor, payload={"cancel_reason": reason})
            for a in self.L.conn.execute(
                    "SELECT attempt_id FROM attempts WHERE task_id=?"
                    " AND status IN ('running','launching','suspected')",
                    (task_id,)):
                self.cancel_attempt(a["attempt_id"], reason=reason, actor=actor)
            # 全部 attempt 确认取消后才完成 Task 取消（七步协议的落点）
            if self.L.get_task(task_id)["status"] == "cancel_requested":
                self.session_allocator.transition_task_guarded(task_id, "cancelled", actor_type=actor,
                                       payload={"cancel_reason": reason})
            self._cascade_cleanup(task_id, reason=reason, actor=actor)
            return self.L.get_task(task_id)["status"]
        # 未派出/阻塞/失败/待返工：直接取消
        self.session_allocator.transition_task_guarded(task_id, "cancelled", actor_type=actor,
                               payload={"cancel_reason": reason})
        self._cascade_cleanup(task_id, reason=reason, actor=actor)
        return "cancelled"

    # ---------- 取消级联清理（2026-12-05 backlog/cancel-cascade-cleanup） ----------
    def cancel_cascade(self, task_id: str, *, reason: str = "user_request",
                       actor: str = "human") -> None:
        """级联清理公开入口：无桥实例（app 进程直连库）也能执行 MR revoke /
        rework_feedback 清理 / 审计；桥侧停会话仅在有 bridge 时生效。"""
        self._cascade_cleanup(task_id, reason=reason, actor=actor)

    def _cascade_cleanup(self, task_id: str, *, reason: str, actor: str) -> None:
        """cancel 后级联：停会话（桥侧 :delete）→ revoke open/approved MR
        → 清 rework_feedback → 幂等审计事件。逐项 try/except 隔离：
        单项失败不阻断其余清理与任务取消本身；全部动作写 events 留痕。
        inbox 卡无显式清理——投影随任务终态（TERMINAL_TASK_STATES 过滤）
        自然消失。"""
        from .observability import write_event
        stopped = self._stop_attempt_sessions(task_id)
        revoked = self._revoke_task_mrs(task_id)
        cur = self.L.conn.execute(
            "DELETE FROM artifacts WHERE task_id=? AND kind='rework_feedback'",
            (task_id,))
        cleared = max(cur.rowcount or 0, 0)
        write_event(
            self.L.conn, event_type="task.cancel_cascade",
            aggregate_type="task", aggregate_id=task_id,
            actor_type="dispatcher", actor_id=f"retry_manager:{actor}",
            idempotency_key=f"cancel_cascade:{task_id}",
            payload={"reason": reason, "sessions_stopped": stopped,
                     "mrs_revoked": revoked, "rework_feedback_cleared": cleared})
        if stopped or revoked or cleared:
            self.notify(f"🧹 任务 {task_id[:8]} 取消级联清理：停会话 {stopped}，"
                        f"revoke MR {revoked}，清返工反馈 {cleared} 条")

    def _stop_attempt_sessions(self, task_id: str) -> int:
        """在途 attempt 的桥侧会话 :delete（cancel 协议 abort 之外兜底，
        防僵尸会话占活跃位）。幂等：会话已不存在时桥返回错误仅忽略。"""
        stopped = 0
        for a in self.L.conn.execute(
                "SELECT attempt_id, session_key, host_id FROM attempts"
                " WHERE task_id=? AND session_key != ''", (task_id,)).fetchall():
            bridge = self.bridges.get(a["host_id"] or "")
            if bridge is None:
                continue
            try:
                bridge.delete_session(a["session_key"])
                stopped += 1
            except Exception as e:
                write_event(
                    self.L.conn, event_type="task.cancel_session_stop_failed",
                    aggregate_type="task", aggregate_id=task_id,
                    actor_type="dispatcher", actor_id="retry_manager",
                    idempotency_key=f"cancel_sess_fail:{a['attempt_id']}",
                    payload={"attempt_id": a["attempt_id"],
                             "session_key": a["session_key"],
                             "error": str(e)[:300]})
        return stopped

    def _revoke_task_mrs(self, task_id: str) -> int:
        """该任务 open/approved 状态的 MR 全部 revoke（含合并管道在途的
        approved——取消后合并执行必须停止）。"""
        revoked = 0
        from .observability import write_event
        rows = self.L.conn.execute(
            "SELECT merge_request_id FROM merge_requests"
            " WHERE task_id=? AND status IN ('open','approved')",
            (task_id,)).fetchall()
        for r in rows:
            self.L.conn.execute(
                "UPDATE merge_requests SET status='revoked', updated_at=?"
                " WHERE merge_request_id=? AND status IN ('open','approved')",
                (_iso(), r["merge_request_id"]))
            write_event(
                self.L.conn, event_type="mr.cancel_cascade_revoked",
                aggregate_type="task", aggregate_id=task_id,
                actor_type="dispatcher", actor_id="retry_manager",
                idempotency_key=f"cancel_mr_revoke:{r['merge_request_id']}",
                payload={"merge_request_id": r["merge_request_id"]})
            revoked += 1
        return revoked

    def mark_upstream_resolved(self, task_id: str, *, reason: str = "",
                               actor: str = "human") -> bool:
        """标记任务「上游已解决」：owner 直修直合 main 后调用，自动返工
        循环立即停止（_maybe_rework 顶部短路）。幂等：重复标记只写一次。
        返回 True=本次首次标记；False=此前已标记过。"""
        from .observability import write_event
        event_id = write_event(
            self.L.conn, event_type="task.upstream_resolved",
            aggregate_type="task", aggregate_id=task_id,
            actor_type="human", actor_id=actor,
            idempotency_key=f"upstream_resolved:{task_id}",
            payload={"reason": reason})
        if event_id:
            self.notify(f"✅ 任务 {task_id[:8]} 已标记上游已解决，"
                        f"停止自动返工（reason: {reason or 'unspecified'}）")
        return event_id is not None

    def upstream_resolved(self, task_id: str) -> bool:
        row = self.L.conn.execute(
            "SELECT 1 FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.upstream_resolved'"
            " LIMIT 1", (task_id,)).fetchone()
        return row is not None

    def cancel_attempt(self, attempt_id: str, *, reason: str = "user_request",
                       actor: str = "human",
                       confirm_timeout_s: int = 25) -> str:
        """Attempt 取消七步的 v1：协议中断 + 前台确认 + 安全检查 + 成果保护。"""
        att = self.L.get_attempt(attempt_id)
        if att["status"] in ("cancelled", "completed", "stale",
                             "cancelled_with_recovery_required"):
            return att["status"]
        aid, sid, host = attempt_id, att["session_key"], att["host_id"]
        self.session_allocator.transition_attempt_guarded(aid, "cancel_requested", actor_type=actor,
                                  payload={"reason": reason})
        bridge = self.bridges.get(host or "")
        if bridge and sid:
            try:
                bridge.abort(sid)          # 协议级中断（bridge :abort）
            except Exception as e:
                self.notify(f"⚠️ attempt {aid[:8]} abort 未确认: {e}（继续安全流程）")
            t0 = time.time()
            stopped = False
            while time.time() - t0 < confirm_timeout_s:
                try:
                    if not bridge.busy(sid):
                        stopped = True
                        break
                except Exception:
                    stopped = True         # 会话查询失败视为已不可达，走安全检查
                    break
                time.sleep(2)
        # 安全检查 + 成果保护（无论前台确认与否）
        quarantine = self._safety_check(att, reason)
        if quarantine:
            self.session_allocator.transition_attempt_guarded(
                aid, "cancelled_with_recovery_required", actor_type="system",
                payload={"reason": reason})
            self.notify(f"🚨 attempt {aid[:8]} 取消后 worktree 异常，已隔离：\n"
                        f"{quarantine}\n保留现场，绝不自动清理，等人工")
            return "cancelled_with_recovery_required"
        self.session_allocator.transition_attempt_guarded(aid, "cancelled", actor_type=actor,
                                  payload={"reason": reason})
        return "cancelled"

    def _safety_check(self, att: dict, reason: str) -> str:
        """返回异常描述（→ quarantine）；空串 = 安全。snapshot 入 artifacts。"""
        wt = self._wt_path(att)
        if not wt or not self.ssh:
            return ""
        try:
            rc, out = self.ssh(att["host_id"] or "",
                               f"cd {wt} && git status --porcelain=v2 --branch"
                               f" 2>&1 | head -8; ls .git/index.lock 2>/dev/null;"
                               f" git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1"
                               f" && echo MID-MERGE")
        except Exception as e:
            return f"安全检查不可执行: {e}"
        anomalies = []
        if rc != 0:
            anomalies.append(f"git status rc={rc}")
        if "index.lock" in out:
            anomalies.append("index.lock 残留")
        if "MID-MERGE" in out:
            anomalies.append("处于 merge 中途")
        # 成果保护：快照入 artifacts（取消后也可审计/恢复）
        self.L.conn.execute(
            "INSERT INTO artifacts (artifact_id, attempt_id, kind, uri,"
            " meta_json, created_at) VALUES (?,?,?,?,?,?)",
            (uuid.uuid4().hex, att["attempt_id"], "cancel_safety_snapshot",
             wt, json.dumps({"reason": reason, "status_tail": out[-1500:]},
                            ensure_ascii=False), _iso()))
        if anomalies:
            try:
                why = "; ".join(anomalies)
                self.ssh(att["host_id"] or "",
                         f"echo 'quarantined: {why}' > {wt}/.ledger-quarantine")
            except Exception:
                pass
            return "; ".join(anomalies)
        return ""

    def _wt_path(self, att: dict) -> str:
        if att.get("workspace_id"):
            bridge = self.bridges.get(att["host_id"] or "")
            if bridge:
                try:
                    wt = bridge.get_worktree(att["session_key"])
                    return wt.get("path") or ""
                except Exception:
                    pass
        return ""
