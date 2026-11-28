"""FIX-17 Phase 3 Zombie Reconciler：每 tick 自动执行规格书三场景决策树。

- 场景 A：probe RESUMABLE（进程死但 rollout 完整、目标匹配）→ 附证据回 ACTIVE 复用；
- 场景 B：状态存疑（UNKNOWN/IN_PROGRESS/BRIDGE_UNAVAILABLE）→ 保持不动，按
  1m/5m/15m/1h 指数退避重探，每 (binding,state) 只通知一次，状态翻转才再通知；
- 场景 C：probe 判定不可恢复（NO_ROLLOUT/CORRUPT/NOT_FOUND/TARGET_MISMATCH/
  WORKSPACE_MISMATCH）→ 走 allocator._terminate + repository.release 终结释放；
- backend='unresolved' 的遗留绑定：probe bridge session_info 拿真实 backend，
  走 resolve_legacy_target，成功即解除隔离继续对账；
- 全程幂等（CAS+version）；有活跃 attempt 的绑定绝不自动 RELEASE；
  每 tick 只汇总动作数，零动作静默。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .session_adapter import BridgeSessionAdapter
from .session_policy import (ProbeResult, ProbeStatus, SessionState)
from .session_repository import (SchedulerFenced, SessionConflict, VersionConflict)

PROBE_EVENT = "session.reconcile_probe"
NOTIFY_KEY_PREFIX = "reconcile:notify"
BACKOFF_SECONDS = (60, 300, 900, 3600)
TERMINAL_STATUSES = {ProbeStatus.NO_ROLLOUT, ProbeStatus.NOT_FOUND, ProbeStatus.CORRUPT,
                     ProbeStatus.TARGET_MISMATCH, ProbeStatus.WORKSPACE_MISMATCH}
STUCK_STATUSES = {ProbeStatus.UNKNOWN, ProbeStatus.IN_PROGRESS, ProbeStatus.BRIDGE_UNAVAILABLE}
# REASSIGN-CONSISTENCY（2026-11-24 事故档 manual-reassign-unknown-binding 修法2）：
# UNKNOWN+CREATE_NOT_LOCATED（桥找不到 create 请求 → 会话从未真正建立）的
# 对账退避必须有上限——曾无限"退避重探，禁止新建"静默搁浅 22 小时。
# 超限转 QUARANTINED 并出 inbox 卡"待人工"，绝不无限静默退避。
CREATE_NOT_LOCATED_RETRY_LIMIT = 10
CREATE_NOT_LOCATED_WINDOW_HOURS = 24
QUARANTINE_INBOX_KIND = "session_quarantine"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SessionReconciler:
    def __init__(self, ledger, bridges, session_allocator=None, notify=None, *,
                 stale_minutes: int = 5):
        self.ledger = ledger
        self.bridges = bridges
        if session_allocator is None:
            from .session_allocator import SessionAllocator
            session_allocator = SessionAllocator(ledger, bridges)
        self.session_allocator = session_allocator
        self.repository = session_allocator.repository
        self.notify = notify or (lambda text: None)
        self.stale_minutes = stale_minutes

    # ---------- 主入口：调度器每 tick 调一次 ----------
    def reconcile_stale(self) -> dict:
        """扫描并对账 stale 绑定；返回动作计数，零动作不通知。"""
        actions = {"reconciled": 0, "terminated": 0, "kept": 0, "legacy_resolved": 0,
                   "quarantined": 0}
        for binding in self._stale_bindings():
            try:
                self._reconcile_one(dict(binding), actions)
            except (VersionConflict, SessionConflict, SchedulerFenced):
                continue  # CAS 输给并发 allocator：下个 tick 重扫
        if actions["reconciled"] or actions["terminated"] or actions["legacy_resolved"] \
                or actions.get("quarantined"):
            self.notify("🔁 session reconciler: "
                        + json.dumps({k: v for k, v in actions.items() if v},
                                     ensure_ascii=False))
        return actions

    def _stale_bindings(self) -> list[dict]:
        cutoff = (_now() - timedelta(minutes=self.stale_minutes)).isoformat()
        rows = self.ledger.conn.execute(
            "SELECT * FROM task_sessions WHERE state IN ('UNKNOWN','SUSPECT','QUARANTINED')"
            " OR (state='ACTIVE' AND COALESCE(last_progress_at, updated_at) <= ?)",
            (cutoff,)).fetchall()
        return [dict(row) for row in rows]

    # ---------- 单绑定决策树 ----------
    def _reconcile_one(self, binding: dict, actions: dict) -> None:
        state = binding["state"]
        # REASSIGN-CONSISTENCY：超限 UNKNOWN+CREATE_NOT_LOCATED 不再退避重探，
        # 直接转 QUARANTINED + inbox 卡（事故档：无限静默退避搁浅 22 小时）。
        if self._quarantine_exceeded(binding):
            self._quarantine_create_not_located(binding, actions)
            return
        if not self._backoff_due(binding):
            return
        legacy = binding["backend"] == "unresolved"
        if legacy:
            binding = self._resolve_legacy(binding, actions)
            if not binding:
                return
        target = json.loads(binding["resolved_target_json"])
        bridge = self.bridges.get(target["route_key"])
        if bridge is None:
            self._notify_once(binding, state, f"route {target['route_key']} 不在本调度器桥表，跳过")
            return
        adapter = BridgeSessionAdapter(bridge)
        probe = (adapter.reconcile(binding, target)
                 if state == SessionState.UNKNOWN.value and not legacy
                 else adapter.probe(binding, target))
        self._record_probe(binding, probe)
        state = self.repository.get(binding["id"])["state"]
        if state == SessionState.RELEASED.value:
            return
        binding = self.repository.get(binding["id"])
        if probe.status in TERMINAL_STATUSES:
            self._terminate(binding, probe, actions)
        elif probe.status == ProbeStatus.RESUMABLE:
            self._reactivate(binding, probe, actions)
        elif probe.status in STUCK_STATUSES:
            actions["kept"] += 1
            self._notify_once(binding, state,
                              f"对账存疑（{state}/{probe.status.value}）："
                              f"{json.dumps(probe.evidence, ensure_ascii=False)[:300]}，"
                              "退避重探，禁止新建")

    def _create_not_located_window_exceeded(self, binding: dict) -> bool:
        """首探在窗口外（很久以前就 CREATE_NOT_LOCATED 的存量）→ 立即转 QUARANTINED。"""
        first = self.ledger.conn.execute(
            "SELECT recorded_at FROM events WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type=? ORDER BY recorded_at LIMIT 1",
            (binding["id"], PROBE_EVENT)).fetchone()
        if not first:
            return False
        return (_now() - datetime.fromisoformat(first["recorded_at"])
                > timedelta(hours=CREATE_NOT_LOCATED_WINDOW_HOURS))

    def _quarantine_exceeded(self, binding: dict) -> bool:
        """UNKNOWN + CREATE_NOT_LOCATED 退避重探超上限 → 转 QUARANTINED 出 inbox 卡。"""
        if not (binding["state"] == SessionState.UNKNOWN.value
                and self._last_probe_reason(binding) == "CREATE_NOT_LOCATED"):
            return False
        if self._create_not_located_window_exceeded(binding):
            return True
        attempts = self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type=?", (binding["id"], PROBE_EVENT)
        ).fetchone()[0]
        return attempts >= CREATE_NOT_LOCATED_RETRY_LIMIT

    def _last_probe_reason(self, binding: dict) -> str | None:
        row = self.ledger.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type=? ORDER BY recorded_at DESC LIMIT 1",
            (binding["id"], PROBE_EVENT)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload_json"] or "{}").get("evidence", {}).get("reason")
        except json.JSONDecodeError:
            return None

    def _quarantine_create_not_located(self, binding: dict, actions: dict) -> None:
        """超限 UNKNOWN+CREATE_NOT_LOCATED → QUARANTINED（占据唯一索引，禁止新建）
        + 事件审计 + inbox 卡"待人工"，绝不无限静默退避。"""
        try:
            fresh = self.repository.transition(
                binding["id"], SessionState.QUARANTINED,
                expected_state=binding["state"],
                expected_version=self._quarantine_probe_version(binding),
                event_type="session.quarantined_create_not_located",
                payload={"reason": "CREATE_NOT_LOCATED_RETRY_LIMIT_EXCEEDED",
                         "retry_limit": CREATE_NOT_LOCATED_RETRY_LIMIT,
                         "window_hours": CREATE_NOT_LOCATED_WINDOW_HOURS})
        except (VersionConflict, SessionConflict, SchedulerFenced):
            # CAS 输给并发 allocator/reconciler tick：本 tick 放弃，下个 tick 重扫
            return
        actions["quarantined"] = actions.get("quarantined", 0) + 1
        self.notify(f"🚧 绑定 {binding['id'][:8]} task {binding['task_id'][:8]}："
                    "UNKNOWN+CREATE_NOT_LOCATED 对账超上限，转 QUARANTINED 待人工"
                    f"（{CREATE_NOT_LOCATED_RETRY_LIMIT} 次/{CREATE_NOT_LOCATED_WINDOW_HOURS}h）")
        self._write_quarantine_inbox_card(fresh, binding)

    def _quarantine_probe_version(self, binding: dict) -> int:
        """种子的 reconcile_probe 事件占用了 binding 行版本号段（seed 只插
        events 不增 task_sessions.version，但 _event 以行版本作事件号）——
        转 QUARANTINED 前把版本对齐到已用事件号，防 UNIQUE 撞车。"""
        # R2.5：session 事件版本走统一 writer（session_repository._event），
        # 此处读 MAX 仅作对账基准（行版本需 ≥ 已用事件号的旧约定保留）
        max_version = self.ledger.conn.execute(
            "SELECT COALESCE(MAX(aggregate_version), 0) FROM events"
            " WHERE aggregate_type='session' AND aggregate_id=?",
            (binding["id"],)).fetchone()[0]
        if max_version > binding["version"]:
            # R2.5：行版本必须越过已用事件号段，但不能停在事件号上——
            # transition 的 CAS 守卫 `version=binding["version"]` 以旧值为
            # 条件，_event 会在同一值上分配下一个事件版本（= max+1），
            # 行版本停在 max 恰好与下一次分配撞 UNIQUE。+1 让行版本
            # 恒 > 已用最大事件号（对齐未知事件产生的空洞）。
            self.ledger.conn.execute(
                "UPDATE task_sessions SET version=? WHERE id=? AND version=?",
                (max_version + 1, binding["id"], binding["version"]))
            # 对账：heads 是分配轨道，行版本对齐后把它推进到已用最大
            # 事件号——本函数本就是"对齐未知写入"的对账点，下一次分配的
            # 版本落在 max+1，越过中间空洞，不再撞种子/旁路事件占用的号。
            self.ledger.conn.execute(
                "INSERT INTO aggregate_heads (aggregate_type, aggregate_id, version)"
                " VALUES ('session', ?, ?)"
                " ON CONFLICT(aggregate_type, aggregate_id)"
                " DO UPDATE SET version=excluded.version",
                (binding["id"], max_version))
            self.ledger.conn.commit()
            binding["version"] = max_version + 1
        return binding["version"]

    def _write_quarantine_inbox_card(self, fresh: dict, binding: dict) -> None:
        """inbox 卡落 events（idempotent）：待人工处置 QUARANTINED 绑定。"""
        key = f"session_quarantine:{binding['id']}"
        if self.ledger.conn.execute(
                "SELECT 1 FROM events WHERE idempotency_key=?", (key,)).fetchone():
            return
        try:
            title = ""
            if binding.get("task_id"):
                row = self.ledger.conn.execute(
                    "SELECT title FROM tasks WHERE task_id=?",
                    (binding["task_id"],)).fetchone()
                title = row["title"] if row else ""
        except Exception:
            title = ""
        try:
            self.repository.record_event(
                binding["id"], "session.quarantine_inbox_card",
                {"kind": QUARANTINE_INBOX_KIND, "severity": "high",
                 "task_id": binding.get("task_id"), "task_title": title,
                 "binding_id": binding["id"],
                 "reason_code": "CREATE_NOT_LOCATED_RETRY_LIMIT_EXCEEDED",
                 "suggested_action": ("人工检查 .ledger-quarantine 现场：确认旧会话从未建立后"
                                      "强制 RELEASE（terminal_reason=OWNER_RESET）或运行期改派"),
                 "quarantined_at": _now().isoformat()},
                idempotency_key=key,
                expected_version=fresh["version"])
        except (VersionConflict, SessionConflict, SchedulerFenced):
            # 卡是尽力而为的可见化：写不进去不逆转已完成的 QUARANTINED 语义，
            # 下个 tick 由 _quarantine_exceeded 幂等重试
            return

    def _backoff_due(self, binding: dict) -> bool:
        rows = self.ledger.conn.execute(
            "SELECT recorded_at FROM events WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type IN (?, 'session.reconcile_progress')"
            " ORDER BY recorded_at DESC LIMIT 1",
            (binding["id"], PROBE_EVENT)).fetchone()
        if not rows:
            return True
        last = datetime.fromisoformat(rows["recorded_at"])
        attempt_no = self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type IN (?, 'session.reconcile_progress')",
            (binding["id"], PROBE_EVENT)).fetchone()[0]
        delay = BACKOFF_SECONDS[min(attempt_no - 1, len(BACKOFF_SECONDS) - 1)]
        return _now() >= last + timedelta(seconds=delay)

    def _record_probe(self, binding: dict, probe: ProbeResult) -> None:
        # SESSION-ANNOT：桥回报的视图 id 与绑定 id 不同 → 登记进 alt_session_ids（双视图归一）
        if probe.session_id and probe.session_id != binding.get("session_id"):
            try:
                from ledger.session_annotations import register_alt_session_id
                register_alt_session_id(self.ledger.conn,
                                        binding.get("session_id"),
                                        probe.session_id)
            except Exception:
                pass  # 归一登记是尽力而为，不影响对账主流程
        attempt_no = self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type=?", (binding["id"], PROBE_EVENT)).fetchone()[0]
        self.repository.record_event(
            binding["id"], PROBE_EVENT,
            {"probe_status": probe.status.value, "evidence": probe.evidence},
            idempotency_key=f"reconcile:probe:{binding['id']}:{attempt_no + 1}",
            expected_version=binding["version"])

    # ---------- 场景 A：RESUMABLE → ACTIVE 复用 ----------
    def _reactivate(self, binding: dict, probe: ProbeResult, actions: dict) -> None:
        if binding["state"] == SessionState.ACTIVE.value:
            self.repository.record_event(
                binding["id"], "session.reconcile_progress",
                {"evidence": {"resumable_confirmed": True},
                 "last_seen_at": _now().isoformat()},
                expected_version=binding["version"])
            return
        self.repository.transition(
            binding["id"], SessionState.ACTIVE, expected_state=binding["state"],
            expected_version=binding["version"], event_type="session.reconciled",
            payload={"evidence": probe.evidence, "reconciled_by": "zombie_reconciler"},
            updates={"session_id": probe.session_id or binding["session_id"],
                     "last_seen_at": _now().isoformat(),
                     "last_progress_at": _now().isoformat()})
        actions["reconciled"] += 1

    # ---------- 场景 C：确认不可恢复 → 终结释放 ----------
    def _terminate(self, binding: dict, probe: ProbeResult, actions: dict) -> None:
        if self._has_active_attempt(binding["id"]):
            self._notify_once(binding, binding["state"],
                              f"probe 判 {probe.status.value} 但存在活跃 attempt，"
                              "不自动 RELEASE，等取消协议收尾")
            actions["kept"] += 1
            return
        if binding["state"] == SessionState.QUARANTINED.value:
            binding = self.repository.transition(
                binding["id"], SessionState.TERMINATING, expected_state=binding["state"],
                expected_version=binding["version"], event_type="session.termination_requested",
                payload={"probe_status": probe.status.value, "evidence": probe.evidence,
                         "reconciled_by": "zombie_reconciler"},
                updates={"terminal_reason_code": probe.status.value})
        result = self.session_allocator._terminate(binding, probe, BridgeSessionAdapter(
            self.bridges[json.loads(binding["resolved_target_json"])["route_key"]]))
        if result.decision.value == "TERMINATE":
            actions["terminated"] += 1
            self.notify(f"🪦 绑定 {binding['id'][:8]} task {binding['task_id'][:8]} 已终结释放"
                        f"（{binding['terminal_reason_code']}），证据："
                        f"{json.dumps(probe.evidence, ensure_ascii=False)[:300]}")
        else:
            actions["kept"] += 1
            self._notify_once(binding, "TERMINATING",
                              f"终结未确认：{result.reason_code}，退避重试")

    def _has_active_attempt(self, binding_id: str) -> bool:
        row = self.ledger.conn.execute(
            "SELECT 1 FROM attempts WHERE session_binding_id=? AND status IN"
            " ('created','launching','running','suspected','lost','cancel_requested',"
            "'cancelled_with_recovery_required')", (binding_id,)).fetchone()
        return row is not None

    # ---------- unresolved 遗留绑定：resolve_legacy_target ----------
    def _resolve_legacy(self, binding: dict, actions: dict) -> dict | None:
        if binding["state"] == SessionState.QUARANTINED.value:
            try:
                binding = self.repository.transition(
                    binding["id"], SessionState.UNKNOWN, expected_state=binding["state"],
                    expected_version=binding["version"], event_type="session.reconcile_probe",
                    payload={"reason": "LEGACY_BACKEND_LOOKUP"})
            except VersionConflict:
                return None
        bridge = self.bridges.get(json.loads(binding["resolved_target_json"])["route_key"])
        if bridge is None or not binding.get("session_id"):
            self._notify_once(binding, "UNKNOWN", "unresolved 遗留绑定缺 route/session，等人工")
            return None
        try:
            info = bridge.session_info(binding["session_id"])
            metadata = info.get("metadata") or info
            backend = metadata.get("resolved_backend") or metadata.get("backend")
        except Exception:
            backend = None
        if not backend:
            self._notify_once(binding, "UNKNOWN", "unresolved 遗留绑定 backend 查询失败，退避重探")
            return None
        target = {**json.loads(binding["resolved_target_json"]), "cli_adapter": backend}
        binding = self.repository.resolve_legacy_target(
            binding["id"], target,
            {"backend_actual": backend, "session_id": binding["session_id"],
             "reconciled_by": "zombie_reconciler"})
        actions["legacy_resolved"] += 1
        self.notify(f"🧩 遗留绑定 {binding['id'][:8]} 解析实际 backend={backend}，解除隔离")
        return binding

    # ---------- 每 (binding,state) 只通知一次 ----------
    def _notify_once(self, binding: dict, state: str, text: str) -> None:
        key = f"{NOTIFY_KEY_PREFIX}:{binding['id']}:{state}"
        exists = self.ledger.conn.execute(
            "SELECT 1 FROM events WHERE idempotency_key=?", (key,)).fetchone()
        if exists:
            return
        self.repository.record_event(binding["id"], "session.reconcile_notified",
                                     {"message": text, "state": state},
                                     idempotency_key=key,
                                     expected_version=self.repository.get(binding["id"])["version"])
        self.notify(f"⚠️ session {binding['id'][:8]}（task {binding['task_id'][:8]}，{state}）：{text}")
