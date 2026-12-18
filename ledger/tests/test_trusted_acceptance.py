"""G-accept 可信 Acceptance 门禁验收测试。

2026-12-19 评审结论（d15b01b9/a44a591）：G0/G1 只证明"测试断言还在"，
工人仍可改自己 worktree 里的测试让断言消失。G-accept 把验收测试文件放在
账本控制面仓库 trusted_acceptance/（worker 不可写），注入到 worktree 受控
位置执行后再清理，并用合同固定 sha256 校验防篡改。

本文件覆盖：normalize_tests 合法性 / verify_pinned 篡改检测 / G-accept
门禁整链（通过、断言红、控制面篡改、注入清理）/ G1 对注入路径的豁免。
"""
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import Ledger
from ledger import trusted_acceptance as ta_mod
from ledger.gates import GateRunner

BASE = {"repo": "/r", "prompt": "干活", "host": "h", "target_branch": "main"}
CONTENT = "def test_ok():\n    assert True\n"


class _FakeWtBridge:
    """仅提供 get_worktree 解析（gate runner 经它拿到 worktree 路径）。"""

    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "ta"}


class _PlainAllocator:
    """测试假 allocator：guarded 转换退化为裸 transition_task。"""

    def __init__(self, ledger):
        self.L = ledger

    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)

    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, to, **kw)


