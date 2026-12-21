"""2026-12-21 直推 main 事故回归：合同不得要求执行者推 main。

事故样本（273a800c / 2a1253ac）：
合同原文写「完成后 push origin main（146 中央仓）」/「push origin main 并
push GitHub」。工人直接 ff 推入中央仓 main，账本 `merge_requests` 零行、
`validations` 零条——G0/G1/S0/G1.5/G15 二审全部门禁被跳过，而任务状态停在
`blocked`（empty_delivery×3），账本永远收不到交付信号。

本文件锁定两件事：
1. `lint_push_main` 能识别各类直推 main 变体（含中文），
2. 不误伤正常口径（`target_branch: main`、正面禁令、分支交付说明），
3. `build_contract` 命中即拒绝落库。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

from scripts.dispatch_nl import build_contract, lint_push_main  # noqa: E402

REPO_LEDGER = "/Users/cherrot/task-ledger"

# 事故原文（应拦）
BLOCKED = [
    ("事故 273a800c", "完成后 push origin main（146 中央仓）；146 部署重启由主对话统一做"),
    ("事故 2a1253ac", "升 version + CHANGELOG.md，push origin main 并 push GitHub"),
    ("git push 全写", "做完执行 git push origin main"),
    ("带上游与选项", "git push -u origin main"),
    ("refspec HEAD:main", "git push origin HEAD:main"),
    ("本地合并后推", "git checkout main && git merge feature"),
    ("中文合并", "完成后直接合并到 main"),
    ("混合真违规", "请勿改动配置，完成后 push origin main"),
]

# 正常口径（应放行）
ALLOWED = [
    ("target_branch 配置", '{"branch_base": "main", "target_branch": "main"}'),
    ("分支交付说明", "交付留在 bridge/<wsid> 分支，由 merge gate 合并入 main"),
    ("正面禁令", "严禁 git push origin main，交付走门禁"),
    ("不得推", "不得 push origin main"),
    ("禁令加正常交付", "禁止 push origin main；交付留在分支，由 merge gate 合并入 main"),
    ("版本与 CHANGELOG", "升 VERSION + 更新 CHANGELOG.md，只提交不推 main"),
]


@pytest.mark.parametrize("name,text", BLOCKED)
def test_lint_blocks_direct_push_to_main(name, text):
    assert lint_push_main(text), f"{name} 应被拦截"


@pytest.mark.parametrize("name,text", ALLOWED)
def test_lint_allows_legit_wording(name, text):
    assert lint_push_main(text) == [], f"{name} 不应被拦截：{lint_push_main(text)}"


def test_lint_empty_prompt_ok():
    assert lint_push_main("") == []


def _build(prompt: str) -> dict:
    _, contract = build_contract({
        "title": "模型池按 runner 过滤", "backend": "codex",
        "repo": REPO_LEDGER, "prompt": prompt, "g0_command": "true",
    }, "模型池按目标桥 runner_id 过滤")
    return contract


def test_build_contract_rejects_direct_push():
    """命中即拒绝落库——这是事故能进 main 的源头。"""
    with pytest.raises(ValueError, match="直推 main"):
        _build("实现 runner_id 过滤；完成后 push origin main（146 中央仓）")


def test_build_contract_accepts_branch_delivery():
    contract = _build("实现 runner_id 过滤；交付留在 worktree 分支，由 merge gate 合并。"
                      "升 VERSION + CHANGELOG.md，只提交不推 main")
    assert "push origin main" not in contract["prompt"]
