#!/usr/bin/env python3
"""FIX-WT-ORIGIN 存量排查（只读）：扫描 worktree 目录，列出 origin 不指向中心仓的清单。

用法：
    python3 scripts/scan_worktree_origins.py [根目录]
    # 根目录默认 /mnt/存储/claude-bridge-worktrees，可用 -r 换中心仓 URL

输出：每行 `状态\tworktree\torigin`，最后汇总。退出码：漂移数>0 时为 1。
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger.wt_origin import CENTRAL_DEFAULT, is_local_origin  # noqa: E402


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1
                and not sys.argv[1].startswith("-")
                else "/mnt/存储/claude-bridge-worktrees")
    central = CENTRAL_DEFAULT
    if "-r" in sys.argv:
        central = sys.argv[sys.argv.index("-r") + 1]
    if not root.is_dir():
        print(f"[skip] 根目录不存在：{root}")
        return 0
    drifted = ok = 0
    for wt in sorted(p for p in root.iterdir() if (p / ".git").exists()):
        r = subprocess.run(["git", "-C", str(wt), "remote", "get-url", "origin"],
                           capture_output=True, text=True)
        url = r.stdout.strip() if r.returncode == 0 else "(no origin)"
        # 漂移 = origin 指向本地路径（从本地克隆建 worktree 的病灶），或
        # 既不是本机中心仓 git-repos 下任何仓（兼容混合项目根目录）
        bad = (is_local_origin(url) or url == "(no origin)"
               or not url.startswith("ssh://larry@100.111.255.71/~/git-repos/"))
        tag = "DRIFT" if bad else "ok"
        if bad:
            drifted += 1
        else:
            ok += 1
        print(f"{tag}\t{wt}\t{url}")
    print(f"\n汇总：{ok} 正常，{drifted} 漂移（origin 为本地路径或非中心仓"
          f" 100.111.255.71 git-repos；本族中心仓 {central}）")
    return 1 if drifted else 0


if __name__ == "__main__":
    sys.exit(main())
