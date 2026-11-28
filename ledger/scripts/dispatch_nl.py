#!/usr/bin/env python3
"""一句话派工入口：任何 CLI/agent 只需会跑一条命令，零上下文派单。

用法（在 deck 上，或经 ssh）：
    python3 scripts/dispatch_nl.py "给桌面的 ModeBar 加一个深色模式开关" [--dry-run] [--backend codex]

机制：复用 feishu_dispatch 的 GLM 扩合同 + 校验 + 兜底（关键词推断 repo），
      账本项目关键词：bridge/app/移动端/手机 → kimi-mobile-app；ledger/账本/任务账 → task-ledger；
      desktop/桌面 → kimi-desktop。推断不出会明确报错让你补 repo，绝不瞎派。

凭证：FREELLMAPI_API_KEY 从 ~/.openclaw/gateway.systemd.env 读（与 feishu-dispatch 同一来源）。
退出码：0=成功（打印 T-xxxx）；2=参数错；1=解析/入账失败（打印原因）。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger.core import Ledger  # noqa: E402
from ledger.feishu_dispatch import build_contract, call_gateway  # noqa: E402


def load_gateway_key() -> None:
    env_file = Path.home() / ".openclaw" / "gateway.systemd.env"
    if os.environ.get("FREELLMAPI_API_KEY"):
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line.startswith("FREELLMAPI_API_KEY="):
            os.environ["FREELLMAPI_API_KEY"] = line.split("=", 1)[1].strip('"').strip("'")
            return


def main() -> int:
    p = argparse.ArgumentParser(prog="dispatch_nl.py",
                                description="一句话派工：GLM 扩合同 → 账本入账")
    p.add_argument("sentence", help="一句话任务描述")
    p.add_argument("--dry-run", action="store_true", help="只扩合同不入账")
    p.add_argument("--backend", default="", help="强制 backend（codex/claude/kimi）")
    p.add_argument("--host", default="", help="强制 host（mac/146）")
    p.add_argument("--title", default="", help="强制标题")
    p.add_argument("--force-dup", action="store_true",
                   help="H7 查重旁路：确认需并行重复执行，留审计后入账")
    args = p.parse_args()

    load_gateway_key()
    import ledger.feishu_dispatch as fd
    try:
        # zcode 免费优先，glm-5.2 兜底，各给两次机会（上游按请求掷骰抖动，交替尝试命中率高）
        expanded = call_gateway(args.sentence,
                                models=[fd.GATEWAY_MODEL, "glm-5.2",
                                        fd.GATEWAY_MODEL, "glm-5.2"])
    except Exception as e:
        print(f"❌ 合同扩写失败（网关，含回落模型）: {type(e).__name__}: {e}", file=sys.stderr)
        print("可重试；或改用 scripts/dispatch_cli.py 手写合同", file=sys.stderr)
        return 1

    try:
        title, contract = build_contract(expanded, args.sentence)
    except ValueError as e:
        print(f"❌ 合同校验失败: {e}", file=sys.stderr)
        print("提示：在话里带上目标仓库关键词（app/账本/桌面/bridge）或改用 dispatch_cli.py --repo", file=sys.stderr)
        return 1

    if args.backend:
        contract["backend"] = args.backend
    if args.host:
        contract["host"] = args.host
    if args.title:
        title = args.title

    if args.dry_run:
        import json
        print(json.dumps({"title": title, "contract": contract}, ensure_ascii=False, indent=1))
        return 0

    import json
    db = REPO_ROOT / "data" / "task-ledger.db"
    L = Ledger(db)
    tid = L.create_task(title, json.dumps(contract, ensure_ascii=False),
                        actor="dispatch_nl", force_dup=args.force_dup)
    L.transition_task(tid, "pending", actor_type="system", actor_id="dispatch_nl")
    print(f"✅ 已派 T-{tid[:8]}（{contract['backend']}@{contract['host']}）：{title}")
    print(f"   查看进度：app「待处理」区或飞书群审批卡；取消："
          f"curl -X POST deck:9300/api/v1/tasks/{tid[:8]}/action -d '{{\"action\":\"cancel\"}}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
