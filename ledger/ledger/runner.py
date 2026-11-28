"""Task Ledger 常驻调度器（systemd 服务形态）。

config：data/runner.json
    {"ledger_db": "...", "tick_seconds": 20,
     "bridges": {"mac": {"base": "...", "token_file": "..."}, ...},
     "feishu": {"app_id": "...", "app_secret": "...", "chat_id": "..."}}

通知双通道：stdout(journald) + 飞书群。每 tick 异常隔离，永不退出。
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher, BridgeClient  # noqa
from ledger.merge_gate import FeishuBot  # noqa
from ledger.tick_heartbeat import emit_heartbeat  # noqa

ROOT = Path(__file__).resolve().parent.parent
RUNNER_CFG = ROOT / "data" / "runner.json"
RUNNER_CFG_EXAMPLE = ROOT / "data" / "runner.json.example"

log = logging.getLogger("ledger.runner")


def load_runner_cfg(path: Path | None = None) -> dict:
    """Load runner.json; bootstrap it from the .example template if missing.

    runner.json 携带各副本敏感的 token 映射与飞书凭证，不入库；
    新克隆缺文件时从入库模板复制生成（占位值需按本机实情填写）并 warn。
    """
    path = path or RUNNER_CFG
    if not path.exists():
        example = path.with_name(path.name + ".example")
        shutil.copyfile(example, path)
        log.warning("[runner config] %s 不存在，已从 %s 复制生成；"
                    "请按本机实情填写 bridges/feishu 后重启调度器。",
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


def main() -> int:
    cfg = load_runner_cfg()
    L = Ledger(ROOT / cfg["ledger_db"])

    bridges = load_bridges(cfg)

    fcfg = cfg["feishu"]
    bot = FeishuBot(fcfg["app_id"], fcfg["app_secret"], fcfg["chat_id"])

    def notify(text: str) -> None:
        print(f"[notify] {text}", flush=True)
        try:
            bot.send(text)
        except Exception as e:
            print(f"[notify] feishu send failed: {e}", flush=True)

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
    d.retry.ssh = ssh
    d.gates.ssh = ssh
    d.attach_feishu(bot, ssh=ssh)

    tick = int(cfg.get("tick_seconds", 20))
    ledger_db = ROOT / cfg["ledger_db"]
    print(f"scheduler up: {len(bridges)} bridges, tick={tick}s", flush=True)
    while True:
        try:
            # CP-WEB-02：保留桥/调度器引用，只热更新配置字段（默认模型）。
            cfg = load_runner_cfg()
            load_bridges(cfg, bridges)
        except Exception as e:
            print(f"[bridge config reload error] {type(e).__name__}: {e}", flush=True)
        # FIX-TICK-HB：本轮调度总耗时起点（心跳行用；慢操作 watchdog 期间
        # 心跳停摆本身即信号，恢复后耗时如实反映阻塞时长）
        tick_started = time.monotonic()
        tick_ok, plan_started_n, plan_waiting_n, plan_skipped_n = "error", 0, 0, 0
        try:
            d.tick()
            tick_ok = "ok"
        except Exception as e:
            print(f"[tick error] {type(e).__name__}: {e}", flush=True)
            import traceback; traceback.print_exc()  # TEMP-DIAG 2026-11-24
            # LOCK-DIAG 2026-11-26：锁风暴仪表化——报错瞬间抓取
            # ①本连接事务态 ②同库其他进程 ③立即写锁试探
            try:
                import subprocess as _sp
                print(f"[lock-diag] in_transaction={L.conn.in_transaction}",
                      flush=True)
                _o = _sp.run(["lsof", "--", str(L.db_path)],
                             capture_output=True, text=True, timeout=5)
                print("[lock-diag] lsof:\n" + _o.stdout[-600:], flush=True)
                import sqlite3 as _sq
                _c = _sq.connect(str(L.db_path), timeout=1,
                                 isolation_level=None)
                try:
                    _c.execute("BEGIN IMMEDIATE"); _c.execute("ROLLBACK")
                    print("[lock-diag] 外部写锁试探: FREE", flush=True)
                except Exception as _e2:
                    print(f"[lock-diag] 外部写锁试探: LOCKED ({_e2})", flush=True)
                finally:
                    _c.close()
            except Exception as _e3:
                print(f"[lock-diag] 诊断自身失败: {_e3}", flush=True)
            # LOCK-HEAL 2026-11-26 v2：锁风暴实证=连接级中毒（报错瞬间
            # 外部试探 FREE、本连接无事务，写必 BUSY 且进程内不可逆；
            # v1 换连接对象失败——组件缓存旧 conn 引用）。改为进程级自愈：
            # 中毒即退出，systemd Restart 拉起全新进程=全新连接。
            if isinstance(e, __import__("sqlite3").OperationalError) \
                    and "locked" in str(e):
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
