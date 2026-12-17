"""P3 Attempt 生命周期状态机升级。

把 Attempt 从派单簿上的简单状态位升级为生命周期主体：除保留现有
status 列的底层语义外，新增一层不可变的人生周期视图（lifecycle state），
外部（看板/进度查询/调度器策略）统一读它判断进展，不靠自然语言回复。

8 个生命周期状态 + 独立异常终态：

  RUNNABLE           可运行（已入账、尚未拿到会话/未派发）
  AGENT_RUNNING      Agent 正在执行（有活跃会话、无等待）
  WAITING_MACHINE    等待机器/基础设施（wait_kind=WAIT_MACHINE）
  WAITING_HUMAN      等待人工输入/审批（wait_kind=WAIT_HUMAN）
  WAITING_EXTERNAL   等待外部依赖（wait_kind=WAIT_EXTERNAL）
  RECOVERY_PENDING   失联/超时/疑似，等待恢复处置
  ACCEPTANCE_PENDING 交付已提交，等待验收门禁（G0/G1/G2）
  COMPLETED          生命周期正常完成

独立异常终态（不并入上述 8 态，语义独立）：
  CANCELLED          已取消
  FAILED             已失败（耗尽/致命错误）
  LOST               失联且放弃

迁移路径（backward-compat）：`migrate_status(old_status, wait_kind)`
把既有小写 status（+wait_kind）投影到生命周期状态；`lifecycle_of(row)`
对任意 attempts 行直接算视图。现有查询读 status 列不受影响，
新消费方读 lifecycle_state 列/视图即可。
"""
from __future__ import annotations

from typing import Mapping

# ---- 生命周期状态常量 ----
RUNNABLE = "RUNNABLE"
AGENT_RUNNING = "AGENT_RUNNING"
WAITING_MACHINE = "WAITING_MACHINE"
WAITING_HUMAN = "WAITING_HUMAN"
WAITING_EXTERNAL = "WAITING_EXTERNAL"
RECOVERY_PENDING = "RECOVERY_PENDING"
ACCEPTANCE_PENDING = "ACCEPTANCE_PENDING"
COMPLETED = "COMPLETED"

# 独立异常终态
CANCELLED = "CANCELLED"
FAILED = "FAILED"
LOST = "LOST"

# 8 个生命周期主态 + 异常终态（状态集合唯一来源，迁移/校验共用）
LIFECYCLE_STATES = (
    RUNNABLE, AGENT_RUNNING,
    WAITING_MACHINE, WAITING_HUMAN, WAITING_EXTERNAL,
    RECOVERY_PENDING, ACCEPTANCE_PENDING, COMPLETED,
)
TERMINAL_LIFECYCLE_STATES = (COMPLETED, CANCELLED, FAILED, LOST)
NON_TERMINAL_LIFECYCLE_STATES = tuple(
    s for s in LIFECYCLE_STATES if s not in TERMINAL_LIFECYCLE_STATES
)

# ---- 8 态迁移矩阵（全覆盖：每个主态列出所有合法出口）----
# 键 = 源生命周期状态，值 = 可达目标状态集合。
# 终态（COMPLETED/CANCELLED/FAILED/LOST）无出口 → 空集合。
LIFECYCLE_TRANSITIONS = {
    RUNNABLE: {AGENT_RUNNING, CANCELLED, FAILED},
    AGENT_RUNNING: {
        WAITING_MACHINE, WAITING_HUMAN, WAITING_EXTERNAL,
        RECOVERY_PENDING, ACCEPTANCE_PENDING, COMPLETED,
        CANCELLED, FAILED,
    },
    WAITING_MACHINE: {AGENT_RUNNING, RECOVERY_PENDING, COMPLETED,
                      CANCELLED, FAILED},
    WAITING_HUMAN: {AGENT_RUNNING, WAITING_EXTERNAL, RECOVERY_PENDING,
                    ACCEPTANCE_PENDING, COMPLETED, CANCELLED, FAILED},
    WAITING_EXTERNAL: {AGENT_RUNNING, RECOVERY_PENDING, COMPLETED,
                       CANCELLED, FAILED},
    RECOVERY_PENDING: {AGENT_RUNNING, RUNNABLE, FAILED, CANCELLED},
    ACCEPTANCE_PENDING: {COMPLETED, FAILED, CANCELLED},
    COMPLETED: set(),
    CANCELLED: set(),
    FAILED: set(),
    LOST: set(),
}

# ---- 既有 status（小写）→ 生命周期状态 迁移路径 ----
# wait_kind 细分 AGENT_RUNNING → WAITING_*。YIELDED/UNKNOWN 视为
# 未细分的 AGENT_RUNNING（YIELDED 主动让出由调度器接管判 RECOVERY_PENDING）。
_STATUS_TO_LIFECYCLE = {
    "created": RUNNABLE,
    "launching": RUNNABLE,
    "running": AGENT_RUNNING,
    "suspected": RECOVERY_PENDING,
    "lost": RECOVERY_PENDING,
    "completed": COMPLETED,
    "failed": FAILED,
    "cancel_requested": CANCELLED,
    "cancelled": CANCELLED,
    "cancelled_with_recovery_required": RECOVERY_PENDING,
    "stale": FAILED,
}

# wait_kind → WAITING_* 细分（仅对 AGENT_RUNNING 有效）
_WAIT_KIND_TO_LIFECYCLE = {
    "WAIT_MACHINE": WAITING_MACHINE,
    "WAIT_HUMAN": WAITING_HUMAN,
    "WAIT_EXTERNAL": WAITING_EXTERNAL,
}


def migrate_status(old_status: str, wait_kind: str = "UNKNOWN") -> str:
    """旧状态 → 新生命周期状态 投影（向后兼容迁移路径）。

    AGENT_RUNNING + wait_kind 细分 → WAITING_MACHINE/HUMAN/EXTERNAL；
    其余 wait_kind（YIELDED/UNKNOWN）保持 AGENT_RUNNING。
    """
    base = _STATUS_TO_LIFECYCLE.get(old_status, RUNNABLE)
    if base == AGENT_RUNNING and wait_kind in _WAIT_KIND_TO_LIFECYCLE:
        return _WAIT_KIND_TO_LIFECYCLE[wait_kind]
    return base


def lifecycle_of(row: Mapping) -> str:
    """对任意 attempts 行计算生命周期视图（读端不依赖持久化投影列）。

    恒用 migrate_status(status, wait_kind) 实时投影，返回的值永远与底层
    status/wait_kind 一致，避免因个别写路径漏同步持久化 lifecycle_state
    列而读到落后值（批2 REJECT#2）。lifecycle_state 列仅作对账/审计用途。
    """
    status = row.get("status") or ""
    wait_kind = row.get("wait_kind") or "UNKNOWN"
    return migrate_status(status, wait_kind)


def validate_transition(src: str, dst: str) -> bool:
    """迁移矩阵校验：dst 必须在 src 的合法出口集合内。"""
    allowed = LIFECYCLE_TRANSITIONS.get(src, set())
    return dst in allowed
