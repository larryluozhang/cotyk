# -*- coding: utf-8 -*-
"""HOTFIX-SOP 工具单测：scripts/hotfix_register.py 的 register/check 两路径。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("register_base")

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "hotfix_register.py"


def run_cli(args, cwd, env_extra=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, cwd=cwd, env=env, timeout=60,
    )


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, cwd=cwd, timeout=60,
    )


@pytest.fixture()
def sandbox(tmp_path):
    """独立 git 沙盒：一个直推 commit（走 main）+ 一个 candidate 分支并入（走管道）。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-b", "main"], ["config", "user.email", "t@t"],
                 ["config", "user.name", "t"]):
        assert git(repo, *args).returncode == 0
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "checkout", "-b", "origin/main")

    # 管道内交付：candidate 分支两个 commit 后 merge 进 main
    git(repo, "checkout", "-b", "candidate/abcd1234")
    (repo / "piped.txt").write_text("piped\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "PIPED-1：走管道的修复")
    (repo / "piped2.txt").write_text("piped2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "PIPED-2：同分支第二修复")
    piped_tip = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "main")
    git(repo, "merge", "--no-ff", "-m", "merge candidate/abcd1234", "candidate/abcd1234")

    # 直推热修：直接在 main 上提交
    (repo / "hotfix.txt").write_text("hotfix\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "FIX-DIRECT-1：直推热修（未登记）")
    direct_sha = git(repo, "rev-parse", "HEAD").stdout.strip()

    # 第二个直推热修（供 register 用）
    (repo / "hotfix2.txt").write_text("hotfix2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "FIX-DIRECT-2：直推热修（将登记）")
    direct2_sha = git(repo, "rev-parse", "HEAD").stdout.strip()

    # 把 main 备份成 origin/main 引用（check 硬编码查 origin/main）
    git(repo, "update-ref", "refs/remotes/origin/main", direct2_sha)
    base_sha = git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.strip()

    # 与真实仓库时间分布不同：沙盒 commit 都是"现在"，--days 覆盖即可
    return {
        "repo": repo, "log": repo / "data" / "hotfixes.log",
        "direct_sha": direct_sha, "direct2_sha": direct2_sha,
        "piped_tip": piped_tip, "base_sha": base_sha,
    }


@pytest.fixture(autouse=True)
def register_base(sandbox):
    """沙盒的 base commit 视为历史存量，预登记避免在每个 check 测试里误报。"""
    env = {"HOTFIX_REPO_ROOT": str(sandbox["repo"])}
    r = run_cli(["register", "task-ledger", sandbox["base_sha"],
                 "--verify-server", "n/a（沙盒基线）",
                 "--verify-client", "n/a（沙盒基线）"],
                cwd=sandbox["repo"], env_extra=env)
    assert r.returncode == 0, r.stderr


# ---------- register 路径 ----------

def test_register_appends_jsonl(sandbox):
    r = run_cli([
        "register", "task-ledger", sandbox["direct_sha"][:8],
        "--verify-server", "curl -sf localhost:8000/api/v1/health",
        "--verify-client", "浏览器打开 /admin/registry/bridges 渲染出桥列表",
    ], cwd=sandbox["repo"], env_extra={"HOTFIX_REPO_ROOT": str(sandbox["repo"])})
    assert r.returncode == 0, r.stderr
    lines = sandbox["log"].read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2  # 含 register_base 预登记的基线
    e = json.loads(lines[1])
    assert e["repo"] == "task-ledger"
    assert e["commit"] == sandbox["direct_sha"]  # 短 sha 被解析为完整 sha
    assert "curl" in e["verify_server"]
    assert "bridges" in e["verify_client"]
    assert e["ts"]


def test_register_requires_both_verifies(sandbox):
    log_before = sandbox["log"].read_text(encoding="utf-8") if sandbox["log"].exists() else None
    r = run_cli(["register", "task-ledger", sandbox["direct_sha"]],
                cwd=sandbox["repo"],
                env_extra={"HOTFIX_REPO_ROOT": str(sandbox["repo"])})
    assert r.returncode == 2
    log_after = sandbox["log"].read_text(encoding="utf-8") if sandbox["log"].exists() else None
    assert log_after == log_before  # 校验失败的 register 不得污染日志


def test_register_is_idempotent_and_updates(sandbox):
    env = {"HOTFIX_REPO_ROOT": str(sandbox["repo"])}
    run_cli(["register", "task-ledger", sandbox["direct_sha"][:8],
             "--verify-server", "v1-server", "--verify-client", "v1-client"],
            cwd=sandbox["repo"], env_extra=env)
    r = run_cli(["register", "task-ledger", sandbox["direct_sha"][:8],
                 "--verify-server", "v2-server", "--verify-client", "v1-client"],
                cwd=sandbox["repo"], env_extra=env)
    assert r.returncode == 0
    lines = sandbox["log"].read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2  # 幂等：含基线仍只有基线+本条
    e = json.loads(lines[1])
    assert e["verify_server"] == "v2-server"
    assert e["re_registered"] is True


# ---------- check 路径 ----------

def test_check_flags_unregistered(sandbox):
    r = run_cli(["check", "--repo", "task-ledger", "--days", "30"],
                cwd=sandbox["repo"],
                env_extra={"HOTFIX_REPO_ROOT": str(sandbox["repo"])})
    assert r.returncode == 1
    out = r.stdout
    assert "FIX-DIRECT-1" in out and "FIX-DIRECT-2" in out
    assert "PIPED-1" not in out and "PIPED-2" not in out  # 管道内交付不算直推热修
    assert "merge candidate" not in out


def test_check_passes_after_register(sandbox):
    env = {"HOTFIX_REPO_ROOT": str(sandbox["repo"])}
    for sha, name in ((sandbox["direct_sha"], "FIX-DIRECT-1"),
                      (sandbox["direct2_sha"], "FIX-DIRECT-2")):
        r = run_cli(["register", "task-ledger", sha,
                     "--verify-server", f"curl -sf /health  # {name}",
                     "--verify-client", f"页面渲染检查  # {name}"],
                    cwd=sandbox["repo"], env_extra=env)
        assert r.returncode == 0, r.stderr
    r = run_cli(["check", "--repo", "task-ledger", "--days", "30"],
                cwd=sandbox["repo"], env_extra=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "未发现未登记" in r.stdout


def test_check_other_repo_sees_no_local_commits(sandbox):
    """换仓名过滤后，登记按仓名隔离——别的仓的登记消不掉本仓直推。"""
    env = {"HOTFIX_REPO_ROOT": str(sandbox["repo"])}
    run_cli(["register", "别的仓", sandbox["direct_sha"],
             "--verify-server", "s", "--verify-client", "c"],
            cwd=sandbox["repo"], env_extra=env)
    r = run_cli(["check", "--repo", "task-ledger", "--days", "30"],
                cwd=sandbox["repo"], env_extra=env)
    assert r.returncode == 1
    assert "FIX-DIRECT-1" in r.stdout


# ---------- list 路径（顺带覆盖） ----------

def test_list_outputs_entries(sandbox):
    env = {"HOTFIX_REPO_ROOT": str(sandbox["repo"])}
    run_cli(["register", "task-ledger", sandbox["direct_sha"],
             "--verify-server", "s", "--verify-client", "c"],
            cwd=sandbox["repo"], env_extra=env)
    r = run_cli(["list"], cwd=sandbox["repo"], env_extra=env)
    assert r.returncode == 0
    assert sandbox["direct_sha"][:8] in r.stdout
    assert sandbox["base_sha"][:8] in r.stdout  # register_base 预登记的基线也列出
