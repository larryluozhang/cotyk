"""2026-11-29 G0 冒烟命令四起事故回归：生成模板硬约束 + 落库前 lint。

事故样本：
1. x1 e2e 缺哨兵误判（命令无 G0_OK，rc=0 但哨兵缺失被当失败/成功混淆）
2. rel-1.1.21 空交付连击（非代码仓任务走分支提交检测必然空交付）
3. 7bc44922 生成 'pytest tests/ -k realm_grant 或 true'（中文 + 裸 pytest）
4. 6ef68fd9 同族（裸 pytest 无路径，zsh command not found）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

from scripts.dispatch_nl import (build_contract, harden_g0_command,
                                 lint_g0_command)

REPO_LEDGER = "/Users/cherrot/task-ledger"
FALLBACK_MARK = "python3 -m pytest tests -q --co -k dummy"


# ---------- lint 基本口径 ----------

def test_lint_rejects_missing_sentinel():
    assert not lint_g0_command("cd /tmp && python3 -m pytest tests -q")


def test_lint_rejects_chinese():
    assert not lint_g0_command("cd /tmp && pytest tests && echo G0_OK 测试")


def test_lint_rejects_bare_pytest_start():
    assert not lint_g0_command("pytest tests/ -k realm_grant && echo G0_OK")


def test_lint_accepts_compliant():
    cmd = "cd /tmp && python3 -m pytest tests -q && echo G0_OK"
    assert lint_g0_command(cmd)


# ---------- 事故 3/4：中文 + 裸 pytest ----------

def test_incident_7bc44922_chinese_bare_pytest_falls_back():
    raw = "pytest tests/ -k realm_grant 或 true"
    cmd, fb = harden_g0_command(raw, REPO_LEDGER)
    assert fb is True
    assert lint_g0_command(cmd)
    assert FALLBACK_MARK in cmd
    assert cmd.startswith(f"cd {REPO_LEDGER} &&")
    assert "echo G0_OK" in cmd


def test_bare_pytest_without_chinese_is_hardened():
    cmd, fb = harden_g0_command("pytest tests -q", REPO_LEDGER)
    assert fb is False
    assert cmd == f"cd {REPO_LEDGER} && python3 -m pytest tests -q && echo G0_OK"
    assert lint_g0_command(cmd)


def test_bare_gradlew_hardened():
    cmd, fb = harden_g0_command("./scripts/x && gradlew assembleDebug",
                                "/Users/cherrot/kimi-mobile-app")
    assert fb is False
    assert "gradlew assembleDebug" not in cmd.replace("./gradlew", "")
    assert "&& ./gradlew assembleDebug" in cmd
    assert lint_g0_command(cmd)


# ---------- 事故 1：缺哨兵 ----------

def test_incident_missing_sentinel_appended():
    cmd, fb = harden_g0_command("cd /Users/cherrot/task-ledger && "
                                "python3 -m pytest tests -q", REPO_LEDGER)
    assert fb is False
    assert cmd.endswith("&& echo G0_OK")
    assert lint_g0_command(cmd)


def test_true_and_empty_fall_back():
    for raw in ("", "true", None):
        cmd, fb = harden_g0_command(raw, REPO_LEDGER)
        assert fb is True
        assert lint_g0_command(cmd)
        assert cmd.startswith(f"cd {REPO_LEDGER} &&")


# ---------- 事故 2：非代码仓任务 external ----------

def _build(sentence: str, d: dict) -> dict:
    _, contract = build_contract(d, sentence)
    return contract


def test_incident_external_task_marked():
    # repo 不在代码仓清单（如发版目录）→ delivery_kind=external
    c = _build("发布 rel-1.1.21 版本包", {
        "title": "发布 rel-1.1.21", "backend": "codex",
        "repo": "/Users/cherrot/releases", "prompt": "发版",
        "g0_command": "true"})
    assert c["delivery_kind"] == "external"
    assert c["g0_lint_fallback"] is True


def test_code_repo_task_not_external():
    c = _build("给账本修个 bug", {
        "title": "修 bug", "backend": "codex", "repo": REPO_LEDGER,
        "prompt": "修复", "g0_command": "python3 -m pytest tests -q"})
    assert "delivery_kind" not in c


def test_build_contract_g0_always_compliant():
    # 任意脏输入，落库合同的 g0_command 必须过 lint
    for raw in ("pytest tests/ -k realm_grant 或 true", "", "true",
                "cd /tmp && pytest -q"):
        c = _build("账本任务", {
            "title": "t", "backend": "codex", "repo": REPO_LEDGER,
            "prompt": "p", "g0_command": raw})
        assert lint_g0_command(c["g0_command"]), c["g0_command"]


# ---------- dispatch.py：external 跳过分支提交检测 ----------

def test_commit_delivery_external_skips_git():
    from ledger.dispatch import Dispatcher
    d = Dispatcher.__new__(Dispatcher)
    task = {"contract": json.dumps({"delivery_kind": "external"})}
    d.L = type("L", (), {"get_task": staticmethod(lambda _: task)})()
    notified = []
    d.notify = lambda m: notified.append(m)
    assert d._commit_delivery({"task_id": "t1", "attempt_id": "a1",
                               "host_id": "", "session_key": ""}) is True
    assert notified and "人工验收" in notified[0]
