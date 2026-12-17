"""P2 统一 Recovery Controller（execution-lifecycle 二期，backlog/p2-recovery-controller.md）。

收敛一期散落的恢复逻辑为单一入口：

- 单一恢复出口：monitor 的 steering 唤醒（silent 判死前诊断）与 dispatcher 的
  意图续接（continue-nudge）统一转调 `recover()`；同一 attempt 同时只允许一个
  在途恢复动作（recovery_actions 表部分唯一索引 + recovery_id 幂等键，
  recovery_id = sha256(attempt_id + 触发原因 + 代次)）。
- 等待四分类状态机：WAIT_MACHINE（工具/长命令，宽限不催）/ WAIT_HUMAN
  （审批/输入，不催，写 inbox 可见性事件）/ WAIT_EXTERNAL（网络/上游，重试预算）/
  YIELDED（工人主动让出，可安全接管续跑）；UNKNOWN 进有限诊断。attempts 新增
  wait_kind 字段，`tick_attempt()` 按分类采取不同策略。
- 恢复预算：每 attempt 每触发类别限 RECOVERY_BUDGET（默认 3）次，预算计数持久化
  在 recovery_actions（不随新 turn/session 重置）；超限升级 task=blocked 并写
  审计事件 recovery.budget_exhausted，防唤醒风暴烧钱。
- 结果接管重水合：会话死（session_info 不可达/报死）但分支已有新提交时，不走
  判死，走 takeover_and_rehydrate()：以交付物为准重建 attempt 结果（转
  completed 走门禁），写事件 recovery_takeover。

幂等/互斥红线：
- 重复触发（同 attempt 同原因同代次）直接返回在途记录，不双发 prompt；
- 同 attempt 存在非终态恢复动作时，任何新触发类别一律挂起为 superseded 观察，
  由在途动作独占执行权（防 steering 唤醒与意图续接双恢复竞争）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone

RECOVERY_CONTROLLER_VERSION = "recovery-controller-p2-v1"

# ---- 等待四分类（attempts.wait_kind） ----
WAIT_MACHINE = "WAIT_MACHINE"     # 工具执行/长命令：宽限，不催
WAIT_HUMAN = "WAIT_HUMAN"         # 审批/输入：绝不催，inbox 可见
WAIT_EXTERNAL = "WAIT_EXTERNAL"   # 网络/上游：重试预算
YIELDED = "YIELDED"               # 工人主动让出：可安全接管续跑
WAIT_UNKNOWN = "UNKNOWN"          # 未知：有限诊断
WAIT_KINDS = (WAIT_MACHINE, WAIT_HUMAN, WAIT_EXTERNAL, YIELDED, WAIT_UNKNOWN)

# ---- 触发类别 ----
TRIGGER_STEERING_WAKE = "steering_wake"       # 原 monitor silent 唤醒
TRIGGER_CONTINUE_NUDGE = "continue_nudge"     # 原 dispatcher 意图续接
TRIGGER_WAIT_EXTERNAL = "wait_external"       # WAIT_EXTERNAL 重试
TRIGGER_TAKEOVER = "recovery_takeover"        # 死会话结果接管
TRIGGER_KINDS = (TRIGGER_STEERING_WAKE, TRIGGER_CONTINUE_NUDGE,
                 TRIGGER_WAIT_EXTERNAL, TRIGGER_TAKEOVER)

# 恢复预算：每 attempt 每触发类别上限（环境变量可覆盖）
RECOVERY_BUDGET = int(os.environ.get("RECOVERY_CONTROLLER_BUDGET", "3"))

# 各 wait_kind 的 tick 策略（合同/设计定稿）：
#   nudge=False → 该等；nudge=True → 该催（仍受预算与互斥约束）
WAIT_POLICY = {
    WAIT_MACHINE:  {"nudge": False, "reason": "grace_machine_wait"},
    WAIT_HUMAN:    {"nudge": False, "reason": "never_nudge_human",
                    "inbox_event": "attempt.wait_human_visible"},
    WAIT_EXTERNAL: {"nudge": True, "trigger": TRIGGER_WAIT_EXTERNAL,
                    "reason": "external_retry_budget"},
    YIELDED:       {"nudge": True, "trigger": TRIGGER_CONTINUE_NUDGE,
                    "reason": "safe_takeover_resume"},
    WAIT_UNKNOWN:  {"nudge": False, "reason": "bounded_diagnosis"},
}

# 恢复动作终态
TERMINAL_ACTION_STATES = ("done", "failed", "superseded")

DDL_RECOVERY_ATTEMPT_ACTIONS = """
CREATE TABLE IF NOT EXISTS recovery_attempt_actions (
  action_row_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  recovery_id     TEXT NOT NULL UNIQUE,     -- sha256(attempt_id:trigger:generation)
  attempt_id      TEXT NOT NULL,
  task_id         TEXT NOT NULL,
  trigger_kind    TEXT NOT NULL CHECK (trigger_kind IN
    ('steering_wake','continue_nudge','wait_external','recovery_takeover')),
  status          TEXT NOT NULL DEFAULT 'inflight' CHECK (status IN
    ('inflight','done','failed','superseded')),
  budget_index    INTEGER NOT NULL DEFAULT 0,  -- 该触发类别第几次（1 起）
  actor           TEXT NOT NULL DEFAULT 'recovery_controller',
  payload_json    TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL,
  finished_at     TEXT
);
-- 同一 attempt 同时只允许一个在途恢复动作（DB 级硬约束，跨进程也成立）
CREATE UNIQUE INDEX IF NOT EXISTS uq_recovery_attempt_inflight
  ON recovery_attempt_actions(attempt_id) WHERE status='inflight';
