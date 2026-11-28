"""head_sha / base_sha 规范化（FIX-20a）。

gates._head_sha 产出 "commit_sha|工作区指纹" 管道格式；历史上消费端
（S0 worktree add、G1.5 collect_diff、漂移比对、决策记录）直接裸用，
管道串被当 git ref → worktree add 必败 → 级联出 "Unable to locate
Java" 烟幕弹（FIX-13b，2026-11-19 实证）。任何消费端一律先过 norm_sha。
"""
from __future__ import annotations


def norm_sha(value: str) -> str:
    """取管道格式指纹的第一段（纯 commit SHA）；无管道则原样去空白。"""
    if not value:
        return value
    return str(value).split("|", 1)[0].strip()
