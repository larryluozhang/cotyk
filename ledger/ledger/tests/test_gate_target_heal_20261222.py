"""门禁层目标分支纠偏 + 合同回写（2026-12-22 实证）。

事故第二层：merge_gate 的纠偏只在合并阶段生效，而 G1 通过后**建 MR 时**
按合同旧值写 `target_branch=main`（MR d55cce45 实证），G1 自身还要靠
`origin/HEAD` 兜底才拿到基线。结果：纠偏救不了门禁，门禁每轮又产出
新的 main 目标 MR。

验收：
- 合同声明分支在远端不存在 → 用远端默认分支，并写回任务合同；
- 合同声明分支存在 → 原样返回，不写合同；
- 探测不可用（ssh 失败/目录不在）→ 沿用合同声明值；
- 探测按 (host, repo, declared) 缓存，同一实例不重复 ssh。

运行：cd task-ledger && python3 -m pytest \
      ledger/tests/test_gate_target_heal_20261222.py -q
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import Ledger  # noqa: E402
from ledger.gates import GateRunner  # noqa: E402

SYMREF_CHE = ("ref: refs/heads/che\tHEAD\n"
              "06b8c92af40b56b09a8c7e6cc3ee2c316a43d82c\tHEAD\n")


def _ssh_factory(existing_refs, ok=True, calls=None):
    def ssh(host, cmd):
        if calls is not None:
            calls.append(cmd)
        if not ok:
            return 255, "ssh: connect to host mac port 22: Connection timed out"
        if "ls-remote" not in cmd:
            return 0, ""
        out = SYMREF_CHE if "--symref" in cmd else ""
        for ref in existing_refs:
            if f"refs/heads/{ref}" in cmd:
                out += f"deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\trefs/heads/{ref}\n"
        return 0, out
    return ssh


@pytest.fixture()
def env():
    tmp = Path(tempfile.mkdtemp(prefix="gateheal-"))
    L = Ledger(tmp / "ledger.db")
    tid = L.create_task("T", json.dumps({
        "repo": "/r", "host": "mac", "prompt": "p",
        "branch_base": "main", "allowed_paths": ["./"]}))
    yield L, tid
    L.close()
    shutil.rmtree(tmp, ignore_errors=True)


def _contract(L, tid):
    return json.loads(L.get_task(tid)["contract"])


def test_declared_missing_heals_and_updates_contract(env):
    L, tid = env
    g = GateRunner(L, {}, notify=lambda _m: None,
                   ssh_runner=_ssh_factory({"che"}))
    contract = dict(_contract(L, tid), _task_id=tid)
    assert g._contract_target(contract, "mac", "/r") == "che"
    assert _contract(L, tid)["branch_base"] == "che", "纠偏必须写回合同"


def test_declared_exists_is_kept(env):
    L, tid = env
    g = GateRunner(L, {}, notify=lambda _m: None,
                   ssh_runner=_ssh_factory({"main", "che"}))
    contract = dict(_contract(L, tid), _task_id=tid)
    assert g._contract_target(contract, "mac", "/r") == "main"
    assert _contract(L, tid)["branch_base"] == "main", "分支存在时不得改动合同"


def test_probe_unusable_keeps_declared(env):
    L, tid = env
    g = GateRunner(L, {}, notify=lambda _m: None,
                   ssh_runner=_ssh_factory(set(), ok=False))
    contract = dict(_contract(L, tid), _task_id=tid)
    assert g._contract_target(contract, "mac", "/r") == "main"
    assert _contract(L, tid)["branch_base"] == "main"


def test_probe_cached_per_repo(env):
    L, tid = env
    calls = []
    g = GateRunner(L, {}, notify=lambda _m: None,
                   ssh_runner=_ssh_factory({"che"}, calls=calls))
    contract = dict(_contract(L, tid), _task_id=tid)
    for _ in range(3):
        g._contract_target(contract, "mac", "/r")
    assert len(calls) == 1, f"同一 (host,repo,declared) 应只探测一次: {calls}"
