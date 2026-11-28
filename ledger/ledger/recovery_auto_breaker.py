"""RC-11：Limited Auto 动作级熔断器（失败率阈值可配 + 灰度恢复）。

作用域 = 动作类型（RECOVER_EXISTING_DELIVERY / RETRY_AFTER_BACKOFF /
SWITCH_LANE）——与 AUTO-2 的 Task/Backend/Provider 三 scope 熔断器
（ledger/circuit_breakers.py，连续次数口径）互补，本模块按滚动窗口
失败率口径治理 auto 通道本身：

    CLOSED --失败率≥阈值--> OPEN（该动作类型降级人工确认 + 通知）
    OPEN   --冷却到期-->  CANARY（灰度 10% 放行，其余仍人工）
    CANARY --连续成功≥N--> CLOSED（全量恢复 auto）
    CANARY --任一失败-->  OPEN（冷却翻倍，canary 计数清零）

- 失败率口径：recovery_decisions 中 approval_type='auto'、该动作最近
  WINDOW 个已执行结果的 EXECUTION_FAILED 占比（执行层回写，全审计）；
- 阈值可配：RECOVERY_AUTO_BREAKER_RATE（默认 0.5）、窗口
  RECOVERY_AUTO_BREAKER_WINDOW（默认 10）、灰度比例/成功数/冷却均可配；
- 状态可观测：OPEN/CANARY 经 inbox_auto_breaker_cards 出 inbox 卡
  （kind='recovery_auto_breaker'，旧客户端可跳过）；
- 灰度放行用 sha256(task_id) 确定性哈希，同一任务同一阶段判定稳定，
  绝不引入随机性导致审计不可复现。
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

AUTO_BREAKER_VERSION = "recovery-auto-breaker-v1"

ST_CLOSED = "CLOSED"
ST_OPEN = "OPEN"
ST_CANARY = "CANARY"

# 治理的动作类型（与 RC-10 Limited Auto 白名单一致）
GOVERNED_ACTIONS = ("RECOVER_EXISTING_DELIVERY", "RETRY_AFTER_BACKOFF",
                    "SWITCH_LANE")

# ---------- 可配阈值（env；解析失败回落默认，fail-closed 不放宽） ----------
RATE_ENV = "RECOVERY_AUTO_BREAKER_RATE"
WINDOW_ENV = "RECOVERY_AUTO_BREAKER_WINDOW"
CANARY_PERCENT_ENV = "RECOVERY_AUTO_BREAKER_CANARY_PERCENT"
CANARY_SUCCESS_ENV = "RECOVERY_AUTO_BREAKER_CANARY_SUCCESS_MIN"
COOLDOWN_ENV = "RECOVERY_AUTO_BREAKER_COOLDOWN_S"

DEFAULT_RATE = 0.5
DEFAULT_WINDOW = 10
DEFAULT_CANARY_PERCENT = 10
DEFAULT_CANARY_SUCCESS_MIN = 5
DEFAULT_COOLDOWN_S = 600.0
MAX_COOLDOWN_S = 3600.0


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return v if lo <= v <= hi else default


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return v if lo <= v <= hi else default


# ---------- DDL（模块自持，migrate_up 幂等；老库同通道升级） ----------
DDL_BREAKER = """
CREATE TABLE IF NOT EXISTS recovery_auto_breaker (
  action_type     TEXT PRIMARY KEY,
  state           TEXT NOT NULL DEFAULT 'CLOSED' CHECK (state IN
    ('CLOSED','OPEN','CANARY')),
  failure_rate    REAL NOT NULL DEFAULT 0,
  opened_at       TEXT,
  open_count      INTEGER NOT NULL DEFAULT 0,
  canary_successes INTEGER NOT NULL DEFAULT 0,
  updated_at      TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return 0.0


class AutoActionBreaker:
    """auto 动作失败率熔断器（动作类型 scope）。"""

    def __init__(self, conn, notify=None, *, rate: float | None = None,
                 window: int | None = None, canary_percent: int | None = None,
                 canary_success_min: int | None = None,
                 cooldown_s: float | None = None):
        self.conn = conn
        self.notify = notify or (lambda msg: None)
        self.rate = (rate if rate is not None
                     else _env_float(RATE_ENV, DEFAULT_RATE, 0.01, 1.0))
        self.window = (window if window is not None
                       else _env_int(WINDOW_ENV, DEFAULT_WINDOW, 1, 1000))
        self.canary_percent = (canary_percent if canary_percent is not None
                               else _env_int(CANARY_PERCENT_ENV,
                                             DEFAULT_CANARY_PERCENT, 0, 100))
        self.canary_success_min = (
            canary_success_min if canary_success_min is not None
            else _env_int(CANARY_SUCCESS_ENV, DEFAULT_CANARY_SUCCESS_MIN,
                          1, 1000))
        self.cooldown_s = (cooldown_s if cooldown_s is not None
                           else _env_float(COOLDOWN_ENV, DEFAULT_COOLDOWN_S,
                                           0.0, MAX_COOLDOWN_S))
        self.conn.execute(DDL_BREAKER)
        self.conn.commit()

    # ---------- 状态查询 ----------
    def _row(self, action: str) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM recovery_auto_breaker WHERE action_type=?",
            (action,)).fetchone()
        return dict(r) if r else None

    def state(self, action: str) -> str:
        row = self._row(action)
        return row["state"] if row else ST_CLOSED

    def snapshot(self, action: str) -> dict:
        row = self._row(action)
        if not row:
            return {"action_type": action, "state": ST_CLOSED,
                    "failure_rate": 0.0, "open_count": 0,
                    "canary_successes": 0, "updated_at": None}
        return {"action_type": action, "state": row["state"],
                "failure_rate": row["failure_rate"],
                "open_count": int(row["open_count"]),
                "canary_successes": int(row["canary_successes"]),
                "updated_at": row["updated_at"]}

    # ---------- 派发前问询（orchestrator._gate 调用） ----------
    def allow_auto(self, action: str, *, seed: str) -> bool:
        """该动作此任务是否仍走 auto；False → 调用方回落人工确认。

        OPEN 且冷却到期 → 转 CANARY（通知），再按灰度比例放行；
        CANARY 按 sha256(seed) 确定性灰度（默认 10%）。
        """
        if action not in GOVERNED_ACTIONS:
            return False
        row = self._row(action)
        if row is None or row["state"] == ST_CLOSED:
            return True
        if row["state"] == ST_OPEN:
            cooldown = min(self.cooldown_s
                           * (2 ** max(0, int(row["open_count"]) - 1)),
                           MAX_COOLDOWN_S)
            if self.cooldown_s <= 0 or \
                    datetime.now(timezone.utc).timestamp() \
                    - _parse(row["opened_at"]) >= cooldown:
                self._set_state(action, ST_CANARY, canary_successes=0)
                self.notify(f"🟡 recovery auto 熔断 {action}: OPEN→CANARY"
                            f"（灰度 {self.canary_percent}% 放行，其余人工）")
                return self._canary_hit(seed)
            return False
        return self._canary_hit(seed)

    def _canary_hit(self, seed: str) -> bool:
        digest = hashlib.sha256((seed or "").encode()).hexdigest()
        return int(digest[:8], 16) % 100 < self.canary_percent

    # ---------- 执行结果回写（orchestrator.execute 调用） ----------
    def record_outcome(self, action: str, *, success: bool,
                       task_id: str = "") -> None:
        """auto 执行结果回写：滚动失败率触发 OPEN / canary 成功推进恢复。"""
        if action not in GOVERNED_ACTIONS:
            return
        row = self._row(action)
        state = row["state"] if row else ST_CLOSED
        if state == ST_OPEN:
            return  # OPEN 期间不应有 auto 执行；防御性忽略
        rate, samples = self._failure_rate(action)
        if state == ST_CLOSED:
            if samples >= self.window and rate >= self.rate:
                oc = (int(row["open_count"]) + 1) if row else 1
                self._set_state(action, ST_OPEN, failure_rate=rate,
                                open_count=oc, canary_successes=0,
                                opened=True)
                self.notify(f"🔴 recovery auto 熔断触发 {action}: "
                            f"失败率 {rate:.0%}≥阈值 {self.rate:.0%}"
                            f"（近 {samples} 次 auto 执行），降级人工确认")
            return
        # CANARY：灰度探测结果驱动恢复/重开
        if success:
            done = int(row["canary_successes"]) + 1
            if done >= self.canary_success_min:
                self._set_state(action, ST_CLOSED, failure_rate=rate,
                                canary_successes=0)
                self.notify(f"🟢 recovery auto 熔断恢复 {action}: "
                            f"灰度连续成功 {done} 次，CANARY→CLOSED"
                            f"（全量恢复 auto）")
            else:
                self._set_state(action, ST_CANARY, failure_rate=rate,
                                canary_successes=done)
        else:
            oc = int(row["open_count"]) + 1
            self._set_state(action, ST_OPEN, failure_rate=rate,
                            open_count=oc, canary_successes=0, opened=True)
            self.notify(f"🔴 recovery auto 熔断 {action}: 灰度探测失败，"
                        f"CANARY→OPEN 重新降级人工确认")

    def _failure_rate(self, action: str) -> tuple[float, int]:
        """最近 WINDOW 个 auto 已执行结果的失败率（含本次，执行层已落账）。"""
        rows = self.conn.execute(
            "SELECT status FROM recovery_decisions"
            " WHERE approval_type='auto' AND approved_action=?"
            " AND status IN ('EXECUTED','EXECUTION_FAILED')"
            " ORDER BY updated_at DESC LIMIT ?",
            (action, self.window)).fetchall()
        samples = len(rows)
        if not samples:
            return 0.0, 0
        failed = sum(1 for r in rows if r["status"] == "EXECUTION_FAILED")
        return failed / samples, samples

    def _set_state(self, action: str, state: str, *, failure_rate: float = 0.0,
                   open_count: int | None = None,
                   canary_successes: int | None = None,
                   opened: bool = False) -> None:
        now = _now_iso()
        row = self._row(action)
        if row is None:
            self.conn.execute(
                "INSERT INTO recovery_auto_breaker (action_type, state,"
                " failure_rate, opened_at, open_count, canary_successes,"
                " updated_at) VALUES (?,?,?,?,?,?,?)",
                (action, state, failure_rate, now if opened else None,
                 open_count or 0, canary_successes or 0, now))
        else:
            sets = ["state=?", "failure_rate=?", "updated_at=?"]
            vals: list = [state, failure_rate, now]
            if opened:
                sets.append("opened_at=?")
                vals.append(now)
            if open_count is not None:
                sets.append("open_count=?")
                vals.append(open_count)
            if canary_successes is not None:
                sets.append("canary_successes=?")
                vals.append(canary_successes)
            vals.append(action)
            self.conn.execute(
                f"UPDATE recovery_auto_breaker SET {', '.join(sets)}"
                " WHERE action_type=?", vals)
        self.conn.commit()


# ---------- inbox 卡（api.inbox 合并数据源；状态机可观测） ----------
def inbox_auto_breaker_cards(conn) -> list[dict]:
    """OPEN/CANARY 熔断状态卡（CLOSED 不出卡，避免噪音）。"""
    try:
        rows = conn.execute(
            "SELECT action_type, state, failure_rate, open_count,"
            " canary_successes, updated_at FROM recovery_auto_breaker"
            " WHERE state IN ('OPEN','CANARY') ORDER BY action_type"
        ).fetchall()
    except Exception:
        return []
    cards = []
    for r in rows:
        cards.append({
            "kind": "recovery_auto_breaker",
            "severity": "high" if r["state"] == ST_OPEN else "medium",
            "action_type": r["action_type"],
            "state": r["state"],
            "failure_rate": r["failure_rate"],
            "open_count": int(r["open_count"]),
            "canary_successes": int(r["canary_successes"]),
            "updated_at": r["updated_at"],
            "policy_version": AUTO_BREAKER_VERSION,
        })
    return cards
