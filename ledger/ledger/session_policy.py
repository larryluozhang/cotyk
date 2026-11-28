"""Session allocation policy frozen by session-control-plane-spec.md."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum


class SessionState(str, Enum):
    ALLOCATING = "ALLOCATING"
    ACTIVE = "ACTIVE"
    SUSPECT = "SUSPECT"
    UNKNOWN = "UNKNOWN"
    QUARANTINED = "QUARANTINED"
    TERMINATING = "TERMINATING"
    RELEASED = "RELEASED"


class CreateReason(str, Enum):
    FIRST_SESSION = "FIRST_SESSION"
    PREVIOUS_NO_ROLLOUT = "PREVIOUS_NO_ROLLOUT"
    PREVIOUS_CORRUPT = "PREVIOUS_CORRUPT"
    PREVIOUS_NOT_FOUND = "PREVIOUS_NOT_FOUND"
    ROUTE_ROTATION = "ROUTE_ROTATION"
    WORKSPACE_ROTATION = "WORKSPACE_ROTATION"
    OWNER_RESET = "OWNER_RESET"
    SESSION_SCHEMA_MIGRATION = "SESSION_SCHEMA_MIGRATION"
    LEGACY_MIGRATION = "LEGACY_MIGRATION"


class Decision(str, Enum):
    REUSE = "REUSE"
    RECONCILE = "RECONCILE"
    TERMINATE = "TERMINATE"
    CREATE = "CREATE"
    BLOCK = "BLOCK"


class ProbeStatus(str, Enum):
    RESUMABLE = "RESUMABLE"
    IN_PROGRESS = "IN_PROGRESS"
    NO_ROLLOUT = "NO_ROLLOUT"
    NOT_FOUND = "NOT_FOUND"
    CORRUPT = "CORRUPT"
    TARGET_MISMATCH = "TARGET_MISMATCH"
    WORKSPACE_MISMATCH = "WORKSPACE_MISMATCH"
    BRIDGE_UNAVAILABLE = "BRIDGE_UNAVAILABLE"
    UNKNOWN = "UNKNOWN"


OCCUPIED_STATES = tuple(state.value for state in SessionState
                        if state != SessionState.RELEASED)
ACTIVE_ATTEMPT_STATES = (
    "created", "launching", "running", "suspected", "lost",
    "cancel_requested", "cancelled_with_recovery_required",
)
# allocator-harden-02 唯一来源（任务书 #4）：attempt 活跃状态集合在
# uq_task_active_attempt 部分唯一索引、create_attempt 活跃位检查、
# 抢救入口守卫里必须一字不差——各处禁止维护副本，漂移由
# ledger/tests/test_stale_rescue.py 的自动化一致性测试兜底。
ATTEMPT_TERMINAL_STATES = (
    "completed", "failed", "cancelled", "stale",
    "cancelled_with_recovery_required", "lost",
)
# stale 重交付抢救的任务状态白名单（allocator-harden-02 任务书 #1 +
# 2026-11-28 锁风暴根治任务书 #1）：仍处执行语义中的任务允许抢救复活；
# merged/cancelled/superseded 等终态任务永不捞（2026-11-24 实证：96 条
# 终态任务的 stale attempt 当雷；2026-11-28 实证：merged 任务 stale 每
# tick 被 ssh 检查是锁风暴放大器）。failed 在白名单内——工人交付落在
# 调度器重启窗口时任务常被标 failed，G15-LLM-A 重交付检测须能复活
# （tests/test_stale_delivery_rescue.py 既定行为）。
STALE_RESCUE_TASK_STATES = ("pending", "dispatched", "running", "failed")
# 抢救原因码（recovery attempt 的 recovery_reason 列取值）
RECOVERY_REASON_STALE_DELIVERY_FOUND = "STALE_DELIVERY_FOUND"
RECOVERY_REASON_STALE_REEXECUTE = "STALE_REEXECUTE"
# stale attempt 场景分流结论（任务书 #3）
STALE_SCENARIO_RECONCILE = "reconcile"        # 已提交未确认 → 交付对账流
STALE_SCENARIO_RECOLLECT = "recollect"        # 完成但回执丢失 → 结果补收
STALE_SCENARIO_REEXECUTE = "reexecute"        # 确认未实际提交 → 建 recovery attempt
SESSION_TRANSITIONS = {
    "ALLOCATING": {"ACTIVE", "UNKNOWN", "QUARANTINED", "TERMINATING"},
    "ACTIVE": {"SUSPECT", "UNKNOWN", "QUARANTINED", "TERMINATING"},
    "SUSPECT": {"ACTIVE", "UNKNOWN", "QUARANTINED", "TERMINATING"},
    "UNKNOWN": {"ACTIVE", "QUARANTINED", "TERMINATING"},
    "QUARANTINED": {"ACTIVE", "UNKNOWN", "TERMINATING"},
    "TERMINATING": {"UNKNOWN", "QUARANTINED", "RELEASED"},
    "RELEASED": set(),
}
INVALID_REASONS = {
    ProbeStatus.NO_ROLLOUT: CreateReason.PREVIOUS_NO_ROLLOUT,
    ProbeStatus.CORRUPT: CreateReason.PREVIOUS_CORRUPT,
    ProbeStatus.NOT_FOUND: CreateReason.PREVIOUS_NOT_FOUND,
    ProbeStatus.TARGET_MISMATCH: CreateReason.ROUTE_ROTATION,
    ProbeStatus.WORKSPACE_MISMATCH: CreateReason.WORKSPACE_ROTATION,
}
OPERATOR_TERMINAL_REASONS = (
    "patrol_break_loop", "patrol_gc_stale", "STALE_RECALL_20261120",
)
# FIX-DUAL-WHITELIST（2026-11-21）：终止码→创建理由映射的唯一来源。
# session_allocator.ensure_session 与 session_repository.reserve 均引用本表，
# 禁止各自维护副本。运维/巡逻终止码按路由轮换放行；未知终止码同样放行
# 但回退到 ROUTE_ROTATION 并记审计事件（不再静默拦截，见 allocator）。
TERMINAL_REASON_TO_CREATE_REASON = {
    "NO_ROLLOUT": CreateReason.PREVIOUS_NO_ROLLOUT,
    "CORRUPT": CreateReason.PREVIOUS_CORRUPT,
    "NOT_FOUND": CreateReason.PREVIOUS_NOT_FOUND,
    "TARGET_MISMATCH": CreateReason.ROUTE_ROTATION,
    "WORKSPACE_MISMATCH": CreateReason.WORKSPACE_ROTATION,
    "OWNER_RESET": CreateReason.OWNER_RESET,
    # REASSIGN-CONSISTENCY（2026-11-24）：owner 运行期改派释放旧绑定的终止码，
    # 按路由轮换放行——释放后调度器可按新合同重建会话正常派发
    # （事故档 manual-reassign-unknown-binding 修法3）。
    "OWNER_ROUTE_REASSIGN": CreateReason.ROUTE_ROTATION,
    "SESSION_SCHEMA_MIGRATION": CreateReason.SESSION_SCHEMA_MIGRATION,
    "patrol_break_loop": CreateReason.ROUTE_ROTATION,
    "patrol_gc_stale": CreateReason.ROUTE_ROTATION,
    "STALE_RECALL_20261120": CreateReason.ROUTE_ROTATION,
}
UNMAPPED_TERMINAL_FALLBACK = CreateReason.ROUTE_ROTATION
POLICY_VERSION = "session-allocation-v1"


def canonical_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def target_fingerprint(target: dict) -> str:
    fields = ("cli_adapter", "cli_major_version", "host_id", "bridge_id",
              "session_store_namespace", "workspace_identity",
              "adapter_protocol_version")
    identity = {name: target.get(name, "") for name in fields}
    return hashlib.sha256(canonical_json(identity).encode()).hexdigest()


def creation_key(task_id: str, generation: int) -> str:
    return f"{task_id}:{generation}"


def turn_key(binding_id: str, attempt_id: str, sequence: int = 1) -> str:
    return f"{binding_id}:{attempt_id}:turn:{sequence}"


def validate_create_reason(reason_code: str | CreateReason, *,
                           legacy: bool = False) -> CreateReason:
    reason = CreateReason(reason_code)
    if reason == CreateReason.LEGACY_MIGRATION and not legacy:
        raise ValueError("LEGACY_MIGRATION is an import, not a creation reason")
    return reason


@dataclass(frozen=True)
class ProbeResult:
    status: ProbeStatus
    session_id: str | None = None
    evidence: dict = field(default_factory=dict)

    @property
    def worker_confirmed_stopped(self) -> bool:
        return self.evidence.get("worker_confirmed_stopped") is True


@dataclass(frozen=True)
class AllocationResult:
    decision: Decision
    binding: dict = field(default_factory=dict)
    reason_code: str = ""
    evidence: dict = field(default_factory=dict)

    @property
    def session_id(self) -> str:
        return self.binding.get("session_id") or ""

    @property
    def ready(self) -> bool:
        return (self.decision in (Decision.REUSE, Decision.CREATE)
                and self.binding.get("state") == SessionState.ACTIVE.value
                and bool(self.session_id))


def decide(binding: dict, probe: ProbeResult, *,
           rotation_authorized: bool = False) -> Decision:
    if binding["state"] == SessionState.RELEASED.value:
        return Decision.BLOCK
    if binding["state"] in (SessionState.ALLOCATING.value, SessionState.TERMINATING.value):
        return Decision.RECONCILE
    if binding["state"] == SessionState.QUARANTINED.value:
        return Decision.BLOCK
    if probe.status in INVALID_REASONS:
        if (probe.status in (ProbeStatus.TARGET_MISMATCH,
                             ProbeStatus.WORKSPACE_MISMATCH)
                and not rotation_authorized):
            return Decision.BLOCK
        return Decision.TERMINATE
    if probe.status == ProbeStatus.RESUMABLE:
        return Decision.REUSE
    if probe.status == ProbeStatus.IN_PROGRESS:
        return Decision.BLOCK
    return Decision.RECONCILE
