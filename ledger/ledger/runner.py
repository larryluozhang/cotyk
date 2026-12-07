"""Task Ledger 常驻调度器（systemd 服务形态）。

config：data/runner.json
    {"ledger_db": "...", "tick_seconds": 20,
     "bridges": {"mac": {"base": "...", "token_file": "..."}, ...}}

通知：仅 stdout(journald)（FEISHU-RETIRE：飞书通道已退役，审批/通知
统一走 app）。每 tick 异常隔离，永不退出。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.config_reconcile import ConfigReconcileHook  # noqa
from ledger.dispatch import Dispatcher, BridgeClient  # noqa
from ledger.tick_heartbeat import emit_heartbeat  # noqa
from ledger import bridge_registry as bridge_registry_mod  # noqa
from ledger import config_reload as config_reload_mod  # noqa

ROOT = Path(__file__).resolve().parent.parent
RUNNER_CFG = ROOT / "data" / "runner.json"
RUNNER_CFG_EXAMPLE = ROOT / "data" / "runner.json.example"
# realm 调度器实例（ADR-REALM §7-6）：--config data/realms/<realm>/runner.json
REALM_CFG_DIRNAME = "data/realms"

log = logging.getLogger("ledger.runner")


def resolve_cfg_path(arg_value: str | None = None) -> Path:
    """runner 配置路径解析（优先级）：--config > LEDGER_RUNNER_CONFIG /
    LEDGER_RUNNER_CFG env > 默认 data/runner.json。

    LEDGER_RUNNER_CONFIG 与既有 bridge_admin/测试口径同名沿用；
    LEDGER_RUNNER_CFG 为本单合同别名，两者等价。
    """
    if arg_value:
        return Path(arg_value).expanduser()
    env = os.environ.get("LEDGER_RUNNER_CONFIG") \
        or os.environ.get("LEDGER_RUNNER_CFG")
    return Path(env).expanduser() if env else RUNNER_CFG


def load_runner_cfg(path: Path | None = None) -> dict:
    """Load runner.json; bootstrap it from the .example template if missing.

    runner.json 携带各副本敏感的 token 映射，不入库；
    新克隆缺文件时从入库模板复制生成（占位值需按本机实情填写）并 warn。
    """
    path = path or RUNNER_CFG
    if not path.exists():
        example = path.with_name(path.name + ".example")
        shutil.copyfile(example, path)
        log.warning("[runner config] %s 不存在，已从 %s 复制生成；"
                    "请按本机实情填写 bridges 后重启调度器。",
                    path, example.name)
    return json.loads(path.read_text())


def load_bridges(cfg: dict, bridges: dict | None = None) -> dict:
    """Build or refresh clients; preserves injected dispatcher references.

    The runner calls this on each tick so a default_model saved by the admin
    console takes effect on the next dispatch.  Tokens remain server-side.
    """
    if bridges is None:
        bridges = {}
    for host, entry in cfg["bridges"].items():
        token = (ROOT / entry["token_file"]).read_text().strip()
        old = bridges.get(host)
        if old is not None and old.base == entry["base"].rstrip("/") \
                and old.token == token:
            old.default_model = entry.get("default_model") or ""
            continue
        bridges[host] = BridgeClient(
            entry["base"], token, host_id=host,
            default_model=entry.get("default_model") or "")
    return bridges


def main(argv: list[str] | None = None) -> int:
    import argparse as _ap
    parser = _ap.ArgumentParser(
        description="task-ledger 调度器（默认 data/runner.json；"
                    "realm 实例用 --config data/realms/<realm>/runner.json）")
    parser.add_argument("--config", default=None,
                        help="runner.json 路径（缺省 LEDGER_RUNNER_CONFIG/"
                             "LEDGER_RUNNER_CFG env > data/runner.json）")
    args = parser.parse_args(argv)
    cfg_path = resolve_cfg_path(args.config)
    cfg = load_runner_cfg(cfg_path)
    L = Ledger(ROOT / cfg["ledger_db"])

    bridges = load_bridges(cfg)

    def notify(text: str) -> None:
        print(f"[notify] {text}", flush=True)

    def ssh(host: str, cmd: str):
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                           capture_output=True, text=True, timeout=600)
        # HOTFIX 2026-11-25： cap 4000→512000。原 4KB 截断为日志尾设计，
        # 但 G1.5 证据采集经此路取全量 diff（74KB 被斩成尾 4KB=单文件，
        # judge 系统性"证据薄"误拒，预审价值归零实证——1ddaee09 根因）。
        # 下游自有截断：build_review_prompt DIFF_MAX/FULL_DIFF_MAX、
        # G0/G1 命令自带 tail。日志类调用方不受 512KB 影响（输出本就小）。
        return p.returncode, (p.stdout + p.stderr)[-512000:]

    d = Dispatcher(L, bridges, notify=notify)
    config_reload_mod.register_dispatcher(d)  # /internal/config/reload 同进程入口
    # BRIDGE-REG-P1 启动序列：
    # 1) 首次上线把现有 runner.json bridges + valid_pairs 幂等导入
    #    bridge_registry（status=active，已存在跳过；导入前旧文件保持可读）；
    # 2) 启动读当前 generation 应用到派生视图/内存配置（辅助路径；
    #    主路径=向导调 reload API，恢复=tick 低频钩子）。
    try:
        imp = bridge_registry_mod.import_legacy_configs(
            L.conn, runner_path=cfg_path,
            registry_path=ROOT / "data" / "resource_registry.json")
        if imp["imported"]:
            print(f"[bridge-registry] 首启导入 {len(imp['imported'])} 桥: "
                  f"{','.join(imp['imported'])}", flush=True)
            bridge_registry_mod.publish_pending_generations(
                L.conn, data_root=ROOT / "data")
    except Exception as e:
        print(f"[bridge-registry import error] {type(e).__name__}: {e}",
              flush=True)
    try:
        if bridge_registry_mod.current_generation(L.conn) is not None:
            res = config_reload_mod.apply_generation(L.conn, d)
            print(f"[config-reload] 启动应用 generation="
                  f"{res.get('generation')}", flush=True)
    except Exception as e:
        print(f"[config-reload startup error] {type(e).__name__}: {e}",
              flush=True)
    d.retry.ssh = ssh
    d.gates.ssh = ssh
    d.attach_merge_gate(ssh=ssh)

    tick = int(cfg.get("tick_seconds", 20))
    ledger_db = ROOT / cfg["ledger_db"]
    # CONFIG-DRIFT：启动即对账一次 + tick 内每日低频钩子（绝不每 20s 跑）
    reconcile_hook = ConfigReconcileHook(notify=notify)
    registry_path = ROOT / "data" / "resource_registry.json"
    print(f"scheduler up: {len(bridges)} bridges, tick={tick}s", flush=True)
    while True:
        try:
            # CP-WEB-02：保留桥/调度器引用，只热更新配置字段（默认模型）。
            cfg = load_runner_cfg(cfg_path)
            load_bridges(cfg, bridges)
        except Exception as e:
            print(f"[bridge config reload error] {type(e).__name__}: {e}", flush=True)
        # FIX-TICK-HB：本轮调度总耗时起点（心跳行用；慢操作 watchdog 期间
        # 心跳停摆本身即信号，恢复后耗时如实反映阻塞时长）
        tick_started = time.monotonic()
        tick_ok, plan_started_n, plan_waiting_n, plan_skipped_n = "error", 0, 0, 0
        # LOCK-CRASH-WAVE3：tick 各阶段耗时日志——216s 长 tick 的时间花在
        # 哪（dispatch/monitor/gates/retry/merge/...）从日志直接可读，
        # 不再靠事后猜。慢阶段（>30s）单独打 SLOW 行。
        stage_ms: dict[str, float] = {}

        def _stage(name: str, fn):
            t0 = time.monotonic()
            try:
                return fn()
            finally:
                dt = (time.monotonic() - t0) * 1000.0
                stage_ms[name] = round(dt, 1)
                if dt > 30000:
                    print(f"[tick-stage] SLOW {name} {dt / 1000.0:.1f}s",
                          flush=True)

        try:
            _stage("dispatch.tick", d.tick)
            tick_ok = "ok"
        except Exception as e:
            print(f"[tick error] {type(e).__name__}: {e}", flush=True)
            import traceback; traceback.print_exc()  # TEMP-DIAG 2026-11-24
            # LOCK-DIAG v2（LOCK-CRASH-WAVE3）：①本连接事务态 ②进程内
            # 全部已登记连接的 in_transaction（lsof 看不见进程内事务态，
            # 三波 crash-loop'外部 FREE 但写不进'悖论的答案常在这里）
            # ③同库其他进程 ④立即写锁试探
            try:
                L.lock_diag(e, where="runner.tick")
            except Exception as _e3:
                print(f"[lock-diag] 诊断自身失败: {_e3}", flush=True)
            # LOCK-HEAL 2026-11-26 v2：锁风暴实证=连接级中毒（报错瞬间
            # 外部试探 FREE、本连接无事务，写必 BUSY 且进程内不可逆；
            # v1 换连接对象失败——组件缓存旧 conn 引用）。改为进程级自愈：
            # 中毒即退出，systemd Restart 拉起全新进程=全新连接。
            if isinstance(e, __import__("sqlite3").OperationalError) \
                    and "locked" in str(e):
                # LOCK-CRASH-WAVE3：exit42 前最后自救——残留事务/旧读快照
                # 先 ROLLBACK 复位（v0.9.1 后仍三度复发的实证形态：主连接
                # 持 SSH 慢操作前建立的读快照，WAL 被本进程 g15 线程等
                # 推进后写入 BUSY_SNAPSHOT；复位即恢复，无需重启进程）。
                try:
                    L.reset_stale_tx("runner.lock-heal")
                except Exception:
                    pass
                print("[lock-heal] 连接中毒，进程退出待 systemd 重启", flush=True)
                import os as _os
                _os._exit(42)
        # FIX-26：计划调度 tick——run_mode=auto/scheduled 的已批准计划
        # 到点自动 start 并放行 stage 任务（异常隔离，不影响派单主循环）
        try:
            from ledger import plan_scheduler
            plan_result = plan_scheduler.tick(db=ledger_db, notify=notify)
            plan_started_n = len(plan_result.get("started") or [])
            plan_waiting_n = len(plan_result.get("waiting") or [])
            plan_skipped_n = plan_result.get("skipped") or 0
        except Exception as e:
            print(f"[plan_scheduler error] {type(e).__name__}: {e}",
                  flush=True)
        # CONFIG-DRIFT：配置对账低频钩子（启动一次 + 默认每日一次；
        # 异常隔离不炸主循环，结果产 inbox config_drift 卡）
        try:
            reconcile_hook.maybe_run(
                L.conn, data_root=ROOT / "data",
                runner_cfg_path=cfg_path, registry_path=registry_path,
                now_mono=time.monotonic())
        except Exception as e:
            print(f"[config-reconcile error] {type(e).__name__}: {e}",
                  flush=True)
        # BRIDGE-REG-P1 恢复钩子（每 tick 低成本检查；无待办即零写）：
        # ①发现未发布 generation 继续发（publication_pending 恢复）；
        # ②发现未应用 generation（outbox reload 事件）在调度器线程内应用
        try:
            rec = config_reload_mod.recovery_tick(L.conn, d)
            if rec.get("published") or rec.get("applied"):
                print(f"[config-reload recovery] {rec}", flush=True)
        except Exception as e:
            print(f"[config-reload recovery error] {type(e).__name__}: {e}",
                  flush=True)
        # LOCK-CRASH-WAVE3：tick 末尾关本线程 per-thread 连接（g15/LLM
        # 线程池在主线程建的惰性连接若残留打开事务/读快照会跨 tick 持锁；
        # 每 tick 回收=连接生命周期与 tick 对齐，零跨轮残留）。
        try:
            from ledger import db as _db
            _db.close_thread_connections()
        except Exception:
            pass
        # LOCK-CRASH-WAVE3：tick 各阶段耗时一行（ms，排序后），慢阶段定位
        if stage_ms:
            _stages = " ".join(f"{k}={v}" for k, v in
                               sorted(stage_ms.items(), key=lambda kv: -kv[1]))
            print(f"[tick-stage] {_stages}", flush=True)
        # FIX-TICK-HB：每轮末尾一行心跳（时间戳+各阶段计数+总耗时）。
        # 空转 tick 心跳照常打——"活着但无事做"与"死了"从日志可直接区分；
        # 外部 patrol 按 TICK-HB 行时间戳间隔判断停摆（>2 个 tick 周期即异常）。
        emit_heartbeat("scheduler", {
            "tick": tick_ok,
            "started": plan_started_n,
            "waiting": plan_waiting_n,
            "skipped": plan_skipped_n,
        }, elapsed_s=time.monotonic() - tick_started)
        time.sleep(tick)


if __name__ == "__main__":
    raise SystemExit(main())
