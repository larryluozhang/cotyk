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
from .delivery_protocol import (inject_delivery_four, inject_delivery_protocol,
                                       inject_sensitive_files_guard,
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


def _parse_porcelain_z(out: str) -> set[str]:
    """解析 `git status --porcelain -z` 输出，返回受影响路径集合。

    -z 下条目 NUL 分隔，彻底避开引号转义与前导空格（旧实现 `.strip()`
    + `line[3:]` 把首行前导空格剥掉后多切一个字符，`bridge/api_sessions.py`
    被解析成 `ridge/api_sessions.py`）。普通条目 `XY <path>\0`；rename/copy
    为两段 `XY <old>\0<new>\0`（第二段无状态前缀，纯路径）。返回段内所有
    受影响路径（rename 的 old 与 new 都算）。无法识别段兜底直接收路径，
    绝不让畸形输入导致误切/丢路径。
    """
    paths: set[str] = set()
    recs = (out or "").split("\0")
    i, n = 0, len(recs)
    while i < n:
        rec = recs[i]
        i += 1
        if not rec:
            continue
        # 状态码前缀段：第 3 字符为空格（XY 两码）。否则是无前缀裸路径
        # （上一条 rename/copy 的 dest 第二段，正常情况下已被上文消费）。
        if len(rec) >= 3 and rec[2] == " " and rec[0] in " MARC?DUT":
            path = rec[3:]
            if not path:
                continue
            paths.add(path)
            xy = rec[0:2]
            if "R" in xy or "C" in xy:
                # rename/copy：下一段为无前缀的对应路径（old/new 的另一个）
                if i < n and recs[i]:
                    paths.add(recs[i])
                    i += 1
        else:
            # 无前缀裸路径：正常是 rename/copy 第二段（已被上文消费）；这里
            # 兜底接收。纯空白段（畸形/空输入）不是路径，跳过避免误收。
            if rec.strip():
                paths.add(rec)
    return paths

def is_canary_contract(contract: dict) -> bool:
    """G3 验收 canary 合同判定（bridge_acceptance.build_canary_contract）。"""
    return bool(contract.get("canary"))


def _registry_gate(conn, route: str, contract: dict) -> str | None:
    """BRIDGE-REG-P1 validating 门禁：返回 None 放行，否则拒绝原因。

    - Registry 无记录/表不存在 → 放行（存量部署未迁移，registry 非门禁）；
    - active → 放行；validating → 仅 canary 合同放行；
    - 其他状态（pending/registered/draining/disabled/retired）→ 拒派。

    ADR-REALM-v1 M4 追加：桥 realm 归属闸——任务库 realm（realm_state）
    与桥 bridge_registry.realm_id 不符即拒派（跨 realm 调度路由封闭：
    family realm 任务只能派 x1:* 桥）。桥注册表在 default 库，realm
    任务库无该表时经 default 库连接查询；查询失败 fail open（不阻断
    存量派单主链路，与表缺失语义一致）。
    """
    from ledger import bridge_registry as _br
    try:
        if not _br._table_exists(conn, "bridge_registry"):
            return None
        row = _br.get_bridge(conn, route)
    except Exception:
        return None   # 注册表故障不阻断存量派单主链路（对账兜底发现）
    if row is None:
        return None
    status = row["status"]
    if status == _br.DISPATCHABLE_STATUS:
        pass
    elif status == _br.CANARY_STATUS:
        if is_canary_contract(contract):
            pass
        else:
            return f"bridge_validating:{route}"
    else:
        return f"bridge_status_{status}:{route}"
    # M4：realm 归属闸（桥 realm_id 与任务库 realm 不符 → 拒派）。
    # ADR-REALM-v1 D2 例外通道：存在共享 grant（bridge_realm_grants）
    # 的跨 realm 桥放行——共享授权与归属正交，仅豁免归属不符这一条，
    # 状态门禁（validating/draining 等）照旧生效。
    try:
        task_realm = _task_realm_id(conn)
        bridge_realm = row["realm_id"] if "realm_id" in row.keys() else None
        if bridge_realm and task_realm and bridge_realm != task_realm \
                and not _br.realm_has_grant(conn, route, task_realm):
            return f"bridge_realm_mismatch:{route}({bridge_realm}!={task_realm})"
    except Exception:
        pass   # realm 判定故障不阻断派单（对账兜底）
    return None


def _task_realm_id(conn) -> str:
    """当前派单连接对应库的 realm_id（realm_state 真源，default='default'）。"""
    try:
        row = conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        if row and row["realm_id"]:
            rid = row["realm_id"]
            # default realm 的 UUID 真源归一化为 'default'（与
            # bridge_registry.realm_id 的 'default' 口径一致）
            from ledger import auth as _la
            if rid == _la.DEFAULT_REALM_ID:
                return "default"
            return rid
    except Exception:
        pass
    return "default"


class Dispatcher:
    def __init__(self, ledger: Ledger, bridges: dict[str, BridgeClient],
                 notify=None, ssh=None):
        """bridges: {host_id: BridgeClient}；notify(text) 完成时通知（默认打印）。"""
        self.L = ledger
        self.bridges = bridges
        self._ssh = ssh   # 可注入（测试）；默认 _commit_delivery 内部 subprocess
        self.notify = notify or (lambda text: print(text))
        # DISP-OBS：binding 延后已报告过的 (attempt, reason)，防每 tick 刷屏
        self._defer_reported: set[tuple[str, str]] = set()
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
        self.merge_gate = MergeGate(ledger, notify=self.notify)
        self.session_reconciler = SessionReconciler(
            ledger, bridges, session_allocator=self.session_allocator,
            notify=self.notify)
        # R4 三态分流：launching 超时无人收尸 → 僵尸永久占活跃位
        # （2026-11-24 ac2d0474 实证，backlog allocator-silent-hang R4）
        self.launch_triage = LaunchTriage(
            ledger, bridges, self.session_allocator, notify=self.notify)
        # 见过 busy 的 attempt：持久化在 dispatcher_meta（内存态重启即清零，
        # 护栏失明——2026-11-28/29 四夜实证根因），Monitor 统一读写。
        self._seen_busy: set[str] = self.monitor.seen_busy_load(ledger)
        # 车道并发闸日志节流（route → 上次打印 monotonic），防每 tick 刷屏
        self._route_cap_last_log: dict[str, float] = {}
        # FIX-20261128：控制面租约续租节流状态（上次续租 monotonic 时刻）
        self._cp_lease_renewed_mono = None

    def _persist_seen_busy(self) -> None:
        try:
            self.monitor.seen_busy_save(self.L, self._seen_busy)
        except Exception:
            pass   # 持久化失败不阻塞监控主路径（下 tick 重写）

    # ---------- 车道并发闸（host:backend 在跑 attempt 上限） ----------
    ROUTE_CONCURRENCY_META_KEY = "route_concurrency_limits"

    def _route_concurrency(self, route: str, task_id: str) -> tuple[int | None, int]:
        """返回 (上限, 其它任务在跑数)；路由未配置上限返回 (None, 0)。"""
        try:
            row = self.L.conn.execute(
                "SELECT value FROM dispatcher_meta WHERE key=?",
                (self.ROUTE_CONCURRENCY_META_KEY,)).fetchone()
            limits = json.loads(row["value"]) if row and row["value"] else {}
            limit = limits.get(route, limits.get("*"))
            limit = int(limit) if limit is not None else None
        except (TypeError, ValueError, json.JSONDecodeError):
            limit = None
        if limit is None:
            return None, 0
        active = self.L.conn.execute(
            "SELECT COUNT(*) c FROM attempts"
            " WHERE host_id=? AND task_id != ?"
            " AND status IN ('launching','running','suspected')",
            (route, task_id)).fetchone()["c"]
        return limit, active

    def _throttled_route_log(self, route: str, msg: str,
                             interval_s: float = 60.0) -> None:
        now = time.monotonic()
        last = self._route_cap_last_log.get(route, 0.0)
        if now - last >= interval_s:
            self._route_cap_last_log[route] = now
            print(msg, flush=True)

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
        # LOCK-CRASH-WAVE3：tick 内各阶段计时（长 tick 216s 实证——门禁
        # ssh 跑测试数分钟与高频 monitor 写并发，慢阶段必须日志可见）。
        _t0 = time.monotonic()

        def _mark(stage: str) -> None:
            nonlocal _t0
            now = time.monotonic()
            dt = (now - _t0) * 1000.0
            _t0 = now
            self._tick_stage_ms[stage] = round(dt, 1)
            if dt > 30000:
                print(f"[tick-stage] SLOW dispatcher.{stage}"
                      f" {dt / 1000.0:.1f}s", flush=True)

        self._tick_stage_ms: dict[str, float] = {}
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
        _mark("recover")
        # 依赖已满足的 blocked 任务自动复活（2026-12-05）：attempts_exhausted
        # 的 blocked 任务不在 ready_tasks()（只扫 pending）里，前序 merged
        # 后也永远卡住（9877a96f 挂 30h 实证）。仅对 blocked 且依赖全满足者
        # 放回 pending；返工/人工召回的 blocked 依赖不满足，不受影响。
        self._unblock_ready()
        _mark("unblock")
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
        _mark("dispatch_ready")
        dag.propagate_failure(self.L, notify=self.notify)
        # 返工任务（changes_requested→dispatched）直接续派
        for r in self.L.conn.execute(
                "SELECT task_id FROM tasks WHERE status='dispatched'"):
            self._dispatch(r["task_id"])
        _mark("dispatch_rework")
        self._watch()
        _mark("watch")
        self.monitor.tick()
        _mark("monitor")
        self.gates.tick()
        _mark("gates")
        self.retry.tick()
        _mark("retry")
        self.recovery.tick()
        _mark("recovery")
        self.session_reconciler.reconcile_stale()
        _mark("reconciler")
        # R4 三态分流必须在 reconciler 之后：本清扫把"交付已发"的 attempt
        # 推进 UNKNOWN 交给 reconciler 探针，reconciler 下 tick 接管
        self.launch_triage.sweep()
        _mark("launch_triage")
        self.merge_gate.tick()
        _mark("merge_gate")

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

    def _bridge_default_model(self, contract: dict) -> str:
        """取合同目标桥的 default_model（键为 host:backend，host 兜底）。"""
        host = contract.get("host") or ""
        backend = contract.get("backend") or ""
        if host and backend:
            b = self.bridges.get(f"{host}:{backend}")
            if b is not None:
                return getattr(b, "default_model", "") or ""
        b = self.bridges.get(host)
        return getattr(b, "default_model", "") or ""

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
        # 模型池三层分离（2026-11-30 产品化定稿）：派单入口统一校验
        # validate_model_request——Realm Policy（open/allowlist+
        # 显式 Deny）+ 合同 backend + 目标桥能力。重试/改派复派均重入本
        # 函数，撤权/转 Deny 不豁免。requested_model 用户请求原样保留，
        # resolved_model 实际执行目标落 attempts（防 CLI 默认漂移失真）。
        from ledger import model_pool as _model_pool
        resolved_model = _model_pool.validate_model_request(
            self.L.conn,
            task_contract=contract,
            requested_model=contract.get("model") or "",
            execution_target="",
            # bridges 的键是 host:backend 完整路由（runner.json 同构），
            # 只取 host 字段必然查不到 → default_model 恒空 → ALLOWLIST 下
            # 每个任务都 ModelNotAllowed 崩掉整个 tick（2026-12-06 实证：
            # 4 张单全部卡 pending 十几小时）。host 兜底保留兼容旧调用。
            cli_default_model=self._bridge_default_model(contract))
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
        # BRIDGE-REG-P1 validating 门禁：validating 桥禁止普通派单、允许
        # canary 派单；其余非 active 状态一律拒派（可解除：状态回转后重派）
        gate_reason = _registry_gate(self.L.conn, route, contract)
        if gate_reason:
            self._st(task_id, "blocked", actor_type="dispatcher",
                     payload={"blocked_reason": gate_reason})
            return
        # 车道并发闸（owner 2026-12-07 指令落地）：按 host:backend 计数
        # 在跑 attempt（launching/running/suspected=调度器认为工作可能在
        # 途的集合），达上限的本 tick 不派（任务留 pending/dispatched，
        # 下 tick 重试）——防止并发对话超 provider 侧账号额度吃 429
        # （zcode "user concurrency limit exceeded" 烧 attempt 实证）。
        # 上限存 dispatcher_meta.route_concurrency_limits（JSON，如
        # {"mac:codex": 7}；支持 "*" 通配默认），未配置的路由不限——
        # 纯增量闸，不碰 attempts/allocator 状态机。本任务自身在跑
        # attempt 不计（续派/返工不得被自己的车位闸死）。
        cap_limit, cap_active = self._route_concurrency(route, task_id)
        if cap_limit is not None and cap_active >= cap_limit:
            self._throttled_route_log(
                route, f"[dispatcher] 车道 {route} 并发上限 {cap_limit}"
                       f"（在跑 {cap_active}）：任务 {task_id[:8]} 缓派，"
                       f"下 tick 重试")
            return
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
                                                   dispatch_id,
                                                   resolved_model=resolved_model)
                if aid is None:
                    return
            elif latest["status"] not in ("created", "launching"):
                return
        else:
            no = (latest["attempt_no"] if latest else 0) + 1
            dispatch_id = f"{task_id}:a{no}"
            aid = self._create_attempt_guarded(task_id, contract, latest,
                                               dispatch_id,
                                               resolved_model=resolved_model)
            if aid is None:
                return
        att = self.L.get_attempt(aid)
        # BRIDGE-REG-P1：attempt 记录 dispatch_config_generation+bridge_id 入账
        try:
            from ledger import config_reload as _cr
            _cr.record_attempt_config(
                self.L.conn, aid, bridge_id=route,
                generation=getattr(_cr.STATE, "applied_generation", None))
        except Exception:
            pass   # 入账失败不阻断派单主链路
        allocation = self.session_allocator.ensure_session(task, att)
        if not allocation.ready:
            self._defer_session(task_id, allocation)
            return
        first_dispatch = self.session_allocator.bind_attempt(allocation, att, contract)
        # P3 结构化进度（Devin 式）：派发（claim/launch）即写入 structured 字段，
        # 外部可查当前在做什么，不靠最终自然语言回复判断进展。幂等——同一
        # attempt 重复 bind（续派/reuse）只覆盖写一次语义一致。
        self.L.set_attempt_progress(
            aid, current_task="dispatch/launch",
            next_task="agent execution",
            waiting_for="agent running",
            actor="dispatcher")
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
                # 目录漂移基线：attempt 开始即快照部署仓已变更文件集，
                # 供空交付收卷时区分「本轮新增」与「部署前既有」（基线内既有
                # 文件永不判漂移）。捕获失败静默跳过，_detect_dir_drift 会
                # 退 mtime 兜底，绝不因捕获失败误判。
                try:
                    repo = (json.loads(self.L.get_task(task_id)["contract"])
                            or {}).get("repo", "")
                except (json.JSONDecodeError, KeyError, TypeError):
                    repo = ""
                self._capture_dir_drift_baseline(att, repo)
                self.session_allocator.submit_turn(
                    allocation, aid, inject_delivery_four(
                        inject_turn_discipline(
                            inject_sensitive_files_guard(
                                inject_delivery_protocol(
                                    _workdir_guard(bridge, _sid, contract)
                                    + contract["prompt"] + extra,
                                    cli=contract.get("backend", ""))))))
            except Exception as e:
                self.L.conn.execute(
                    "UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
                    (f"prompt_error: {e}", aid))

    def _create_attempt_guarded(self, task_id: str, contract: dict,
                                latest: dict, dispatch_id: str,
                                resolved_model: str = "") -> str | None:
        """新建 attempt（活跃位冲突返回 None）+ 依赖快照冻结 + KPI 事件。

        _dispatch 的 else 分支与 lost→stale 回收后的新建路径共用，
        保证两条入口的快照/KPI 语义一字不差。
        """
        try:
            aid = self.L.create_attempt(
                task_id, backend=contract.get("backend"),
                dispatch_id=dispatch_id,
                supersedes_attempt_id=latest["attempt_id"] if latest else None,
                requested_model=contract.get("model") or None,
                resolved_model=resolved_model or None)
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
            return
        # DISP-OBS-20261208-1：RECONCILE（binding UNKNOWN / CREATION_PENDING /
        # CREATE_RESPONSE_UNKNOWN / BACKEND_LOOKUP_FAILED / BRIDGE_UNAVAILABLE /
        # ATTEMPT_UNCONFIRMED 等）此前**什么都不做**：attempt 已建、binding 悬空，
        # 无事件、无日志、无告警，调度器每个 tick 静默返回。cc11327e 实证因此
        # 悬挂 6.5 小时，app 上看不到"有单在跑"也看不到"卡住了"。
        self._report_binding_deferred(task_id, allocation)

    def _report_binding_deferred(self, task_id: str, allocation) -> None:
        """binding 未就绪的延后必须留痕：结构化事件 + WARNING 日志 + 告警。

        同一 attempt 的同一原因只报一次（self._defer_reported），避免每 tick
        刷屏；原因码变化（如 CREATE_RESPONSE_UNKNOWN -> BRIDGE_UNAVAILABLE）
        才重新报告——原因变了本身就是新信息。
        """
        import logging
        log = logging.getLogger("ledger.dispatch")
        latest = self.L.latest_attempt(task_id)
        aid = (latest or {}).get("attempt_id") or ""
        reason = allocation.reason_code or "UNKNOWN"
        binding_state = str((allocation.binding or {}).get("state") or "UNKNOWN")
        key = (aid, reason)
        if key in self._defer_reported:
            return
        self._defer_reported.add(key)

        route = ""
        try:
            route = json.loads(
                (allocation.binding or {}).get("resolved_target_json") or "{}"
            ).get("route_key") or ""
        except Exception:
            route = ""
        detail = {
            "task_id": task_id,
            "attempt_id": aid,
            "reason_code": reason,
            "binding_state": binding_state,
            "route": route,
            "evidence": allocation.evidence or {},
            "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
        }
        log.warning(
            "[dispatch] binding 未就绪，派单延后：task=%s attempt=%s reason=%s "
            "binding_state=%s route=%s",
            task_id[:8], (aid or "-")[:8], reason, binding_state, route or "-")
        try:
            write_event(
                self.L.conn,
                event_type="attempt.binding_deferred",
                aggregate_type="attempt",
                aggregate_id=aid or task_id,
                correlation_id=task_id,
                actor_type="dispatcher", actor_id="scheduler",
                host=route.partition(":")[0] or None,
                payload=detail,
                idempotency_key=f"binding_deferred:{aid}:{reason}")
        except Exception:
            log.warning(
                "[dispatch] binding 延后事件落库失败 task=%s attempt=%s",
                task_id[:8], (aid or "-")[:8], exc_info=True)
        self.notify(
            f"⏳ 任务 {task_id[:8]} 派单延后：binding 未就绪（{reason}"
            f" / {binding_state}），等待下一轮对账")

    def attach_merge_gate(self, ssh=None):
        """runner 注入 ssh 后，merge gate 全功能生效（合并执行走 ssh）。

        G15-SSH-INJECT（2026-12-10 实证，MR 8557eb5b）：`g15_jobs` 的模块级
        `_SSH_FN` 原先只有独立 worker（g15_worker.py）注入，而 **收结果 /
        七元组重验 / review_state 重采发生在调度器进程的 merge_gate 里** ——
        调度器进程 `_SSH_FN is None`，于是 diff 采集恒失败（判 stale_binding）、
        review_state 恒为空（授权门第 4 条恒不过）。这里与 merge gate 一并
        注入同一通道，两处同源。"""
        self.merge_gate = MergeGate(self.L, notify=self.notify,
                                    ssh=ssh, bridges=self.bridges,
                                    now=time.time)
        if ssh is not None:
            from ledger import g15_jobs
            g15_jobs.configure_ssh(ssh)

    # ---------- Cancel（E2.5 协议，委托 RetryManager） ----------
    def cancel_task(self, task_id: str, **kw) -> str:
        return self.retry.cancel_task(task_id, **kw)

    def cancel_attempt(self, attempt_id: str, **kw) -> str:
        return self.retry.cancel_attempt(attempt_id, **kw)

    # ---------- 监控（v1：busy 翻转判完成） ----------
    def _unblock_ready(self) -> None:
        """只复活「因依赖等待而 blocked」的任务（2026-12-06 收窄）。

        背景：2026-12-05 版按「依赖已满足」复活所有 blocked，把门禁失败
        （attempts_exhausted / reworks_exhausted）也一并复活——G0 环境故障
        时每 30 秒烧一个 attempt（1831755f 烧到 508 个实证）。门禁失败是
        必须让人看的信号，绝不能自动重试。

        白名单：仅 dependency_wait / dependency_unsatisfied 这类明确的依赖
        等待态。当前派发链路依赖不满足时只保持 pending、不置 blocked，故本
        方法通常无事可做——保留为未来依赖阻塞语义的兜底。
        """
        from ledger.core import IllegalTransition
        reasons = ("dependency_wait", "dependency_unsatisfied",
                   "dependencies_unsatisfied")
        marks = ",".join("?" * len(reasons))
        for r in self.L.conn.execute(
                "SELECT task_id FROM tasks WHERE status='blocked'"
                " AND blocked_reason IN (%s)" % marks, reasons).fetchall():
            tid = r["task_id"]
            try:
                if dag.unsatisfied_dependencies(self.L, tid):
                    continue
                self.L.transition_task(
                    tid, "pending", actor_type="system", actor_id="dispatcher",
                    event_type="task.unblocked_ready",
                    payload={"reason": "dependencies satisfied"})
                self.notify(f"🔓 任务 {tid[:8]} 依赖已满足，blocked → pending 重新入队")
            except IllegalTransition:
                continue
            except Exception as e:
                print(f"[dispatcher] unblock {tid[:8]} failed: {e}", flush=True)

    def _watch(self) -> None:
        # 调度器重启后护栏不失明：持久态之外的 running attempt 用桥侧
        # 当前 busy 现查回填（_seen_busy 原为纯内存态，重启清零后
        # busy→idle 翻转路径全灭，空交付护栏跟着失明）。
        if self._seen_busy != self.monitor.seen_busy_load(self.L):
            self._seen_busy |= self.monitor.rehydrate_seen_busy(self._seen_busy)
            self._persist_seen_busy()
        dirty_seen = False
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
                if aid not in self._seen_busy:
                    self._seen_busy.add(aid)
                    dirty_seen = True
            elif aid in self._seen_busy:
                # 见过忙→闲：本轮完成（v1 语义；E2.3 以三信号精化）。
                # 空交付护栏（2026-11-18 FED-0 八连观察）：工人"分析完就停笔"，
                # turn 结束但分支无提交 → 不立即收卷，先发续跑指令（每 attempt 上限 2 次），
                # 仍无交付才走 _complete_attempt 的 empty_delivery 判定。
                self._seen_busy.discard(aid)
                dirty_seen = True
                self.session_allocator.finish_attempt_turn(aid)
                att = self.L.get_attempt(aid)
                nudged = self.L.conn.execute(
                    "SELECT COUNT(*) c FROM events WHERE aggregate_id=?"
                    " AND event_type='attempt.continue_nudge'", (aid,)).fetchone()["c"]
                if (att["status"] == "running" and nudged < 2
                        and not self._has_commits(att)):
                    if self._nudge_continue(att, nudged):
                        self._seen_busy.add(aid)
                        continue
                    # nudge 未发出/被策略拦下：跳过本轮收卷，下 tick 再判
                    continue
                self._complete_attempt(aid)
        if dirty_seen:
            self._persist_seen_busy()

    def _nudge_continue(self, att: dict, nudged: int,
                        prompt: str | None = None, *,
                        direct: bool = False) -> bool:
        """空交付补交 nudge：P2 收敛后意图续接经 RecoveryController 单一出口
        （与 steering 唤醒互斥、recovery_id 幂等、wait_kind 策略、预算耗尽
        自动升级 blocked）。

        direct=False（running attempt）：经 session_allocator.submit_turn 发
        （走 turn 状态机/幂等键）。direct=True（stale/lost 恢复路径）：
        submit_turn 要求 execution-eligible（launching/running），stale 被拒；
        退回 RecoveryController 默认直发桥 prompt（发送事实仍由
        recovery_actions 幂等/互斥/预算约束，单一出口语义不变）。

        返回 True=已发（或已有同类别在途，工人被催）→ 调用方应收进
        _seen_busy 等下一个 busy→idle 周期；False=未发出/该等/失败 →
        调用方跳过本轮收卷，下 tick 再判。发送失败绝不可落入收卷
        （2026-11-18 a9 事故：except 落入 _complete_attempt 误杀正在提交的
        工人）——任何异常一律 False。
        """
        aid = att["attempt_id"]
        try:
            if direct:
                # stale/lost 恢复路径：submit_turn 拒非 execution-eligible
                # attempt；直发桥 prompt。host_id 未回填的旧数据从合同 host
                # 回退解析（与 _branch_has_commits 同款），桥不可达则不催。
                def _submit_direct(att_, prompt):
                    host_id = att_.get("host_id") or ""
                    host = host_id.split(":")[0]
                    bridge = self.bridges.get(host_id) or self.bridges.get(host)
                    if bridge is None and not host:
                        try:
                            contract = json.loads(
                                self.L.get_task(att_["task_id"])["contract"])
                            host = (contract.get("host") or "").split(":")[0]
                            bridge = self.bridges.get(host)
                        except Exception:
                            bridge = None
                    if bridge is None:
                        raise RuntimeError(f"no bridge for host {host_id}")
                    bridge.send_prompt(att_["session_key"], prompt)
                self.recovery_controller._submit_turn = _submit_direct
            else:
                allocation = self.session_allocator.ensure_session(
                    self.L.get_task(att["task_id"]), att, operation="inspect")
                if not allocation.ready:
                    return False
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
                prompt=prompt or inject_delivery_protocol(
                    "【调度器】你的上一轮已结束，但分支上没有任何提交。"
                    "现在继续：直接修改合同允许路径内的文件、完成实现并"
                    " git commit。不要只输出分析或计划。",
                    cli="scheduler-nudge"),
                payload={"sequence": nudged + 2})
            if result["outcome"] == "budget_exhausted":
                return True    # 已升级 blocked：本轮不收卷（attempt 已不在 running）
            if result["outcome"] in ("started", "inflight_duplicate",
                                     "mutex_held"):
                if result["outcome"] == "started":
                    try:
                        self.session_allocator.repository.record_continue_nudge(
                            aid, nudged + 1)
                    except Exception:
                        pass  # 事件没记上不致命（下轮按消息数重新评估）
                return True
            # wait_blocked（WAIT_HUMAN 等该等分类）：不催也不收卷
            return False
        except Exception:
            return False

    def _has_commits(self, att: dict) -> bool:
        """worktree 分支相对合同 base 有无提交（只读；查不出=True 防误续）。"""
        import shlex
        import subprocess
        try:
            location = self._execution_location(att)
            wt, host = location["path"], location["host"]
            contract = json.loads(self.L.get_task(att["task_id"])["contract"])
            branch = (contract.get("target_branch")
                      or contract.get("branch_base") or "")
        except Exception:
            return True
        if not wt or not host:
            return True
        # 合同没声明分支时用 origin/HEAD（仓库真实默认分支）作基线——
        # 原实现一律回落 origin/main，非 main 默认分支的仓库会把「有提交」
        # 读成查不出；反过来若直接提前 return True 又会抑制补交 nudge、
        # 把空停的工人直接收卷（2026-12-22 回归实证）。
        base_ref = ("origin/" + branch) if branch else "origin/HEAD"
        cmd = (f"cd {shlex.quote(wt)} && git rev-list --count {base_ref}..HEAD 2>/dev/null"
               f" || git rev-list --count $(git merge-base HEAD {base_ref})..HEAD"
               f" 2>/dev/null || echo 1")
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

    def _delivery_facts(self, att: dict) -> tuple[bool, bool]:
        """交付事实双信号（与空交付护栏同一纪律）：(分支有提交, worktree 脏)。

        交付验证统一定义：分支领先基线 ≥1 commit 且 worktree
        `git status --porcelain` 为空。脏树（含 untracked 新文件）单独成
        信号：commit 了但新文件未 add 的半提交态（session-mode-truth 实证）
        不再被"分支有提交"掩盖，也不再被当成"完全无交付"误杀。
        查询失败/无法定位 worktree 返回 (False, False)——stale 路径保守
        方向：证据不足不复活、不催交。
        """
        import shlex
        import subprocess
        try:
            contract = json.loads(self.L.get_task(att["task_id"])["contract"])
            branch = (contract.get("target_branch")
                      or contract.get("branch_base") or "")
        except Exception:
            return False, False
        # host 解析与 monitor._branch_has_commits 同款回退链：host_id 未回填
        # 的 stale 旧数据从合同 host 取 bridge/ssh 别名（resolve_execution_location
        # 在该场景拿不到 host 会整体判死，丢失真实交付事实）。
        host_id = att.get("host_id") or ""
        host = host_id.split(":")[0]
        if not host:
            host = ((contract.get("host") or "").split(":")[0])
        bridge = self.bridges.get(host_id) or self.bridges.get(host)
        wt = ""
        if bridge:
            try:
                wt = bridge.get_worktree(att["session_key"]).get("path") or ""
            except Exception:
                wt = ""
        if not wt or not host:
            return False, False
        base_ref = ("origin/" + branch) if branch else "origin/HEAD"
        cmd = (f"cd {shlex.quote(wt)} && git rev-list --count {base_ref}..HEAD"
               f" 2>/dev/null || git rev-list --count"
               f" $(git merge-base HEAD {base_ref})..HEAD 2>/dev/null || echo 1"
               f"; git status --porcelain | head -1")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                rc, out = r.returncode, r.stdout + r.stderr
            if rc != 0:
                return False, False
            lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
            if not lines:
                return False, False
            has_commits = False
            try:
                has_commits = int(lines[0]) > 0
            except (ValueError, IndexError):
                pass
            return has_commits, len(lines) > 1
        except Exception:
            return False, False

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
        # delivery_kind=external（非代码仓/发版运维类）：分支提交判定对这类
        # 任务必然空交付（2026-11-29 rel-1.1.21 空交付连击），跳过 git 检测
        # 直接按交付成立走门禁/人工验收卡
        try:
            _c = json.loads(self.L.get_task(att["task_id"])["contract"])
            if _c.get("delivery_kind") == "external":
                self.notify(f"ℹ️ attempt {att['attempt_id'][:8]} 外部交付任务，"
                            f"跳过分支提交检测，交人工验收卡")
                return True
        except Exception:
            pass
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

    def _capture_dir_drift_baseline(self, att: dict, repo: str) -> None:
        """attempt 开始时快照部署仓的已变更文件集，存 artifacts 作目录漂移基线。

        漂移判定只认「本轮 attempt 真正新增/改写的文件」；基线里已存在的文件
        （部署前遗留热修等）永不判漂移。捕获失败（主机不可达/非 git 仓）静默
        跳过——_detect_dir_drift 无基线时退 mtime 兜底，绝不因捕获失败误判。
        """
        try:
            location = self._execution_location(att)
            host = location["host"]
            if not host or not repo:
                return
            cmd = f"cd {repo} && git status --porcelain -z --untracked-files=all"
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                import subprocess
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                rc, out = r.returncode, r.stdout
            if rc != 0:
                return
            import datetime as _dt
            now = _dt.datetime.now(_dt.timezone.utc).isoformat()
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, attempt_id, kind, uri,"
                " meta_json, created_at) VALUES (?,?,?,?,?,?)",
                (__import__("uuid").uuid4().hex, att["attempt_id"],
                 "dir_drift_baseline", "",
                 json.dumps({"repo": repo, "files": sorted(_parse_porcelain_z(out)),
                             "captured_at": now}, ensure_ascii=False), now))
        except Exception:
            return

    def _drift_baseline(self, att: dict) -> set[str] | None:
        """读 attempt 的目录漂移基线；无基线（捕获失败/旧 attempt）返回 None。

        有基线但空集 = 仓库在 attempt 开始时是干净的（合法，不算"没有基线"）。
        """
        try:
            row = self.L.conn.execute(
                "SELECT meta_json FROM artifacts WHERE attempt_id=?"
                " AND kind='dir_drift_baseline' ORDER BY created_at DESC LIMIT 1",
                (att["attempt_id"],)).fetchone()
            if not row:
                return None
            meta = json.loads(row["meta_json"] or "{}")
            return set(meta.get("files") or [])
        except Exception:
            return None

    def _drift_fallback_mtime(self, att: dict, repo: str, host: str) -> set[str]:
        """无基线兜底：按仓库交付类文件 mtime > attempt 开始时间判漂移。

        started_at 通常为空（调度流程未统一回填），退回 created_at 作参考。
        find -newermt 只筛交付类扩展名并排除 .git，命中即视为本轮写入仓库。
        """
        try:
            start = att.get("started_at") or att.get("created_at") or ""
            if not start:
                return set()
            import datetime as _dt
            ts = _dt.datetime.fromisoformat(start).timestamp()
            ref = _dt.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%dT%H:%M:%S")
            cmd = (f"cd {repo} && find . -type f \\( -name '*.kt' -o -name '*.py'"
                   f" -o -name '*.xml' \\) -newermt '{ref}' -not -path './.git/*'")
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                import subprocess
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                rc, out = r.returncode, r.stdout
            if rc != 0:
                return set()
            return {ln for ln in (out or "").splitlines() if ln.strip()}
        except Exception:
            return set()

    def _filter_new_files_by_mtime(self, att, repo, host, paths):
        """按 attempt 开始时间过滤候选文件：只保留 mtime >= started_at - 60s。

        60s 容差覆盖时钟抖动与 worker 启动前 auto-commit 窗口（不可更宽松，
        否则漏真漂移）。stat 失败（mtime 拿不到）时保守计入并置 unknown。
        返回 (保留文件集, mtime_unknown 是否触发)。
        """
        if not paths:
            return set(), False
        import datetime as _dt
        start = att.get("started_at") or att.get("created_at") or ""
        if not start:
            # 无参考时间：无法判断新旧，保守全部计入但标注 unknown
            return set(paths), True
        try:
            ts = _dt.datetime.fromisoformat(start).timestamp()
        except ValueError:
            return set(paths), True
        # 逐文件 stat epoch mtime；失败输出哨兵 MISSING 以区分"旧文件"与"未知"
        import shlex
        quoted = " ".join(shlex.quote(p) for p in paths)
        cmd = (f"cd {shlex.quote(repo)} && for p in {quoted}; do"
               f" stat -c '%Y' \"$p\" 2>/dev/null || echo MISSING; done")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
                if rc != 0:
                    return set(paths), True
            else:
                import subprocess
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    return set(paths), True
                out = r.stdout
        except Exception:
            return set(paths), True
        lines = (out or "").splitlines()
        hits: set[str] = set()
        unknown = False
        for path, val in zip(paths, lines):
            val = val.strip()
            if val == "MISSING":
                hits.add(path)
                unknown = True
                continue
            try:
                if int(val) >= ts - 60:
                    hits.add(path)
            except (ValueError, TypeError):
                hits.add(path)
                unknown = True
        return hits, unknown

    def _detect_dir_drift(self, att: dict, repo: str) -> tuple[bool, str, str]:
        """空交付时的目录漂移（DIRFT）检测：产出文件落在原仓库而非 worktree。

        前提：worktree 分支无新提交（调用方空交付分支）。
        ssh 到原仓库 `git status --porcelain -z`，与 attempt 开始时的基线比对，
        只把本轮 attempt 真正新增/改写的交付类文件（kt/py/xml/layout）判漂移；
        基线里已存在的文件（部署前遗留热修等）永不判漂移。对"新增/改写"的候选
        文件再按 mtime >= started_at-60s 过滤（区分部署前既有与本轮产出）。
        返回 (是否漂移, 命中文件列表文本, worktree 路径)；取不到环境则跳过检测。
        stat 拿不到 mtime 时保守计入，并把 mtime_unknown 存入 self._last_mtime_unknown
        供调用方写 meta。
        """
        self._last_mtime_unknown = False
        location = self._execution_location(att)
        wt_path = location["path"]
        host = location["host"]
        if not host or not repo:
            return False, "", wt_path
        baseline = self._drift_baseline(att)
        if baseline is None:
            # 无基线（旧 attempt/捕获失败）：mtime 兜底，命中即漂移
            hits = sorted(self._drift_fallback_mtime(att, repo, host))
            return bool(hits), "\n".join(hits), wt_path
        cmd = f"cd {repo} && git status --porcelain -z --untracked-files=all"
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
        current = _parse_porcelain_z(out)
        # 本次 attempt 真正新增/改写的脏路径 = 当前集 − 基线集；基线里已存在的
        # 文件（部署前遗留热修等）绝不判漂移。
        new = current - baseline
        candidates = [p for p in sorted(new)
                      if p and (p.endswith((".kt", ".py", ".xml"))
                                or "layout" in Path(p).parts)]
        # 只把 mtime 落在 attempt 开始窗口内的候选计入漂移（60s 容差）；stat
        # 失败保守计入并在 meta 标注 mtime_unknown。
        hits, unknown = self._filter_new_files_by_mtime(att, repo, host, candidates)
        self._last_mtime_unknown = unknown
        return bool(hits), "\n".join(sorted(hits)), wt_path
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
        branch = (contract.get("target_branch")
                  or contract.get("branch_base") or "")
        # 未声明分支时用 origin/HEAD（仓库真实默认分支）；查不出才算「查不出」，
        # 不能提前 return True——那会掩盖真空交付（见 _has_commits 注释）。
        base_ref = ("origin/" + branch) if branch else "origin/HEAD"
        cmd = (f"cd {shlex.quote(wt)} && git rev-list --count {base_ref}..HEAD"
               f" 2>/dev/null || git rev-list --count"
               f" $(git merge-base HEAD {base_ref})..HEAD 2>/dev/null || echo 1")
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
            mtime_unknown = getattr(self, "_last_mtime_unknown", False)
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
                # R2：stat 拿不到 mtime 时保守计入漂移并显式标注，便于人工复核
                if mtime_unknown:
                    meta["mtime_unknown"] = True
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
        # P3 结构化进度（Devin 式）：交付（submit/complete）写入完成态，
        # completed_tasks 记录交付产物事实，外部可按结构化字段确认交付。
        self.L.set_attempt_progress(
            aid, current_task="",
            next_task="acceptance gate",
            waiting_for="acceptance_pending",
            actor="dispatcher")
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
    def _release_orphan_binding(self, task_id: str, bridge) -> None:
        """对账无果（会话桥侧消失）后回收仍 ACTIVE 的孤儿绑定。

        走 allocator 的 terminate 通道（probe=NOT_FOUND），与 reconciler 同
        一决策树，不直改库；失败只记日志不阻断——下 tick reconciler 会兜底。
        """
        try:
            binding = self.session_allocator.repository.active(task_id)
            if not binding:
                return
            from .session_policy import ProbeResult, ProbeStatus
            from .session_adapter import BridgeSessionAdapter
            adapter = BridgeSessionAdapter(bridge)
            probe = ProbeResult(ProbeStatus.NOT_FOUND,
                                binding.get("session_id") or "",
                                {"reason": "ORPHAN_SESSION_GONE",
                                 "worker_confirmed_stopped": True})
            self.session_allocator._terminate(binding, probe, adapter)
        except Exception:
            pass

    def _recover_reconcile(self, att: dict, bridge) -> str:
        """对账单一权威来源：返回桥侧确认存活的 session_id（找不到返 ""）。

        两路证据，任一确证存活即返回：
        1. dispatch_id 反查（session 注册表幂等键，崩溃丢记录窗口唯一可靠
           锚点）——桥注册表有该 dispatch 的会话直接采信；
        2. attempt.session_key 直查桥活性——dispatch_id 反查不到（桥重启丢
           注册表/老会话未登记 dispatch_id）时，session_key 指向的会话若
           桥侧仍存活（session_info 可查）则采信，不冤判 orphan。
        两路都落空才判"对账无果"。只读，不写。
        """
        did = att.get("dispatch_id") or ""
        if did:
            try:
                sid = bridge.find_by_dispatch_id(did)
                if sid:
                    return sid
            except Exception:
                pass
        sid = att.get("session_key") or ""
        if sid:
            try:
                bridge.session_info(sid)
                return sid
            except Exception:
                return ""
        return ""

    def recover(self, full_scan: bool = False) -> None:
        # 调度器租约自声明：recover 可能由 runner 在 tick 外直接调用
        # （启动恢复/手动触发），没有 tick 开头的 guard_scheduler 兜底。
        self.session_allocator._claim_scheduler()
        dirty_seen = False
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
            sid = self._recover_reconcile(att, bridge)
            if not sid:
                # 对账无果：桥侧已无该 dispatch 的会话（外力删除/桥重启丢
                # 注册表）。suspected 是 reconcile 已判的死亡候选，直接落
                # lost(orphan) 让 _dispatch 下 tick 走新 attempt 重派；
                # launching/running 先转 suspected 给一轮宽限。
                if att["status"] == "suspected":
                    task_id = att["task_id"]
                    # 先落 lost（suspected→lost 合法）：语义是"对账无果、会话
                    # 确认死亡"。必须在回收绑定之前——release 只扫
                    # ACTIVE_ATTEMPT_STATES 把活跃 attempt 转 stale，先落
                    # lost 让它成为终态，绑定回收就不会再碰它。
                    self._sa(aid, "lost", actor_type="dispatcher",
                             event_type="attempt.orphan_lost",
                             payload={"reason": "orphan: session not found "
                                                "by dispatch_id at recover"})
                    self.L.conn.execute(
                        "UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
                        ("orphan: session gone", aid))
                    # attempt 落 lost 后任务不能滞留 running（活跃 attempt
                    # 已死）——转 failed(retryable)，retry/人工才能从
                    # failed→pending 重派新 attempt。
                    if self.L.get_task(task_id)["status"] in ("dispatched",
                                                              "running"):
                        self._st(task_id, "failed", actor_type="dispatcher",
                                 payload={"reason": "orphan_lost"})
                    # 回收孤儿绑定：会话已死但 binding 仍 ACTIVE，不终止会让
                    # 下 tick _dispatch 的 ensure_session 复用死会话/拒绝新建，
                    # 重派永远落不了地。
                    self._release_orphan_binding(task_id, bridge)
                elif att["status"] in ("launching", "running"):
                    self._sa(aid, "suspected", actor_type="dispatcher",
                             payload={"reason": "orphan: session not found "
                                                "by dispatch_id at recover"})
                continue
            # 找回会话：崩溃丢记录窗口（session_key 空）按 dispatch_id 补回，
            # 不重复 spawn；桥侧注册表是唯一事实源。
            if not att.get("session_key"):
                self.L.conn.execute(
                    "UPDATE attempts SET session_key=? WHERE attempt_id=?"
                    " AND session_key=''", (sid, aid))
                att = self.L.get_attempt(aid)
            try:
                info = bridge.session_info(sid)
            except Exception:
                info = {"busy": True}      # 查不到就当还在跑，不猜完成
            # 完成事件丢失恢复：会话已闲且派单后超过宽限期才可考虑收卷，
            # 但必须与 _watch 共用同一空交付护栏（先补交 nudge 至多 2 次，
            # 催不动本轮跳过收卷），且近期转录仍活跃（桥 busy 误报 False，
            # 如 Codex willRetry 内部重试期间）绝不收卷。
            # updated_at 可能缺省或为创建时刻（无 jsonl 的 kimi 会话），
            # 缺失/不可解析时跳过活性豁免交给 nudge 护栏兜底。
            import datetime as _dt
            grace = 90
            now_ts = time.time()
            started_ts = 0.0
            if att["started_at"]:
                try:
                    started_ts = _dt.datetime.fromisoformat(
                        att["started_at"]).timestamp()
                except ValueError:
                    pass
            idle_past_grace = bool(
                not info.get("busy") and started_ts
                and now_ts - started_ts > grace)
            if info.get("busy"):
                if aid not in self._seen_busy:
                    self._seen_busy.add(aid)
                    dirty_seen = True
                if att["status"] == "launching":
                    self._sa(aid, "running", actor_type="dispatcher",
                             payload={"reason": "reattached"})
                continue
            if not idle_past_grace:
                continue
            activity_window = 300.0
            try:
                activity_window = float(
                    (json.loads(self.L.get_task(att["task_id"])["contract"]) or {})
                    .get("recover_idle_activity_window_s", 300))
            except Exception:
                activity_window = 300.0
            upd_ts = None
            raw_upd = info.get("updated_at")
            if raw_upd:
                try:
                    if isinstance(raw_upd, (int, float)):
                        upd_ts = float(raw_upd)
                    else:
                        upd_ts = _dt.datetime.fromisoformat(
                            str(raw_upd).replace("Z", "+00:00")).timestamp()
                except (ValueError, TypeError, OSError):
                    upd_ts = None
            # 容差未来偏移 120s（跨机时钟差）；超出 120s 的未来时间视为异常不豁免
            recently_active = (upd_ts is not None
                               and -120.0 <= (now_ts - upd_ts) <= activity_window)
            if att["status"] == "launching":
                self._sa(aid, "running", actor_type="dispatcher",
                         payload={"reason": "reattach idle past grace"})
            if recently_active:
                if aid not in self._seen_busy:
                    self._seen_busy.add(aid)
                    dirty_seen = True
                continue
            # 与 _watch 同款：先结清上一轮未闭 session_turn，否则
            # ensure_session(inspect) 报 TURN_RESULT_UNCONFIRMED 致 nudge 永远发不出
            self.session_allocator.finish_attempt_turn(aid)
            att = self.L.get_attempt(aid)
            nudged = self.L.conn.execute(
                "SELECT COUNT(*) c FROM events WHERE aggregate_id=?"
                " AND event_type='attempt.continue_nudge'", (aid,)).fetchone()["c"]
            if (att["status"] == "running" and nudged < 2
                    and not self._has_commits(att)):
                if self._nudge_continue(att, nudged):
                    self._seen_busy.add(aid)
                    dirty_seen = True
                # 无论 nudge 是否发出，本轮均不收卷（发不出下 tick 再试）
                continue
            if self.L.get_attempt(aid)["status"] != "running":
                continue
            self._complete_attempt(aid)
        if dirty_seen:
            self._persist_seen_busy()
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

    def _stale_active_holder(self, aid: str, tid: str) -> str:
        """R3 每任务互斥：返回占着该任务活跃位的其他 attempt_id，无则 ""。

        只读；活跃态集合取 session_policy.ACTIVE_ATTEMPT_STATES 唯一来源。
        调用方在写事务内调用时即与复活写入串行化（见
        _recover_stale_delivery 写入阶段）。"""
        from .session_policy import ACTIVE_ATTEMPT_STATES
        placeholders = ",".join("?" for _ in ACTIVE_ATTEMPT_STATES)
        row = self.L.conn.execute(
            f"SELECT attempt_id FROM attempts WHERE task_id=? AND status IN"
            f" ({placeholders}) AND attempt_id != ?",
            (tid, *ACTIVE_ATTEMPT_STATES, aid)).fetchone()
        return row["attempt_id"] if row else ""

    def _stale_rescue_skipped(self, aid: str, tid: str, holder: str,
                              phase: str) -> None:
        """R3 可观测：复活因活跃位被占而跳过，落 task 事件（不静默）。

        同一对 (stale attempt, 占位 attempt) 只记一次——全量重扫不刷事件。
        不打 notify：这是预期内的幂等跳过，不是告警。写事件失败只降级
        为日志，不改变跳过结论。"""
        try:
            seen = self.L.conn.execute(
                "SELECT 1 FROM events WHERE aggregate_type='task'"
                " AND aggregate_id=? AND event_type='stale_rescue_skipped'"
                " AND json_extract(payload_json,'$.stale_attempt_id')=?"
                " AND json_extract(payload_json,'$.holder_attempt_id')=?"
                " LIMIT 1", (tid, aid, holder)).fetchone()
            if seen:
                return
            dag.record_event(self.L, tid, "stale_rescue_skipped", {
                "stale_attempt_id": aid, "holder_attempt_id": holder,
                "reason": "ACTIVE_ATTEMPT_HELD", "phase": phase,
            }, dedup=False)
        except Exception as error:
            import logging
            logging.getLogger("ledger.dispatch").debug(
                "stale rescue skip event failed %s: %s", aid[:8], error)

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
        holder = self._stale_active_holder(aid, tid)
        if holder:
            # R3 可观测：活跃位被占的跳过不再是 debug 日志，落 task 事件
            self._stale_rescue_skipped(aid, tid, holder, "precheck")
            return False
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
        holder = self._stale_active_holder(aid, tid)
        if holder:
            self._stale_rescue_skipped(aid, tid, holder, "precheck")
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
        # 内部 ssh 异常一律 False，保守方向不复活）。
        # 与空交付护栏同一交付验证纪律：分支领先基线 ≥1 commit 且 worktree
        # 干净才算可收卷交付；半提交态（已 commit 但新文件 untracked / 改了
        # 未 commit，session-mode-truth 实证）不算可收卷，但也不判"无交付"
        # ——先走与护栏相同的补交 nudge（复用 RecoveryController 出口），
        # 催工人把剩余改动 commit 干净；会话已死催不动才退回原复活路径
        # （收卷侧 _commit_delivery 会自动提交兜底，不丢交付）。
        has_commits, has_dirty = self._delivery_facts(att)
        if not has_commits and not has_dirty:
            return False
        if has_dirty and not has_commits:
            nudged = self.L.conn.execute(
                "SELECT COUNT(*) c FROM events WHERE aggregate_id=?"
                " AND event_type='attempt.continue_nudge'", (aid,)).fetchone()["c"]
            if nudged < 2 and self._nudge_continue(
                    att, nudged,
                    direct=True,
                    prompt=inject_delivery_protocol(
                        "【调度器】你的任务 worktree 里有改动但尚未提交"
                        "（git status 非空）。交付要求：分支领先基线至少 1 个"
                        " commit 且工作区干净。现在执行 git add -A（合同"
                        " allowed_paths 内）并 git commit，确认 git status"
                        " --porcelain 为空后再结束。不要只输出分析或计划。",
                        cli="scheduler-nudge")):
                dag.record_event(self.L, tid, "stale_delivery_commit_nudged", {
                    "attempt_id": aid,
                    "reason": "stale attempt worktree dirty without commits; "
                              "commit nudge sent before rescue",
                }, dedup=False)
                self.notify(f"🟡 任务 {tid[:8]} stale attempt worktree 有未提交"
                            f"改动：先发补交 nudge 催 commit，干净后再收卷")
                return True     # 已催交：本 tick 不复活，等工人 commit
        # 写入阶段：活跃位复检与复活同事务（R3）。前置检查到此处隔着 ssh
        # 探测，期间同任务可能已派出新 attempt——只信预检就会撞
        # uq_task_active_attempt；复检与状态迁移必须在同一 BEGIN IMMEDIATE，
        # "查到无活跃位"与"本 attempt 占位"之间才没有缝隙。
        #
        # R3-RESCUE-TXN（2026-12-11 实证）：不能在外层 immediate_transaction
        # 里调 _sa()——transition_attempt_guarded 自己就开 BEGIN IMMEDIATE，
        # 嵌套会抛 "cannot start a transaction within a transaction"，复活
        # 静默失败、attempt 永远停在 stale（6 条 stale 复活测试全红）。
        # 正确写法：外层开一次事务，租约校验 + 复检 + transition_attempt
        # (in_transaction=True) 全在同一事务内，既不嵌套也不留缝隙。
        from .session_repository import immediate_transaction
        holder = ""
        try:
            with immediate_transaction(self.L.conn):
                allocator = self.session_allocator
                allocator.repository.assert_scheduler(allocator.scheduler_id,
                                                      allocator.fencing_token)
                holder = self._stale_active_holder(aid, tid)
                if not holder:
                    # attempt 转 launching（stale→launching 合法迁移），让
                    # _dispatch 走"未完成 attempt 续窗口"分支复用它正常收卷
                    # （stale→completed 非法，复用 stale 状态永远收不了卷——
                    # 本次修复的关键落点）
                    self.L.transition_attempt(
                        aid, "launching", actor_type="dispatcher",
                        event_type="attempt.stale_delivery_rescued",
                        payload={"reason": "stale_delivery"}, in_transaction=True)
        except Exception as e:
            # 任务书 #4：状态机非法迁移已在前置检查拦截；走到这里的是真
            # 异常（并发/fencing），仍不打 ⚠️——下 tick 前置检查会再判，
            # 持续失败由日志可见，不刷通知通道
            import logging
            logging.getLogger("ledger.dispatch").debug(
                "stale attempt -> launching failed %s: %s", aid[:8], e)
            return False
        if holder:
            self._stale_rescue_skipped(aid, tid, holder, "write")
            return False
        dag.record_event(self.L, tid, "stale_delivery_rescued", {
            "attempt_id": aid,
            "reason": "stale attempt branch gained commits; "
                      "redelivered delivery re-admitted",
        }, dedup=False)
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
