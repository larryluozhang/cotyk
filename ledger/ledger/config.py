"""账本运行配置（FIX-9 起集中）。

WORKTREE_DIR：bridge worktree 根目录（workspace_id 直接拼在其下：
WORKTREE_DIR/<workspace_id> 即 worktree 路径）。可用环境变量覆盖。
"""
from __future__ import annotations

import os
from pathlib import Path

WORKTREE_DIR = Path(os.environ.get(
    "LEDGER_WORKTREE_DIR",
    str(Path.home() / ".claude-bridge" / "worktrees")))
