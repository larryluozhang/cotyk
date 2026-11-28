#!/usr/bin/env python3
"""FED-P0c ③：注册表 reconciliation 巡逻。

对账三路输入：
- data/runner.json bridges 段（调度器固定桥）；
- data/app-bridges.json（可选，app host_profiles 导出的脱敏 ad-hoc 桥清单，
  不存在则跳过并记日志）；
- registry GET /api/v1/realms/{realm}/bridges。

三输出（FED-P0b ③草图）：
- 未注册集合（清单 − 注册表）→ 飞书告警；
- 幽灵注册（注册表 − 清单）→ 高危告警；
- 注册表内 last_seen 超 90s（registry ONLINE_WINDOW_SECONDS）→ offline 告警。

退出码（按位或组合）：0 正常 / 2 未注册 / 3 幽灵 / 4 心跳异常。
--dry-run 只打印不发告警。

独立运行：python3 scripts/registry_reconcile.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ONLINE_WINDOW_SECONDS = 90  # 与 registry/config.py 保持一致

EXIT_OK, EXIT_UNREGISTERED, EXIT_GHOST, EXIT_OFFLINE = 0, 2, 3, 4

DEFAULT_REGISTRY_URL = "http://localhost:9400"
DEFAULT_REALM = "default"


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def local_bridge_ids(runner: dict, app_bridges) -> tuple[set[str], list[str]]:
    """调度器 bridges 段 + 可选 app-bridges 清单 → 期望 bridge_id 集合。"""
    ids = set((runner.get("bridges") or {}).keys())
    notes = []
    if app_bridges is None:
        notes.append("data/app-bridges.json 不存在，跳过 app 端 ad-hoc 桥清单")
    else:
        entries = app_bridges if isinstance(app_bridges, list) else app_bridges.get("bridges", [])
        for e in entries:
            if isinstance(e, dict) and e.get("bridge_id"):
                ids.add(e["bridge_id"])
    return ids, notes


def fetch_registry_bridges(url: str, realm: str, token: str | None) -> list[dict]:
    req = urllib.request.Request(f"{url.rstrip('/')}/api/v1/realms/{realm}/bridges")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp).get("bridges", [])


def reconcile(local_ids: set[str], registry_bridges: list[dict],
              now: int | None = None) -> dict:
    """纯对账逻辑：返回 {unregistered, ghost, offline}（均为 bridge_id 有序列表）。"""
    now = now if now is not None else int(time.time())
    registered = {b.get("bridge_id") for b in registry_bridges}
    unregistered = sorted(local_ids - registered)
    ghost = sorted(rid for rid in registered if rid and rid not in local_ids)
    offline = sorted(
        b["bridge_id"] for b in registry_bridges
        if b.get("bridge_id") and b.get("bridge_id") in local_ids
        and (b.get("status") == "offline"
             or now - int(b.get("last_seen") or 0) > ONLINE_WINDOW_SECONDS)
    )
    return {"unregistered": unregistered, "ghost": ghost, "offline": offline}


def report_text(result: dict, realm: str) -> str:
    lines = [f"[registry-reconcile] realm={realm} 对账报告（北京时间 {time.strftime('%Y-%m-%d %H:%M:%S')}）"]
    if result["unregistered"]:
        lines.append("⚠️ 未注册桥（清单有、注册表无）：" + ", ".join(result["unregistered"]))
    if result["ghost"]:
        lines.append("🚨 幽灵注册（注册表有、清单无，高危）：" + ", ".join(result["ghost"]))
    if result["offline"]:
        lines.append(f"💀 心跳超 {ONLINE_WINDOW_SECONDS}s offline：" + ", ".join(result["offline"]))
    if len(lines) == 1:
        lines.append("✅ 全部对齐：无未注册、无幽灵、心跳全绿")
    return "\n".join(lines)


def exit_code(result: dict) -> int:
    code = EXIT_OK
    if result["unregistered"]:
        code |= EXIT_UNREGISTERED
    if result["ghost"]:
        code |= EXIT_GHOST
    if result["offline"]:
        code |= EXIT_OFFLINE
    return code


def send_alert(text: str, runner: dict) -> bool:
    """复用 ledger/merge_gate.py::FeishuBot，凭证取 runner.json feishu 段。"""
    feishu = runner.get("feishu") or {}
    if not (feishu.get("app_id") and feishu.get("chat_id")):
        print("feishu 凭证缺失，跳过告警")
        return False
    try:
        from ledger.merge_gate import FeishuBot
        bot = FeishuBot(feishu["app_id"], feishu.get("app_secret", ""), feishu["chat_id"])
        bot.send(text)
        return True
    except Exception as exc:  # 告警失败不影响退出码语义，只记日志
        print(f"飞书告警发送失败：{exc}")
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="注册表 reconciliation 巡逻")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发飞书告警")
    args = ap.parse_args(argv)

    runner = load_json(ROOT / "data/runner.json") or {}
    app_bridges = load_json(ROOT / "data/app-bridges.json")
    local_ids, notes = local_bridge_ids(runner, app_bridges)
    for note in notes:
        print(f"note: {note}")

    reg_cfg = runner.get("registry") or {}
    url = reg_cfg.get("url", DEFAULT_REGISTRY_URL)
    realm = reg_cfg.get("realm", DEFAULT_REALM)
    try:
        registry_bridges = fetch_registry_bridges(url, realm, reg_cfg.get("token"))
    except Exception as exc:
        print(f"registry 查询失败：{exc}")
        return 1

    result = reconcile(local_ids, registry_bridges)
    text = report_text(result, realm)
    print(text)
    if args.dry_run:
        print("--dry-run：不发送告警")
    elif exit_code(result) != EXIT_OK:
        sent = send_alert(text, runner)
        print(f"飞书告警{'已发送' if sent else '未发送'}")
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