def _mk_reviewing(L: Ledger, contract: dict):
    t = L.create_task("T", json.dumps(contract), force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed', version=3, workspace_id='ws1'"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="dispatcher")
    return t, aid


def _runner(tmp_path, ssh):
    L = Ledger(Path(tmp_path) / "ledger.db")
    g = GateRunner(L, {"h": _FakeWtBridge()},
                   notify=lambda *_: None, ssh_runner=ssh)
    g.session_allocator = _PlainAllocator(L)
    return g


def _control_plane(tmp_path):
    """建临时控制面目录 + 一个可信测试文件，返回 (dir, sha256)。"""
    cdir = Path(tmp_path) / "ta_control"
    (cdir / "trusted_acceptance").mkdir(parents=True)
    f = cdir / "trusted_acceptance" / "accept_test.py"
    f.write_text(CONTENT)
    sha = hashlib.sha256(CONTENT.encode()).hexdigest()
    return cdir, sha


def _accepted_contract(sha, command=None):
    return {
        "acceptance_tests": [
            {"name": "acc1", "file": "trusted_acceptance/accept_test.py",
             "sha256": sha,
             "command": command or "python3 -m pytest {test_path} -q"},
        ],
    }


def _delivery_report(tmp_path):
    dr = Path(tmp_path) / "delivery_reports"
    dr.mkdir(exist_ok=True)
    (dr / "s1.1.json").write_text('{"report": "完成验收测试修复"}')


# ---------- 模块级纯函数 ----------

def test_normalize_tests_rejects_traversal():
    with pytest.raises(ValueError):
        ta_mod.normalize_tests({"acceptance_tests": [
            {"name": "a", "file": "../../etc/passwd",
             "sha256": "a" * 64, "command": "x {test_path}"}]})
    # 缺少 {test_path} 占位符
    with pytest.raises(ValueError):
        ta_mod.normalize_tests({"acceptance_tests": [
            {"name": "a", "file": "trusted_acceptance/x.py",
             "sha256": "a" * 64, "command": "pytest"}]})
    # 合法项通过
    ok = ta_mod.normalize_tests({"acceptance_tests": [
        {"name": "a", "file": "trusted_acceptance/x.py",
         "sha256": "a" * 64, "command": "pytest {test_path}"}]})
    assert ok[0]["name"] == "a"


def test_verify_pinned_detects_mismatch(tmp_path):
    cdir, sha = _control_plane(tmp_path)
    good = ta_mod.verify_pinned(cdir, [{
        "name": "a", "file": "trusted_acceptance/accept_test.py",
        "sha256": sha}])
    assert good == []
    bad = ta_mod.verify_pinned(cdir, [{
        "name": "a", "file": "trusted_acceptance/accept_test.py",
        "sha256": "b" * 64}])
    assert bad and bad[0]["name"] == "a" and bad[0]["reason"].startswith("sha256_mismatch")
    missing = ta_mod.verify_pinned(cdir, [{
        "name": "a", "file": "trusted_acceptance/nope.py",
        "sha256": "b" * 64}])
    assert missing and missing[0]["reason"] == "file_not_found"


# ---------- G-accept 门禁整链 ----------

def test_g_accept_passes_when_trusted_test_green(tmp_path, monkeypatch):
    cdir, sha = _control_plane(tmp_path)
    monkeypatch.setattr(ta_mod, "ledger_root", lambda: cdir)
    ran = []

    def ssh(host, cmd):
        ran.append(cmd)
        if "rev-parse" in cmd:
            return 0, "shaHEAD\n"
        return 0, "OK\nRan 1 tests"

    g = _runner(tmp_path, ssh)
    c = dict(BASE, gates=["G-accept"], **_accepted_contract(sha))
    t, _ = _mk_reviewing(g.L, c)
    g.tick()
    assert g.L.get_task(t)["status"] == "awaiting_merge"
    row = g.L.conn.execute(
        "SELECT status FROM validations WHERE gate='G-accept'").fetchone()
    assert row["status"] == "passed"


def test_g_accept_fails_when_test_red(tmp_path, monkeypatch):
    cdir, sha = _control_plane(tmp_path)
    monkeypatch.setattr(ta_mod, "ledger_root", lambda: cdir)
    _delivery_report(tmp_path)

    def ssh(host, cmd):
        if "rev-parse" in cmd:
            return 0, "shaHEAD\n"
        # 仅真实测试执行命令（cd <wt> && pytest ...）返回红；注入 mkdir/echo 返回 0
        if "&& python3 -m pytest" in cmd:
            return 1, "FAILED tests/accept_test.py::test_ok - AssertionError"
        return 0, "ok"

    g = _runner(tmp_path, ssh)
    c = dict(BASE, gates=["G-accept"], **_accepted_contract(sha))
    t, _ = _mk_reviewing(g.L, c)
    g.tick()
    assert g.L.get_task(t)["status"] == "changes_requested"
    row = g.L.conn.execute(
        "SELECT status, evidence_json FROM validations WHERE gate='G-accept'").fetchone()
    assert row["status"] == "failed"
    ev = json.loads(row["evidence_json"] or "{}")
    assert ev.get("failure_class") == "acceptance_failed"
    assert ev.get("failure_domain") == "WORKER"
    assert "G-accept 失败" in ev.get("output_tail", "")


def test_g_accept_detects_tampered_control_plane_test(tmp_path, monkeypatch):
    cdir, sha = _control_plane(tmp_path)
    # 篡改控制面文件后 pin 不再匹配
    (cdir / "trusted_acceptance" / "accept_test.py").write_text("def tampered():\n    pass\n")
    monkeypatch.setattr(ta_mod, "ledger_root", lambda: cdir)
    _delivery_report(tmp_path)

    def ssh(host, cmd):
        if "rev-parse" in cmd:
            return 0, "shaHEAD\n"
        return 0, "ok"

    g = _runner(tmp_path, ssh)
    c = dict(BASE, gates=["G-accept"], **_accepted_contract(sha))
    t, _ = _mk_reviewing(g.L, c)
    g.tick()
    assert g.L.get_task(t)["status"] == "changes_requested"
    row = g.L.conn.execute(
        "SELECT status, evidence_json FROM validations WHERE gate='G-accept'").fetchone()
    assert row["status"] == "failed"
    assert "TRUSTED_TEST_TAMPERED" in json.loads(row["evidence_json"] or "{}")["output_tail"]


def test_g_accept_cleans_injected_dir(tmp_path, monkeypatch):
    cdir, sha = _control_plane(tmp_path)
    monkeypatch.setattr(ta_mod, "ledger_root", lambda: cdir)
    ran = []

    def ssh(host, cmd):
        ran.append(cmd)
        if "rev-parse" in cmd:
            return 0, "shaHEAD\n"
        return 0, "OK"

    g = _runner(tmp_path, ssh)
    c = dict(BASE, gates=["G-accept"], **_accepted_contract(sha))
    t, _ = _mk_reviewing(g.L, c)
    g.tick()
    assert any("rm -rf /wt/.trusted_acceptance" in x for x in ran), \
        "G-accept 必须清理注入目录 .trusted_acceptance"


# ---------- G1 对注入路径的豁免 ----------

def test_g1_ignores_trusted_acceptance_injected_paths():
    def ssh(host, cmd):
        return 0, ".trusted_acceptance/acc1/accept_test.py\n" + \
                 ".trusted_acceptance\n" + "ledger/app.py\n"

    g = GateRunner(None, {}, notify=lambda *_: None, ssh_runner=ssh,
                   session_allocator=_PlainAllocator(None))
    contract = {"host": "h", "allowed_paths": ["ledger/"],
                "target_branch": "main"}
    rc, out = g._g1(None, "/wt", contract)
    # .trusted_acceptance/ 注入路径被豁免，不判越界；ledger/app.py 在 allowed 内
    assert rc == 0, out
    assert "paths ok" in out
    assert "改动越界" not in out
