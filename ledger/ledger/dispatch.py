"""E2.2 Dispatcher：账本 ready → bridge worktree 会话幂等派单 → 轮次监控 → reviewing。

铁律（SPEC/评审）：结果未知禁止不可逆重复——
- 派单前先在 ledger 落 dispatch intent（create_attempt 幂等）；
- bridge 建会话带 dispatch_id，重启后按它找回会话（先对账，找不到才准新 attempt）；
- 监控 v1 只认"见过 busy→变闲"为完成（E2.3 才上三信号健康）；
- 完成 → attempt completed + task reviewing，通知人（G0-G2 属 E2.4）。

合同格式（tasks.contract 为 JSON）：
    {"repo": "/path/to/repo", "prompt": "任务描述", "backend": "claude",
     "host": "mac", "branch_base": "main"}
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

from .core import ActiveAttemptConflict, Ledger
from .bridge_client import BridgeClient
from . import dag
from .delivery_protocol import (inject_delivery_protocol, inject_sensitive_files_guard,
                                       inject_turn_discipline)
from .monitor import Monitor
from .gates import GateRunner, resolve_execution_location
from .retry import RetryManager
from .merge_gate import MergeGate
from .observability import write_event
from .recovery import ShadowRecoveryController, infra_attempt_ids
from .circuit_breakers import CircuitBreakers
from .budget import RetryBudget
from .session_allocator import SessionAllocator
from .session_reconciler import SessionReconciler
from .session_policy import Decision
from .launch_triage import LaunchTriage
from . import realm as ledger_realm
from . import wt_origin
from . import targets as route_targets


def _workdir_guard(bridge, sid, contract) -> str:
    """工作目录铁律：合同 repo 字段指主克隆，agent 据此漂移是目录漂移的根
    （2026-11-17 B2-Android/GC-1 各烧 5+ attempt）。能解析出 worktree 路径就追加
    强制声明；解析不出则返回空（不阻塞派单）。"""
    try:
        wt = bridge.get_worktree(sid)
        path = (wt or {}).get("path") or ""
        if not path:
            return ""
        return ("\n\n【工作目录铁律】你的唯一工作目录是 worktree：" + path
                + ("（分支 " + (wt.get("branch") or "") + "）" if wt.get("branch") else "")
                + "。所有文件修改、创建、删除必须在该目录内完成。合同中的 repo 路径（"
                + contract.get("repo", "") + "）是主克隆，绝对禁止修改——写在那里等于没交。"
                )
    except Exception:
        return ""

class Dispatcher:
    def __init__(self, ledger: Ledger, bridges: dict[str, BridgeClient],
                 notify=None, ssh=None):
        """bridges: {host_id: BridgeClient}；notify(text) 完成时通知（默认打印）。"""
        self.L = ledger
        self.bridges = bridges
        self._ssh = ssh   # 可注入（测试）；默认 _commit_delivery 内部 subprocess
        self.notify = notify or (lambda text: print(text))
        self.session_allocator = SessionAllocator(ledger, bridges, notify=self.notify)
        self.monitor = Monitor(ledger, bridges, notify=self.notify,
                               session_allocator=self.session_allocator,
                               ssh=ssh)
        self.monitor.dispatcher = self   # FIX-40 抢救路径复用 _complete_attempt
        # P2 统一 Recovery Controller：steering 唤醒（monitor）与意图续接
        # （_watch continue-nudge）的唯一执行出口；复用 monitor 持有的实例，
        # 保证同一 attempt 互斥/幂等/预算判定全局一致。has_commits 换成本类
        # 的 _has_commits（合同 base 感知），收卷回调走 _complete_attempt。
        self.recovery_controller = self.monitor.recovery_controller
        self.recovery_controller._has_commits = self._has_commits
        self.gates = GateRunner(ledger, bridges, notify=self.notify,
                                session_allocator=self.session_allocator)
        self.breakers = CircuitBreakers(ledger.conn, notify=self.notify)
        self.gates.breakers = self.breakers   # FIX-19b ENVIRONMENT 域接入熔断
        self.budget = RetryBudget(ledger.conn, notify=self.notify)
        self.recovery = ShadowRecoveryController(ledger, notify=self.notify,
                                                 breakers=self.breakers)
        self.retry = RetryManager(ledger, bridges, notify=self.notify,
                                  session_allocator=self.session_allocator,
                                  recovery=self.recovery, budget=self.budget)
        self.merge_gate = MergeGate(ledger, None, notify=self.notify)
        self.session_reconciler = SessionReconciler(
            ledger, bridges, session_allocator=self.session_allocator,
            notify=self.notify)
        # R4 三态分流：launching 超时无人收尸 → 僵尸永久占活跃位
        # （2026-11-24 ac2d0474 实证，backlog allocator-silent-hang R4）
        self.launch_triage = LaunchTriage(
            ledger, bridges, self.session_allocator, notify=self.notify)
        self._feishu = None
        self._seen_busy: set[str] = set()   # 运行期状态：见过 busy 的 attempt
        # FIX-20261128：控制面租约续租节流状态（上次续租 monotonic 时刻）
        self._cp_lease_renewed_mono = None

    # ---------- T14：旧主双写栅栏 ----------
    # 租约到期换主时旧调度器若仅卡顿未死（T6 恢复），SQLite 写锁只串行化
    # 物理写入、不判断租约合法性——旧主凭过期 fencing token 仍能写。所有
    # 调度器状态转换写入必须走 _st/_sa：租约 owner+epoch 校验与业务写入在
    # 同一 BEGIN IMMEDIATE 事务内（tick 开头 guard_scheduler 一次不够）。
    def _st(self, task_id: str, to: str, **kw):
        return self.session_allocator.transition_task_guarded(task_id, to, **kw)

    def _sa(self, attempt_id: str, to: str, **kw):
        return self.session_allocator.transition_attempt_guarded(attempt_id, to, **kw)

    # ---------- 主循环 ----------
    def tick(self) -> None:
        if not self.session_allocator.guard_scheduler():
            return
        # ADR-REALM-003 控制面单写者租约：本进程持本 realm 租约才可 tick；
        # 备份恢复脑裂（epoch 已递增）时旧实例在此被栅栏。
        try:
            self._cp_lease_epoch = ledger_realm.acquire_control_plane_lease(
                self.L.conn, f"runner:{os.getpid()}")
            # 心跳续租：按 TTL/2 周期顺延 lease_until（实证：只 acquire 不
            # renew 时 lease_until 停滞，半残租约把进程抖动放大成围栏风暴）
            self._cp_lease_epoch, self._cp_lease_renewed_mono = \
                ledger_realm.renew_control_plane_lease_if_due(
                    self.L.conn, f"runner:{os.getpid()}",
                    self._cp_lease_epoch, self._cp_lease_renewed_mono)
        except ledger_realm.ControlPlaneFenced as exc:
            print(f"[dispatcher] control-plane fenced: {exc}", flush=True)
            return
        self.recover()
        for tid in self.L.ready_tasks():
            unmet = dag.unsatisfied_dependencies(self.L, tid)
            if unmet:
                # 依赖未满足：不派单；首次等待写一次事件（写前查重防刷屏）
                dag.record_event(self.L, tid, "dependency_wait_started", {
                    "unsatisfied": [{"task_id": d["predecessor_task_id"],
                                     "condition": d["condition"]}
                                    for d in unmet]})
                continue
            # 依赖满足后的首次派单：release 事件各写一次（查重防重复）
            dag.record_event(self.L, tid, "dependency_satisfied", {
                "dependencies": [{"task_id": d["predecessor_task_id"],
                                  "condition": d["condition"]}
                                 for d in dag.dependencies_of(self.L, tid)]})
            dag.record_event(self.L, tid, "task_released", {})
            self._dispatch(tid)
        dag.propagate_failure(self.L, notify=self.notify)
        # 返工任务（changes_requested→dispatched）直接续派
        for r in self.L.conn.execute(
                "SELECT task_id FROM tasks WHERE status='dispatched'"):
            self._dispatch(r["task_id"])
        self._watch()
        self.monitor.tick()
        self.gates.tick()
        self.retry.tick()
        self.recovery.tick()
        self.session_reconciler.reconcile_stale()
        # R4 三态分流必须在 reconciler 之后：本清扫把"交付已发"的 attempt
        # 推进 UNKNOWN 交给 reconciler 探针，reconciler 下 tick 接管
        self.launch_triage.sweep()
        self.merge_gate.tick()

    def _kpi_event(self, event_type: str, att: dict,
                   payload: dict | None = None,
                   occurred_at: str | None = None) -> None:
        """attempt 生命周期关键 KPI 事件（规格书 §6 契约字段）。"""
        try:
            write_event(self.L.conn, event_type=event_type,
                        aggregate_type="attempt", aggregate_id=att["attempt_id"],
                        occurred_at=occurred_at,
                        correlation_id=att.get("dispatch_id") or att["attempt_id"],
                        causation_id=att.get("supersedes_attempt_id"),
                        actor_type="dispatcher", actor_id="scheduler",
                        host=att.get("host_id"), provider=att.get("backend"),
                        contract_hash=att.get("contract_hash"),
                        payload=payload,
                        idempotency_key=f"kpi:{event_type}:{att['attempt_id']}")
        except Exception:
            pass  # KPI 旁路：绝不影响主链路

    # ---------- 派单（幂等） ----------
    def _dispatch(self, task_id: str) -> None:
        if not self.session_allocator.guard_scheduler():
            return
        # AUTO-2 Recovery 接管：挂起窗口内不派单（不烧 attempt，到期自然复活）
        if self.recovery.hold_active(task_id):
            return
        # ADR-REALM-003 消费端重验（T6）：对象 realm 戳≠当前 Realm Context
        # 的异步任务拒派（旧 epoch 实例/跨 realm 消息），栅栏拒绝不停轮询
        fenced = ledger_realm.fenced_tasks(self.L.conn, [task_id])
        if task_id in fenced:
            self._st(task_id, "blocked", actor_type="dispatcher",
                                   payload={"blocked_reason":
                                            f"realm_fence: {fenced[task_id]}"})
            return
        task = self.L.get_task(task_id)
        try:
            contract = json.loads(task["contract"])
        except json.JSONDecodeError:
            # pending→failed 非合法迁移；坏合同用 blocked（可解除：修合同后回 pending）
            self._st(task_id, "blocked", actor_type="dispatcher",
                                   payload={"blocked_reason": "bad_contract"})
            return
        # AUTO-2 熔断器问询：task/backend/provider 任一 scope OPEN 拒派
        backend = contract.get("backend", "claude")
        for scope_type, scope_key in (("task", task_id), ("backend", backend),
                                      ("provider", backend)):
            if not self.breakers.allow(scope_type, scope_key):
                return
        # ADR-REALM-v1 D2：用户/app 选择=requested，调度器解析=resolved 并落
        # 路由证据（fallback_reason 事件 task.route_resolved）。受限任务
        # （restricted/allowed_targets）解析不出 eligible 目标即 BLOCK，
        # 绝不静默回退到未授权/未就绪后端。
        binding = self.session_allocator.repository.active(task_id)
        if binding:
            route = json.loads(binding["resolved_target_json"])["route_key"]
            bridge = route_targets.bridge_for(self.bridges, route)
            if bridge is None:
                self._st(task_id, "blocked", actor_type="dispatcher",
                                       payload={"blocked_reason": f"no bridge: {route}"})
                return
            route_targets.resolve_route(self.L.conn, self.bridges, contract,
                                  task_id=task_id, resolved_route=route)
        else:
            routing = route_targets.resolve_route(self.L.conn, self.bridges,
                                            contract, task_id=task_id)
            if not routing["resolved"]:
                self._st(task_id, "blocked", actor_type="dispatcher",
                                       payload={"blocked_reason":
                                                f"route:{routing['fallback_reason']}"})
                return
            bridge = route_targets.bridge_for(self.bridges, routing["resolved"])
            if bridge is None:
                self._st(task_id, "blocked", actor_type="dispatcher",
                                       payload={"blocked_reason":
                                                f"no bridge: {routing['resolved']}"})
                return
            route = getattr(bridge, "host_id", "") or routing["resolved"]
            # requested 原样保留在证据事件里；下游按 resolved 走
            contract["host"], contract["backend"] = (
                route_targets.route_host_backend(route, self.bridges, contract))
        # 1) 派单意图先落账。dispatch_id=f"{task}:a{n}"：崩溃重试时最新无会话
        #    的 attempt 被复用（续窗口），已终结的 attempt 则递增进新号。
        # LOST-REUSE-FIX（2026-11-26 三案实证，backlog/cancel-cascade-cleanup.md）：
        # lost 移出复用窗口——超时死亡的会话不可续，复用死 attempt 且
        # attempt_has_turn 跳过 prompt 重发 → 任务永久空转零日志。
        # lost attempt 复用前探测会话活性：活会话（判死误判/桥侧仍在跑）
        # 保留复用窗口续跑；死会话自动转 stale 走新建（stale→launching
        # 复用窗口本就不含，自然落到 else 分支新建 attempt）。
        latest = self.L.latest_attempt(task_id)
        if latest and latest["status"] in ("created", "launching", "running", "suspected",
                                           "lost", "cancel_requested", "cancelled_with_recovery_required"):
            dispatch_id = latest["dispatch_id"]
            aid = latest["attempt_id"]
            if latest["status"] == "running":
                binding = self.session_allocator.repository.active(task_id)
                if (not binding or binding["create_reason_code"] == "LEGACY_MIGRATION"
                        or self.session_allocator.repository.attempt_has_turn(aid)):
                    return
            elif latest["status"] == "lost":
                if self._lost_session_alive(latest):
                    return                      # 活会话：保留复用窗口，等收卷
                # 死会话：lost → stale（合法迁移），落 else 新建 attempt
                self._sa(aid, "stale", actor_type="dispatcher",
                         event_type="attempt.lost_session_dead",
                         payload={"reason": "lost session not alive at "
                                            "redispatch; recycle to stale"})
                self.notify(f"♻️ 任务 {task_id[:8]} lost attempt {aid[:8]} "
                            f"会话已死，转 stale 走新建重派")
                latest = self.L.latest_attempt(task_id)
                no = (latest["attempt_no"] if latest else 0) + 1
                dispatch_id = f"{task_id}:a{no}"
                aid = self._create_attempt_guarded(task_id, contract, latest,
                                                   dispatch_id)
                if aid is None:
                    return
            elif latest["status"] not in ("created", "launching"):
                return
        else:
            no = (latest["attempt_no"] if latest else 0) + 1
            dispatch_id = f"{task_id}:a{no}"
            aid = self._create_attempt_guarded(task_id, contract, latest,
                                               dispatch_id)
            if aid is None:
                return
        att = self.L.get_attempt(aid)
        allocation = self.session_allocator.ensure_session(task, att)
        if not allocation.ready:
            self._defer_session(task_id, allocation)
            return
        first_dispatch = self.session_allocator.bind_attempt(allocation, att, contract)
        route_key = json.loads(
            allocation.binding["resolved_target_json"])["route_key"]
        bridge = (route_targets.bridge_for(self.bridges, route_key)
                  or self.bridges.get(route_key.partition(":")[0]))
        # 3) 推进任务状态机
        if self.L.get_task(task_id)["status"] == "pending":
            self._st(task_id, "dispatched", actor_type="dispatcher")
        if self.L.get_task(task_id)["status"] == "dispatched":
            self._st(task_id, "running", actor_type="dispatcher")
        # 4) 发任务（重放时 prompt 可能已发过——v1 靠 dispatch 窗口内一次成功，
        #    重复发 prompt 的风险由"会话已存在"路径规避：仅首次建会话才发）
        if first_dispatch or not self.session_allocator.repository.attempt_has_turn(aid):
            try:
                # 派单任务放权跑（routing-policy：消耗大任务放权+验收兜底；
                # manual 模式审批无人点会永久 busy）
                extra = self.retry.rework_prompt_extra(task_id)
                _sid = self.L.get_attempt(aid)["session_key"]
                self.session_allocator.submit_turn(
                    allocation, aid, inject_turn_discipline(
                        inject_sensitive_files_guard(
                            inject_delivery_protocol(
                                _workdir_guard(bridge, _sid, contract)
                                + contract["prompt"] + extra,
                                cli=contract.get("backend", "")))))
            except Exception as e:
                self.L.conn.execute(
                    "UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
                    (f"prompt_error: {e}", aid))

    def _create_attempt_guarded(self, task_id: str, contract: dict,
                                latest: dict, dispatch_id: str) -> str | None:
        """新建 attempt（活跃位冲突返回 None）+ 依赖快照冻结 + KPI 事件。

        _dispatch 的 else 分支与 lost→stale 回收后的新建路径共用，
        保证两条入口的快照/KPI 语义一字不差。
        """
        try:
            aid = self.L.create_attempt(
                task_id, backend=contract.get("backend"),
                dispatch_id=dispatch_id,
                supersedes_attempt_id=latest["attempt_id"] if latest else None)
        except ActiveAttemptConflict:
            return None
        # 冻结依赖 SHA 快照（T5）：上游无 sha 的依赖项记 ""
        self.L.conn.execute(
            "UPDATE attempts SET dependency_snapshot=? WHERE attempt_id=?",
            (dag.dependency_snapshot(self.L, task_id,
                                     bridges=self.bridges,
                                     ssh=self._ssh), aid))
        self._kpi_event("kpi.attempt_created", self.L.get_attempt(aid),
                        {"attempt_no": self.L.get_attempt(aid)["attempt_no"]})
        return aid

    def _lost_session_alive(self, att: dict) -> bool:
        """lost attempt 复用前的会话活性探测（LOST-REUSE-FIX）。

        超时死亡的会话不可续（backlog 既定结论），但判死存在误伤窗口
        （桥短暂不可达/monitor 与工人竞态）。探测语义：
        - 无 session_key / 无桥 → 死（无从续起）；
        - bridge.busy 探测异常 → 死（桥不可达时复用必然再撞死）；
        - busy=True → 活（工人实际还在跑，保留复用窗口等收卷）；
        - busy=False → 死（会话闲且 attempt 已判 lost：续跑无意义，
          转 stale 新建让新工人接手）。
        """
        sid = att.get("session_key") or ""
        host = att.get("host_id") or ""
        if not sid or not host:
            return False
        bridge = self.bridges.get(host)
        if bridge is None:
            return False
        try:
            return bool(bridge.busy(sid))
        except Exception:
            return False

    def _defer_session(self, task_id: str, allocation) -> None:
        if allocation.decision == Decision.BLOCK:
            task = self.L.get_task(task_id)
            if task["status"] in ("pending", "dispatched"):
                self._st(
                    task_id, "blocked", actor_type="dispatcher",
                    payload={"blocked_reason": f"session:{allocation.reason_code}"})

    def attach_feishu(self, bot, ssh=None):
        """runner 注入真实飞书 bot + ssh 后，merge gate 全功能生效。"""
        self._feishu = bot
        self.merge_gate = MergeGate(self.L, bot, notify=self.notify,
                                    ssh=ssh, bridges=self.bridges,
                                    now=time.time)

    # ---------- Cancel（E2.5 协议，委托 RetryManager） ----------
    def cancel_task(self, task_id: str, **kw) -> str:
        return self.retry.cancel_task(task_id, **kw)

    def cancel_attempt(self, attempt_id: str, **kw) -> str:
        return self.retry.cancel_attempt(attempt_id, **kw)

    # ---------- 监控（v1：busy 翻转判完成） ----------
    def _watch(self) -> None:
        for r in self.L.conn.execute(
                "SELECT attempt_id, session_key, host_id FROM attempts"
                " WHERE status='running' AND session_key != ''"):
            aid, sid, host = r["attempt_id"], r["session_key"], r["host_id"]
            bridge = self.bridges.get(host)
            if bridge is None:
                continue
            try:
                busy = bridge.busy(sid)
            except Exception:
                continue  # bridge 故障：下轮再看，不猜
            if busy:
                self._seen_busy.add(aid)
            elif aid in self._seen_busy:
                # 见过忙→闲：本轮完成（v1 语义；E2.3 以三信号精化）。
                # 空交付护栏（2026-11-18 FED-0 八连观察）：工人"分析完就停笔"，
                # turn 结束但分支无提交 → 不立即收卷，先发续跑指令（每 attempt 上限 2 次），
                # 仍无交付才走 _complete_attempt 的 empty_delivery 判定。
                self._seen_busy.discard(aid)
                self.session_allocator.finish_attempt_turn(aid)
                att = self.L.get_attempt(aid)
                nudged = self.L.conn.execute(
                    "SELECT COUNT(*) c FROM events WHERE aggregate_id=?"
                    " AND event_type='attempt.continue_nudge'", (aid,)).fetchone()["c"]
                if (att["status"] == "running" and nudged < 2
                        and not self._has_commits(att)):
                    # P2 收敛：意图续接转调 RecoveryController 单一出口——
                    # 与 steering 唤醒互斥（同一 attempt 单在途恢复）、
                    # recovery_id 幂等、按 wait_kind 策略判定该催/该等、
                    # 每触发类别预算耗尽自动升级 blocked。
                    # 续跑指令发送失败绝不可落入收卷（工人可能活着在干活，
                    # 2026-11-18 a9 事故：发送成功后事件写入撞 db-lock，
                    # except 落入 _complete_attempt 误杀正在提交的工人）。
                    # 任何异常都跳过本轮收卷，下 tick 再判。
                    try:
                        allocation = self.session_allocator.ensure_session(
                            self.L.get_task(att["task_id"]), att, operation="inspect")
                        if not allocation.ready:
                            continue
                        def _submit(att, prompt, _alloc=allocation,
                                    _seq=nudged + 2):
                            self.session_allocator.submit_turn(
                                _alloc, att["attempt_id"], prompt,
                                sequence=_seq)
                        self.recovery_controller._submit_turn = _submit
                        # 上次续接已观察到 busy→idle 新周期（走到这里说明工人
                        # 又空停一轮）：收尾旧在途动作，允许新一代次续接——
                        # 预算计数持久化不重置，防唤醒风暴语义不变。
                        prev = self.recovery_controller.inflight_of(aid)
                        if prev is not None:
                            self.recovery_controller.finish_recovery(
                                prev["recovery_id"], ok=True,
                                evidence={"detail": "new idle cycle observed;"
                                                    " supersede previous nudge"})
                        result = self.recovery_controller.recover(
                            aid, "continue_nudge",
                            prompt=inject_delivery_protocol(
                                "【调度器】你的上一轮已结束，但分支上没有任何提交。"
                                "现在继续：直接修改合同允许路径内的文件、完成实现并"
                                " git commit。不要只输出分析或计划。",
                                cli="scheduler-nudge"),
                            payload={"sequence": nudged + 2})
                        if result["outcome"] == "budget_exhausted":
                            continue   # 已升级 blocked，不再收卷
                        if result["outcome"] in ("started", "inflight_duplicate",
                                                 "mutex_held"):
                            if result["outcome"] == "started":
                                try:
                                    self.session_allocator.repository.record_continue_nudge(
                                        aid, nudged + 1)
                                except Exception:
                                    pass  # 事件没记上不致命（下轮按消息数重新评估）
                            self._seen_busy.add(aid)
                            continue
                        # wait_blocked（WAIT_HUMAN 等该等分类）：不催也不收卷，
                        # 下 tick 再判；failed：发送失败同样跳过本轮收卷
                        continue
                    except Exception:
                        continue
                self._complete_attempt(aid)

    def _has_commits(self, att: dict) -> bool:
        """worktree 分支相对合同 base 有无提交（只读；查不出=True 防误续）。"""
        import shlex
        import subprocess
        try:
            location = self._execution_location(att)
            wt, host = location["path"], location["host"]
            contract = json.loads(self.L.get_task(att["task_id"])["contract"])
            branch = contract.get("target_branch") or contract.get("branch_base") or "main"
        except Exception:
            return True
        if not wt or not host:
            return True
        base_ref = "origin/" + branch
        cmd = (f"cd {shlex.quote(wt)} && git rev-list --count {base_ref}..HEAD 2>/dev/null"
               f" || git rev-list --count $(git merge-base HEAD {base_ref})..HEAD")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                rc, out = r.returncode, r.stdout + r.stderr
            if rc != 0:
                return True
            return int(out.strip().splitlines()[-1] or "0") > 0
        except Exception:
            return True

    def _deliverable_files_done(self, att: dict):
        """合同声明外部交付物（deliverables 路径清单，运维类任务）时：
        全部文件存在=True（交付成立），任一缺失=False；合同未声明返 None。
        交付物在仓库之外（MSI/安装包等），git 提交判定对这类任务必然空交付——
        2026-11-17 OPS-2 死循环根因。"""
        try:
            contract = json.loads(self.L.get_task(att["task_id"])["contract"])
        except Exception:
            return None
        paths = [x for x in (contract.get("deliverables") or []) if x]
        if not paths:
            return None
        host = (att["host_id"] or "").split(":")[0]
        checks = " && ".join("test -f '" + x + "'" for x in paths)
        try:
            if self._ssh is not None:
                rc, _ = self._ssh(host, checks)
            else:
                import subprocess
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, checks],
                                   capture_output=True, timeout=60)
                rc = r.returncode
            return rc == 0
        except Exception:
            return None

    def _commit_delivery(self, att: dict) -> bool:
        """交付落提交：agent 常不 commit，空分支会让 merge 空转（假 merged 事故）。

        返回是否有实际提交；提交失败只记证据不阻断（验收会挡）。
        运维类任务（合同有 deliverables）改按文件存在判定，不走 git 提交。
        """
        _ext = self._deliverable_files_done(att)
        if _ext is not None:
            return _ext
        import subprocess
        wt = ""
        bridge = self.bridges.get(att["host_id"] or "")
        if bridge:
            try:
                wt = bridge.get_worktree(att["session_key"]).get("path") or ""
            except Exception:
                wt = ""
        if not wt:
            # worktree 路径查不到 ≠ 空交付：无法证明没有产出就不得判 empty
            # （结果未知不重复；门禁会验真实内容）
            self.notify(f"⚠️ attempt {att['attempt_id'][:8]} worktree 路径未知，"
                        f"跳过自动提交判定，交由门禁验证")
            return True
        msg = f"task {att['task_id'][:8]} attempt {att['attempt_no']}"
        # host_id 可能是路由键（mac:kimi），ssh 别名取主机段
        host = (att["host_id"] or "").split(":")[0]
        # add -A 会把漂进 worktree 的其他任务文件一并扫进提交（2026-11-15 事故：
        # T4 文件被卷进 T2 的提交污染 main）。合同带 allowed_paths 时只提交
        # 任务自有路径；未配置保持 -A 兼容旧合同
        scope = "*"
        try:
            c = json.loads(self.L.get_task(att["task_id"])["contract"])
            paths = [p for p in (c.get("allowed_paths") or []) if p and p != "./"]
            if paths:
                # FIX-20261121-11：只 add 存在的 allowed_paths——此前任一不存在路径
                # （如合同带 web/ 而工人未建）使整个 git add 失败 → 交付提交流产 →
                # 误判空交付（CP-WEB/P0-4 实证连环）。
                scope = ("for p in " + " ".join(f"'{x}'" for x in paths) +
                         "; do [ -e \"$p\" ] && git add -- \"$p\"; done")
        except Exception:
            scope = "*"
        # FIX-20261121-11b：scope 为 for 循环时必须整体替换 add 命令——此前保留
        # "git add -- " 前缀把循环变成 pathspec 参数，ssh 侧语法错误 100% 失败
        # （取证：attempt 10-12 新签名失败，36 次/日）。
        add = "git add -A" if scope == "*" else scope
        cmd = (f"cd {wt} && {add} && git diff --cached --quiet ||"
               f" git -c user.email=agent@ledger.local"
               f" -c user.name=task-ledger commit -m '{msg}'")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
                if rc != 0 and out.strip():
                    self.notify(f"⚠️ 交付自动提交失败: {out[-200:]}")
                return bool((out or "").strip())   # 有输出=有提交；||短路时输出为空
            r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                self.notify(f"⚠️ 交付自动提交失败: {r.stderr[-200:]}")
                return False
            return bool((r.stdout + r.stderr).strip())
        except Exception as e:
            self.notify(f"⚠️ 交付自动提交异常: {e}")
            return False

    def _detect_dir_drift(self, att: dict, repo: str) -> tuple[bool, str, str]:
        """空交付时的目录漂移（DIRFT）检测：产出文件落在原仓库而非 worktree。

        前提：worktree 分支无新提交（调用方空交付分支）。
        ssh 到原仓库看 git status，若出现 kt/py/xml/layout 类产出文件 → 漂移。
        返回 (是否漂移, 命中文件列表文本, worktree 路径)；取不到环境则跳过检测。
        """
        location = self._execution_location(att)
        wt_path = location["path"]
        host = location["host"]
        if not host or not repo:
            return False, "", wt_path
        cmd = f"cd {repo} && git status --porcelain | head -20"
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
                if rc != 0:
                    return False, "", wt_path
            else:
                import subprocess
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    return False, "", wt_path
                out = r.stdout
        except Exception:
            return False, "", wt_path
        hits = []
        for line in (out or "").strip().splitlines():
            path = line[3:].strip() if len(line) > 3 else ""
            if path and (path.endswith((".kt", ".py", ".xml"))
                         or "layout" in Path(path).parts):
                hits.append(path)
        return bool(hits), "\n".join(hits), wt_path

    def _execution_location(self, att: dict) -> dict:
        return resolve_execution_location(self.L, self.bridges, att)

    def _cumulative_delivery(self, att: dict) -> bool:
        """Check the actual session checkout against the contract repository.

        A route such as ``146:codex`` identifies a bridge, not necessarily the
        machine running the delegated shell.  Never infer that machine from the
        backend name; use the execution metadata registered by the bridge.
        Unknown paths or git errors mean "cannot prove empty", not empty.
        """
        import shlex
        import subprocess
        location = self._execution_location(att)
        wt, host = location["path"], location["host"]
        if not wt or not host:
            return True
        try:
            contract = json.loads(self.L.get_task(att["task_id"])["contract"])
        except (json.JSONDecodeError, KeyError, TypeError):
            return True
        branch = contract.get("target_branch") or contract.get("branch_base") or "main"
        base_ref = "origin/" + branch
        cmd = (f"cd {shlex.quote(wt)} && git rev-list --count {base_ref}..HEAD"
               f" 2>/dev/null || git rev-list --count $(git merge-base HEAD {base_ref})..HEAD")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                rc, out = r.returncode, r.stdout + r.stderr
            if rc != 0:
                return True   # 查不出 ≠ 空
            return int(out.strip().splitlines()[-1] or "0") > 0
        except (ValueError, IndexError):
            return True
        except Exception:
            return True

    def _complete_attempt(self, aid: str) -> None:
        self.session_allocator.finish_attempt_turn(aid)
        att = self.L.get_attempt(aid)
        delivered = self._commit_delivery(att)
        if not delivered and self._cumulative_delivery(att):
            # 本次无新提交但分支已有累计交付（返工续会话常态）→ 不算空交付，
            # 按完成走门禁，让 G0/G1/G2 验真实内容
            delivered = True
        if not delivered:
            # 空交付：agent 声称完成但分支无新提交（GLM/zcode 常见假完成）。
            # 不当 completed 走门禁虚过——记 evidence 后转 changes_requested 返工，
            # 评审意见强制要求实际改动；连续空交付由 reworks 封顶转 blocked。
            # 目录漂移（DIRFT）：产出被写进原仓库而非 worktree——精准返工指令。
            tid = att["task_id"]
            repo = ""
            try:
                repo = (json.loads(self.L.get_task(tid)["contract"]) or {}).get(
                    "repo", "")
            except (json.JSONDecodeError, KeyError, TypeError):
                repo = ""
            drifted, drift_files, wt_path = self._detect_dir_drift(att, repo)
            # FIX-WT-ORIGIN：空交付先查 origin 归属——worktree origin 指向本地
            # hub 克隆时 push 中心仓收不到，是 empty_delivery 的真根因之一，
            # 打回原因必须写明 origin 漂移（指向性返工）而不是笼统空交付
            origin_diag = {}
            if not drifted:
                try:
                    origin_diag = wt_origin.diagnose(
                        wt_path, repo, host=self._execution_location(att)["host"],
                        branch=att.get("branch") or "", ssh=self._ssh)
                except Exception:
                    origin_diag = {}
            kind = "dir_drift" if drifted else (
                "origin_drift" if origin_diag.get("status") == "origin_drift"
                else "empty_delivery")
            meta = {"reason": ("产出落在原仓库（目录漂移）" if drifted
                               else ("worktree origin 指向本地克隆而非中心仓"
                                     if kind == "origin_drift"
                                     else "no commits after auto-commit"))}
            if drifted:
                meta["repo"] = repo
                meta["drift_files"] = drift_files
            if origin_diag:
                meta["origin_diag"] = origin_diag
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, attempt_id, kind, uri,"
                " meta_json, created_at) VALUES (?,?,?,?,?,?)",
                (__import__("uuid").uuid4().hex, aid, kind, "",
                 json.dumps(meta, ensure_ascii=False),
                 __import__("datetime").datetime.now(
                     __import__("datetime").timezone.utc).isoformat()))
            self._sa(
                aid, "failed", actor_type="dispatcher",
                payload={"reason": kind})
            if self.L.get_task(tid)["status"] == "running":
                # running→changes_requested 非合法迁移；failed 同效
                # （retry 自动重派并注入 rework_feedback）
                self._st(tid, "failed", actor_type="dispatcher",
                                       payload={"reason": kind})
                if drifted:
                    comment = (f"[dir_drift] 你的文件写到了原仓库 {repo}。"
                               f"所有产出必须写在 worktree 目录 {wt_path} 内。"
                               f"把已写的文件移动到 {wt_path} 对应路径后"
                               f"重新完成任务。已发现的漂移文件：\n{drift_files}")
                elif kind == "origin_drift":
                    comment = wt_origin.origin_drift_comment(
                        origin_diag.get("canonical") or wt_origin.CENTRAL_DEFAULT,
                        wt_path)
                else:
                    comment = ("[empty_delivery] 上轮没有任何文件改动。"
                               "必须实际修改目标文件，空谈完成不算交付。")
                self.L.conn.execute(
                    "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                    " kind, uri, meta_json, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (__import__("uuid").uuid4().hex, tid, aid,
                     "rework_feedback", "",
                     json.dumps({"comments": [comment]}, ensure_ascii=False),
                     __import__("datetime").datetime.now(
                         __import__("datetime").timezone.utc).isoformat()))
            if drifted:
                self.notify(f"🔴 任务 {tid[:8]} 疑似目录漂移（产出落在原仓库 "
                            f"{repo}）：已返工重派，要求把文件移入 worktree "
                            f"{wt_path}")
            elif kind == "origin_drift":
                self.notify(f"🔴 任务 {tid[:8]} origin 漂移（worktree origin="
                            f"{origin_diag.get('origin_url')}，非中心仓）："
                            f"已返工重派，要求 set-url 后重推中心仓")
            else:
                self.notify(f"🔴 任务 {tid[:8]} 空交付（分支无新提交）："
                            f"已返工重派，要求实际改动")
            return
        self._sa(aid, "completed", actor_type="dispatcher")
        # G15-LLM-A：stale attempt 被 recover() 重交付检测复活收卷时，把收卷
        # tip 写回 attempts.exit_reason（rescued_head），重复 recover() 不重复
        # 触发复活（幂等）；正常 attempt 不受影响
        if att.get("status") == "stale":
            try:
                wt_head = ""
                loc = self._execution_location(att)
                if loc["path"] and loc["host"]:
                    rc, out = (self._ssh(loc["host"],
                                         f"git -C {loc['path']} rev-parse HEAD")
                               if self._ssh is not None else (1, ""))
                    if rc == 0 and out.strip():
                        wt_head = out.strip().splitlines()[-1]
                prev = {}
                try:
                    prev = json.loads(att.get("exit_reason") or "{}")
                except (json.JSONDecodeError, TypeError):
                    prev = {}
                prev = prev if isinstance(prev, dict) else {}
                prev["rescued_head"] = wt_head
                self.L.conn.execute(
                    "UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
                    (json.dumps(prev, ensure_ascii=False), aid))
            except Exception:
                pass
        self._kpi_event("kpi.attempt_completed", self.L.get_attempt(aid),
                        {"head_sha": att.get("head_sha")})
        # AUTO-2 熔断器：成功闭合三 scope（HALF_OPEN 探测成功 → CLOSED）
        try:
            backend = (json.loads(self.L.get_task(att["task_id"])["contract"])
                       or {}).get("backend", "claude")
            for st, sk in (("task", att["task_id"]), ("backend", backend),
                           ("provider", backend)):
                self.breakers.record_success(st, sk)
        except Exception:
            pass
        tid = att["task_id"]
        if self.L.get_task(tid)["status"] == "running":
            self._st(tid, "reviewing", actor_type="dispatcher")
            bridge = self.bridges.get(att["host_id"] or "")
            wt = {}
            if bridge:
                try:
                    wt = bridge.get_worktree(att["session_key"])
                except Exception:
                    pass
            self.notify(f"任务 {tid[:8]} 进入 reviewing\n"
                        f"分支: {wt.get('branch', '?')}\n"
                        f"worktree: {wt.get('path', '?')}")

    # ---------- 启动恢复：先对账，找不到才准新 attempt ----------
    def recover(self, full_scan: bool = False) -> None:
        for r in self.L.conn.execute(
                "SELECT attempt_id, dispatch_id, host_id, lease_until FROM attempts"
                " WHERE status IN ('launching','running','suspected')"):
            aid, did, host = r["attempt_id"], r["dispatch_id"], r["host_id"]
            if not did:
                continue
            bridge = self.bridges.get(host or "")
            if bridge is None:
                continue
            att = self.L.get_attempt(aid)
            allocation = self.session_allocator.ensure_session(
                self.L.get_task(att["task_id"]), att, operation="inspect")
            if allocation.ready:
                sid = allocation.session_id
                contract = json.loads(self.L.get_task(att["task_id"])["contract"])
                self.session_allocator.bind_attempt(allocation, att, contract)
                # 完成事件丢失恢复：会话已闲且派单后超过宽限期 → 判 completed。
                # （busy 翻转可能因 turn 短于 tick 间隔而永远没被见证；
                # updated_at 不可靠：无 jsonl 的会话（kimi）updated_at=创建时刻。
                # 质量由门禁兜底，空交付由 merge gate 挡。）
                att = self.L.get_attempt(aid)
                try:
                    info = bridge.session_info(sid)
                except Exception:
                    info = {"busy": True}      # 查不到就当还在跑，不猜完成
                import datetime as _dt
                grace = 90
                started_ts = 0.0
                if att["started_at"]:
                    try:
                        started_ts = _dt.datetime.fromisoformat(
                            att["started_at"]).timestamp()
                    except ValueError:
                        pass
                if (not info.get("busy") and started_ts
                        and time.time() - started_ts > grace):
                    self._complete_attempt(aid)
            elif allocation.decision == Decision.TERMINATE and allocation.binding["state"] == "RELEASED":
                task_id = att["task_id"]
                if self.L.get_task(task_id)["status"] in ("dispatched", "running"):
                    self._st(task_id, "failed", actor_type="dispatcher",
                                           payload={"reason": "session_terminated",
                                                    "terminal_reason_code": allocation.reason_code})
        # G15-LLM-A stale-delivery：调度器重启窗口内工人照常交付（attempt 分支
        # 出现新提交），但 attempt 已被标 stale（人工清障/会话回收），recover()
        # 不扫 stale、监控不扫非 running——交付事实永远无人收卷，任务永久
        # pending、MR 永不出现在 inbox。复用 FIX-40 attempt_silent 抢救模式：
        # 分支确证有新提交 → 重新纳入调度（任务回 pending 走 _dispatch 收卷
        # 流程），无提交不动（stale 语义保持）。幂等：rescued_head 记录已
        # 收卷的 tip，只有分支继续前进才重复触发。
        self._scan_stale_deliveries(full_scan=full_scan)

    # ---------- stale 扫描：增量游标（2026-11-28 锁风暴根治） ----------
    # 每 tick 全表扫 stale（31 条历史存量 × 每条 ssh 探测 × 长事务持锁）
    # 是当晚 'database is locked' 锁风暴的最大放大器。改增量游标：只扫
    # rowid 大于上次游标的 stale 行（stale 落终态时 rowid 不变但 updated_at
    # 变——新转 stale 的行由 transition 写入，rowid 必大于旧游标的覆盖
    # 前提不成立；故游标键用 attempts.rowid 单调性 + updated_at 双键兜底，
    # 见 _stale_cursor_where）。手动全量入口：recover(full_scan=True) 或
    # 管理端点调 scan_stale_deliveries(full_scan=True)。
    _STALE_CURSOR_KEY = "stale_delivery_cursor"

    def _stale_cursor_get(self) -> tuple[int, str]:
        """读增量游标（last_rowid, last_updated_at）。无记录=从未扫过，
        返回 (-1, '') 让首 tick 走一次全量（等价现状，保证不丢存量）。"""
        try:
            row = self.L.conn.execute(
                "SELECT value FROM dispatcher_meta WHERE key=?",
                (self._STALE_CURSOR_KEY,)).fetchone()
        except Exception:
            return -1, ""
        if not row:
            return -1, ""
        try:
            meta = json.loads(row["value"])
            return int(meta.get("rowid", -1)), str(meta.get("updated_at", ""))
        except (json.JSONDecodeError, TypeError, ValueError):
            return -1, ""

    def _stale_cursor_set(self, rowid: int, updated_at: str) -> None:
        self.L.conn.execute(
            "INSERT INTO dispatcher_meta (key, value, updated_at)"
            " VALUES (?,?,datetime('now'))"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " updated_at=excluded.updated_at",
            (self._STALE_CURSOR_KEY,
             json.dumps({"rowid": rowid, "updated_at": updated_at})))

    def _stale_candidates(self, full_scan: bool) -> list:
        """纯只读候选查询（不持写事务）。增量模式只取游标之后新增/变化的
        stale 行；full_scan=True 兜底全量。"""
        if full_scan:
            return self.L.conn.execute(
                "SELECT rowid AS _rid, attempt_id, updated_at FROM attempts"
                " WHERE status='stale' ORDER BY rowid").fetchall()
        last_rid, last_upd = self._stale_cursor_get()
        return self.L.conn.execute(
            "SELECT rowid AS _rid, attempt_id, updated_at FROM attempts"
            " WHERE status='stale' AND (rowid > ? OR updated_at > ?)"
            " ORDER BY rowid",
            (last_rid, last_upd)).fetchall()

    def scan_stale_deliveries(self, full_scan: bool = False) -> dict:
        """stale 重交付扫描入口（tick 增量 / 手动全量）。

        三阶段（任务书 #3 ssh 移出写事务）：
        1. 只读阶段：取候选清单 + 每条做纯 DB 前置检查（终态任务/活跃位/
           rescued_head/状态机合法性），产出待探测短名单——零 ssh、零写锁；
        2. 探测阶段：逐个 ssh git rev-parse 查分支新提交——仍不持任何事务；
        3. 写入阶段：命中才开短事务做复活写入（每条独立事务，互不影响）。
        """
        candidates = self._stale_candidates(full_scan)
        probed = []
        for row in candidates:
            aid = row["attempt_id"]
            if not self._stale_rescue_precheck(aid):
                continue
            probed.append(aid)
        rescued = 0
        for aid in probed:
            if self._recover_stale_delivery(aid, skip_precheck=True):
                rescued += 1
        # 游标推进到本批最大 (rowid, updated_at)；全量扫描后同样推进，
        # 让下个增量 tick 从零新增开始
        if candidates:
            last = candidates[-1]
            try:
                self._stale_cursor_set(last["_rid"], last["updated_at"] or "")
            except Exception:
                pass          # 游标写失败不致命：下 tick 重扫本批，幂等兜底
        return {"candidates": len(candidates), "probed": len(probed),
                "rescued": rescued, "full_scan": full_scan}

    def _scan_stale_deliveries(self, full_scan: bool = False) -> dict:
        return self.scan_stale_deliveries(full_scan=full_scan)

    def _stale_rescue_precheck(self, aid: str) -> bool:
        """复活前置检查（纯只读，任务书 #1/#4）：任一不满足即跳过，不打
        ⚠️ notify（降级为 debug 日志）——终态任务/活跃位占用/已收卷 tip/
        状态机非法这些"预期内不复活"每 tick 刷 ⚠️ 是告警噪声源。

        返回 True 才进入 ssh 探测阶段。"""
        import logging
        log = logging.getLogger("ledger.dispatch")
        att = self.L.get_attempt(aid)
        if not att or att.get("status") != "stale":
            return False
        tid = att["task_id"]
        # 任务书 #1：母任务已终态（merged/cancelled/superseded）的 stale
        # 复活毫无意义——白名单外一律跳过（复用 allocator-harden-02 唯一
        # 来源 STALE_RESCUE_TASK_STATES，不维护副本）
        from .session_policy import STALE_RESCUE_TASK_STATES
        task = self.L.get_task(tid)
        if not task or task["status"] not in STALE_RESCUE_TASK_STATES:
            log.debug("stale rescue skip %s: task %s terminal/not-whitelisted"
                      " (%s)", aid[:8], tid[:8],
                      task["status"] if task else "missing")
            return False
        # R3 每任务互斥：活跃位被占即跳过（store 小虾 e63b6e6a 实证噪声）
        from .session_policy import ACTIVE_ATTEMPT_STATES
        placeholders = ",".join("?" for _ in ACTIVE_ATTEMPT_STATES)
        holder = self.L.conn.execute(
            f"SELECT attempt_id FROM attempts WHERE task_id=? AND status IN"
            f" ({placeholders}) AND attempt_id != ?",
            (tid, *ACTIVE_ATTEMPT_STATES, aid)).fetchone()
        if holder:
            log.debug("stale rescue skip %s: active holder %s",
                      aid[:8], holder["attempt_id"][:8])
            return False
        # rescued_head 幂等：该 tip 已收卷过不重复触发
        try:
            meta = json.loads(att.get("exit_reason") or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        if isinstance(meta, dict) and meta.get("rescued_head"):
            log.debug("stale rescue skip %s: rescued_head already recorded",
                      aid[:8])
            return False
        # 任务书 #4：状态机合法性前置拦截——stale→launching 不在
        # ATTEMPT_TRANSITIONS 时直接跳过（不再走到写入阶段炸
        # IllegalTransition 再打 ⚠️）
        from .core import ATTEMPT_TRANSITIONS
        if "launching" not in ATTEMPT_TRANSITIONS.get("stale", set()):
            log.debug("stale rescue skip %s: stale->launching not legal",
                      aid[:8])
            return False
        return True

    def _recover_stale_delivery(self, aid: str, *,
                                skip_precheck: bool = False) -> bool:
        """单条 stale 复活：ssh 探测（无事务）→ 命中后短事务写入。

        返回 True=实际复活。任务书 #3：ssh git rev-parse 探测期间不得持有
        sqlite 写事务——本函数只在探测命中后才经 _sa/_st 开短事务（各自的
        BEGIN IMMEDIATE 只包状态写入，不包 ssh）。
        """
        att = self.L.get_attempt(aid)
        if not att:
            return False
        tid = att["task_id"]
        if not skip_precheck and not self._stale_rescue_precheck(aid):
            return False
        # 探测阶段：纯 ssh 只读，零写事务零写锁（monitor._branch_has_commits
        # 内部 ssh 异常一律 False，保守方向不复活）
        if not self.monitor._branch_has_commits(att):
            return False
        # 写入阶段：事件 + 状态迁移各自短事务
        dag.record_event(self.L, tid, "stale_delivery_rescued", {
            "attempt_id": aid,
            "reason": "stale attempt branch gained commits; "
                      "redelivered delivery re-admitted",
        }, dedup=False)
        # attempt 转 launching（stale→launching 合法迁移），让 _dispatch 走
        # "未完成 attempt 续窗口" 分支复用它正常收卷（stale→completed 非法，
        # 复用 stale 状态永远收不了卷——本次修复的关键落点）
        try:
            self._sa(aid, "launching", actor_type="dispatcher",
                                      event_type="attempt.stale_delivery_rescued",
                                      payload={"reason": "stale_delivery"})
        except Exception as e:
            # 任务书 #4：状态机非法迁移已在前置检查拦截；走到这里的是真
            # 异常（并发/fencing），仍不打 ⚠️——下 tick 前置检查会再判，
            # 持续失败由日志可见，不刷通知通道
            import logging
            logging.getLogger("ledger.dispatch").debug(
                "stale attempt -> launching failed %s: %s", aid[:8], e)
            return False
        self.notify(f"🟡 任务 {tid[:8]} stale attempt 分支出现新提交"
                    f"（G15-LLM-A 重交付检测）：复活 attempt 转 launching，"
                    f"任务回 pending 走正常收卷")
        if self.L.get_task(tid)["status"] == "pending":
            return True     # 已回 pending：等 _dispatch 自然收卷
        try:
            self._st(tid, "pending", actor_type="dispatcher",
                                   event_type="task.stale_delivery_rescued",
                                   payload={"reason": "stale_delivery",
                                            "attempt_id": aid})
        except Exception as e:
            import logging
            logging.getLogger("ledger.dispatch").debug(
                "stale rescue task landing failed %s: %s", tid[:8], e)
        return True
