"""BRIDGE-REG-P1：调度器配置热加载（generation 切换，不做裸文件 watch）。

设计定稿 §3：
- 调度器内部端点 POST /internal/config/reload {target_generation}：从权威
  存储重读全量、校验、应用，返回 {applied, generation, previous_generation}；
  GET /internal/config/status 返回 desired/applied generation +
  last_reload_at/error。
- 应用语义：新旧 RuntimeConfig 并存——新任务用新配置；在跑任务持旧
  RunnerClient 引用至完成（引用计数/显式 lease，无引用才关连接池）；
  attempt 记录 dispatch_config_generation+bridge_id 入账。
- 主路径 = 向导/发布器调 reload API；辅助 = 启动读当前 generation；
  恢复 = 周期检查未应用 generation。
- reload 只能由调度器控制面写者执行（围栏语义沿用
  realm_control_plane_lease：reload 前重校验本进程仍持租约）。

实现要点：BridgeClient 是无连接池的薄 HTTP 客户端（urllib，无长连接），
"引用计数"退化为引用登记——apply 时把被替换/下架的旧 client 登记进
retired 集，等无在跑 attempt 引用其 host 后从登记集清除（release），
全程不 close 任何共享资源（无可关），语义等价于"无引用才回收"。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from ledger import bridge_registry as _br


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _root() -> Path:
    from ledger.runner import ROOT
    return ROOT


class ConfigReloadError(Exception):
    pass


class RuntimeConfigState:
    """调度器内热配置状态：applied generation + 在跑任务旧 client 引用登记。

    线程安全：API 进程内 reload 端点与调度器线程共享（同进程部署形态）；
    跨进程部署形态下 API 端点只写 desired（outbox），调度器周期恢复钩子
    读到未应用 generation 后在调度器线程内 apply。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.applied_generation: int | None = None
        self.last_reload_at: str | None = None
        self.last_error: str | None = None
        # route → 被替换下来的旧 client（在跑任务持引用至完成）
        self.retired_clients: dict[str, object] = {}

    def snapshot(self, conn) -> dict:
        with self._lock:
            desired = _br.current_generation(conn)
            return {
                "desired_generation": (desired or {}).get("generation"),
                "desired_status": (desired or {}).get("status"),
                "applied_generation": self.applied_generation,
                "last_reload_at": self.last_reload_at,
                "last_error": self.last_error,
                "retired_clients": sorted(self.retired_clients.keys()),
            }


# 进程级单例：调度器与 API 同进程时共享同一状态
STATE = RuntimeConfigState()

# 进程内调度器实例登记（runner 启动时注入；同进程部署形态下
# /internal/config/reload 端点据此拿到 dispatcher 同步应用。
# 跨进程部署形态为 None，reload 走 outbox + 恢复钩子）。
DISPATCHER = None


def register_dispatcher(dispatcher) -> None:
    global DISPATCHER
    DISPATCHER = dispatcher


def reset_state_for_tests() -> None:
    global STATE
    STATE = RuntimeConfigState()


def build_bridges_from_registry(conn, *, root: Path | None = None) -> dict:
    """从权威存储重读全量 → {route: BridgeClient}（含校验）。

    token 读不到（token_file 缺失/不可读）的桥不进配置——与 runner.json
    时代"文件缺失即 load 失败"相比，热加载语义是"坏条目隔离，好条目生效"。
    """
    from ledger.bridge_client import BridgeClient
    root = root or _root()
    bridges: dict = {}
    for b in _br.list_bridges(conn, include_retired=False):
        if b["status"] not in (_br.DISPATCHABLE_STATUS, _br.CANARY_STATUS,
                               "draining"):
            continue
        token = ""
        token_file = b.get("token_file") or ""
        if token_file:
            path = Path(token_file)
            if not path.is_absolute():
                path = root / path
            try:
                token = path.read_text().strip()
            except OSError:
                token = ""
        route = b["bridge_id"]
        bridges[route] = BridgeClient(
            b["base_url"], token, host_id=route,
            backend=b["backend"], default_model=b["default_model"] or "")
    return bridges