CREATE INDEX IF NOT EXISTS idx_recovery_attempt_actions_attempt
  ON recovery_attempt_actions(attempt_id, trigger_kind);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def recovery_id_of(attempt_id: str, trigger_kind: str, generation: int = 1) -> str:
    """幂等键：recovery_id = hash(attempt_id + 触发原因 + 代次)。

    代次 = 该 (attempt, trigger) 已发起次数 + 1；同代次重复触发直接命中
    UNIQUE 返回在途/历史记录，保证调度器崩溃重启/双检测器并发不双发。
    """
    raw = f"{attempt_id}:{trigger_kind}:{generation}"
    return hashlib.sha256(raw.encode()).hexdigest()


def migrate_up(conn) -> None:
    """幂等建表 + attempts.wait_kind 列（老库补列，新库 schema 同款）。"""
    for statement in DDL_RECOVERY_ATTEMPT_ACTIONS.split(";"):
        if statement.strip():
            conn.execute(statement)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(attempts)")}
    if "wait_kind" not in cols:
        conn.execute("ALTER TABLE attempts ADD COLUMN wait_kind TEXT"
                     f" NOT NULL DEFAULT '{WAIT_UNKNOWN}'")


class RecoveryController:
    """统一恢复调度器：steering 唤醒 + 意图续接的唯一执行出口。

    依赖注入与 Monitor/Dispatcher 同款（ledger / bridges / session_allocator /
    notify / has_commits / ssh），兼容壳只做参数转调，语义全在本类。
    """

    def __init__(self, ledger, bridges, *, session_allocator=None, notify=None,
                 has_commits=None, submit_turn=None, ssh=None, now=None):
        self.L = ledger
        self.bridges = bridges
        self.session_allocator = session_allocator
        self.notify = notify or (lambda t: None)
        self._has_commits = has_commits      # (attempt) -> bool；缺省走桥侧快照
        self._submit_turn = submit_turn      # (attempt, prompt) -> None；缺省直发
        self._ssh = ssh
        self._now = now or time.time
        migrate_up(ledger.conn)

    # ---------- wait_kind 分类 ----------
    def classify_wait_kind(self, attempt: dict, *, busy: bool | None,
                           snapshot_changed: bool) -> str:
        """按桥侧信号分类等待类型（写 attempts.wait_kind 并返回）。

        - busy=True 且快照在变 → WAIT_MACHINE（干活中，宽限）
        - busy=True 且快照长期不变 → WAIT_MACHINE 仍成立（由 silent 路径判），
          这里按 busy 信号归 WAIT_MACHINE；
        - busy=False 但会话存活且未见忙→闲完成语义 → YIELDED（主动让出）；
        - 桥侧报 waiting_for（approval/input）→ WAIT_HUMAN；
        - bridge 不可达 → WAIT_EXTERNAL；
        - 会话信息缺失 → WAIT_UNKNOWN。
        """
        kind = WAIT_UNKNOWN
        try:
            bridge = self._bridge_of(attempt)
            info = bridge.session_info(attempt["session_key"]) if bridge else None
        except Exception:
            info, kind = None, WAIT_EXTERNAL
        else:
            if info is None:
                kind = WAIT_UNKNOWN
            else:
                waiting_for = (info.get("waiting_for") or "").lower()
                if waiting_for in ("approval", "input", "human"):
                    kind = WAIT_HUMAN
                elif busy is True:
                    # busy 但快照长期不变仍归 WAIT_MACHINE（机器等待宽限由
                    # silent 路径升级；本字段表达"当前在等什么"）
                    kind = WAIT_MACHINE
                elif busy is False:
                    # 不忙且无变化 → 工人主动让出（可安全接管续跑）
                    kind = YIELDED if not snapshot_changed else WAIT_MACHINE
        self.set_wait_kind(attempt["attempt_id"], kind)
        return kind

    def set_wait_kind(self, attempt_id: str, wait_kind: str) -> None:
        assert wait_kind in WAIT_KINDS, f"非法 wait_kind: {wait_kind}"
        # P3 生命周期投影同步：wait_kind 变化会影响 AGENT_RUNNING 的 WAITING_*
        # 细分，故一并重算 lifecycle_state，避免持久化投影列滞后读端实时投影。
        row = self.L.conn.execute(
            "SELECT status FROM attempts WHERE attempt_id=?",
            (attempt_id,)).fetchone()
        if row is None:
            return
        from ledger.attempt_lifecycle import migrate_status as _lc_migrate
        self.L.conn.execute(
            "UPDATE attempts SET wait_kind=?, lifecycle_state=?"
            " WHERE attempt_id=?",
            (wait_kind,
             _lc_migrate(row["status"], wait_kind), attempt_id))

    def wait_kind_of(self, attempt_id: str) -> str:
        row = self.L.conn.execute(
            "SELECT wait_kind FROM attempts WHERE attempt_id=?",
            (attempt_id,)).fetchone()
        return (row["wait_kind"] if row else None) or WAIT_UNKNOWN

    # ---------- 统一恢复入口 ----------
    def recover(self, attempt_id: str, trigger_kind: str, *,
                prompt: str, payload: dict | None = None) -> dict:
        """单一恢复出口。返回 {outcome, recovery_id, ...}。

        outcome:
          started            —— 已获得执行权并发出恢复 prompt
          inflight_duplicate —— 同 recovery_id 重复触发，返回在途记录（幂等）
          mutex_held         —— 另一恢复动作在途（双恢复互斥），本次不执行
          budget_exhausted   —— 该触发类别预算耗尽，已升级 blocked + 审计
          wait_blocked       —— 当前 wait_kind 策略禁止催办（WAIT_HUMAN 等）
          failed             —— prompt 发送失败（动作落 failed，可重试）
        """
        assert trigger_kind in TRIGGER_KINDS, f"非法触发类别: {trigger_kind}"
        att = self.L.get_attempt(attempt_id)
        task_id = att["task_id"]

        # 1) 策略闸：WAIT_HUMAN 是全局红线——人工等待（审批/输入）任何入口
        # 都绝不催（防 steering/续接绕过 tick 策略直捣）。其余 wait_kind 的
        # 该催/该等策略由 tick_attempt 分类执行（直接 recover 调用方各自已
        # 判定该催：monitor silent 唤醒 / dispatcher 空交付续接）。
        wait_kind = self.wait_kind_of(attempt_id)
        if wait_kind == WAIT_HUMAN and trigger_kind != TRIGGER_TAKEOVER:
            self._record_attempt_event(attempt_id, "attempt.wait_human_visible", {
                "attempt_id": attempt_id, "wait_kind": wait_kind,
                "trigger_kind": trigger_kind,
                "detail": "人工等待不催办，进 inbox 可见性"})
            return {"outcome": "wait_blocked", "wait_kind": wait_kind,
                    "reason": "never_nudge_human"}

        # 2) steer 仅用于进行中 turn：已完成 turn（会话空闲交付已闭卷/放弃）
        # 不得再直接 re-steer 注入同一会话——续接必须走 turn/start 新开
        # （dispatch._nudge_continue 经 session_allocator.submit_turn 建新
        # turn），防把唤醒 prompt 注入已完成交付的会话造成双重恢复/重复劳动。
        # TRIGGER_TAKEOVER 是死会话结果接管（补建结果不重发 prompt），不受限。
        if (trigger_kind == TRIGGER_STEERING_WAKE
                and self._turn_is_terminal(attempt_id)):
            return {"outcome": "turn_completed",
                    "turn_state": self._turn_state(attempt_id),
                    "reason": "completed turn must continue via turn/start new"}

        # 2) 预算闸：每 attempt 每触发类别限 N 次（持久化计数，不随 turn 重置）
        used = self._budget_used(attempt_id, trigger_kind)
        if used >= RECOVERY_BUDGET:
            self._escalate_budget_exhausted(att, trigger_kind, used)
            return {"outcome": "budget_exhausted", "trigger_kind": trigger_kind,
                    "used": used, "budget": RECOVERY_BUDGET}

        # 3) 幂等 + 互斥：同 (attempt, trigger) 已有在途 → 重复触发直接返回
        # 在途记录（recovery_id 幂等键 = hash(attempt+原因+代次)，代次由已用
        # 次数派生，崩溃重启重放也命中同一键）；另一类别在途 → superseded 让行。
        generation = used + 1
        rid = recovery_id_of(attempt_id, trigger_kind, generation)
        existing = self._action_by_id(rid)
        if existing is not None:
            return {"outcome": "inflight_duplicate", "recovery_id": rid,
                    "status": existing["status"],
                    "trigger_kind": existing["trigger_kind"]}
        inflight = self._inflight_of(attempt_id)
        if inflight is not None and inflight["trigger_kind"] == trigger_kind:
            # 同类别在途（前一代次未收尾）：重复触发幂等返回在途记录
            return {"outcome": "inflight_duplicate",
                    "recovery_id": inflight["recovery_id"],
                    "status": inflight["status"],
                    "trigger_kind": trigger_kind}
        if inflight is not None:
            # 双恢复互斥：在途动作独占执行权；本次触发登记 superseded 审计
            self._insert_action(rid, attempt_id, task_id, trigger_kind,
                                status="superseded", budget_index=generation,
                                payload={**(payload or {}),
                                         "superseded_by": inflight["recovery_id"]})
            return {"outcome": "mutex_held", "recovery_id": rid,
                    "inflight_recovery_id": inflight["recovery_id"],
                    "inflight_trigger": inflight["trigger_kind"]}

        # 4) 占位在途（DB 唯一索引兜底并发），随后发 prompt
        self._insert_action(rid, attempt_id, task_id, trigger_kind,
                            status="inflight", budget_index=generation,
                            payload=payload or {})
        try:
            self._dispatch_prompt(att, prompt)
        except Exception as error:
            self._finish_action(rid, "failed", {"error": str(error)})
            return {"outcome": "failed", "recovery_id": rid, "error": str(error)}
        self._record_attempt_event(attempt_id, "recovery.started", {
            "recovery_id": rid, "trigger_kind": trigger_kind,
            "budget_index": generation, "wait_kind": wait_kind,
            "controller": RECOVERY_CONTROLLER_VERSION})
        return {"outcome": "started", "recovery_id": rid,
                "budget_index": generation, "trigger_kind": trigger_kind}

    def finish_recovery(self, recovery_id: str, *, ok: bool = True,
                        evidence: dict | None = None) -> None:
        """在途恢复动作收尾（窗口内有进展→done；失败→failed）。"""
        self._finish_action(recovery_id, "done" if ok else "failed",
                            evidence or {})

    def inflight_of(self, attempt_id: str) -> dict | None:
        return self._inflight_of(attempt_id)

    def budget_used(self, attempt_id: str, trigger_kind: str) -> int:
        return self._budget_used(attempt_id, trigger_kind)

    # ---------- turn 状态辅助（steer 仅用于进行中 turn） ----------
    def _turn_state(self, attempt_id: str) -> str | None:
        """attempt 最近一个 turn 的状态（session_turns.state）。

        取最新 turn：turn_sequence 倒序，同序按 rowid 倒序兜底（人工补录）。
        无 turn 记录返回 None（不阻塞：未开 turn 的 attempt 视为可 steer，
        交给调用方既有 running/会话判定）。
        """
        row = self.L.conn.execute(
            "SELECT state FROM session_turns WHERE attempt_id=?"
            " ORDER BY turn_sequence DESC, rowid DESC LIMIT 1",
            (attempt_id,)).fetchone()
        return row["state"] if row else None

    def _turn_is_terminal(self, attempt_id: str) -> bool:
        """当前 turn 是否已闭卷（COMPLETED/ABANDONED）→ 不得再 steer。"""
        return self._turn_state(attempt_id) in ("COMPLETED", "ABANDONED")

    # ---------- tick：按 wait_kind 分类策略 ----------
    def tick_attempt(self, attempt_id: str, *, busy: bool | None,
                     snapshot_changed: bool,
                     steering_prompt: str | None = None,
                     nudge_prompt: str | None = None) -> dict:
        """调度器 tick 的统一入口：分类 → 按策略决定是否恢复。

        返回 {wait_kind, action}；action ∈
        none/grace/observe/inbox_visible/recover_started/...（见 WAIT_POLICY）。
        """
        att = self.L.get_attempt(attempt_id)
        if att["status"] != "running":
            return {"wait_kind": self.wait_kind_of(attempt_id), "action": "none"}
        wait_kind = self.classify_wait_kind(att, busy=busy,
                                            snapshot_changed=snapshot_changed)
        policy = WAIT_POLICY[wait_kind]
        if wait_kind == WAIT_MACHINE:
            return {"wait_kind": wait_kind, "action": "grace"}   # 宽限不催
        if wait_kind == WAIT_HUMAN:
            self._record_attempt_event(attempt_id,
                                       "attempt.wait_human_visible", {
                                           "attempt_id": attempt_id,
                                           "wait_kind": wait_kind})
            return {"wait_kind": wait_kind, "action": "inbox_visible"}
        if wait_kind == WAIT_UNKNOWN:
            return {"wait_kind": wait_kind, "action": "bounded_diagnosis"}
        # WAIT_EXTERNAL / YIELDED：该催（受预算与互斥约束）
        trigger = policy["trigger"]
        prompt = steering_prompt if trigger == TRIGGER_STEERING_WAKE else nudge_prompt
        prompt = prompt or nudge_prompt or steering_prompt
        if not prompt:
            return {"wait_kind": wait_kind, "action": "observe"}
        result = self.recover(attempt_id, trigger, prompt=prompt)
        return {"wait_kind": wait_kind, "action": f"recover_{result['outcome']}",
                "recovery": result}

    # ---------- 结果接管重水合 ----------
    def takeover_and_rehydrate(self, attempt_id: str, *,
                               complete_attempt=None) -> dict:
        """会话死但工作完成 → 接管重建 attempt 结果，绝不走判死。

        以交付物为准：分支有新提交（或桥侧交付事件）→ 转 completed 走门禁，
        写事件 recovery_takeover（含重水合上下文：合同/阶段/分支/恢复记录）。
        无交付事实返回 taken_over=False，调用方继续原判死路径。
        """
        att = self.L.get_attempt(attempt_id)
        if att["status"] not in ("running", "suspected"):
            return {"taken_over": False, "reason": f"status={att['status']}"}
        has = self._has_commits(att) if self._has_commits else False
        if not has:
            return {"taken_over": False, "reason": "no_delivery_evidence"}

        rid = recovery_id_of(attempt_id, TRIGGER_TAKEOVER,
                             self._budget_used(attempt_id, TRIGGER_TAKEOVER) + 1)
        existing = self._action_by_id(rid)
        if existing is None:
            self._insert_action(rid, attempt_id, att["task_id"],
                                TRIGGER_TAKEOVER, status="inflight",
                                budget_index=self._budget_used(
                                    attempt_id, TRIGGER_TAKEOVER) + 1,
                                payload={"delivery_first": True})
        # 重水合上下文：合同/阶段/分支/execution 结果/恢复记录
        task = self.L.get_task(att["task_id"])
        try:
            contract = json.loads(task["contract"])
        except Exception:
            contract = {}
        history = [dict(r) for r in self.L.conn.execute(
            "SELECT recovery_id, trigger_kind, status, budget_index,"
            " created_at, finished_at FROM recovery_attempt_actions"
            " WHERE attempt_id=? ORDER BY action_row_id", (attempt_id,))]
        rehydrate = {
            "contract_repo": contract.get("repo"),
            "target_branch": contract.get("target_branch")
                             or contract.get("branch_base"),
            "attempt_no": att.get("attempt_no"),
            "recovery_history": history,
            "unmet_acceptance": contract.get("acceptance") or [],
        }
        self._record_attempt_event(attempt_id, "recovery_takeover", {
            "recovery_id": rid, "attempt_id": attempt_id,
            "detail": "会话死但分支已有交付；以交付物为准重建 attempt 结果",
            "rehydrate": rehydrate})
        # 以交付物为准重建结果：转 completed 走门禁（G0/G1/G2 验真实内容）
        if complete_attempt is not None:
            complete_attempt(attempt_id)
        else:
            self.session_allocator.transition_attempt_guarded(
                attempt_id, "completed", actor_type="system",
                actor_id="recovery_controller",
                payload={"reason": "recovery_takeover"})
        self._finish_action(rid, "done", {"takeover": True})
        self.notify(f"🟣 attempt {attempt_id[:8]} 死会话接管重水合："
                    f"分支已有交付，转 completed 走门禁")
        return {"taken_over": True, "recovery_id": rid,
                "rehydrate": rehydrate}

    # ---------- 内部 ----------
    def _bridge_of(self, attempt: dict):
        host = (attempt.get("host_id") or "").split(":")[0]
        return self.bridges.get(attempt.get("host_id") or "") \
            or self.bridges.get(host)

    def _dispatch_prompt(self, att: dict, prompt: str) -> None:
        if self._submit_turn is not None:
            self._submit_turn(att, prompt)
            return
        bridge = self._bridge_of(att)
        if bridge is None:
            raise RuntimeError(f"no bridge for host {att.get('host_id')}")
        # 模型池三层分离（2026-11-30）：recovery 直发 prompt 统一校验——
        # 在途 attempt 的 requested/resolved model 过 Realm Policy+桥能力，
        # 能力表变化不得悄悄改在途任务（resolved 锁定，撤权即拒发）。
        from ledger import model_pool as _model_pool
        contract = {}
        try:
            contract = json.loads(
                self.L.get_task(att["task_id"])["contract"])
        except Exception:
            pass
        _model_pool.validate_model_request(
            self.L.conn,
            task_contract=contract,
            requested_model=(att.get("requested_model")
                             or contract.get("model") or ""),
            execution_target=att.get("host_id") or "",
            cli_default_model=getattr(bridge, "default_model", "") or "")
        bridge.send_prompt(att["session_key"], prompt)

    def _budget_used(self, attempt_id: str, trigger_kind: str) -> int:
        row = self.L.conn.execute(
            "SELECT COUNT(*) c FROM recovery_attempt_actions"
            " WHERE attempt_id=? AND trigger_kind=?"
            " AND status != 'superseded'",
            (attempt_id, trigger_kind)).fetchone()
        return int(row["c"])

    def _action_by_id(self, rid: str) -> dict | None:
        row = self.L.conn.execute(
            "SELECT * FROM recovery_attempt_actions WHERE recovery_id=?",
            (rid,)).fetchone()
        return dict(row) if row else None

    def _inflight_of(self, attempt_id: str) -> dict | None:
        row = self.L.conn.execute(
            "SELECT * FROM recovery_attempt_actions"
            " WHERE attempt_id=? AND status='inflight'"
            " ORDER BY action_row_id DESC LIMIT 1", (attempt_id,)).fetchone()
        return dict(row) if row else None

    def _insert_action(self, rid: str, attempt_id: str, task_id: str,
                       trigger_kind: str, *, status: str, budget_index: int,
                       payload: dict) -> None:
        now = _now_iso()
        self.L.conn.execute(
            "INSERT INTO recovery_attempt_actions (recovery_id, attempt_id,"
            " task_id, trigger_kind, status, budget_index, payload_json,"
            " created_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, attempt_id, task_id, trigger_kind, status, budget_index,
             json.dumps(payload, ensure_ascii=False), now,
             now if status in TERMINAL_ACTION_STATES else None))

    def _finish_action(self, rid: str, status: str, evidence: dict) -> None:
        assert status in ("done", "failed", "superseded")
        row = self._action_by_id(rid)
        payload = json.loads(row["payload_json"]) if row else {}
        payload.update(evidence)
        self.L.conn.execute(
            "UPDATE recovery_attempt_actions SET status=?, payload_json=?,"
            " finished_at=? WHERE recovery_id=?",
            (status, json.dumps(payload, ensure_ascii=False), _now_iso(), rid))

    def _escalate_budget_exhausted(self, att: dict, trigger_kind: str,
                                   used: int) -> None:
        """预算耗尽：升级 blocked + 审计事件（防唤醒风暴烧钱）。"""
        task_id = att["task_id"]
        self._record_attempt_event(att["attempt_id"],
                                   "recovery.budget_exhausted", {
                                       "attempt_id": att["attempt_id"],
                                       "trigger_kind": trigger_kind,
                                       "used": used, "budget": RECOVERY_BUDGET,
                                       "action": "escalate_blocked"})
        try:
            if self.session_allocator is not None:
                if self.L.get_task(task_id)["status"] in ("dispatched",
                                                          "running"):
                    self.session_allocator.transition_task_guarded(
                        task_id, "blocked", actor_type="system",
                        actor_id="recovery_controller",
                        payload={"blocked_reason":
                                 f"recovery_budget_exhausted:{trigger_kind}"})
            elif self.L.get_task(task_id)["status"] in ("dispatched",
                                                        "running"):
                self.L.transition_task(
                    task_id, "blocked", actor_type="system",
                    actor_id="recovery_controller",
                    payload={"blocked_reason":
                             f"recovery_budget_exhausted:{trigger_kind}"})
        except Exception:
            pass   # 状态迁移失败不吞审计事件（已写）
        self.notify(f"🔴 attempt {att['attempt_id'][:8]} 恢复预算耗尽"
                    f"（{trigger_kind} ×{used}），task 升级 blocked")

    def _record_attempt_event(self, attempt_id: str, event_type: str,
                              payload: dict) -> None:
        """恢复事件挂 task 聚合（与一期 monitor 事件同款通道），失败不阻塞。"""
        try:
            att = self.L.get_attempt(attempt_id)
            from .dag import record_event
            record_event(self.L, att["task_id"], event_type, payload,
                         dedup=False)
        except Exception:
            pass
