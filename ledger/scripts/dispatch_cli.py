#!/usr/bin/env python3
"""命令行派工入口：任何 agent/人都可用它往 task-ledger 账本派任务。

用法：
    python3 scripts/dispatch_cli.py --title "..." --backend codex --host mac \
        --repo /path/to/repo --prompt "..." \
        [--gates G0,G1] [--g0 "命令"] [--judge kimi] \
        [--deps 任务前缀,前缀（仅 --direct）] [--prompt-file 合同文件] \
        [--direct 显式直派（缺省走计划审批：批计划即执行）] \
        [--run-at ISO|free_window] [--run-mode auto|manual|scheduled]

定时派工（FIX-34，治"批准后 auto 秒启动"时序坑）：
    # 到点启动（ISO，建议东八区带偏移）：
    python3 scripts/dispatch_cli.py ... --run-at 2026-11-19T23:00:00+08:00
    # 下一免费窗起点（读 data/resource_registry.json windows.nightly，东八区）：
    python3 scripts/dispatch_cli.py ... --run-at free_window
    # 显式模式：--run-mode scheduled|manual|auto（缺省 auto 兼容旧行为；
    # 给了 --run-at 未给 --run-mode 时自动取 scheduled）。
    # 原理：run_mode 随 plan JSON 物化落库；run_at 由库内触发器在批准
    # 物化的同一事务内从 plan_json 带到 plans.run_at——批准即 scheduled，
    # 调度器（20s tick）到点前不会启动，无竞态窗口。

自测（内嵌单测，无需 pytest）：
    python3 scripts/dispatch_cli.py --self-test

数据库路径：环境变量 LEDGER_DB，缺省 data/task-ledger.db（相对仓库根）。
退出码：0=成功（打印 task_id）；2=参数/用法错误；1=账本错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger.core import Ledger, LedgerError  # noqa: E402

BACKENDS = ("claude", "codex", "kimi")
HOSTS = ("mac", "146")
ALL_GATES = ("G0", "G1", "G2")
RUN_MODES = ("auto", "manual", "scheduled")
REGISTRY_PATH = REPO_ROOT / "data" / "resource_registry.json"


def default_db() -> Path:
    env = os.environ.get("LEDGER_DB")
    if env:
        return Path(env)
    return REPO_ROOT / "data" / "task-ledger.db"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dispatch_cli.py",
        description="往 task-ledger 账本创建并置 pending 一个任务（详见 docs/dispatch_sop.md）")
    p.add_argument("--title", required=True, help="任务标题")
    p.add_argument("--backend", required=True, help=f"执行后端，可选：{'/'.join(BACKENDS)}")
    p.add_argument("--host", required=True, help=f"执行主机，可选：{'/'.join(HOSTS)}")
    p.add_argument("--repo", required=True, help="合同 repo 绝对路径（产出必须落在此 repo 内）")
    p.add_argument("--prompt", help="合同正文（长合同建议用 --prompt-file）")
    p.add_argument("--prompt-file", help="从文件读取合同正文，覆盖 --prompt")
    p.add_argument("--gates", default="G0,G1", help="门禁列表，逗号分隔（缺省 G0,G1）")
    p.add_argument("--g0", help="G0 门禁命令；必须显式输出失败消息，禁 && 静默链")
    p.add_argument("--judge", help="G2 评判后端（claude/kimi/codex）")
    p.add_argument("--deps", help="DEP-GATE-01 依赖任务 id 前缀，逗号分隔"
                        "（声明内容先后依赖，调度器阻塞至前序 merged）")
    p.add_argument("--parallel-confirm", action="store_true",
                   help="DEP-GATE-01：确认无内容依赖、接受冲突风险并行（服务端记审计留痕）")
    p.add_argument("--priority", type=int, default=100, help="优先级（越小越先派，缺省 100）")
    p.add_argument("--deadline-minutes", type=float, default=None,
                   help="硬截止分钟数（大任务建议 480+；缺省 120，合同 deadline_minutes 覆盖）")
    p.add_argument("--max-silent-minutes", type=float, default=None,
                   help="无快照变化上限分钟数（缺省 30）")
    p.add_argument("--allowed-paths", help="允许修改的路径（逗号分隔，相对 repo），"
                                           "用于自动提交圈定范围与 G1 检查；缺省不限制")
    p.add_argument("--target-branch", help="交付要合入的目标分支（如 che/master）。"
                                           "缺省不猜 main：派单时按 --repo 的远端默认"
                                           "分支探测；探测不到则留空，由合并门禁"
                                           "按仓库实际默认分支纠正或显式转人工")
    p.add_argument("--force-dup", action="store_true",
                   help="显式跳过计划/直派 objective 查重（写强制跳过审计）")
    p.add_argument("--direct", action="store_true",
                   help="显式直派（绕过计划审批，AUTO 通道兼容）；默认改道计划层："
                        "wrap 成单 stage plan 停在 awaiting_approval，批计划即执行")
    p.add_argument("--run-at",
                   help="定时启动时间：ISO 时间（如 2026-11-19T23:00:00+08:00）"
                        "或 free_window（读 resource_registry.json windows 配置"
                        "算下一免费窗起点）；设置后自动 --run-mode scheduled")
    p.add_argument("--run-mode", choices=RUN_MODES, default=None,
                   help="启动模式：auto=批准后调度器自动启动（缺省，旧行为）；"
                        "manual=等待手动启动；scheduled=到 run_at 才启动")
    p.add_argument("--token", help="派工 token（长期 dispatcher token，"
                   "或短期 capability token）；缺省读环境变量"
                   " LEDGER_DISPATCH_TOKEN，再读 LEDGER_DISPATCH_TOKEN_FILE"
                   "（缺省 data/dispatcher.token）。无有效 token 拒派（CP-AUTH-01）")
    p.add_argument("--cash-budget-usd", type=float, default=None,
                   help="现金预算上限（USD，双账之一，写入合同与 grant 约束）")
    p.add_argument("--quota-max-requests", type=int, default=None,
                   help="Provider 额度预算：最大请求数（双账之二 Quota Budget）")
    p.add_argument("--quota-max-tokens", type=int, default=None,
                   help="Provider 额度预算：最大 token 数")
    p.add_argument("--self-test", action="store_true",
                   help="运行内嵌单测（free_window/ISO 两路径 + token 闸），不派工")
    return p


def load_dispatch_token(args) -> str:
    """token 解析顺序：--token > env LEDGER_DISPATCH_TOKEN >
    LEDGER_DISPATCH_TOKEN_FILE > data/dispatcher.token。缺文件返回空。"""
    if getattr(args, "token", None):
        return args.token.strip()
    env = os.environ.get("LEDGER_DISPATCH_TOKEN")
    if env:
        return env.strip()
    path = Path(os.environ.get("LEDGER_DISPATCH_TOKEN_FILE",
                               str(REPO_ROOT / "data" / "dispatcher.token")))
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def check_dispatch_token(token: str, needs_schedule: bool,
                         db: Path | None = None) -> dict:
    """校验长期 dispatcher token；返回 principal 信息，失败拒派（exit 3）。"""
    from ledger import auth as ledger_auth
    from ledger import db as _db
    conn = _db.connect(str(db or default_db()))
    conn.row_factory = sqlite3.Row
    try:
        info = ledger_auth.verify_dispatcher_token(
            conn, token, needed_capability="task.dispatch")
        if needs_schedule:
            ledger_auth.verify_dispatcher_token(
                conn, token, needed_capability="task.schedule")
        return info
    finally:
        conn.close()


def fail_usage(msg: str, parser: argparse.ArgumentParser) -> None:
    print(f"参数错误：{msg}\n", file=sys.stderr)
    parser.print_usage(sys.stderr)
    sys.exit(2)


def resolve_dep(ledger: Ledger, prefix: str) -> str:
    rows = ledger.conn.execute(
        "SELECT task_id FROM tasks WHERE task_id LIKE ?", (prefix + "%",)).fetchall()
    ids = [r["task_id"] for r in rows]
    if len(ids) == 1:
        return ids[0]
    if len(ids) == 0:
        raise LedgerError(f"依赖任务不存在（前缀无匹配）: {prefix}")
    raise LedgerError(f"依赖前缀不唯一（{len(ids)} 个匹配）: {prefix}")


def resolve_free_window(registry_path: Path = REGISTRY_PATH) -> str:
    """读 resource_registry.json windows.nightly，算下一个免费窗起点（ISO）。"""
    try:
        cfg = json.loads(registry_path.read_text(encoding="utf-8"))
    except OSError as e:
        raise LedgerError(f"读不到 resource_registry.json: {e}") from None
    for _name, w in (cfg.get("windows") or {}).items():
        nightly = w.get("nightly")
        if not nightly or not nightly.get("start"):
            continue
        hh, mm = (int(x) for x in nightly["start"].split(":"))
        tz = ZoneInfo(w.get("timezone") or "Asia/Shanghai")
        now = datetime.now(tz)
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        return cand.isoformat()
    raise LedgerError("resource_registry.json 无 windows.nightly 配置，"
                      "无法解析 free_window")


def ensure_carry_run_at_trigger(db: Path) -> None:
    """物化同事务内把 plan_json.run_at 带到 plans.run_at 列。

    plan_compiler.materialize 只从 plan JSON 写 run_mode 不写 run_at；
    批准后异步 configure 有被 20s tick 抢跑的竞态。触发器在 approve_plan
    物化 UPDATE status='materialized' 的同一事务内补写 run_at，等价于
    "批准后同事务内 configure"，调度器第一次看到该计划时 run_at 已就位。
    """
    from ledger import db as _db
    conn = _db.connect(str(db), read_only=True)
    try:
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS tl_dispatch_carry_run_at "
            "AFTER UPDATE OF status ON plans "
            "WHEN NEW.status = 'materialized' AND NEW.run_at IS NULL "
            " AND json_extract(NEW.plan_json, '$.run_at') IS NOT NULL "
            "BEGIN "
            " UPDATE plans SET run_at = json_extract(NEW.plan_json, '$.run_at')"
            " WHERE rowid = NEW.rowid; "
            "END")
        conn.commit()
    finally:
        conn.close()


def submit_plan_layer(title: str, contract: dict, run_mode: str,
                      run_at: str | None, db: Path,
                      force_dup: bool = False) -> dict:
    """计划层提交（含 run_mode/run_at 调度配置），幂等语义与 submit_wrapped 一致。"""
    from ledger import plan_flow
    from ledger.dispatch_plan_wrap import (existing_plan, plan_id_for,
                                           route_summary, wrap_dispatch_plan)
    existing = existing_plan(db, plan_id_for(title, contract))
    revision = 1
    if existing:
        if existing["status"] != "rejected":
            return {"plan_id": existing["plan_id"],
                    "revision": existing["revision"],
                    "status": existing["status"],
                    "approval_token": existing.get("approval_token"),
                    "run_mode": run_mode, "run_at": run_at,
                    "idempotent": True}
        revision = existing["revision"] + 1
    plan = wrap_dispatch_plan(title, contract, revision=revision)
    plan["run_mode"] = run_mode
    if run_at:
        plan["run_at"] = run_at
    result = plan_flow.submit_plan(plan, actor="dispatch_cli", db=db,
                                   notify=lambda *_: None, force_dup=force_dup)
    if run_at:
        # plans 表由 submit_plan 建出后再挂触发器；批准必然发生在其后
        ensure_carry_run_at_trigger(db)
    result["run_mode"] = run_mode
    result["run_at"] = run_at
    result["route_summary"] = route_summary(plan)
    if result.get("status") == "rejected":
        details = [check["detail"] for gate in result.get("gate", {}).get("gates", [])
                   if gate["status"] == "reject" for check in gate["checks"]]
        raise LedgerError("计划未过硬门禁：\n" + "\n".join(details))
    return result


def self_test() -> None:
    """内嵌单测：free_window 与 ISO 两路径，断言 run_mode/run_at 与任务未启动。"""
    import shutil
    import tempfile
    from ledger import plan_flow
    from ledger.plan_scheduler import _due

    plan_flow._run_reviewer = lambda plan, registry_path=None, review_llm=None: {
        "verdict": "pass", "summary": "selftest", "findings": [],
        "recommendation": ""}

    passed = []

    def ok(name):
        passed.append(name)
        print(f"  ✓ {name}")

    def contract_for(tag):
        return {"repo": "/Users/cherrot/task-ledger", "prompt": f"selftest {tag}",
                "backend": "codex", "host": "mac", "gates": ["G1"]}

    print("路径 1: --run-at free_window")
    tmp1 = Path(tempfile.mkdtemp(prefix="fix34-selftest-a-")) / "a.db"
    Ledger(tmp1).close()
    fw = resolve_free_window()
    print(f"[run] 定时启动: run_mode=scheduled run_at={fw}（free_window 解析）")
    r1 = submit_plan_layer("FIX-34 自测A", contract_for("A"), "scheduled", fw, tmp1)
    assert r1["status"] == "awaiting_approval" and r1["approval_token"], r1
    ok("提交后停在 awaiting_approval（未批准不会物化/启动）")
    plan_flow.approve_plan(r1["plan_id"], r1["approval_token"], actor="selftest",
                           db=tmp1, notify=lambda *_: None)
    from ledger import db as _db
    conn = _db.connect(str(tmp1), read_only=True)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM plans").fetchone()
    tasks = [t["status"] for t in
             conn.execute("SELECT status FROM tasks WHERE plan_id=?",
                          (row["plan_id"],)).fetchall()]
    conn.close()
    assert row["status"] == "materialized", dict(row)
    ok("批准后物化：materialized")
    assert row["run_mode"] == "scheduled", dict(row)
    assert row["run_at"] == fw, dict(row)
    ok(f"run_mode=scheduled run_at={row['run_at']}（触发器同事务带到列）")
    assert tasks and all(t == "draft" for t in tasks), tasks
    ok("任务未启动（draft）")
    due_dt = datetime.fromisoformat(row["run_at"])
    assert _due(row, due_dt - timedelta(hours=1)) is False
    ok("调度器 _due(到点前)=False（不会秒启动）")
    assert _due(row, due_dt + timedelta(hours=1)) is True
    ok("调度器 _due(到点后)=True")

    print("路径 2: --run-at ISO")
    tmp2 = Path(tempfile.mkdtemp(prefix="fix34-selftest-b-")) / "b.db"
    Ledger(tmp2).close()
    iso = "2026-11-30T23:00:00+08:00"
    print(f"[run] 定时启动: run_mode=scheduled run_at={iso}")
    r2 = submit_plan_layer("FIX-34 自测B", contract_for("B"), "scheduled", iso, tmp2)
    assert r2["status"] == "awaiting_approval" and r2["approval_token"], r2
    plan_flow.approve_plan(r2["plan_id"], r2["approval_token"], actor="selftest",
                           db=tmp2, notify=lambda *_: None)
    from ledger import db as _db
    conn = _db.connect(str(tmp2), read_only=True)
    conn.row_factory = sqlite3.Row
    row2 = conn.execute("SELECT * FROM plans").fetchone()
    tasks2 = [t["status"] for t in
              conn.execute("SELECT status FROM tasks WHERE plan_id=?",
                           (row2["plan_id"],)).fetchall()]
    conn.close()
    assert row2["run_mode"] == "scheduled" and row2["run_at"] == iso, dict(row2)
    ok(f"run_at 原样落库: {row2['run_at']}")
    assert tasks2 and all(t == "draft" for t in tasks2), tasks2
    ok("任务未启动（draft）")
    due_dt2 = datetime.fromisoformat(iso)
    assert _due(row2, due_dt2 - timedelta(hours=1)) is False
    assert _due(row2, due_dt2 + timedelta(hours=1)) is True
    ok("调度器 _due 与到点一致")

    print("路径 3: token 闸（CP-AUTH-01）")
    import subprocess as sp
    tmp3 = Path(tempfile.mkdtemp(prefix="cpauth01-selftest-c-"))
    db3 = tmp3 / "c.db"
    Ledger(db3).close()
    os.environ["LEDGER_DISPATCH_TOKEN_FILE"] = str(tmp3 / "none.token")
    env = {**os.environ, "LEDGER_DISPATCH_TOKEN_FILE": str(tmp3 / "none.token"), "LEDGER_DB": str(db3)}
    p = sp.run([sys.executable, str(Path(__file__).resolve()),
                "--title", "x", "--backend", "codex", "--host", "mac",
                "--repo", "/tmp/x", "--prompt", "x"],
               capture_output=True, text=True, env=env)
    assert p.returncode == 3, (p.returncode, p.stderr)
    ok("无 token 拒派（exit 3）")
    from ledger import auth as ledger_auth
    from ledger import db as _db
    conn = _db.connect(str(db3), read_only=True)
    issued = ledger_auth.ensure_dispatcher_token(tmp3, conn)
    conn.close()
    os.environ["LEDGER_DISPATCH_TOKEN_FILE"] = str(tmp3 / "none.token")
    good = issued["token"]
    info = check_dispatch_token(good, needs_schedule=False, db=db3)
    assert "task.dispatch" in info["capabilities"], info
    ok("有效 token 通过（owner 签发 → 600 文件 → sha256 grant）")
    os.environ["LEDGER_DISPATCH_TOKEN_FILE"] = str(tmp3 / "bad.token")
    (tmp3 / "bad.token").write_text("dtk_" + "0" * 64)
    p = sp.run([sys.executable, str(Path(__file__).resolve()),
                "--title", "x", "--backend", "codex", "--host", "mac",
                "--repo", "/tmp/x", "--prompt", "x"],
               capture_output=True, text=True,
               env={**os.environ, "LEDGER_DB": str(db3)})
    assert p.returncode == 3, (p.returncode, p.stderr)
    ok("无效 token 拒派（exit 3）")
    from ledger import db as _db
    conn = _db.connect(str(db3), read_only=True)
    ledger_auth.revoke_grant(conn, issued["grant_id"])
    conn.close()
    try:
        check_dispatch_token(good, needs_schedule=False)
        raise AssertionError("撤销后 token 仍可用")
    except Exception:
        ok("撤销 grant 后 token 立即失效")
    os.environ.pop("LEDGER_DISPATCH_TOKEN_FILE", None)

    for tmp in (tmp1.parent, tmp2.parent, tmp3):
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"通过 {len(passed)} 项断言 ✓")


def main() -> None:
    if "--self-test" in sys.argv:
        self_test()
        return
    parser = build_parser()
    args = parser.parse_args()

    # CP-AUTH-01 P0 第一刀：切断"SSH 即派工"——无有效 token 一律拒派
    token = load_dispatch_token(args)
    if not token:
        print("拒派：未提供派工 token（--token / env LEDGER_DISPATCH_TOKEN / "
              "data/dispatcher.token 均未命中）。请 Owner 运行 "
              "scripts/ledger_auth_cli.py ensure-dispatcher-token 签发。",
              file=sys.stderr)
        sys.exit(3)
    needs_schedule = bool(args.run_at) or (
        args.run_mode or "") == "scheduled"
    try:
        principal = check_dispatch_token(token, needs_schedule)
    except Exception as e:  # AuthError / 库错误：一律拒派
        print(f"拒派：token 校验失败：{e}", file=sys.stderr)
        sys.exit(3)
    print(f"[auth] principal={principal['principal_id']}"
          f" grant={principal['grant_id'][:16]}…"
          f" caps={','.join(principal['capabilities'])}")

    if args.backend not in BACKENDS:
        fail_usage(f"--backend 必须是 {'/'.join(BACKENDS)}，收到 {args.backend!r}", parser)
    if args.host not in HOSTS:
        fail_usage(f"--host 必须是 {'/'.join(HOSTS)}，收到 {args.host!r}", parser)
    prompt = args.prompt
    if args.prompt_file:
        try:
            prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        except OSError as e:
            fail_usage(f"--prompt-file 读不到: {e}", parser)
    if not prompt or not prompt.strip():
        fail_usage("--prompt 与 --prompt-file 必须二选一提供合同正文", parser)
    if not Path(args.repo).is_absolute():
        fail_usage("--repo 必须是绝对路径", parser)

    gates = [g.strip() for g in args.gates.split(",") if g.strip()]
    for g in gates:
        if g not in ALL_GATES:
            fail_usage(f"--gates 只允许 {'/'.join(ALL_GATES)}，收到 {g!r}", parser)
    if "G0" in gates and not args.g0:
        fail_usage('启用 G0 门禁必须提供 --g0 "命令"（且命令须显式失败消息，禁 && 静默链）', parser)
    if args.judge and args.judge not in BACKENDS:
        fail_usage(f"--judge 必须是 {'/'.join(BACKENDS)}，收到 {args.judge!r}", parser)
    run_mode = args.run_mode or ("scheduled" if args.run_at else "auto")
    run_at = args.run_at
    if args.run_at == "free_window":
        run_at = resolve_free_window()
    elif args.run_at:
        try:
            datetime.fromisoformat(args.run_at)
        except ValueError:
            fail_usage("--run-at 须为 ISO 时间（如 2026-11-19T23:00:00+08:00）"
                       "或 free_window", parser)
    if run_mode == "scheduled" and not run_at:
        fail_usage("--run-mode scheduled 必须搭配 --run-at（ISO 或 free_window）", parser)
    if (args.run_at or run_mode != "auto") and args.direct:
        fail_usage("--run-at/--run-mode 与 --direct 互斥（直派无计划层调度）", parser)
    if args.run_at == "free_window" or (args.run_at and run_mode != "auto"):
        print(f"[run] 定时启动: run_mode={run_mode} run_at={run_at}"
              + ("（free_window 解析）" if args.run_at == "free_window" else ""))

    contract = {
        "repo": args.repo,
        "prompt": prompt,
        "backend": args.backend,
        "host": args.host,
        "gates": gates,
    }
    if args.deadline_minutes:
        contract["deadline_minutes"] = args.deadline_minutes
    if args.max_silent_minutes:
        contract["max_silent_minutes"] = args.max_silent_minutes
    if args.g0:
        # 事故 2026-11-15 双保险之一：G0 由门禁 runner 在 worktree 内执行，
        # 合同里硬编码 cd 主克隆会覆盖 worktree 导致新文件类交付必然假失败
        stripped = args.g0.strip()
        if re.match(r"^cd\s+/(Users|home|mnt)", stripped):
            fail_usage("g0 命令禁止以 cd 绝对路径开头（门禁 runner 已 cd 进 "
                       "worktree）；如需限定目录请用相对路径或 cd ./", parser)
        contract["g0_command"] = args.g0
    if args.allowed_paths:
        contract["allowed_paths"] = [p.strip() for p in args.allowed_paths.split(",") if p.strip()]
    if args.judge:
        contract["judge_backend"] = args.judge
    # TARGET-BRANCH-HEAL-20261222：显式目标分支优先；未给则按远端默认分支
    # 探测（只读 ls-remote），探测不到就留空——绝不静默写成 main。
    from ledger.target_branch import probe_repo_local
    target_branch = (args.target_branch or "").strip()
    if not target_branch:
        probed = probe_repo_local(args.repo)
        if probed["ok"] and probed["default"]:
            target_branch = probed["default"]
            print(f"[target-branch] 未显式指定，按远端默认分支探测：{target_branch}")
        else:
            print("[target-branch] 未指定且探测失败：合同不写分支，"
                  "由合并门禁按仓库实际默认分支纠正或转人工")
    if target_branch:
        contract["target_branch"] = target_branch
        contract["branch_base"] = target_branch
    # CP-AUTH-01：预算双账（cash + quota）入合同——免费额度也进治理
    if args.cash_budget_usd is not None or args.quota_max_requests \
            or args.quota_max_tokens:
        contract["budget"] = {
            "cash_budget_usd": args.cash_budget_usd,
            "provider_quota": {
                "max_requests": args.quota_max_requests,
                "max_tokens": args.quota_max_tokens,
            },
        }
    if run_mode != "auto" or run_at:
        # 进 identity：改调度=新 plan_id，不会误撞旧计划的幂等键
        contract["run_mode"] = run_mode
        contract["run_at"] = run_at

    db = default_db()
    if not db.parent.exists():
        db.parent.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(db)

    # DEP-GATE-01：派单入口同仓依赖强制闸门——入账前（建任务/plan 前置）执行。
    # 命中同仓在途任务必须声明 --deps（内容依赖）或 --parallel-confirm（并行
    # 确认+审计留痕），缺则拒收并回显检测到的任务清单。闸门对 --direct 与默认
    # 改道计划层两条路径同等生效（在 submit_plan / create_task 前置）。
    from ledger.dep_gate import (DepGateRejected, find_inflight_same_repo,
                                 record_parallel_confirm)
    deps_prefixes = [d.strip() for d in (args.deps or "").split(",") if d.strip()]
    inflight = find_inflight_same_repo(ledger.conn, contract)
    if inflight and not deps_prefixes and not args.parallel_confirm:
        raise DepGateRejected(inflight)
    if inflight and args.parallel_confirm:
        # 审计在各自路径的事务内落库（direct=建任务同事务；plan=提交后）。
        _pc_pending = True
    else:
        _pc_pending = False

    if not args.direct:
        # FIX-26 默认改道：派工先入 plan（awaiting_approval），批计划即执行
        # FIX-34：run_mode/run_at 非 auto 时一并进 plan JSON（提交即带调度配置）
        r = submit_plan_layer(args.title, contract, run_mode, run_at, db,
                              force_dup=args.force_dup)
        if _pc_pending:
            # DEP-GATE-01 parallel-confirm 审计：以 plan_id 作为 owner 落 events
            # （任务物化前 owner 用 plan_id，供事后按 dep_gate 聚合查询）。
            record_parallel_confirm(ledger.conn, r["plan_id"], inflight,
                                    actor="dispatch_cli")
        if r.get("idempotent"):
            print(f"计划已存在，不重复提交（幂等）")
        print(f"plan_id: {r['plan_id']}  revision: {r['revision']}  status: {r['status']}")
        if r.get("route_summary"):
            print(f"路由:\n  {r['route_summary'].replace(chr(10), chr(10) + '  ')}")
        if r.get("approval_token"):
            print(f"approval_token: {r['approval_token']}")
            print("批计划即执行：请在 app 待处理区批准本计划"
                  f"（{r['plan_id']} Rev{r['revision']}）")
        if run_mode != "auto":
            print(f"启动配置: run_mode={run_mode}"
                  + (f" run_at={run_at}" if run_at else ""))
        return

    # --direct：显式直派（AUTO 通道兼容）。H7 任务级查重内置在
    # create_task（与建任务同事务防并发穿透，--force-dup 旁路留审计）。
    print("[audit] --direct 显式直派：绕过计划审批，直接 create_task（FIX-26 兼容通道）")
    ledger.conn.execute("BEGIN IMMEDIATE")
    try:
        task_id = ledger.create_task(args.title, json.dumps(contract, ensure_ascii=False),
                                     priority=args.priority, in_transaction=True,
                                     force_dup=args.force_dup)
        if _pc_pending:
            # DEP-GATE-01 parallel-confirm 审计：与建任务同事务落 events。
            record_parallel_confirm(ledger.conn, task_id, inflight,
                                    actor="dispatch_cli")
        ledger.transition_task(task_id, "pending", actor_type="agent",
                               actor_id="dispatch_cli", in_transaction=True)
        if args.deps:
            prefixes = [d.strip() for d in args.deps.split(",") if d.strip()]
            deps = [resolve_dep(ledger, d) for d in prefixes]
            ledger.set_dependencies(task_id, deps, actor="dispatch_cli",
                                    in_transaction=True)
            print(f"依赖: {', '.join(deps)}")
        ledger.conn.execute("COMMIT")
    except BaseException:
        ledger.conn.execute("ROLLBACK")
        raise
    finally:
        ledger.close()

    print(f"task_id: {task_id}")
    print(f"前缀: {task_id[:8]}")
    print(f"db: {db}  status: pending")


if __name__ == "__main__":
    try:
        main()
    except LedgerError as e:
        print(f"账本错误：{e}", file=sys.stderr)
        sys.exit(1)
