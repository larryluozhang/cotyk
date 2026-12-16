"""E2.3 Monitor：租约续期 + worktree 快照差分（弱进展代理）+ 硬截止/静默超时落点。

设计落点（SPEC/四轮评审）：
- 租约≠进展：仅当 bridge 会话 busy 且可达才续租（bridge 故障自然过期→suspected）；
- 真进展埋点延后期，用 worktree 快照差分当弱进展代理 + max_silent_duration 保守上限；
- 超时落点：suspected → lost，task blocked(attempt_timeout/attempt_silent)，
  快照留证写 artifacts，通知人工接管；不动 worktree、不自动重派（E2.5 接 cancel）；
- 进程健康 v1 无 bridge API，如实采用会话健康代理（本地 acpx 派单后再补真进程检查）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone

from .delivery_protocol import inject_delivery_protocol

DEFAULT_DEADLINE_MIN = 120     # 默认硬截止（合同可覆盖 deadline_minutes）
DEFAULT_SILENT_MIN = 30        # 无快照变化的上限（合同可覆盖 max_silent_minutes）
LEASE_TTL = 120                # 租约 TTL（秒）
RECOVERY_WINDOW_S = 600        # 唤醒后观察窗口（10 分钟有进展则续命）
RECOVERY_MAX_ATTEMPTS = 2      # 连续唤醒无果次数上限，超过才走原判死
ROLLOUT_ACTIVITY_WINDOW_S = 600  # 交付协议交付活性窗：rollout/转录 mtime 10 分钟内算活跃
ZOMBIE_CREATED_GRACE = 600       # created/launching 无会话超过此秒数即回收（10 分钟）
BINDING_STALL_GRACE = 600       # binding 停在 UNKNOWN/ALLOCATING 超此秒数即告警（10 分钟）
SEEN_BUSY_META_KEY = "dispatcher_seen_busy"  # dispatcher_meta 持久化键（重启不失明）


def parse_iso_ts(value: str | None) -> float | None:
    """ISO 时间戳 → epoch 秒；空/坏格式返回 None（不猜）。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class Monitor:
    def __init__(self, ledger, bridges, notify=None, session_allocator=None,
                 ssh=None):
        self.L = ledger
        self.bridges = bridges
        self._ssh = ssh   # 可注入（测试）；默认经 subprocess ssh
        self.dispatcher = None   # Dispatcher 创建后回填，抢救路径复用收卷
        self.notify = notify or (lambda t: print(t))
        if session_allocator is None:
            from .session_allocator import SessionAllocator
            session_allocator = SessionAllocator(ledger, bridges)
        self.session_allocator = session_allocator
        self._snap_key: dict[str, str] = {}       # attempt → 上次快照指纹
        self._snap_at: dict[str, float] = {}      # attempt → 上次快照变化时间
        self._flagged: set[str] = set()           # 已通知/已落点的 attempt（防重复）
        self._stalled_reported: set[str] = set()  # 已报过 binding 长期未就绪的 attempt
        # FIX-SILENT-DISCIPLINE（2026-11-24）：silent 判死前先做恢复诊断。
        # P2 收敛：steering 唤醒与意图续接统一走 RecoveryController 单一出口
        # （互斥/幂等/预算/wait_kind 策略全在 Controller）；本类保留窗口观察
        # 状态与 API 兼容壳，执行一律转调 Controller。
        from .recovery_controller import RecoveryController
        self.recovery_controller = RecoveryController(
            ledger, bridges, session_allocator=session_allocator,
            notify=self.notify, has_commits=self._branch_has_commits,
            ssh=ssh)
        self._recovery_inflight: set[str] = set()   # 恢复诊断在途的 attempt
        self._recovery_count: dict[str, int] = {}   # attempt → 已唤醒次数
        self._recovery_at: dict[str, float] = {}    # attempt → 上次唤醒时间
        self._recovery_ids: dict[str, str] = {}     # attempt → 在途 recovery_id

    # ---------- 见过 busy 的持久化（重启后护栏不失明） ----------
    # _seen_busy 原是 Dispatcher 内存态：调度器重启即清零，busy→idle 翻转
    # 路径全灭，空交付护栏跟着失明（2026-11-28/29 四夜实证根因）。改为
    # dispatcher_meta 持久化 + 内存镜像；启动时若持久态缺失，从 running
    # attempt 的桥侧真实 busy 状态回填（busy 现查），重启后翻转判定仍成立。
    @staticmethod
    def seen_busy_load(ledger) -> set[str]:
        try:
            row = ledger.conn.execute(
                "SELECT value FROM dispatcher_meta WHERE key=?",
                (SEEN_BUSY_META_KEY,)).fetchone()
        except Exception:
            return set()
        if not row:
            return set()
        try:
            data = json.loads(row["value"])
            return set(data) if isinstance(data, list) else set()
        except (json.JSONDecodeError, TypeError):
            return set()

    @staticmethod
    def seen_busy_save(ledger, aids: set[str]) -> None:
        ledger.conn.execute(
            "INSERT INTO dispatcher_meta (key, value, updated_at)"
            " VALUES (?,?,datetime('now'))"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " updated_at=excluded.updated_at",
            (SEEN_BUSY_META_KEY, json.dumps(sorted(aids))))

    def rehydrate_seen_busy(self, aids: set[str]) -> set[str]:
        """启动回填：持久态缺失的 running attempt，用桥侧当前 busy 现查补齐。"""
        rehydrated = set(aids)
        for r in self.L.conn.execute(
                "SELECT attempt_id, session_key, host_id FROM attempts"
                " WHERE status='running' AND session_key != ''"):
            aid = r["attempt_id"]
            if aid in rehydrated:
                continue
            bridge = self.bridges.get(r["host_id"])
            if bridge is None:
                continue
            try:
                if bridge.busy(r["session_key"]):
                    rehydrated.add(aid)
            except Exception:
                continue
        if rehydrated != set(aids):
            self.seen_busy_save(self.L, rehydrated)
        return rehydrated

    # ---------- 交付活性第二信号：会话转录/rollout mtime ----------
    def _session_activity_at(self, att: dict, bridge) -> float | None:
        """attempt 会话最近活性时间（epoch 秒）：session_info.updated_at
        （桥侧转录/rollout mtime 折算）→ worktree files mtime 兜底。
        取不到一律 None（不猜、不影响判死主路径）。"""
        sid = att.get("session_key") or ""
        if not sid or bridge is None:
            return None
        try:
            info = bridge.session_info(sid) or {}
            ts = parse_iso_ts(info.get("updated_at") or info.get("last_active_at"))
            if ts is not None:
                return ts
        except Exception:
            pass
        try:
            wt = bridge.get_worktree(sid) or {}
            mtimes = [f.get("mtime") for f in (wt.get("files") or [])
                      if f.get("mtime")]
            if mtimes:
                return max(float(m) for m in mtimes)
        except Exception:
            pass
        # FIX-LIVENESS-CODE (2026-12-07 allocator-hang): the 146 codex
        # bridge get_session does not return updated_at/last_active_at, and
        # worktree file mtime only covers write paths -- read-heavy, low-write
        # tasks were mis-killed by attempt_silent. Third fallback: read the
        # host-side codex rollout transcript mtime (honest liveness signal).
        # Conservative: any lookup failure returns None (no guessing, no
        # hardcoding).
        try:
            ts = self._rollout_activity_at(att)
            if ts is not None:
                return ts
        except Exception:
            pass
        return None

    def _rollout_activity_at(self, att: dict) -> float | None:
        """host-side codex rollout transcript mtime (epoch sec).
        Only applies to the codex backend; any lookup failure returns None.
        """
        import subprocess
        host_id = att.get("host_id") or ""
        host = host_id.split(":")[0]
        if not host:
            try:
                host = ((json.loads(self.L.get_task(att["task_id"])["contract"])
                         or {}).get("host") or "").split(":")[0]
            except Exception:
                host = ""
        if not host:
            return None
        codex_home = os.environ.get("CODEX_HOME") or "/mnt/存储/codex/home"
        sid = att.get("session_key") or ""
        cmd = ("find " + codex_home + "/sessions -name 'rollout-*-" + sid
               + ".jsonl' 2>/dev/null | head -1 | xargs -r stat -c '%Y'")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=30)
                rc, out = r.returncode, r.stdout + r.stderr
            if rc != 0:
                return None
            lines = out.strip().splitlines()
            if not lines or not lines[0].strip().isdigit():
                return None
            return float(lines[0].strip())
        except Exception:
            return None

    def _reap_sessionless_attempts(self, now: float) -> int:
        """回收从未拿到会话的 created/launching 僵尸 attempt。

        判据（任一即回收，宁可让任务重派也不永久占锁）：
        - 有 lease_until 且已过期；
        - 无租约，但 updated_at 早于 now - ZOMBIE_CREATED_GRACE。

        只动 session_key 为空的行——有会话的交给主循环按 busy 判定。
        """
        reaped = 0
        rows = self.L.conn.execute(
            "SELECT attempt_id, status, session_key, updated_at,"
            "       lease_until FROM attempts"
            " WHERE status IN ('created','launching')"
            "   AND (session_key IS NULL OR session_key='')").fetchall()
        for r in rows:
            aid = r["attempt_id"]
            if aid in self._flagged:
                continue
            lease = parse_iso_ts(r["lease_until"])
            if lease is not None:
                expired = lease <= now
            else:
                ts = parse_iso_ts(r["updated_at"])
                expired = ts is not None and (now - ts) > ZOMBIE_CREATED_GRACE
            if not expired:
                continue
            try:
                self.L.transition_attempt(
                    aid, "stale", actor_type="system", actor_id="monitor",
                    payload={"reason": "ZOMBIE_CREATED_NO_SESSION",
                             "prev_status": r["status"],
                             "updated_at": r["updated_at"]})
                self._flagged.add(aid)
                reaped += 1
            except Exception as error:
                # 并发/非法迁移（已 running 或已终态）不打断整个 tick
                print(f"[monitor] reap sessionless attempt {aid[:8]} skipped:"
                      f" {error}", flush=True)
        if reaped:
            print(f"[monitor] reaped {reaped} sessionless attempt(s)", flush=True)
        return reaped

    def _flag_stalled_bindings(self, now: float) -> int:
        """binding 长期未就绪的 attempt 必须留下可消费信号（DISP-OBS）。

        派单侧 `_report_binding_deferred` 覆盖"当轮延后"，但那只在派单被调用时
        发生。若 attempt 已经建好、binding 停在 UNKNOWN/ALLOCATING，之后调度器
        再没走到那一支（或者进程重启丢了内存态），就会重新变成"零可观测悬挂"
        （cc11327e 实证 6.5h）。这里按 updated_at 超期兜底扫一遍：
        - attempt 状态 created/launching/running；
        - task_sessions.state 为 UNKNOWN 或 ALLOCATING；
        - updated_at 早于 now - BINDING_STALL_GRACE。

        只落事件 + 告警，不改状态、不动预算（是否判死仍由租约/静默超时链路决定）。
        同一 attempt 只报一次（self._stalled_reported），恢复后清标记。
        """
        import logging
        log = logging.getLogger("ledger.monitor")
        try:
            rows = self.L.conn.execute(
                "SELECT a.attempt_id, a.status, a.updated_at, a.task_id,"
                "       b.state AS binding_state, b.resolved_target_json"
                "  FROM attempts a"
                "  LEFT JOIN task_sessions b"
                "    ON b.id = a.session_binding_id"
                " WHERE a.status IN ('created','launching','running')"
                "   AND (b.state IN ('UNKNOWN','ALLOCATING'))").fetchall()
        except Exception:
            log.warning("[monitor] stalled-binding 扫描失败", exc_info=True)
            return 0

        flagged = 0
        live: set[str] = set()
        for r in rows:
            aid = r["attempt_id"]
            ts = parse_iso_ts(r["updated_at"])
            if ts is None or (now - ts) <= BINDING_STALL_GRACE:
                live.add(aid)
                continue
            live.add(aid)
            if aid in self._stalled_reported:
                continue
            route = ""
            try:
                route = json.loads(r["resolved_target_json"] or "{}"
                                   ).get("route_key") or ""
            except Exception:
                route = ""
            log.warning(
                "[monitor] binding 长期未就绪：task=%s attempt=%s state=%s "
                "route=%s stalled_for=%.0fs",
                (r["task_id"] or "")[:8], aid[:8], r["binding_state"],
                route or "-", now - ts)
            try:
                from .observability import write_event
                write_event(
                    self.L.conn,
                    event_type="attempt.binding_stalled",
                    aggregate_type="attempt",
                    aggregate_id=aid,
                    correlation_id=r["task_id"],
                    actor_type="system", actor_id="monitor",
                    host=route.partition(":")[0] or None,
                    payload={
                        "task_id": r["task_id"], "attempt_id": aid,
                        "binding_state": r["binding_state"],
                        "route": route, "status": r["status"],
                        "stalled_seconds": int(now - ts),
                    },
                    idempotency_key=f"binding_stalled:{aid}")
            except Exception:
                log.warning("[monitor] binding_stalled 事件落库失败 attempt=%s",
                            aid[:8], exc_info=True)
            self._stalled_reported.add(aid)
            flagged += 1
            self.notify(
                f"⏳ attempt {aid[:8]} binding 长期未就绪"
                f"（{r['binding_state']}，已 {(now - ts) / 60:.0f} 分钟），请检查桥与路由")
        # 恢复正常的 attempt 清标记，下次再卡可以重新报
        self._stalled_reported &= live
        return flagged


    def _recently_active(self, att: dict, bridge, now: float,
                         window: float = ROLLOUT_ACTIVITY_WINDOW_S) -> bool:
        """近 window 秒内会话仍有活性（rollout/转录更新）→ 不判 silent。"""
        ts = self._session_activity_at(att, bridge)
        return ts is not None and (now - ts) < window

    def tick(self, now: float | None = None) -> None:
        now = now or _now()
        # ZOMBIE-CREATED（2026-12-11 实证：TASK 39c40fe1 / attempt c719f11b）：
        # 主循环只扫 running 且 session_key 非空，于是 `created`/`launching`
        # 但从未拿到会话的 attempt 落在所有清扫路径之外——既不走硬截止、也不
        # 走静默超时，永久占着 uq_task_active_attempt 活跃位。retry 见 latest
        # 非终态即 return，任务于是永远 blocked，且桥侧早已 busy:false。
        # 这里补一道租约回收：无会话的 created/launching 超过 ZOMBIE_CREATED_GRACE
        # 仍未被派发，判 stale（attempt 层终态，不算 attempts 预算），让 reclaim
        # 与重派继续推进。
        self._reap_sessionless_attempts(now)
        self._flag_stalled_bindings(now)
        for r in self.L.conn.execute(
                "SELECT attempt_id, session_key, host_id, deadline_at,"
                " started_at FROM attempts WHERE status='running'"
                " AND session_key != ''"):
            aid, sid, host = r["attempt_id"], r["session_key"], r["host_id"]
            bridge = self.bridges.get(host)
            if bridge is None:
                continue
            # 1) 会话健康 + 弱进展代理
            try:
                busy = bridge.busy(sid)
            except Exception:
                busy = None       # bridge 不可达：不续租，租约自然过期
            # P2 等待四分类：tick 按 wait_kind 采取不同策略（WAIT_MACHINE 宽限
            # 不催 / WAIT_HUMAN 不催进 inbox 可见性 / WAIT_EXTERNAL 重试预算 /
            # YIELDED 可安全接管）。分类失败不阻塞既有健康检查。
            if busy:
                self.L.touch_lease(aid, ttl_seconds=LEASE_TTL)
                prev_snap = self._snap_at.get(aid, 0)
                self._snapshot(aid, bridge, sid, now)
                # P2 等待四分类：tick 按 wait_kind 采取不同策略（WAIT_MACHINE
                # 宽限不催 / WAIT_HUMAN 不催进 inbox 可见性 / WAIT_EXTERNAL
                # 重试预算 / YIELDED 可安全接管）。分类失败不阻塞既有健康检查。
                try:
                    att = self.L.get_attempt(aid)
                    kind = self.recovery_controller.classify_wait_kind(
                        att, busy=busy,
                        snapshot_changed=self._snap_at.get(aid, 0) > prev_snap)
                    if kind == "WAIT_HUMAN":
                        self._record_recovery_event(
                            aid, "attempt.wait_human_visible",
                            {"attempt_id": aid, "wait_kind": kind})
                except Exception:
                    pass
            elif busy is None and aid not in self._flagged:
                # P2 结果接管重水合：bridge 不可达（会话疑似死亡）时先查交付
                # 事实——分支有新提交则接管重建结果，绝不走判死丢失交付。
                # 以真实 attempt 行探测（含 host_id/worktree 定位）。
                try:
                    att = self.L.get_attempt(aid)
                    if self.recovery_controller.takeover_and_rehydrate(
                            aid, complete_attempt=lambda a: (
                                self.dispatcher._complete_attempt(a)
                                if self.dispatcher else None))["taken_over"]:
                        self._flagged.add(aid)
                        continue
                except Exception:
                    pass
            # 2) 硬截止
            dl = r["deadline_at"]
            if dl and dl < _iso(now):
                self._escalate(aid, "attempt_timeout",
                               f"超过硬截止 {dl}", now)
                continue
            # 3) 静默超时：busy 但快照长期无变化
            if busy and aid in self._snap_at:
                silent_for = now - self._snap_at[aid]
                limit = self._silent_limit(aid)
                if silent_for > limit and aid not in self._flagged:
                    # FIX-SILENT-MISKILL（2026-11-29 sqlite-governance 实证）：
                    # 快照差分只覆盖 worktree 写路径，读多写少的大改造任务
                    # （大量读文件/跑测试不改树）长期无快照变化被误杀。判死
                    # 前加第二信号——会话转录/rollout mtime 近 10 分钟内有
                    # 更新即视为活跃，本轮不判 silent（也不发唤醒，工人正在
                    # 干活，催办反而是干扰）。
                    att = self.L.get_attempt(aid)
                    if att and self._recently_active(att, bridge, now):
                        self._record_recovery_event(
                            aid, "attempt_silent_activity_exempt", {
                                "attempt_id": aid,
                                "silent_for_s": int(silent_for),
                                "limit_s": int(limit),
                                "detail": "worktree snapshot stale but session"
                                          " transcript/rollout mtime active"
                                          " within window; not silent"})
                        continue
                    # FIX-SILENT-DISCIPLINE：先诊断唤醒，不直接判死
                    if self._try_recovery(aid, bridge, sid, now, silent_for, limit):
                        continue
                    self._escalate(aid, "attempt_silent",
                                   f"busy 但 {int(silent_for)}s 无快照变化"
                                   f"（上限 {limit}s）", now)

    # ---------- 弱进展代理：worktree 快照差分 ----------
    def _snapshot(self, aid: str, bridge, sid: str, now: float) -> None:
        try:
            wt = bridge.get_worktree(sid)
        except Exception:
            return
        key_src = json.dumps(
            [wt.get("commits_ahead"), wt.get("dirty"),
             sorted(wt.get("untracked") or []),
             sorted(f["path"] for f in (wt.get("files") or []))],
            ensure_ascii=False)
        key = hashlib.sha256(key_src.encode()).hexdigest()[:16]
        head = wt.get("base") or ""
        if self._snap_key.get(aid) != key:
            self._snap_key[aid] = key
            self._snap_at[aid] = now
            self._record_snapshot(aid, wt, head)

    def _record_snapshot(self, aid: str, wt: dict, head: str) -> None:
        """快照写 artifacts（诊断证据；恢复与人工接管都靠它）。

        LOCK-CRASH-WAVE3：改走 Ledger._tx——monitor 每 tick 对每个 busy
        attempt 写一次快照，是调度器内最高频的自治写；WAL 快照过期时
        裸 execute 的兜底重试不传 conn 无法回滚快照，_tx 重试前先
        ROLLBACK 重置，一次退避即恢复。
        """
        meta = json.dumps({"head": wt.get("base"), "branch": wt.get("branch"),
                           "commits_ahead": wt.get("commits_ahead"),
                           "dirty": wt.get("dirty"),
                           "untracked": len(wt.get("untracked") or [])},
                          ensure_ascii=False)
        uri = wt.get("path") or ""
        art_id = uuid.uuid4().hex

        def _do():
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, attempt_id, kind, uri,"
                " meta_json, created_at) VALUES (?,?,?,?,?,?)",
                (art_id, aid, "worktree_snapshot", uri, meta, _iso(_now())))

        self.L._tx(_do)

    # ---------- FIX-SILENT-DISCIPLINE：silent 判死前的恢复诊断 ----------
    def _record_recovery_event(self, aid: str, event_type: str, payload: dict) -> None:
        """记录恢复诊断事件（task 聚合事件，dedup=False 允许重复记录）。"""
        try:
            att = self.L.get_attempt(aid)
            from .dag import record_event
            record_event(self.L, att["task_id"], event_type, payload, dedup=False)
        except Exception:
            pass   # 事件记录失败不阻塞恢复流程

    def _try_recovery(self, aid: str, bridge, sid: str, now: float,
                      silent_for: float, limit: float) -> bool:
        """silent 判死前的恢复诊断（API 兼容壳）：窗口观察语义保留在本类，
        唤醒执行统一转调 RecoveryController（互斥/幂等/预算/wait_kind 策略）。

        返回 True 表示已接管（调用方跳过本次判死），False 表示可走判死路径。
        """
        from .recovery_controller import TRIGGER_STEERING_WAKE
        baseline_key = f"{aid}:recovery_baseline"
        # 已有在途恢复：检查是否有进展，或窗口是否到期
        if aid in self._recovery_inflight:
            recovery_at = self._recovery_at.get(aid, 0)
            # 窗口内：检测恢复后是否有新进展（快照时间戳晚于唤醒时间）
            if now - recovery_at < RECOVERY_WINDOW_S:
                snap_at = self._snap_at.get(aid, 0)
                if snap_at > recovery_at:
                    # 唤醒后有新进展：恢复成功，清除状态 + Controller 收尾
                    rid = self._recovery_ids.pop(aid, None)
                    if rid:
                        self.recovery_controller.finish_recovery(
                            rid, ok=True,
                            evidence={"detail": "snapshot changed after wake-up"})
                    self._recovery_inflight.discard(aid)
                    self._recovery_count.pop(aid, None)
                    self._recovery_at.pop(aid, None)
                    self._snap_key.pop(baseline_key, None)
                    self._record_recovery_event(aid, "attempt_silent_recovered", {
                        "attempt_id": aid,
                        "detail": "snapshot changed after wake-up",
                    })
                    self.notify(f"🟢 attempt {aid[:8]} 静默唤醒后恢复进展，续命成功")
                    return True
                return True   # 窗口内继续观察，不判死
            # 超窗无进展：本次唤醒失败，清理在途标记 + Controller 收尾
            rid = self._recovery_ids.pop(aid, None)
            if rid:
                self.recovery_controller.finish_recovery(
                    rid, ok=False, evidence={"detail": "no progress in window"})
            self._recovery_inflight.discard(aid)
            self._snap_key.pop(baseline_key, None)
            count = self._recovery_count.get(aid, 0)
            if count >= RECOVERY_MAX_ATTEMPTS:
                return False   # 连续唤醒无果，走判死
            # 未达上限：继续尝试唤醒（fall through）
        # 互斥：同一 attempt 同时只允许一个在途恢复动作
        if aid in self._recovery_inflight:
            return True
        # 发起恢复：复用原 session 发唤醒 prompt（执行权在 Controller）
        try:
            att = self.L.get_attempt(aid)
            session_id = att.get("session_key") or sid
            # 验证 session 仍存活且空闲（可接收新 prompt）
            info = bridge.session_info(session_id)
            if not info or info.get("busy") is True:
                return False   # session 忙或不可用，无法唤醒，走判死
            # 记录基线快照，用于窗口内进展检测
            self._snap_key[baseline_key] = self._snap_key.get(aid, "")
            result = self.recovery_controller.recover(
                aid, TRIGGER_STEERING_WAKE,
                prompt=inject_delivery_protocol(
                    "【调度器】检测到你上轮可能有未完成任务（长时间无进展）。"
                    "请检查当前工作状态并继续：若任务未完成，请继续执行；"
                    "若已完成，请输出交付报告。不要只输出分析或计划。",
                    cli="scheduler-recovery"),
                payload={"silent_for_s": int(silent_for),
                         "limit_s": int(limit)})
            if result["outcome"] in ("wait_blocked", "budget_exhausted",
                                     "failed"):
                # Controller 拒绝/发送失败：不阻塞判死路径（预算耗尽已自行升级）
                self._snap_key.pop(baseline_key, None)
                return result["outcome"] == "budget_exhausted"
            if result["outcome"] in ("inflight_duplicate", "mutex_held"):
                # 已有恢复在途（意图续接等）：窗口观察交给在途动作，本路径让行
                self._snap_key.pop(baseline_key, None)
                return True
            if result["outcome"] == "turn_completed":
                # P2 steer 仅用于进行中 turn：当前 turn 已闭卷（COMPLETED/
                # ABANDONED）→ 不再 re-steer 注入已完成会话；让行给
                # _watch/_complete_attempt 的收卷流程，本轮不判死不唤醒。
                self._snap_key.pop(baseline_key, None)
                return True
            self._recovery_inflight.add(aid)
            self._recovery_ids[aid] = result["recovery_id"]
            self._recovery_count[aid] = self._recovery_count.get(aid, 0) + 1
            self._recovery_at[aid] = now
            self._record_recovery_event(aid, "attempt_silent_recovery_started", {
                "attempt_id": aid,
                "recovery_attempt": self._recovery_count[aid],
                "recovery_id": result["recovery_id"],
                "silent_for_s": int(silent_for),
                "limit_s": int(limit),
            })
            self.notify(f"🟡 attempt {aid[:8]} 静默超时，启动恢复诊断"
                        f"（第 {self._recovery_count[aid]} 次唤醒）")
            return True
        except Exception as e:
            # 唤醒失败（bridge 故障等）：不阻塞判死路径
            self._recovery_inflight.discard(aid)
            self._snap_key.pop(baseline_key, None)
            return False

    def _silent_limit(self, aid: str) -> float:
        att = self.L.get_attempt(aid)
        t = self.L.get_task(att["task_id"])
        try:
            c = json.loads(t["contract"])
            return float(c.get("max_silent_minutes", DEFAULT_SILENT_MIN)) * 60
        except Exception:
            return DEFAULT_SILENT_MIN * 60

    # ---------- FIX-40：attempt_silent 抢救式回收 ----------
    def _branch_has_commits(self, att: dict) -> bool:
        """attempt 分支相对基线有无交付事实（提交 或 worktree 脏）。

        判定与空交付护栏同一纪律（交付验证=分支领先基线 ≥1 commit 且
        worktree 干净）：rev-list --count base..HEAD > 0 → True；否则
        worktree `git status --porcelain` 非空（已改未 commit / 新文件
        untracked 的半提交态）同样算交付事实——抢救/复活接管后由收卷侧
        补交 nudge 催 commit，而不是把半提交态误判成"无交付"直接判死。
        确定性检查：ssh 查不出/查询失败一律 False——只有确证有交付才救，
        维持判死路径的保守方向。"""
        import subprocess
        host_id = att.get("host_id") or ""
        # host_id 未回填（stale attempt 旧数据）：从合同 host 回退取 bridge/ssh 别名
        host = host_id.split(":")[0]
        if not host:
            try:
                host = ((json.loads(self.L.get_task(att["task_id"])["contract"])
                         or {}).get("host") or "").split(":")[0]
            except Exception:
                host = ""
        bridge = self.bridges.get(host_id) or self.bridges.get(host)
        wt = ""
        if bridge:
            try:
                wt = bridge.get_worktree(att["session_key"]).get("path") or ""
            except Exception:
                wt = ""
        if not wt:
            return False
        cmd = (f"cd {wt} && git rev-list --count origin/main..HEAD 2>/dev/null"
               f" || git rev-list --count $(git merge-base HEAD origin/main)..HEAD"
               f"; git status --porcelain | head -1")
        try:
            if self._ssh is not None:
                rc, out = self._ssh(host, cmd)
            else:
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                rc, out = r.returncode, r.stdout + r.stderr
            if rc != 0:
                return False
            lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
            if not lines:
                return False
            try:
                if int(lines[0]) > 0:
                    return True
            except (ValueError, IndexError):
                pass
            # 无提交但 worktree 有改动/untracked → 半提交态，算交付事实
            return len(lines) > 1
        except Exception:
            return False

    def _rescue(self, aid: str, detail: str) -> None:
        """有交付事实的静默 attempt 不判 lost，转 completed 路径走门禁。"""
        att = self.L.get_attempt(aid)
        from .dag import record_event
        record_event(self.L, att["task_id"], "attempt_silent_rescued", {
            "attempt_id": aid,
            "detail": detail,
            "reason": "branch has commits ahead of base; "
                      "silent timeout bypassed delivery",
        }, dedup=False)
        self.notify(f"🟡 任务 {att['task_id'][:8]} attempt 静默超时但分支已有"
                    f"提交（FIX-40 抢救）：转 completed 走门禁")
        if self.dispatcher is not None:
            self.dispatcher._complete_attempt(aid)


    # ---------- 超时落点：安全停下等人工 ----------
    def _escalate(self, aid: str, reason_code: str, detail: str, now: float) -> None:
        if aid in self._flagged:
            return
        self._flagged.add(aid)
        # 清理恢复状态（如有）
        self._recovery_inflight.discard(aid)
        self._recovery_count.pop(aid, None)
        self._recovery_at.pop(aid, None)
        self._recovery_ids.pop(aid, None)
        self._snap_key.pop(f"{aid}:recovery_baseline", None)
        att = self.L.get_attempt(aid)
        if att["status"] != "running":
            return
        # FIX-40 抢救式回收（2026-11-19 MIG-2）：工人已交付但收尾会话卡死，
        # 静默检测先行把交付事实绕过成 lost。判死前先查分支新提交（确定性
        # git 事实，不引入模型判断）：有新提交 → 转 completed 路径复用
        # _complete_attempt 的累计交付逻辑，让 G0/G1/G2 验真实内容。
        if reason_code == "attempt_silent" and self._branch_has_commits(att):
            self._rescue(aid, detail)
            return
        # T14：调度器组件的状态转换与租约校验同一事务；旧主 fenced 时
        # SchedulerFenced 冒泡（tick 异常隔离）——拒绝旧主双写。
        self.session_allocator.transition_attempt_guarded(
            aid, "suspected", actor_type="system", actor_id="monitor",
            payload={"reason": reason_code})
        self.session_allocator.transition_attempt_guarded(
            aid, "lost", actor_type="system", actor_id="monitor",
            payload={"reason": reason_code})
        self.L.conn.execute(
            "UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
            (f"{reason_code}: {detail}", aid))
        tid = att["task_id"]
        self.session_allocator.ensure_session(self.L.get_task(tid), att, operation="suspect")
        if self.L.get_task(tid)["status"] in ("dispatched", "running"):
            self.session_allocator.transition_task_guarded(
                tid, "blocked", actor_type="system", actor_id="monitor",
                payload={"blocked_reason": reason_code})
        self.notify(f"⚠️ attempt {aid[:8]} {reason_code}\n{detail}\n"
                    f"task {tid[:8]} 已 blocked，worktree 保留现场待人工接管")
