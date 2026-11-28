#!/bin/sh
# FIX-WT-ORIGIN：把 worktree origin 校正到中心仓（桥/调度器建完 worktree 后调用）。
# 用法： ensure_worktree_origin.sh <worktree路径> [canonical URL]
# 已指向 canonical 则幂等跳过。
set -e
wt="$1"
central="${2:-ssh://larry@100.111.255.71/~/git-repos/task-ledger.git}"
[ -d "$wt/.git" ] || { echo "not a worktree: $wt" >&2; exit 2; }
cur=$(git -C "$wt" remote get-url origin 2>/dev/null || echo "")
if [ "$cur" = "$central" ]; then
  echo "origin ok: $wt -> $central"
  exit 0
fi
if git -C "$wt" remote | grep -qx origin; then
  git -C "$wt" remote set-url origin "$central"
else
  git -C "$wt" remote add origin "$central"
fi
echo "origin fixed: $wt '$cur' -> $central"
