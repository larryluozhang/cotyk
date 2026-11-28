"""调度器 tick 心跳（FIX-TICK-HB，2026-11-24 停摆事故修复）。

背景实证：单线程 tick 被同步 ssh 合并 / LLM 评判阻塞 5 分钟，期间到位的
批准全部延迟处理，日志无任何输出——外部 patrol 无法发现停摆。

本模块提供两个互补机制：

1. tick_heartbeat：每次 tick 末尾打一行心跳日志（时间戳 + 各阶段处理计数
   + 耗时）。外部 patrol 直接 grep 时间戳即可判断停摆——超过 2 个 tick
   周期无心跳行即异常。慢操作 watchdog 触发时追加 STALLED 行，停摆原因
   从日志直接可读。

2. SlowStageWatchdog：探测 tick 内已知的慢阶段（合并管道 / LLM 评判）
   的进入与退出，整体阻塞超过阈值后打 STALLED 告警行并记账本事件。
   最小实现：不杀线程（Python 无法安全中止线程），只保证可观测；
   tick 线程阻塞期间心跳停摆本身即信号。
"""
from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timezone

# 心跳行前缀：外部 patrol 按此 grep（如 `grep 'TICK-HB' scheduler.log`）
HEARTBEAT_PREFIX = "TICK-HB"
# STALLED 告警行前缀
STALL_PREFIX = "TICK-STALL"

# 慢阶段名（MergeGate._stage_probe 写入）：合并管道与 LLM 评判
STAGE_MERGE = "merge"
STAGE_LLM_JUDGE = "llm_judge"


def _log(line: str) -> None:
    """心跳/告警行：stdout（journald 捕获）+ stderr 双写，flush 立即可见。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            print(line, file=stream, flush=True)
        except Exception:
            pass


def emit_heartbeat(component: str, counters: dict, elapsed_s: float,
                   extra: str = "") -> None:
    """打一行心跳日志：ISO 时间戳 + 组件 + 各阶段计数 + 本轮耗时。

    counters 示例：{"dispatched": 2, "merge_gate": "ok", ...}。
    计数为 0 也如实打印——空转 tick 的心跳行本身就是"调度器活着"的证据。
    """
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    parts = [f"{k}={v}" for k, v in sorted(counters.items())]
    line = (f"{HEARTBEAT_PREFIX} ts={ts} component={component}"
            f" elapsed_s={elapsed_s:.2f}")
    if parts:
        line += " " + " ".join(parts)
    if extra:
        line += " " + extra
    _log(line)


def emit_stall(component: str, stage: str, stage_s: float,
               threshold_s: float, detail: str = "") -> None:
    """慢阶段 watchdog 触发：STALLED 告警行（定位被卡阶段与时长）。"""
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = (f"{STALL_PREFIX} ts={ts} component={component} stage={stage}"
            f" blocked_s={stage_s:.1f} threshold_s={threshold_s:.0f}")
    if detail:
        line += f" detail={detail}"
    _log(line)


class SlowStageWatchdog:
    """探测 tick 内慢阶段（进入/退出配对），超阈值打告警并记账本事件。

    用法（tick 线程内）：
        wd = SlowStageWatchdog("merge_gate", threshold_s=120, conn=...)
        with wd.stage(SlowStageWatchdog 由 MergeGate 持有):
            ... 慢操作 ...

    线程安全：enter/exit 仅被 tick 线程调用（watchdog 探测的是该线程自身）；
    后台哨兵线程只读共享状态上报，不触碰账本连接。
    """

    def __init__(self, component: str, threshold_s: float = 120.0,
                 conn=None, record_event=None, log_fn=None):
        self.component = component
        self.threshold_s = threshold_s
        self._conn = conn            # 账本连接（可选，用于落 stalled 事件）
        self._record_event = record_event  # 可选 write_event 兼容函数
        self._log = log_fn or _log
        self._lock = threading.Lock()
        self._stage: str | None = None
        self._since: float = 0.0
        self._notified = False
        self._stop = threading.Event()
        self._sentinel: threading.Thread | None = None

    def start(self, check_interval_s: float = 10.0) -> None:
        """启动后台哨兵线程（幂等：重复调用不重复启动）。"""
        if self._sentinel is not None:
            return
        self._stop.clear()
        self._sentinel = threading.Thread(
            target=self._sentinel_loop, args=(check_interval_s,),
            name=f"stall-watchdog-{self.component}", daemon=True)
        self._sentinel.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._sentinel
        self._sentinel = None
        if t is not None:
            t.join(timeout=2)

    def probe(self, stage: str) -> None:
        """记录慢阶段进入（MergeGate._stage_probe 调用；同阶段重复进入忽略）。"""
        with self._lock:
            if self._stage == stage:
                return
            self._stage = stage
            self._since = time.monotonic()
            self._notified = False

    def clear(self, stage: str | None = None) -> None:
        """记录慢阶段退出。stage 为 None 表示当前阶段退出（探测方不写名）。"""
        with self._lock:
            if self._stage is None:
                return
            if stage is not None and stage != self._stage:
                return
            self._stage = None
            self._since = 0.0
            self._notified = False

    def current(self) -> tuple[str | None, float]:
        """返回 (当前阶段, 已进入秒数)。哨兵线程只读该状态。"""
        with self._lock:
            if self._stage is None:
                return None, 0.0
            return self._stage, time.monotonic() - self._since

    def _sentinel_loop(self, check_interval_s: float) -> None:
        while not self._stop.wait(check_interval_s):
            stage, blocked = self.current()
            if stage is None or blocked < self.threshold_s:
                continue
            with self._lock:
                if self._notified:
                    continue          # 同一阶段只告警一次（退出后重新进入可再报）
                self._notified = True
            emit_stall(self.component, stage, blocked, self.threshold_s)
            self._record_stall_event(stage, blocked)

    def _record_stall_event(self, stage: str, blocked_s: float) -> None:
        """stalled 事件落账本（旁路：绝不影响主链路；重复不致命）。"""
        try:
            if self._record_event is not None:
                self._record_event(self._conn, stage, blocked_s)
                return
            if self._conn is None:
                return
            from ledger.observability import write_event
            write_event(
                self._conn,
                event_type="scheduler.tick_stalled",
                aggregate_type="scheduler", aggregate_id=self.component,
                actor_type="system", actor_id="stall_watchdog",
                payload={"stage": stage, "blocked_s": round(blocked_s, 1),
                         "threshold_s": self.threshold_s})
        except Exception as e:
            self._log(f"[{STALL_PREFIX}] record event failed: {e}")
