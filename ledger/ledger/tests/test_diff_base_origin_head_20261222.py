"""G1 基线解析：合同分支名不存在时回退 origin/HEAD（2026-12-22 实证）。

事故：合同写 `branch_base=main`，而 unwalled-api 仓只有 `che`。G1 的
`_diff_cmd` 只认 `origin/main` / 本地 `main`，两个都解析不到 → 直接
`diff_base_unresolvable: origin/main` + rc=2 → G1 error。门禁跑在 reviewing
阶段（早于合并阶段的纠偏），所以合同还没被修正，MR 永远过不了 G1。

验收：
- 合同分支存在 → 用它（快路径不变）；
- 合同分支不存在、仓库有 origin/HEAD → 用 origin/HEAD 取基线并成功；
- 三者都取不到 → 仍然 rc=2 显式失败（绝不回落 HEAD = fail-open）。

运行：cd task-ledger && python3 -m pytest \
      ledger/tests/test_diff_base_origin_head_20261222.py -q
"""
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger.gates import GateRunner  # noqa: E402


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True)
    assert p.returncode == 0, f"git {args}: {p.stderr}"
    return p.stdout.strip()


@pytest.fixture()
def repo_with_che():
    """远端默认分支是 che、没有 main 的仓；当前分支带着一个新提交。"""
    tmp = Path(tempfile.mkdtemp(prefix="diffbase-"))
    origin = tmp / "origin.git"
    work = tmp / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    git(work, "config", "user.email", "t@t")
    git(work, "config", "user.name", "t")
    git(work, "checkout", "-qb", "che")
    (work / "base.txt").write_text("base")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c0")
    git(work, "push", "-q", "origin", "che")
    subprocess.run(["git", "-C", str(origin), "symbolic-ref", "HEAD",
                    "refs/heads/che"], check=True)
    (work / "feature.txt").write_text("new")
    git(work, "add", ".")
    git(work, "commit", "-qm", "feature")
    subprocess.run(["git", "-C", str(work), "fetch", "-q", "origin"],
                   check=True)
    return work


def _run(cmd):
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def test_contract_branch_missing_falls_back_to_origin_head(repo_with_che):
    """合同说 main、仓里只有 che → 用 origin/HEAD 取基线，G1 不 error。"""
    cmd = GateRunner._diff_cmd(str(repo_with_che), names_only=True,
                               target_branch="main")
    rc, out = _run(cmd)
    assert rc == 0, f"应能回退到 origin/HEAD 取基线，实际: {out}"
    assert "feature.txt" in out


def test_existing_branch_still_used(repo_with_che):
    """合同分支在仓里存在时仍按它取基线（快路径不变）。"""
    cmd = GateRunner._diff_cmd(str(repo_with_che), names_only=True,
                               target_branch="che")
    rc, out = _run(cmd)
    assert rc == 0, out
    assert "feature.txt" in out


def test_unresolvable_still_fails_explicitly(tmp_path):
    """连 origin/HEAD 都没有 → rc=2 显式失败，绝不回落 HEAD（fail-open）。"""
    repo = tmp_path / "empty"
    # 本地分支刻意命名为 legacy：合同写 main、无远端、也没有 origin/HEAD
    subprocess.run(["git", "init", "-q", "-b", "legacy", str(repo)], check=True)
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "c0")
    cmd = GateRunner._diff_cmd(str(repo), names_only=True,
                               target_branch="main")
    rc, out = _run(cmd)
    assert rc == 2, f"基线解析不到必须显式失败，实际 rc={rc}: {out}"
    assert "diff_base_unresolvable" in out