def _running_routes(conn) -> set[str]:
    """在跑 attempt 引用的桥路由集合（旧 client 引用计数数据源）。"""
    if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='attempts'").fetchone():
        return set()   # 独立注册库/测试库无 attempts 表：无在跑引用
    return {r["host_id"] for r in conn.execute(
        "SELECT DISTINCT host_id FROM attempts WHERE status IN"
        " ('created','launching','running','suspected') AND host_id IS NOT NULL"
        " AND host_id != ''")}


def apply_generation(conn, dispatcher, target_generation: int | None = None, *,
                     state: RuntimeConfigState | None = None,
                     root: Path | None = None) -> dict:
    """应用目标 generation：重读全量、校验、切换，返回 reload 结果。

    - target_generation=None → 应用当前 desired（最新 generation）；
    - 校验：目标必须是已存在的 generation，且 ≥ 已应用代次（防回退）；
    - 切换语义：dispatcher.bridges 按 route 平滑替换——新/变更条目立即
      生效（新任务用新配置）；被下架/替换且仍有在跑 attempt 引用的旧
      client 登记进 retired 集，无引用后释放；所有引用组件共享同一
      dict 对象（in-place 更新），在跑 attempt 持有的局部引用不受影响。
    """
    state = state or STATE
    _br.ensure_schema(conn)
    with state._lock:
        previous = state.applied_generation
        desired = _br.current_generation(conn)
        if target_generation is None:
            if desired is None:
                return {"applied": False, "generation": None,
                        "previous_generation": previous,
                        "reason": "no_generation"}
            target_generation = desired["generation"]
        row = conn.execute(
            "SELECT * FROM bridge_config_generations WHERE generation=?",
            (target_generation,)).fetchone()
        if row is None:
            raise ConfigReloadError(f"generation 不存在: {target_generation}")
        if previous is not None and target_generation < previous:
            raise ConfigReloadError(
                f"禁止 generation 回退: applied={previous} > "
                f"target={target_generation}")
        try:
            new_bridges = build_bridges_from_registry(conn, root=root)
        except Exception as exc:
            state.last_error = f"{type(exc).__name__}: {exc}"
            state.last_reload_at = _now()
            raise ConfigReloadError(
                f"权威存储重读失败: {state.last_error}") from exc
        # 平滑切换：in-place 更新共享 dict（dispatcher/session_allocator/
        # monitor/gates/retry 全部引用同一对象）
        live = dispatcher.bridges
        running = _running_routes(conn)
        for route, client in new_bridges.items():
            old = live.get(route)
            if old is not None and old is not client:
                same = (getattr(old, "base", "") == client.base
                        and getattr(old, "token", "") == client.token
                        and getattr(old, "default_model", "")
                        == client.default_model)
                if same:
                    new_bridges[route] = old   # 无变化复用旧实例
                    continue
                if route in running:
                    # 在跑任务持旧引用至完成：live dict 保留旧实例（新
                    # 任务下次 reload 才切换），登记 retired 待无引用释放
                    state.retired_clients[route] = old
                    new_bridges[route] = old
                    continue
        for route, old in list(live.items()):
            if route not in new_bridges:
                if route in running:
                    state.retired_clients[route] = old   # 下架但仍有在跑引用
                    new_bridges[route] = old             # 在跑期间保留可用
                # 无引用：直接下架（旧 client 无连接池可关，回收即出 dict）
        live.clear()
        live.update(new_bridges)
        # 释放已无引用的 retired client
        for route in list(state.retired_clients.keys()):
            if route not in running:
                del state.retired_clients[route]
        state.applied_generation = target_generation
        state.last_reload_at = _now()
        state.last_error = None
        _br.mark_reload_done(conn, target_generation)
        # HOTFIX 2026-11-29：applied 落库——原只写进程内存 STATE，跨进程部署
        # （API 与调度器分进程）下 /internal/config/status 恒 applied=null，
        # 向导 G2 门禁（applied=目标代次）永不通过。
        try:
            conn.execute("ALTER TABLE bridge_config_generations"
                         " ADD COLUMN applied_at TEXT")
        except Exception:
            pass  # 列已存在
        conn.execute(
            "UPDATE bridge_config_generations SET applied_at=?"
            " WHERE generation=?",
            (_now(), target_generation))
        conn.commit()
        return {"applied": True, "generation": target_generation,
                "previous_generation": previous,
                "bridges": sorted(live.keys())}


