#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HOTFIX-SOP 登记/校验工具（docs/sop/HOTFIX-SOP.md）。

子命令：
  register <repo> <commit-msg-prefix> --verify-server "..." --verify-client "..."
      追加一条登记到 data/hotfixes.log（JSONL）。重复登记同一 (repo, commit)
      时更新该条的 verify_* 字段并标 re-registered（幂等）。
  check [--repo X] [--days N] [--log PATH]
      比对 git log（近 N 天 first-parent 直推，排除 merge 与
      candidate/<sha8>/bridge/<uuid>/MR 工作区临时分支提交）与登记日志，
      输出未登记清单。退出码：0=全部已登记，1=有未登记，2=用法/环境错误。
  list [--log PATH] [--n N]
      输出最近 N 条登记（默认 20）。

环境变量 HOTFIX_REPO_ROOT 可覆盖仓库根目录（默认取脚本上两级）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_LOG = "data/hotfixes.log"


def repo_root() -> Path:
    env = os.environ.get("HOTFIX_REPO_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[1]


def log_path(root: Path, override: str | None = None) -> Path:
    p = Path(override) if override else root / DEFAULT_LOG
    if not p.is_absolute():
        p = root / p
    return p


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def git(root: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {out.stderr.strip()}")
    return out.stdout


def load_entries(path: Path) -> list[dict]:
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            # 容忍手工编辑造成的坏行：保留原文，校验时按"无法解析"处理
            entries.append({"_corrupt": line})
    return entries


def key_of(repo: str, commit: str) -> tuple[str, str]:
    return (repo, commit)


def _log_repos(path: Path) -> set[str]:
    return {e.get("repo") for e in load_entries(path)
            if not e.get("_corrupt") and e.get("repo")}


def cmd_register(args: argparse.Namespace) -> int:
    if not args.verify_server or not args.verify_client:
        print("register 必须同时提供 --verify-server 与 --verify-client（HOTFIX-SOP 规矩③）", file=sys.stderr)
        return 2
    root = repo_root()
    path = log_path(root, args.log)
    path.parent.mkdir(parents=True, exist_ok=True)

    # 尝试解析短 sha 为完整 sha 并核对该 commit 存在
    commit = args.commit
    try:
        commit = git(root, "rev-parse", "--verify", f"{args.commit}^{{commit}}").strip()
    except RuntimeError:
        print(f"警告: git 中未找到 commit '{args.commit}'，按原样登记", file=sys.stderr)

    entries = load_entries(path)
    k = key_of(args.repo, commit)
    hit = False
    for e in entries:
        if e.get("_corrupt"):
            continue
        if key_of(e.get("repo", ""), e.get("commit", "")) == k:
            e["verify_server"] = args.verify_server
            e["verify_client"] = args.verify_client
            e["registered_at"] = now_iso()
            e["re_registered"] = True
            hit = True
    if not hit:
        entries.append({
            "ts": now_iso(),
            "repo": args.repo,
            "commit": commit,
            "verify_server": args.verify_server,
            "verify_client": args.verify_client,
        })

    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for e in entries:
            if e.get("_corrupt"):
                f.write(e["_corrupt"] + "\n")
            else:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    tmp.replace(path)
    print(f"已登记: {args.repo} {commit[:8]} -> {path.relative_to(root)}")
    return 0


def piped_tips(root: Path, days: int) -> set[str]:
    """近 N 天 main 上"merge candidate/<sha8> (<sha8>)"提交所并入的候选 tip 集合。

    不用 `branch --contains` 判定（候选分支在本地持续叠加、main 快进都会
    让旧 commit 被误判为"仍被 candidate 包含"，2026-11-23 实测误滤 13 条）。
    """
    head = git(root, "rev-parse", "--verify", "HEAD").strip()
    out = git(root, "log", f"--since={days}.days.ago", "--first-parent",
              "--merges", "--pretty=format:%s", head)
    tips = set()
    for subj in out.splitlines():
        m = re.search(r"candidate/[0-9a-f]{8,40}\s+\(([0-9a-f]{8,40})\)", subj)
        if m:
            tips.add(m.group(1))
    return tips


def direct_commits(root: Path, days: int) -> list[dict]:
    """近 N 天 first-parent 直推 commit：排除 merge 与被 merge 进 main 的候选 tip。"""
    # 以 origin/main 为准（远端共享基准）；本地无该引用时退回 HEAD（沙盒/离线场景）
    try:
        head = git(root, "rev-parse", "--verify", "refs/remotes/origin/main").strip()
    except RuntimeError:
        head = git(root, "rev-parse", "--verify", "HEAD").strip()
    out = git(root, "log", f"--since={days}.days.ago", "--first-parent", "--no-merges",
              "--pretty=format:%H%x1f%ad%x1f%s", "--date=format:%Y-%m-%d %H:%M", head)
    tips = piped_tips(root, days)
    commits = []
    for line in out.splitlines():
        if not line.strip():
            continue
        sha, ad, subj = line.split("\x1f")
        if sha[:8] in tips or sha in tips:
            continue
        commits.append({"sha": sha, "date": ad, "subject": subj})
    return commits


def cmd_check(args: argparse.Namespace) -> int:
    root = repo_root()
    path = log_path(root, args.log)
    # None=全部仓；指定仓名时仅统计该仓的登记与该仓产的直推
    # （commit 归属哪个仓靠登记日志反查，日志里没有的一律视为未登记）
    registered = {}
    for e in load_entries(path):
        if e.get("_corrupt"):
            print(f"[warn] 登记日志存在无法解析的行: {e['_corrupt'][:80]}", file=sys.stderr)
            continue
        if args.repo and e.get("repo") != args.repo:
            continue
        registered[key_of(e.get("repo", ""), e.get("commit", ""))] = e
        # 同时允许按短 sha 命中
        if len(e.get("commit", "")) >= 8:
            registered[(e["repo"], e["commit"][:8])] = e

    commits = direct_commits(root, args.days)
    unregistered = []
    for c in commits:
        # 按任意仓名命中都算已登记；本仓历史额外允许默认仓名 "task-ledger" 命中
        names = {args.repo} if args.repo else (_log_repos(path) | {"task-ledger"})
        hit = any((n, c["sha"]) in registered or (n, c["sha"][:8]) in registered
                  for n in names)
        if not hit:
            unregistered.append(c)

    print(f"== hotfix 登记校验（近 {args.days} 天，repo={args.repo or '全部'}） ==")
    print(f"直推 commit 数: {len(commits)}，已登记匹配: {len(commits) - len(unregistered)}")
    if unregistered:
        print("\n未登记清单（动手前请按 SOP ①补 backlog 登记 + ②register 双侧验证）：")
        for c in unregistered:
            print(f"  {c['sha'][:8]}  {c['date']}  {c['subject']}")
        return 1
    print("未发现未登记的直推热修 ✅")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    root = repo_root()
    entries = [e for e in load_entries(log_path(root, args.log)) if not e.get("_corrupt")]
    for e in entries[-args.n:]:
        print(f"{e.get('ts', '?')}  {e.get('repo', '?')}  {str(e.get('commit', ''))[:8]}  "
              f"S:{e.get('verify_server', '?')[:40]}  C:{e.get('verify_client', '?')[:40]}")
    if not entries:
        print("（登记日志为空）")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="HOTFIX-SOP 登记/校验工具")
    p.add_argument("--log", default=None, help="登记日志路径（默认 data/hotfixes.log）")
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("register", help="登记一次热修（双侧验证必填）")
    pr.add_argument("repo")
    pr.add_argument("commit", help="commit 前缀或完整 sha")
    pr.add_argument("--verify-server", required=True)
    pr.add_argument("--verify-client", required=True)
    pr.set_defaults(fn=cmd_register)

    pc = sub.add_parser("check", help="检出近 N 天未登记的直推热修")
    pc.add_argument("--repo", default=None)
    pc.add_argument("--days", type=int, default=7)
    pc.set_defaults(fn=cmd_check)

    pl = sub.add_parser("list", help="列出最近登记")
    pl.add_argument("--n", type=int, default=20)
    pl.set_defaults(fn=cmd_list)

    args = p.parse_args()
    try:
        return args.fn(args)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
