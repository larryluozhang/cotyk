"""三 scope 熔断器（v1.0 规格书 §5 资源治理，AUTO-2）。

Task/Backend/Provider 三 scope；Backend/Provider 连续 3 次 infra 失败 →
OPEN 停派该 scope → 冷却到期 HALF_OPEN 放 1 个探测任务 → 成功 CLOSED、
失败立即重开。防恢复风暴：每次重开冷却翻倍（渐进），上限 1 小时。

复用 AUTO-1 的 circuit_breakers 表；open_count 列由本模块幂等迁移补齐。
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone

THRESHOLD = 3
BASE_COOLDOWN_S = 300.0
MAX_COOLDOWN_S = 3600.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return 0.0


class CircuitBreakers:
    def __init__(self, conn, notify=None, *, threshold: int = THRESHOLD,
                 base_cooldown_s: float = BASE_COOLDOWN_S,
                 rng=random.uniform):
        self.conn = conn
        self.notify = notify or (lambda t: print(t))
        self.threshold = threshold
        self.base_cooldown_s = base_cooldown_s
        self.rng = rng
        self._ensure_column()

    def _ensure_column(self) -> None:
        cols = {r["name"] for r in self.conn.execute(
            "PRAGMA table_info(circuit_breakers)")}
        if "open_count" not in cols:
            self.conn.execute(
                "ALTER TABLE circuit_breakers ADD COLUMN open_count"
                " INTEGER NOT NULL DEFAULT 0")

    # ---------- 状态查询 ----------
    def _row(self, scope_type: str, scope_key: str) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM circuit_breakers WHERE scope_type=? AND scope_key=?",
            (scope_type, scope_key)).fetchone()
        return dict(r) if r else None

    def state(self, scope_type: str, scope_key: str) -> str:
        row = self._row(scope_type, scope_key)
        return row["state"] if row else "CLOSED"

    def allow(self, scope_type: str, scope_key: str) -> bool:
        """派单前问询。OPEN 冷却到期 → 转 HALF_OPEN 放行 1 个探测；
        HALF_OPEN 有探测在途（60s 探测租约内）→ 拒绝后续，防恢复风暴。"""
        row = self._row(scope_type, scope_key)
        if row is None:
            return True
        st = row["state"]
        if st == "CLOSED":
            return True
        if st == "OPEN":
            cooldown = self._cooldown(row)
            if time.time() - _parse(row["opened_at"]) >= cooldown:
                self.conn.execute(
                    "UPDATE circuit_breakers SET state='HALF_OPEN',"
                    " half_open_at=?, updated_at=? WHERE scope_type=?"
                    " AND scope_key=?",
                    (_now_iso(), _now_iso(), scope_type, scope_key))
                self.notify(f"🟡 熔断器 {scope_type}:{scope_key} OPEN→HALF_OPEN"
                            f"（放 1 个探测任务）")
                return True
            return False
        # HALF_OPEN：探测租约 60s 内只放一个；租约过期视为探测无果，续等下轮
        return time.time() - _parse(row["half_open_at"]) > 60

    def _cooldown(self, row: dict) -> float:
        n = int(row.get("open_count") or 0)
        return min(self.base_cooldown_s * (2 ** max(0, n - 1)),
                   MAX_COOLDOWN_S)

    # ---------- 记录 ----------
    def record_failure(self, scope_type: str, scope_key: str) -> None:
        now = _now_iso()
        row = self._row(scope_type, scope_key)
        if row is None:
            self.conn.execute(
                "INSERT INTO circuit_breakers (scope_type, scope_key, state,"
                " failure_count, updated_at) VALUES (?,?,'CLOSED',0,?)",
                (scope_type, scope_key, now))
            row = self._row(scope_type, scope_key)
        st, count = row["state"], int(row["failure_count"]) + 1
        if st == "HALF_OPEN":
            # 探测失败：立即重开（冷却渐进翻倍）
            oc = int(row.get("open_count") or 0) + 1
            self.conn.execute(
                "UPDATE circuit_breakers SET state='OPEN', failure_count=?,"
                " opened_at=?, open_count=?, updated_at=?"
                " WHERE scope_type=? AND scope_key=?",
                (count, now, oc, now, scope_type, scope_key))
            self.notify(f"🔴 熔断器 {scope_type}:{scope_key} 探测失败重开"
                        f"（冷却 {self._cooldown({**row, 'open_count': oc})/60:.0f}"
                        f" 分钟）")
        elif count >= self.threshold:
            if st == "CLOSED":
                oc = int(row.get("open_count") or 0) + 1
                self.conn.execute(
                    "UPDATE circuit_breakers SET state='OPEN', failure_count=?,"
                    " opened_at=?, open_count=?, updated_at=?"
                    " WHERE scope_type=? AND scope_key=?",
                    (count, now, oc, now, scope_type, scope_key))
                self.notify(f"🔴 熔断器 {scope_type}:{scope_key} OPEN（连续 "
                            f"{count} 次基础设施失败，停派该 scope）")
            else:
                self.conn.execute(
                    "UPDATE circuit_breakers SET failure_count=?, updated_at=?"
                    " WHERE scope_type=? AND scope_key=?",
                    (count, now, scope_type, scope_key))
        else:
            self.conn.execute(
                "UPDATE circuit_breakers SET failure_count=?, updated_at=?"
                " WHERE scope_type=? AND scope_key=?",
                (count, now, scope_type, scope_key))

    def record_success(self, scope_type: str, scope_key: str) -> None:
        now = _now_iso()
        row = self._row(scope_type, scope_key)
        reopened = bool(row) and row["state"] == "HALF_OPEN"
        self.conn.execute(
            "INSERT INTO circuit_breakers (scope_type, scope_key, state,"
            " failure_count, open_count, updated_at)"
            " VALUES (?,?,'CLOSED',0,0,?)"
            " ON CONFLICT(scope_type, scope_key) DO UPDATE SET"
            " state='CLOSED', failure_count=0, open_count=0,"
            " updated_at=excluded.updated_at",
            (scope_type, scope_key, now))
        if reopened:
            self.notify(f"🟢 熔断器 {scope_type}:{scope_key} 探测成功，"
                        f"HALF_OPEN→CLOSED")
