"""R4 三态分流：launching 超时清扫（attempt 僵尸占活跃位根治）。

背景（backlog/allocator-silent-hang.md R4 + 2026-11-24 ac2d0474 实证）：
attempt 超时清扫只覆盖 running（monitor.py tick 的 WHERE status='running'），
launching 态超时无人收尸 → 僵尸永久占用 uq_task_active_attempt 活跃位，
任务永不重派。

ChatGPT 评审警示：launching 超时 ≠ worker 未创建——交付请求可能已发出、
worker 可能已建，盲目重派会造成重复执行。所以按确定性时间戳三态分流
（判定依据禁用 updated_at：任何触碰都刷新它，无法表达"交付请求是否确已
发出"的语义）：

- 态一（未发出）：delivery_submitted_at IS NULL（交付请求确定未发）→ 安全转
  failed + 联动 R1 清孤儿 turn（不得留 failed attempt + SUBMITTED turn
  组合，否则 REUSE 路径被 TURN_RESULT_UNCONFIRMED 卡死）→ 释放活跃位，
  任务 dispatched/running → failed，retry.tick 的 failed(retryable) 分支
  把任务回 pending 正常重派（attempt_timeout 在 RETRYABLE_REASONS 内）。
- 态二（已发、结果未知）：delivery_submitted_at NOT NULL 且会话状态未确认
  （无绑定，或绑定仍 ALLOCATING/UNKNOWN/SUSPECT/QUARANTINED）→ 转对账流：
  把绑定推进 UNKNOWN 交给 reconciler 探针先查 worker/session 是否存在，
  禁止盲目重派（防重复执行）。探针终态确认不可恢复后由 reconciler 正常
  终结释放（其 _has_active_attempt 红线会等 attempt 先落终态——本清扫
  本身就是那个落点）。
- 态三（已创建、确认丢失）：delivery_submitted_at NOT NULL 且绑定 ACTIVE、
  attempt 已有 session_key（创建成功证据齐全，只是确认回执丢失）→ 恢复
  session 绑定继续状态转换：attempt launching→running（bind_attempt 幂等
  短路），任务 dispatched/running 保持，recover() 的完成事件丢失恢复分支
  自然收卷。

幂等：同一 attempt 只落点一次（状态机天然保证——终态后不再命中扫描），
turn 清理走 complete_turn 幂等。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .session_policy import SessionState

DEFAULT_LAUNCH_TIMEOUT_MIN = 15


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class LaunchTriage:
    """Dispatcher tick 挂载的 launching 超时三态分流器。"""

    def __init__(self, ledger, bridges, session_allocator, notify=None, *,
                 timeout_minutes: int = DEFAULT_LAUNCH_TIMEOUT_MIN):
        self.ledger = ledger
        self.bridges = bridges
        self.session_allocator = session_allocator
        self.notify = notify or (lambda text: None)
        self.timeout = timedelta(minutes=timeout_minutes)

    # ---------- 主入口 ----------
    def sweep(self) -> dict:
        """扫描 launching 超时 attempt，三态分流落点；返回动作计数。"""
        actions = {"released": 0, "reconciled": 0, "rebound": 0}
        cutoff = (_now() - self.timeout).isoformat()
        rows = self.ledger.conn.execute(
            # 判定基准禁用 updated_at：created_at 是 attempt born 时刻，之后
            # 无人触碰（launching 段不续租、不快照），单调可靠
            "SELECT * FROM attempts WHERE status='launching' AND created_at <= ?",
            (cutoff,)).fetchall()
        for row in rows:
            try:
                self._triage_one(dict(row), actions)
            except Exception as error:  # 单 attempt 失败绝不冒泡杀 tick
                self.notify(f"⚠️ launching 三态分流落点失败 {row['attempt_id'][:8]}: {error}")
        if any(actions.values()):
            self.notify("🧹 launching 三态分流: "
                        + __import__("json").dumps(actions, ensure_ascii=False))
        return actions

    # ---------- 单 attempt 决策 ----------
    def _triage_one(self, att: dict, actions: dict) -> None:
        if att["delivery_submitted_at"]:
            self._triage_submitted(att, actions)
        else:
            self._release_unsent(att, actions)

    # 态一：交付请求确定未发 → 安全转 failed，释放活跃位，允许重派
    # （终态转换经统一 _transition 落点：未确认 turn 同事务 ABANDONED，孤儿
    # turn 不再把 REUSE 卡死在 TURN_RESULT_UNCONFIRMED——R1 根治）
    def _release_unsent(self, att: dict, actions: dict) -> None:
        aid = att["attempt_id"]
        self.ledger.transition_attempt(
            aid, "failed", actor_type="system", actor_id="launch_triage",
            event_type="attempt.launch_unsent_failed",
            payload={"reason": "launch_timeout_unsent",
                     "launch_started_at": att["launch_started_at"],
                     "note": "交付请求未发出：释放活跃位，允许重派"})
        self.ledger.conn.execute(
            "UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
            ("launch_timeout_unsent: delivery request never submitted", aid))
        tid = att["task_id"]
        task = self.ledger.get_task(tid)
        # 任务同步落 failed：当前状态机 dispatched 无 →pending 直边，而
        # retry.tick 的 failed(retryable) 分支会把任务回 pending 正常重派
        # （attempt_timeout 在 RETRYABLE_REASONS 内）。blocked/cancelled 等
        # 人工态不动，只清 attempt 僵尸。
        if task and task["status"] in ("dispatched", "running"):
            self.ledger.transition_task(
                tid, "failed", actor_type="system", actor_id="launch_triage",
                event_type="task.launch_unsent_failed",
                payload={"reason": "attempt_timeout", "attempt_id": aid,
                         "note": "launching 超时交付未发：任务落 failed，"
                                 "retry.tick 回 pending 允许重派"})
        actions["released"] += 1
        self.notify(f"🧹 attempt {aid[:8]}（task {tid[:8]}）launching 超时且"
                    f"交付请求未发：转 failed 释放活跃位，任务交 retry 重派")

    # 态二/态三：交付请求已发出（结果未知 vs 确认丢失）
    def _triage_submitted(self, att: dict, actions: dict) -> None:
        binding = self._binding_of(att)
        state = binding.get("state", "")
        if (binding and state == SessionState.ACTIVE.value
                and att.get("session_key")):
            self._rebind_confirmed(att, binding, actions)
        else:
            self._route_to_reconcile(att, binding, actions)

    # 态二：已发但结果未知 → 转对账流（reconciler 探针查 worker/session），
    # 禁止盲目重派——worker 可能真活着，重派 = 同一会话/同任务双执行
    def _route_to_reconcile(self, att: dict, binding: dict, actions: dict) -> None:
        aid = att["attempt_id"]
        if binding and binding.get("state") == SessionState.ACTIVE.value:
            # 绑定仍 ACTIVE（probe 尚未定性）：保持 launching 让对账流继续查，
            # 下次清扫再分流——不转 running（执行未确认），不重派（结果未知）
            actions.setdefault("pending", 0)
            actions["pending"] += 1
            return
        if binding and binding.get("state") in (
                SessionState.SUSPECT.value, SessionState.UNKNOWN.value,
                SessionState.QUARANTINED.value):
            # 已在 reconciler 扫描集：探针按既有退避查 worker/session 是否存在，
            # 终态确认不可恢复后由 reconciler 正常终结释放
            actions["reconciled"] += 1
            return
        if binding and binding.get("state") == SessionState.RELEASED.value:
            # 绑定已释放但 attempt 卡 launching（release 会把活跃 attempt 转
            # stale，此处是异常残留）：安全转 stale（release 语义保持），未确认
            # turn 由终态清扫自动 ABANDONED，交 G15-LLM-A 重交付检测复活有提交的
            self.ledger.transition_attempt(
                aid, "stale", actor_type="system", actor_id="launch_triage",
                event_type="attempt.launch_orphan_staled",
                payload={"reason": "binding_released_but_launching",
                         "binding_id": binding.get("id")})
            actions["stale"] = actions.get("stale", 0) + 1
            self.notify(f"🧹 attempt {aid[:8]}（task {att['task_id'][:8]}）"
                        f"绑定已释放但 launching 残留：转 stale（孤儿 turn 已 ABANDONED），"
                        f"交重交付检测")
            return
        # 无绑定或 ALLOCATING/TERMINATING：推进 UNKNOWN 交给 reconciler 探针
        if binding and binding.get("state") == SessionState.ALLOCATING.value:
            if binding.get("create_lease_until") and _parse(
                    binding["create_lease_until"]) is not None \
                    and binding["create_lease_until"] > _now().isoformat():
                # 创建租约仍有效：可能正在建，保持 launching 等下轮
                actions.setdefault("pending", 0)
                actions["pending"] += 1
                return
            self.session_allocator.repository.transition(
                binding["id"], SessionState.UNKNOWN,
                expected_state=binding["state"],
                expected_version=binding["version"],
                event_type="session.create_unknown",
                payload={"evidence": {"reason": "LAUNCH_TIMEOUT_DELIVERY_SUBMITTED",
                         "attempt_id": aid}})
        elif not binding:
            # 极端残留：attempt 有绑定外键但行缺失/无绑定——对账无从查起，
            # 按态一安全释放（交付去向无从证实，但绑定都不在，重派无重复执行风险）
            self._release_unsent(att, actions)
            return
        actions["reconciled"] += 1
        self.notify(f"🔎 attempt {aid[:8]}（task {att['task_id'][:8]}）交付已发出"
                    f"但结果未知：转对账流由 reconciler 探针查 worker/session，"
                    f"禁止盲目重派")

    # 态三：已确认创建成功（确认丢失）→ 恢复 session 绑定继续状态转换
    def _rebind_confirmed(self, att: dict, binding: dict, actions: dict) -> None:
        aid = att["attempt_id"]
        fresh = self.ledger.get_attempt(aid)
        if fresh["status"] == "running":
            # 已被其它路径（recover 完成恢复/retry 重派）推进：幂等短路
            actions["rebound"] += 1
            return
        # bind_attempt 幂等短路：attempt 已绑同会话时直接返回 False 无副作用。
        # 注意 bind_attempt 自己会推进 launching→running（合法迁移），此后
        # 绝不可再 transition running→running（非法）——先刷新状态再决定
        self.session_allocator.repository.bind_attempt(
            binding["id"], aid, reused=True)
        if self.ledger.get_attempt(aid)["status"] != "running":
            self.ledger.transition_attempt(
                aid, "running", actor_type="system", actor_id="launch_triage",
                event_type="attempt.launch_confirmed",
                payload={"reason": "launch_timeout_but_session_confirmed",
                         "session_key": att["session_key"],
                         "note": "创建成功确认丢失：恢复绑定继续状态转换，"
                                 "recover() 完成事件丢失恢复分支自然收卷"})
        actions["rebound"] += 1
        self.notify(f"🔁 attempt {aid[:8]}（task {att['task_id'][:8]}）launching 超时"
                    f"但会话 {att['session_key'][:12]} 确认存在：恢复绑定转 running"
                    f"继续状态转换")

    # ---------- 工具 ----------
    def _binding_of(self, att: dict) -> dict:
        bid = att.get("session_binding_id")
        if not bid:
            return {}
        return self.session_allocator.repository.get(bid) or {}

    # R1 联动（allocator-harden-02 根治版）：attempt 终态转换已统一在
    # core._transition 落点做同事务清扫（SUBMITTED/REQUESTED → ABANDONED），
    # 不再在此回退清 COMPLETED——严禁伪造完成，UNKNOWN 保留对账。
