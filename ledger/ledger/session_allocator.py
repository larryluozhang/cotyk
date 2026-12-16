"""Session Creation Is A Governed State Transition, Not A Fallback Operation."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from .core import LedgerError, VersionConflict, _now
from . import targets as route_targets
from .session_adapter import BridgeSessionAdapter, resolved_target
from .session_policy import (UNMAPPED_TERMINAL_FALLBACK, AllocationResult, CreateReason,
                             Decision, ProbeResult, ProbeStatus, SessionState,
                             TERMINAL_REASON_TO_CREATE_REASON, canonical_json, decide,
                             target_fingerprint)
from .session_repository import (IdempotencyConflict, SchedulerFenced, SessionConflict,
                                 SessionRepository, immediate_transaction)


TURN_OWNER_ELIGIBLE_STATES = ("launching", "running")
TURN_CONFIRM_GRACE_SECONDS = 300
TURN_CONFIRM_FALLBACK_SECONDS = 6 * 3600


def turn_confirm_deadline(turn: dict, attempt: dict | None) -> str:
    """未确认 turn 的确认时限（ISO 串，可与 _now() 直接字典序比较）。

    兜底时限按 turn 最后一次状态变化起算，环境变量
    TASK_LEDGER_TURN_CONFIRM_TIMEOUT_SECONDS 可覆盖（<=0 关闭兜底，
    只认 attempt 硬截止）；attempt 有 deadline_at 时取两者较晚者加宽限。
    """
    base = datetime.fromisoformat(turn["updated_at"])
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    fallback = float(os.environ.get("TASK_LEDGER_TURN_CONFIRM_TIMEOUT_SECONDS",
                                    TURN_CONFIRM_FALLBACK_SECONDS))
    candidates = []
    if fallback > 0:
        candidates.append(base + timedelta(seconds=fallback))
    if attempt and attempt.get("deadline_at"):
        hard = datetime.fromisoformat(attempt["deadline_at"])
        if hard.tzinfo is None:
            hard = hard.replace(tzinfo=timezone.utc)
        candidates.append(hard)
    deadline = max(candidates) + timedelta(seconds=TURN_CONFIRM_GRACE_SECONDS)
    return deadline.astimezone(timezone.utc).isoformat()


class SessionAllocator:
    # FIX-18 缺口3：BLOCK 决策曾完全静默（无 inbox 项无日志，任务卡 pending 无人知，
    # 2026-11-18 一晚三次）。统一出口：写 session_blocks（task+reason 幂等）+ 通知一次。
    BLOCK_ACTIONS = {
        "QUARANTINE_REQUIRES_RECONCILIATION":
            "人工检查 .ledger-quarantine 现场，确认后走 reconciler 恢复或人工重派",
        "NO_AUTHORIZED_CREATE_REASON":
            "人工授权会话重建（确认旧会话归属与处置后再派）",
        "STALE_SCHEDULER":
            "调度器租约被接管：确认无双主后重启调度器或人工重派",
        "SESSION_CONFLICT":
            "检查 attempt/会话归属冲突（详情见 evidence）后人工重派",
        "INVALID_SESSION_OPERATION":
            "内部错误：ensure_session 的 operation 参数非法，排查调用方",
    }

    def __init__(self, ledger, bridges, *, scheduler_id: str | None = None,
                 fencing_token: int | None = None, notify=None):
        self.ledger = ledger
        self.bridges = bridges
        self.repository = SessionRepository(ledger)
        self.scheduler_id = scheduler_id or uuid.uuid4().hex
        self.fencing_token = fencing_token
        self.notify = notify or (lambda t: None)
        self._ensure_block_table()

    def _ensure_block_table(self) -> None:
        self.ledger.conn.execute(
            "CREATE TABLE IF NOT EXISTS session_blocks ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " task_id TEXT NOT NULL,"
            " binding_id TEXT,"
            " reason_code TEXT NOT NULL,"
            " evidence_json TEXT NOT NULL DEFAULT '{}',"
            " created_at TEXT NOT NULL,"
            " UNIQUE (task_id, reason_code))")

    def _block(self, task, binding, reason_code: str, evidence: dict | None = None) -> AllocationResult:
        """BLOCK 决策统一出口：入库可见 + notify 一次（同 task+reason 不重复打扰）。"""
        try:
            task_id = (task or {}).get("task_id") if isinstance(task, dict) else task
            now = _now()
            self.ledger.conn.execute(
                "INSERT OR IGNORE INTO session_blocks"
                " (task_id, binding_id, reason_code, evidence_json, created_at)"
                " VALUES (?,?,?,?,?)",
                (task_id or "", (binding or {}).get("id") or "",
                 reason_code, canonical_json(evidence or {}), now))
            # INSERT OR IGNORE 命中幂等键时不触发通知：changes()==0 即重复
            fresh = self.ledger.conn.execute(
                "SELECT changes()").fetchone()[0] > 0
            if fresh:
                task_title = ""
                try:
                    task_title = self.ledger.get_task(task_id)["title"]
                except Exception:
                    pass
                self.notify(
                    f"🛑 会话分配 BLOCK：任务 {task_id[:8] if task_id else '?'}"
                    f"（{task_title}）\n原因：{reason_code}\n"
                    f"建议动作：{self.BLOCK_ACTIONS.get(reason_code, '人工介入排查')}"
                    + (f"\n证据：{json.dumps(evidence, ensure_ascii=False)[:300]}"
                       if evidence else ""))
        except Exception:
            pass  # 可见化失败不改变 BLOCK 语义本身
        return AllocationResult(Decision.BLOCK, binding or {}, reason_code,
                                evidence or {})

    def _claim_scheduler(self) -> int:
        if self.fencing_token is None:
            self.fencing_token = self.repository.acquire_scheduler(self.scheduler_id)
        else:
            self.fencing_token = self.repository.renew_scheduler(self.scheduler_id, self.fencing_token)
        return self.fencing_token

    def guard_scheduler(self) -> bool:
        try:
            self._claim_scheduler()
            return True
        except SchedulerFenced:
            return False

    def assert_scheduler_atomic(self, conn=None) -> None:
        """BEGIN IMMEDIATE 内校验调度器租约（owner+epoch 仍最新）。

        T14 防双写：旧调度器仅卡顿未死（T6 恢复）时，tick 开头查一次
        租约不能挡住同 tick 内的业务写入——SQLite 写锁只串行化物理写入，
        不判断租约合法性。所有调度器状态转换写入必须在校验与写入同一
        事务内执行（guard_scheduler_atomic / transition_task_guarded）。
        """
        conn = conn or self.ledger.conn
        with immediate_transaction(conn):
            self.repository.assert_scheduler(self.scheduler_id, self.fencing_token)

    def transition_task_guarded(self, task_id: str, to: str, **kw) -> int:
        """调度器状态转换：租约校验与业务写入同一 BEGIN IMMEDIATE 事务。"""
        conn = self.ledger.conn
        with immediate_transaction(conn):
            self.repository.assert_scheduler(self.scheduler_id, self.fencing_token)
            return self.ledger.transition_task(task_id, to, in_transaction=True, **kw)

    def transition_attempt_guarded(self, attempt_id: str, to: str, **kw) -> int:
        """调度器 attempt 状态转换：租约校验与业务写入同一事务（T14）。"""
        conn = self.ledger.conn
        with immediate_transaction(conn):
            self.repository.assert_scheduler(self.scheduler_id, self.fencing_token)
            return self.ledger.transition_attempt(attempt_id, to, in_transaction=True, **kw)

    def _route(self, contract: dict, binding: dict | None = None,
               task_id: str = ""):
        if binding and not contract.get("session_rotation_authorized"):
            target = json.loads(binding["resolved_target_json"])
            route_key = target["route_key"]
            bridge = self.bridges.get(route_key)
        elif not binding and (contract.get("restricted")
                              or contract.get("allowed_targets")):
            # ADR-REALM-v1 D2 防御闸：受限任务新鲜路由只走 Eligible Targets
            # 解析（授权∩就绪），解析不出即拒——绝不回退未授权/未就绪后端
            routing = route_targets.resolve_route(
                self.ledger.conn, self.bridges, contract, task_id=task_id)
            if not routing["resolved"]:
                raise LedgerError(f"route:{routing['fallback_reason']}")
            route_key = routing["resolved"]
            bridge = self.bridges.get(route_key) or route_targets.bridge_for(
                self.bridges, route_key)
        else:
            host = contract.get("host", "mac")
            requested = f"{host}:{contract.get('backend', 'claude')}"
            route_key = requested if requested in self.bridges else host
            bridge = self.bridges.get(route_key)
        if bridge is None:
            raise LedgerError(f"no bridge: {route_key}")
        target = resolved_target(bridge, route_key, contract)
        if binding:
            stored = json.loads(binding["resolved_target_json"])
            requested_workspace = stored.get("requested_workspace_identity", contract["repo"])
            if target["requested_workspace_identity"] == requested_workspace:
                target["workspace_identity"] = stored["workspace_identity"]
        return bridge, target

    def ensure_session(self, task: dict | str, attempt: dict | str, *,
                       operation: str = "allocate") -> AllocationResult:
        task = self.ledger.get_task(task) if isinstance(task, str) else task
        attempt = self.ledger.get_attempt(attempt) if isinstance(attempt, str) else attempt
        binding = {}
        try:
            if operation not in ("allocate", "inspect", "suspect"):
                return self._block(task, binding, "INVALID_SESSION_OPERATION")
            self._claim_scheduler()
            if not task or not attempt or task["task_id"] != attempt["task_id"]:
                raise SessionConflict("task and attempt ownership mismatch")
            contract = json.loads(task["contract"])
            binding = self.repository.active(task["task_id"])
            bridge, target = self._route(contract, binding, task_id=task["task_id"])
            adapter = BridgeSessionAdapter(bridge)
            if binding and binding["backend"] == "unresolved":
                info = bridge.session_info(binding["session_id"])
                metadata = info.get("metadata") or info
                actual_backend = metadata.get("resolved_backend") or metadata.get("backend")
                if not actual_backend:
                    return AllocationResult(Decision.RECONCILE, binding, "BACKEND_LOOKUP_FAILED")
                target["cli_adapter"] = actual_backend
                binding = self.repository.resolve_legacy_target(
                    binding["id"], target, {"backend_actual": actual_backend,
                                           "session_id": binding["session_id"]})
            if not binding and not self.repository.latest(task["task_id"]):
                binding = self._legacy_binding(task, attempt, target)
                if binding:
                    bridge, target = self._route(contract, binding, task_id=task["task_id"])
                    adapter = BridgeSessionAdapter(bridge)
            if binding and binding["state"] == SessionState.QUARANTINED.value:
                return self._block(task, binding, "QUARANTINE_REQUIRES_RECONCILIATION")
            if operation == "inspect" and not binding:
                return AllocationResult(Decision.REUSE, reason_code="NO_ACTIVE_BINDING")
            if operation == "suspect":
                if binding and binding["state"] == SessionState.ACTIVE.value:
                    binding = self.repository.transition(
                        binding["id"], SessionState.SUSPECT, expected_state=binding["state"],
                        expected_version=binding["version"], event_type="session.suspected",
                        payload={"attempt_id": attempt["attempt_id"]})
                return AllocationResult(Decision.RECONCILE, binding, "ATTEMPT_UNCONFIRMED")
            if not binding:
                previous = self.repository.latest(task["task_id"])
                reason = CreateReason.FIRST_SESSION
                if previous:
                    reason = TERMINAL_REASON_TO_CREATE_REASON.get(
                        previous["terminal_reason_code"])
                    if reason is None:
                        # FIX-DUAL-WHITELIST：未知终止码放行但记审计——映射缺失曾致
                        # NO_AUTHORIZED_CREATE_REASON 静默卡死整批重派（2026-11-21 实证）。
                        reason = UNMAPPED_TERMINAL_FALLBACK
                        self.repository.record_event(previous["id"],
                                                     "session.create_reason_audited", {
                            "previous_terminal_reason": previous["terminal_reason_code"],
                            "granted_create_reason": reason.value,
                        }, expected_version=previous["version"])
                binding, reserved = self.repository.reserve(
                    task, attempt, target, reason, {"previous_binding_id": previous.get("id")})
                if reserved:
                    return self._create_session(binding, task, contract, bridge)
            if binding["state"] == SessionState.ALLOCATING.value:
                if binding["create_started_at"]:
                    expired = not binding.get("create_lease_until") or binding["create_lease_until"] <= _now()
                    if not expired:
                        return AllocationResult(Decision.RECONCILE, binding, "CREATION_PENDING")
                    binding = self._unknown(binding, {"reason": "CREATE_LEASE_EXPIRED"})
                elif operation == "allocate":
                    return self._create_session(binding, task, contract, bridge)
                else:
                    return AllocationResult(Decision.RECONCILE, binding, "CREATION_PENDING")
            if binding["state"] == SessionState.TERMINATING.value:
                probe = ProbeResult(ProbeStatus(binding["terminal_reason_code"] or "UNKNOWN"))
                return self._terminate(binding, probe, adapter)
            probe = (adapter.reconcile(binding, target)
                     if binding["state"] in (SessionState.UNKNOWN.value, SessionState.SUSPECT.value)
                     else adapter.probe(binding, target))
            if (binding["session_id"] and probe.session_id
                    and probe.session_id != binding["session_id"]):
                probe = ProbeResult(ProbeStatus.UNKNOWN, evidence={"reason": "EXTERNAL_ID_MISMATCH"})
            binding = self.repository.record_event(binding["id"], "session.probe_completed", {
                "probe_result": {"status": probe.status.value, "evidence": probe.evidence},
            }, expected_version=binding["version"])
            decision = decide(binding, probe,
                              rotation_authorized=contract.get("session_rotation_authorized") is True)
            if decision == Decision.REUSE:
                session_id = probe.session_id or binding["session_id"]
                if not session_id:
                    return AllocationResult(Decision.RECONCILE, binding, "CREATE_RESPONSE_MISSING")
                pending = self.repository.pending_turn(binding["id"])
                if pending:
                    if (probe.evidence.get("turn_confirmed_completed") is True
                            and probe.evidence.get("turn_idempotency_key") == pending["idempotency_key"]):
                        self.repository.complete_turn(pending["idempotency_key"], "COMPLETED",
                                                      evidence=probe.evidence)
                        binding = self.repository.get(binding["id"])
                    else:
                        orphaned = self._settle_unconfirmed_turn(binding, pending, attempt, probe)
                        if orphaned is not None:
                            return orphaned
                        binding = self.repository.get(binding["id"])
                        return AllocationResult(Decision.RECONCILE, binding, "TURN_RESULT_UNCONFIRMED")
                if binding["state"] != SessionState.ACTIVE.value:
                    binding = self.repository.transition(
                        binding["id"], SessionState.ACTIVE, expected_state=binding["state"],
                        expected_version=binding["version"], event_type="session.reconciled",
                        payload={"evidence": probe.evidence}, updates={"session_id": session_id,
                                                                     "last_seen_at": _now()})
                if not binding["workspace_path"]:
                    workspace = (bridge.get_worktree(session_id) if contract.get("session_worktree", True)
                                 else {"path": contract["repo"]})
                    binding = self.repository.record_workspace(binding["id"], workspace)
                binding = self.repository.record_event(binding["id"], "session.reuse_decided", {
                    "decision": "REUSE", "attempt_id": attempt["attempt_id"],
                })
                return AllocationResult(Decision.REUSE, binding)
            if decision == Decision.TERMINATE:
                return self._terminate(binding, probe, adapter)
            if probe.status in (ProbeStatus.UNKNOWN, ProbeStatus.BRIDGE_UNAVAILABLE):
                binding = self._unknown(binding, probe.evidence)
            return AllocationResult(decision, binding, probe.status.value, probe.evidence)
        except SchedulerFenced as error:
            return self._block(task, binding, "STALE_SCHEDULER", {"error": str(error)})
        except VersionConflict as error:
            return AllocationResult(Decision.RECONCILE, binding, "CAS_CONFLICT", {"error": str(error)})
        except SessionConflict as error:
            return self._block(task, binding, "SESSION_CONFLICT", {"error": str(error)})
        except Exception as error:
            if binding and binding.get("state") not in (SessionState.RELEASED.value,
                                                        SessionState.QUARANTINED.value):
                try:
                    binding = self._unknown(self.repository.get(binding["id"]), {"error": str(error)})
                except (LedgerError, ValueError):
                    pass
            return AllocationResult(Decision.RECONCILE, binding, "BRIDGE_UNAVAILABLE", {"error": str(error)})

    def _legacy_binding(self, task: dict, attempt: dict, target: dict) -> dict:
        rows = self.ledger.conn.execute(
            "SELECT * FROM attempts WHERE task_id=? AND session_key IS NOT NULL"
            " AND session_key != '' AND session_binding_id IS NULL"
            " ORDER BY attempt_no DESC", (task["task_id"],)).fetchall()
        if not rows:
            return {}
        sessions = {row["session_key"] for row in rows}
        old = dict(rows[0])
        route_key = old["host_id"] or target["route_key"]
        old_bridge = self.bridges.get(route_key)
        contract = json.loads(task["contract"])
        target = resolved_target(old_bridge, route_key, contract) if old_bridge else {
            **target, "route_key": route_key, "host_id": route_key.split(":", 1)[0],
        }
        try:
            info = old_bridge.session_info(old["session_key"])
            metadata = info.get("metadata") or info
            actual_backend = metadata.get("resolved_backend") or metadata.get("backend")
        except Exception:
            actual_backend = None
        target["cli_adapter"] = actual_backend or "unresolved"
        binding, reserved = self.repository.reserve(
            task, attempt, target, CreateReason.LEGACY_MIGRATION,
            {"attempt_ids": [row["attempt_id"] for row in rows],
             "legacy_session_ids": sorted(sessions), "ownership_unconfirmed": True},
            legacy_session_id=old["session_key"],
            legacy_state=SessionState.QUARANTINED if len(sessions) > 1 else SessionState.UNKNOWN)
        return binding

    def _create_session(self, binding: dict, task: dict, contract: dict, bridge) -> AllocationResult:
        expected_hash = hashlib.sha256(canonical_json({
            "task_id": task["task_id"], "generation": binding["generation"],
            "resolved_target": json.loads(binding["resolved_target_json"]),
            "contract_hash": task["contract_hash"],
        }).encode()).hexdigest()
        if expected_hash != binding["request_hash"]:
            self.repository.record_event(binding["id"], "session.idempotency_conflict", {
                "idempotency_key": binding["idempotency_key"], "request_hash": expected_hash,
            })
            raise IdempotencyConflict("creation content changed after its generation was reserved")
        request = {
            "binding_id": binding["id"], "idempotency_key": binding["idempotency_key"],
            "request_hash": binding["request_hash"], "reason_code": binding["create_reason_code"],
            "fencing_token": self.fencing_token,
            "metadata": {"cwd": contract["repo"], "worktree": contract.get("session_worktree", True),
                         "dispatch_id": binding["create_dispatch_id"],
                         "binding_id": binding["id"], "task_id": task["task_id"],
                         "generation": binding["generation"],
                         "idempotency_key": binding["idempotency_key"],
                         "create_reason_code": binding["create_reason_code"],
                         "owner_agent_id": "dispatcher", "title": task["title"],
                         "permission_mode": "auto"},
        }
        # 模型池三层分离（2026-11-30）：派单建会话统一校验——Realm
        # Policy + 合同 backend + 目标桥能力（重试/改派走同一入口，撤权
        # 不豁免）。
        from ledger import model_pool as _model_pool
        target_route = json.loads(binding["resolved_target_json"]).get(
            "route_key", "")
        _model_pool.validate_model_request(
            self.ledger.conn,
            task_contract=contract,
            requested_model=contract.get("model") or "",
            execution_target=target_route,
            cli_default_model=getattr(bridge, "default_model", "") or "")
        binding = self.repository.start_creation(binding["id"], binding["version"], request=request,
                                                  scheduler_id=self.scheduler_id, epoch=self.fencing_token)
        try:
            self.repository.assert_creation(binding["id"], self.scheduler_id, self.fencing_token)
            session_id = bridge._create_session(request)
        except Exception as error:
            binding = self._unknown(binding, {"error": str(error), "create_response_lost": True})
            return AllocationResult(Decision.RECONCILE, binding, "CREATE_RESPONSE_UNKNOWN")
        if not session_id:
            binding = self._unknown(binding, {"reason": "EMPTY_CREATE_RESPONSE"})
            return AllocationResult(Decision.RECONCILE, binding, "CREATE_RESPONSE_UNKNOWN")
        binding = self.repository.transition(
            binding["id"], SessionState.ACTIVE, expected_state=binding["state"],
            expected_version=binding["version"], event_type="session.create_succeeded",
            updates={"session_id": session_id, "last_seen_at": _now()},
            payload={"session_id": session_id, "idempotency_key": binding["idempotency_key"]})
        try:
            workspace = (bridge.get_worktree(session_id) if contract.get("session_worktree", True)
                         else {"path": contract["repo"]})
            binding = self.repository.record_workspace(binding["id"], workspace)
        except Exception as error:
            binding = self._unknown(binding, {"reason": "WORKSPACE_UNCONFIRMED", "error": str(error)})
            return AllocationResult(Decision.RECONCILE, binding, "WORKSPACE_UNCONFIRMED")
        return AllocationResult(Decision.CREATE, binding)

    def _unknown(self, binding: dict, evidence: dict) -> dict:
        if binding["state"] in (SessionState.UNKNOWN.value, SessionState.RELEASED.value,
                                 SessionState.QUARANTINED.value):
            return binding
        return self.repository.transition(
            binding["id"], SessionState.UNKNOWN, expected_state=binding["state"],
            expected_version=binding["version"], event_type="session.create_unknown"
            if binding["state"] == SessionState.ALLOCATING.value else "session.probe_unknown",
            payload={"evidence": evidence})

    def _settle_unconfirmed_turn(self, binding: dict, pending: dict, attempt: dict,
                                 probe: ProbeResult) -> AllocationResult | None:
        """R1 超时上限：未确认 turn 不得无限期占着执行槽。

        占槽合法性有两个判据，任一不成立即判 NOT_FOUND 走 terminate 回收：
        1. owner attempt 仍具执行资格（launching/running，与 reserve_turn
           的提交资格同一集合）——lost/suspected/missing 的 owner 不会再
           产出该 turn 的结果，是孤儿；
        2. turn 未过确认时限：max(turn.updated_at + 兜底时限,
           attempt.deadline_at + 宽限)。deadline 内的 turn 绝不判超时
           （工人在 deadline 前一直在干活是正常态，monitor 硬截止会把
           attempt 转 stale、同事务清扫 turn）；过了 deadline 仍挂着说明
           硬截止清扫漏了它（存量数据/UNKNOWN 残留）。
        回收本身复用 _terminate：桥确认 worker 停止才 RELEASED，未确认则
        下 tick 从 TERMINATING 续做，幂等。每一步都落 session 事件。
        """
        turn_key = pending["idempotency_key"]
        owner = self.ledger.get_attempt(pending["attempt_id"])
        owner_status = owner["status"] if owner else "missing"
        deadline = turn_confirm_deadline(pending, owner)
        if owner_status in TURN_OWNER_ELIGIBLE_STATES and _now() < deadline:
            self.repository.record_event(
                binding["id"], "session.turn_unconfirmed", {
                    "turn_idempotency_key": turn_key,
                    "owner_attempt_id": pending["attempt_id"],
                    "owner_attempt_status": owner_status,
                    "turn_state": pending["state"],
                    "turn_updated_at": pending["updated_at"],
                    "confirm_deadline": deadline,
                    "probe_status": probe.status.value,
                }, idempotency_key=f"turn-unconfirmed:{turn_key}")
            return None
        reason = ("TURN_OWNER_NOT_ELIGIBLE"
                  if owner_status not in TURN_OWNER_ELIGIBLE_STATES
                  else "TURN_CONFIRM_TIMEOUT")
        binding = self.repository.record_event(
            binding["id"], "session.turn_confirm_timeout", {
                "turn_idempotency_key": turn_key,
                "owner_attempt_id": pending["attempt_id"],
                "owner_attempt_status": owner_status,
                "turn_state": pending["state"],
                "turn_updated_at": pending["updated_at"],
                "confirm_deadline": deadline, "reason": reason,
                "dispatching_attempt_id": attempt["attempt_id"],
            }, idempotency_key=f"turn-timeout:{turn_key}")
        self.notify(f"🟠 任务 {binding['task_id'][:8]} turn {turn_key} 未确认且"
                    f"已过上限（{reason}，owner attempt "
                    f"{pending['attempt_id'][:8]}={owner_status}）：判 NOT_FOUND，"
                    f"回收会话")
        return self._terminate(binding, ProbeResult(
            ProbeStatus.NOT_FOUND, evidence={
                "reason": reason, "turn_idempotency_key": turn_key,
                "owner_attempt_id": pending["attempt_id"]}))

    def _terminate(self, binding: dict, probe: ProbeResult, adapter) -> AllocationResult:
        if binding["state"] == SessionState.QUARANTINED.value:
            return self._block(self.ledger.get_task(binding["task_id"]), binding,
                               "QUARANTINE_REQUIRES_RECONCILIATION")
        if binding["state"] != SessionState.TERMINATING.value:
            binding = self.repository.transition(
                binding["id"], SessionState.TERMINATING, expected_state=binding["state"],
                expected_version=binding["version"], event_type="session.termination_requested",
                payload={"probe_status": probe.status.value, "evidence": probe.evidence},
                updates={"terminal_reason_code": probe.status.value})
        old_route = json.loads(binding["resolved_target_json"])["route_key"]
        old_bridge = self.bridges.get(old_route)
        if old_bridge is None:
            return AllocationResult(Decision.RECONCILE, binding, "TERMINATION_BRIDGE_UNAVAILABLE")
        stored = json.loads(binding["resolved_target_json"])
        current = resolved_target(old_bridge, old_route, {
            "repo": stored["workspace_identity"], "workspace_identity": stored["workspace_identity"],
        })
        if target_fingerprint(current) != binding["target_fingerprint"]:
            return AllocationResult(Decision.RECONCILE, binding, "TERMINATION_TARGET_UNCONFIRMED")
        adapter = BridgeSessionAdapter(old_bridge)
        evidence = adapter.terminate(binding, probe)
        if evidence.get("worker_confirmed_stopped") is not True:
            return AllocationResult(Decision.RECONCILE, binding, "TERMINATION_UNCONFIRMED", evidence)
        binding = self.repository.release(binding["id"], expected_version=binding["version"],
                                          terminal_reason_code=binding["terminal_reason_code"],
                                          evidence=evidence)
        return AllocationResult(Decision.TERMINATE, binding, binding["terminal_reason_code"], evidence)

    def bind_attempt(self, allocation: AllocationResult, attempt: dict, contract: dict) -> bool:
        self.repository.assert_scheduler(self.scheduler_id, self.fencing_token)
        deadline = (datetime.now(timezone.utc) + timedelta(
            minutes=float(contract.get("deadline_minutes", 120)))).isoformat()
        return self.repository.bind_attempt(allocation.binding["id"], attempt["attempt_id"],
                                            deadline_at=deadline,
                                            reused=allocation.decision == Decision.REUSE)

    def review_owner(self, task_id: str, route_key: str, cwd: str) -> tuple[dict, dict]:
        """Keep validation conversations separate from the producer's session slot."""
        owner_id = "session-review-" + hashlib.sha256(
            f"{task_id}:{route_key}:{cwd}".encode()).hexdigest()
        owner = self.ledger.get_task(owner_id)
        if not owner:
            contract = {"repo": cwd, "prompt": "", "host": route_key.split(":", 1)[0],
                        "backend": route_key.split(":", 1)[1], "session_worktree": False,
                        "workspace_identity": cwd}
            # DEP-GATE-EXEMPT: G2 评审挂靠会话任务——系统内部虚拟任务（repo=cwd 仅
            # 供会话上下文，不派工不调度），非用户派单，不挂同仓依赖闸门。
            try:
                self.ledger.create_task(f"G2 session for {task_id}", json.dumps(contract),
                                        task_id=owner_id, actor="session_allocator")
            except sqlite3.IntegrityError:
                pass
            owner = self.ledger.get_task(owner_id)
        attempt = self.ledger.latest_attempt(owner_id)
        if not attempt or attempt["status"] in ("completed", "failed", "cancelled", "stale"):
            number = attempt["attempt_no"] + 1 if attempt else 1
            attempt_id = self.ledger.create_attempt(owner_id, dispatch_id=f"{owner_id}:a{number}")
            attempt = self.ledger.get_attempt(attempt_id)
        return owner, attempt

    def finish_review(self, attempt_id: str, *, completed: bool) -> None:
        attempt = self.ledger.get_attempt(attempt_id)
        if attempt["status"] == "running":
            self.ledger.transition_attempt(attempt_id, "completed" if completed else "suspected",
                                           actor_type="dispatcher", actor_id="session_allocator")

    def submit_turn(self, allocation: AllocationResult, attempt_id: str, prompt: str, *,
                    sequence: int = 1, permission_mode: str = "auto") -> dict:
        self._claim_scheduler()
        turn, reserved = self.repository.reserve_turn(
            allocation.binding["id"], attempt_id, sequence, prompt,
            scheduler_id=self.scheduler_id, epoch=self.fencing_token,
            permission_mode=permission_mode)
        if not reserved:
            return turn
        target = json.loads(allocation.binding["resolved_target_json"])
        bridge = self.bridges[target["route_key"]]
        # 模型池三层分离：prompt 转发前二次校验（接单与发送间撤权窗口；
        # 被撤权/转 Deny 拒绝发送，不静默降级）。model 取 attempt 记录的
        # requested_model（用户请求原样），合同兜底。
        from ledger import model_pool as _model_pool
        att = self.ledger.get_attempt(attempt_id)
        contract = json.loads(
            self.ledger.get_task(att["task_id"])["contract"])
        _model_pool.validate_model_request(
            self.ledger.conn,
            task_contract=contract,
            requested_model=(att.get("requested_model")
                             or contract.get("model") or ""),
            execution_target=target.get("route_key", ""),
            cli_default_model=getattr(bridge, "default_model", "") or "")
        try:
            self.repository.assert_scheduler(self.scheduler_id, self.fencing_token)
            parameters = inspect.signature(bridge.send_prompt).parameters
            supports_keywords = any(parameter.kind == inspect.Parameter.VAR_KEYWORD
                                    for parameter in parameters.values())
            kwargs = {"permission_mode": permission_mode}
            if "idempotency_key" in parameters or supports_keywords:
                kwargs["idempotency_key"] = turn["idempotency_key"]
            if "fencing_token" in parameters or supports_keywords:
                kwargs["fencing_token"] = self.fencing_token
            # 交付幂等（任务书 #3）：一次逻辑派发固定 delivery_id，重试复用同一
            # id。桥侧若不支持按 delivery_id 持久化幂等，不得假设 exactly-once——
            # 重复执行由门禁与 validations 幂等键挡（见 session_operations.sql）。
            if "delivery_id" in parameters or supports_keywords:
                kwargs["delivery_id"] = turn["delivery_id"]
            bridge.send_prompt(allocation.session_id, prompt, **kwargs)
        except Exception as error:
            self.repository.complete_turn(turn["idempotency_key"], "UNKNOWN", evidence={"error": str(error)})
            raise
        # R4：交付请求确定已发出（send_prompt 无异常返回）才记
        # delivery_submitted_at——launching 超时三态分流的核心判定依据，
        # 绝不能用 updated_at 兼任（任何触碰都刷新它）
        self.ledger.conn.execute(
            "UPDATE attempts SET delivery_submitted_at=? WHERE attempt_id=?",
            (_now(), attempt_id))
        return self.repository.complete_turn(turn["idempotency_key"], "SUBMITTED")

    def finish_attempt_turn(self, attempt_id: str) -> None:
        row = self.ledger.conn.execute(
            "SELECT idempotency_key FROM session_turns WHERE attempt_id=? AND state != 'COMPLETED'",
            (attempt_id,)).fetchone()
        if row:
            self.repository.complete_turn(row["idempotency_key"], "COMPLETED",
                                          evidence={"completion_observed": True})


def create_idea_discussion_session(bridge, request: dict) -> str:
    """IDEA-CORE-01：idea 讨论会话的受治理创建入口。

    会话创建必须收敛到本模块（test_static_all_creation_calls_are_allocator_owned）。
    讨论会话不走 task binding 状态机（不伪造 Task/Attempt），owner_type=idea
    的通用归属由桥侧前置单承接；此处仅作为唯一创建 choke point。
    """
    return bridge._create_session(request)