def reload_from_request(conn, dispatcher, target_generation: int | None, *,
                        holder: str, epoch: int | None = None,
                        state: RuntimeConfigState | None = None,
                        root: Path | None = None) -> dict:
    """控制面端点入口：先重校验本进程仍持控制面租约（围栏语义沿用
    realm_control_plane_lease），再应用。旧主/脑裂实例调用即 fenced。

    holder 为调度器身份（runner:<pid>）；epoch 缺省时取调度器 tick 记录
    的当前 epoch（dispatcher._cp_lease_epoch）。库内尚无租约行（调度器
    从未跑过）视为无围栏冲突，放行——首启导入场景。
    """
    from ledger import realm as ledger_realm
    row = conn.execute(
        "SELECT holder FROM realm_control_plane_lease LIMIT 1").fetchone() \
        if _lease_table_exists(conn) else None
    if row is not None:
        ep = epoch if epoch is not None else getattr(
            dispatcher, "_cp_lease_epoch", None)
        if ep is None:
            raise ConfigReloadError(
                "控制面租约存在但本进程无 epoch 记录（非调度器写者），拒绝 reload")
        try:
            ledger_realm.assert_control_plane_lease(conn, holder, ep)
        except ledger_realm.ControlPlaneFenced as exc:
            raise ConfigReloadError(f"control-plane fenced: {exc}") from exc
    return apply_generation(conn, dispatcher, target_generation, state=state,
                            root=root)


def _lease_table_exists(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table'"
        " AND name='realm_control_plane_lease'").fetchone() is not None


def recovery_tick(conn, dispatcher, *, state: RuntimeConfigState | None = None,
                  root: Path | None = None,
                  data_root: Path | None = None) -> dict:
    """恢复钩子（调度器 tick 低频调用）：

    1. 发布恢复：发现未发布 generation（pending/publication_pending）继续发；
    2. 应用恢复：发现未应用 generation（outbox reload 事件 pending/failed）
       在调度器线程内 apply。
    异常隔离由调用方负责（runner tick 已有 try/except 传统）。
    """
    out: dict = {"published": None, "applied": None}
    data_root = data_root or (_root() / "data")
    pending_pub = _br.pending_publications(conn)
    if pending_pub:
        out["published"] = _br.publish_pending_generations(
            conn, data_root=data_root)
    pending_reload = _br.pending_reloads(conn)
    if pending_reload:
        latest = pending_reload[-1]["generation"]
        state = state or STATE
        if state.applied_generation != latest:
            out["applied"] = apply_generation(conn, dispatcher, latest,
                                              state=state, root=root)
    return out


def record_attempt_config(conn, attempt_id: str, *, bridge_id: str,
                          generation: int | None) -> None:
    """attempt 入账 dispatch_config_generation + bridge_id（幂等补列）。"""
    cols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(attempts)")}
    if "dispatch_config_generation" not in cols:
        conn.execute("ALTER TABLE attempts ADD COLUMN"
                     " dispatch_config_generation INTEGER")
    if "dispatch_bridge_id" not in cols:
        conn.execute("ALTER TABLE attempts ADD COLUMN dispatch_bridge_id TEXT")
    conn.execute(
        "UPDATE attempts SET dispatch_config_generation=?,"
        " dispatch_bridge_id=? WHERE attempt_id=?",
        (generation, bridge_id, attempt_id))
    conn.commit()
