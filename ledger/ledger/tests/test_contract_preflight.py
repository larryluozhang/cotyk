"""FIX-19 Dispatch Preflight Gate 测试：五起史实回归 + L0 自动修 + 拒单不入账
+ contract_infra_error 不烧预算。

运行：python3 ledger/tests/test_contract_preflight.py

事故编号（2026-11-15~18 同期五起"合同未经验证就生效"）：
- INC-20261115-PREFIX-DEPTH   allowed_paths 前缀少一层
- INC-20261115-G0-MISSING     g0 引用不存在的文件
- INC-20261115-ALLOWED-MISSING-TEST  allowed_paths 漏目录致 G1 误杀工人
- INC-20261115-HOST-REPO-MISMATCH    host-repo 跨机错配
- INC-20261115-G0-CD-MAIN-CLONE      g0 硬编码 cd 主克隆
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.core import PreflightRejected  # noqa
from ledger.contract_preflight import (  # noqa
    classify_gate_failure, extract_g0_path_candidates, run_preflight)
from ledger.gates import GateRunner  # noqa
from ledger.budget import RetryBudget  # noqa
from ledger.retry import RetryManager  # noqa

PASS = []


class FakeBridge:
    """最小会话桩（对齐 test_retry_e2_5，供 SessionAllocator inspect 不早退）。"""
    def __init__(self):
        self.n = 0
        self.sessions = {}

    def create_worktree_session(self, repo, dispatch_id):
        self.n += 1
        self.sessions[f"s{self.n}"] = dispatch_id
        return f"s{self.n}"

    def get_worktree(self, sid):
        return {"path": f"/wt{sid}", "branch": "b"}

    def session_info(self, sid):
        return {"busy": False, "updated_at": ""}

    def busy(self, sid):
        return False

    def send_prompt(self, sid, text, permission_mode="manual"):
        pass

    def find_by_dispatch_id(self, did):
        return None

    def abort(self, sid):
        pass

    def delete_session(self, sid):
        pass

    def last_text(self, sid, n=30):
        return ""


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def make_ssh(exists=(), repo_exists=True, listings=None):
    """假 ssh：test -d / 批量存在性探测 / ls 都可注入。"""
    exists = set(exists)
    listings = listings or {}

    def ssh(host, cmd):
        if cmd.startswith("test -d "):
            return (0, "") if repo_exists else (1, "no such dir")
        if "for p in" in cmd:
            out = []
            for m in cmd.split("for p in ", 1)[1].split(";")[0].split():
                p = m.strip("'")
                out.append(("OK " if p in exists else "MISS ") + p)
            return 0, "\n".join(out)
        if cmd.startswith("cd ") and "ls -1" in cmd:
            d = cmd.split("ls -1 '", 1)[1].split("'")[0]
            return 0, "\n".join(listings.get(d, []))
        if "find . -name '" in cmd:
            base = cmd.split("find . -name '", 1)[1].split("'")[0]
            hits = ["./" + e for e in exists if e.endswith("/" + base)]
            return 0, "\n".join(hits)
        if "app-server" in cmd:   # FIX-19b 工具链 smoke：app-server 回包正常
            return 0, '{"jsonrpc":"2.0","id":0,"result":{}}'
        if "--version" in cmd:    # claude/kimi CLI 版本可解析
            return 0, "cli 1.2.3"
        return 0, ""
    return ssh


BRIDGES = {"mac": {}, "mac:codex": {}, "mac:kimi": {}, "146": {}}
BASE = {"repo": "/r", "prompt": "干活", "backend": "codex", "host": "mac"}


def rejects(ssh, contract, expect_issue=None):
    r = run_preflight(dict(BASE, **contract), ssh=ssh, bridges=BRIDGES)
    assert not r.ok, f"应拒单: {r.summary()}"
    if expect_issue:
        assert any(expect_issue in i["message"] for i in r.issues), r.summary()
    return r


# ---------- 五起史实回归 ----------
def test_inc_prefix_depth():
    """INC-20261115-PREFIX-DEPTH：allowed_paths 前缀少一层 → L1 给相似候选。"""
    ssh = make_ssh(exists={"ledger/tests/test_preflight.py"},
                   listings={"tests": ["test_preflight.py"]})
    r = rejects(ssh, {"allowed_paths": ["tests/test_preflight.py"]},
                "前缀深度错列")
    s = r.issues[0]["suggestions"][0]
    assert s["candidates"] == ["ledger/tests/test_preflight.py"], s
    ok("INC-20261115-PREFIX-DEPTH 前缀少一层：拒单 + L1 候选 "
       + str(s["candidates"]))


def test_inc_g0_missing_file():
    """INC-20261115-G0-MISSING：g0 引用不存在文件 → 拒单。"""
    ssh = make_ssh(exists={"ledger/core.py"},
                   listings={"tests": ["test_core.py"]})
    assert extract_g0_path_candidates(
        "cd /r && python3 -m unittest tests.test_missing") == \
        ["tests/test_missing.py"]
    rejects(ssh, {"gates": ["G0"],
                  "g0_command": "python3 -m unittest tests.test_missing"},
            "g0 引用的文件")
    ok("INC-20261115-G0-MISSING g0 引用不存在文件：拒单 + L1 建议")


def test_inc_allowed_missing_dir_g1_misjudge():
    """INC-20261115-ALLOWED-MISSING-TEST：allowed_paths 漏目录 → G1 全越界
    且路径形如前缀拼错时判 contract_infra_error（不烧工人预算）。"""
    # 工人改了 ledger/test/foo.py，合同只允许 ledger/foo.py：前缀深度错列
    infra, sugg = classify_gate_failure(
        "G1", "改动越界: ['ledger/test/foo.py']", ["ledger/foo.py"])
    assert infra and sugg[0]["bad"] == "ledger/test/foo.py"
    # 真实越界（路径与 allowed 毫无相似）：保持 failed=工人失败，红线不碰
    infra2, _ = classify_gate_failure(
        "G1", "改动越界: ['docs/other/random.md']", ["ledger/foo.py"])
    assert not infra2
    ok("INC-20261115-ALLOWED-MISSING-TEST G1 前缀拼错改判 contract_infra_error，"
       "真实越界不受影响")


def test_inc_host_repo_mismatch():
    """INC-20261115-HOST-REPO-MISMATCH：repo 在指定 host 上不存在 → 拒单。"""
    ssh = make_ssh(repo_exists=False)
    r = rejects(ssh, {"allowed_paths": []}, "跨机错配")
    assert r.checks["repo_exists"] is False
    ok("INC-20261115-HOST-REPO-MISMATCH host-repo 错配：拒单")


def test_inc_g0_cd_main_clone_l0():
    """INC-20261115-G0-CD-MAIN-CLONE：g0 硬编码 cd 主克隆 + allowed 绝对路径
    → L0 自动修后通过。"""
    ssh = make_ssh(exists={"ledger/foo.py"})
    r = run_preflight(dict(
        BASE, gates=["G0"],
        g0_command="cd /Users/cherrot/task-ledger && python3 ledger/foo.py",
        allowed_paths=["/Users/cherrot/task-ledger/ledger/foo.py"]),
        ssh=ssh, bridges=BRIDGES, repo_root="/Users/cherrot/task-ledger")
    assert r.ok, r.summary()
    assert r.contract["g0_command"] == "python3 ledger/foo.py"
    assert r.contract["allowed_paths"] == ["ledger/foo.py"]
    assert len(r.l0_notes) == 2
    ok("INC-20261115-G0-CD-MAIN-CLONE L0 自动修：剥 cd 前缀 + 路径相对化")


def test_hash_mismatch_rejected():
    """⑤ 合同 hash 与内容不一致 → invalid（verify_contract_hash）。"""
    from ledger.contract_preflight import contract_hash, verify_contract_hash
    text = json.dumps({"a": 1}, ensure_ascii=False)
    assert verify_contract_hash(text, contract_hash(text))
    assert not verify_contract_hash(text + " ", contract_hash(text))
    ok("合同 hash 校验：内容一致才 sealed")


# ---------- gates → contract_infra_error 闭环 ----------
class _PlainAllocator:
    """测试假 allocator：guarded 转换退化为裸 transition（reject-feedback-01
    之后 retry/gates 依赖；单测无 scheduler 租约）。"""
    def __init__(self, ledger):
        self.L = ledger
    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)
    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, to, **kw)


class _FakeWtBridge:
    """夹具 bridge：get_worktree 返回真 git repo（evidence_chain git_source）。"""
    def __init__(self, wt_path):
        self._wt_path = wt_path
    def get_worktree(self, sid):
        return {"path": self._wt_path}
    def session_meta(self, sid):
        return {}


def _make_git_wt() -> str:
    import subprocess as _sp
    wt = Path(tempfile.mkdtemp(prefix="preflight-wt-"))
    _sp.run(["git", "init", "-q"], cwd=wt, check=True)
    _sp.run(["git", "-C", str(wt), "commit", "-q", "--allow-empty",
             "-m", "init"], check=True)
    return str(wt)


def mk_reviewing(L, contract):
    t = L.create_task("T", json.dumps(contract), force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='mac',"
                   " status='completed', version=3, workspace_id='ws1'"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="dispatcher")
    return t, aid


def test_gate_infra_error_artifacts():
    """G0 infra 失败 → validation 带 failure_class + 任务附 L1 建议 artifact。"""
    tmp = Path(tempfile.mkdtemp(prefix="preflight-gates-"))
    L = Ledger(tmp / "ledger.db")
    from ledger.config import WORKTREE_DIR
    ws = WORKTREE_DIR / "ws1"
    ws.mkdir(parents=True, exist_ok=True)   # resolve_wt_path 需要目录存在

    def ssh(host, cmd):
        if "rev-parse" in cmd:
            return 0, "shaHEAD\n"
        if "test_missing" in cmd:
            return 1, ("python3: can't open file "
                       "'tests/test_missing.py': No such file or directory")
        return 0, ""
    try:
        import os
        wt = _make_git_wt()
        dr = tmp / "delivery_reports"
        dr.mkdir(exist_ok=True)
        (dr / "s1.1.json").write_text('{"status":"ok"}', encoding="utf-8")
        os.environ["LEDGER_DELIVERY_REPORTS_DIR"] = str(dr)
        g = GateRunner(L, {"mac": _FakeWtBridge(wt)},
                       notify=lambda t: None, ssh_runner=ssh)
        g.session_allocator = _PlainAllocator(L)
        c = dict(BASE, gates=["G0"], g0_command="python3 tests/test_missing.py")
        t, aid = mk_reviewing(L, c)
        g.tick()
        assert L.get_task(t)["status"] == "changes_requested"
        v = L.conn.execute(
            "SELECT evidence_json FROM validations WHERE gate='G0'").fetchone()
        ev = json.loads(v["evidence_json"])
        assert ev["failure_class"] == "contract_infra_error"
        marker = L.conn.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE task_id=? AND"
            " kind='contract_infra_error'", (t,)).fetchone()["c"]
        sugg = L.conn.execute(
            "SELECT meta_json FROM artifacts WHERE task_id=? AND"
            " kind='contract_fix_suggestion'", (t,)).fetchone()
        assert marker == 1 and sugg is not None
        meta = json.loads(sugg["meta_json"])
        assert meta["field"] == "g0_command"
        ok("G0 infra 失败：改判 contract_infra_error + L1 建议 artifact 入账")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_infra_error_does_not_burn_budget():
    """contract_infra_error：reworks 计数豁免 + retry 预算豁免（对照烧掉）。"""
    tmp = Path(tempfile.mkdtemp(prefix="preflight-budget-"))
    L = Ledger(tmp / "ledger.db")
    try:
        budget = RetryBudget(L.conn, daily_usd=0.0)   # 预算必然耗尽
        contract = dict(BASE, max_reworks=1)

        def mk(task, n):
            for st in ("pending", "dispatched"):
                L.transition_task(task, st, actor_type="planner")
            a0 = L.create_attempt(task, dispatch_id=f"{task}:a0")
            L.transition_attempt(a0, "stale", actor_type="test")
            for i in range(n):
                a = L.create_attempt(task, dispatch_id=f"{task}:a{i+1}",
                                     supersedes_attempt_id=a0)
                L.transition_attempt(a, "stale", actor_type="test")
            for st in ("running", "reviewing"):
                L.transition_task(task, st, actor_type="planner")
            L.transition_task(task, "changes_requested", actor_type="dispatcher")

        # 对照组：无 infra 标记 → reworks 耗尽转 blocked
        t1 = L.create_task("对照", json.dumps(contract))
        mk(t1, 1)     # reworks=1 == max_reworks
        r1 = RetryManager(L, {"mac": FakeBridge()}, notify=lambda x: None,
                          budget=budget, session_allocator=_PlainAllocator(L))
        r1._maybe_rework(t1, json.dumps(contract))
        assert L.get_task(t1)["status"] == "blocked", L.get_task(t1)["status"]

        # 实验组：同状态 + 最新 attempt 带 contract_infra_error 标记 → 豁免放行
        t2 = L.create_task("豁免", json.dumps(contract))
        mk(t2, 1)
        latest = L.latest_attempt(t2)
        L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
            " uri, meta_json, created_at) VALUES ('m1',?,?,"
            "'contract_infra_error','','{}','2026-01-01')", (t2, latest["attempt_id"]))
        r2 = RetryManager(L, {"mac": FakeBridge()}, notify=lambda x: None,
                          budget=budget, session_allocator=_PlainAllocator(L))
        r2._maybe_rework(t2, json.dumps(contract))
        assert L.get_task(t2)["status"] == "dispatched", L.get_task(t2)["status"]
        ok("contract_infra_error：reworks 计数与 retry 预算双豁免（对照烧掉）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 入口硬闸（ledger/core，零脚本改动） ----------
def test_entry_gate_reject_no_task():
    """LEDGER_CONTRACT_PREFLIGHT=1：preflight 拒单 → PreflightRejected，
    tasks/dispatch_contracts 零行（不入账不建任务）。"""
    tmp = Path(tempfile.mkdtemp(prefix="preflight-gate-"))
    os.environ["LEDGER_CONTRACT_PREFLIGHT"] = "1"
    try:
        L = Ledger(tmp / "ledger.db")
        try:
            L.create_task("t", json.dumps(dict(BASE)))
            raise AssertionError("应 PreflightRejected")
        except PreflightRejected as e:
            assert "拒单" in e.summary
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM tasks").fetchone()["c"] == 0
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM dispatch_contracts").fetchone()["c"] == 0
        L.close()
        ok("入口硬闸拒单不入账：PreflightRejected，tasks/dispatch_contracts 零行")
    finally:
        os.environ.pop("LEDGER_CONTRACT_PREFLIGHT", None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_entry_gate_skip_draft_and_seal():
    """skip_preflight=true → 入账但 Draft 未 sealed + 审计事件；
    正常过闸 → dispatch_contracts sealed=valid。"""
    tmp = Path(tempfile.mkdtemp(prefix="preflight-gate2-"))
    os.environ["LEDGER_CONTRACT_PREFLIGHT"] = "1"
    try:
        L = Ledger(tmp / "ledger.db")
        t1 = L.create_task("豁免", json.dumps(
            dict(BASE, skip_preflight=True), ensure_ascii=False))
        row = L.conn.execute(
            "SELECT sealed, validation_status FROM dispatch_contracts"
            " WHERE task_id=?", (t1,)).fetchone()
        assert row["sealed"] == 0 and row["validation_status"] == "draft"
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE"
            " event_type='contract.preflight_skipped'").fetchone()["c"] == 1
        # 正常合同过闸（真桥表含 mac；假 ssh 让 repo 探测过）
        import ledger.contract_preflight as cp
        orig = cp.default_ssh
        def fake_ssh(host, cmd):     # 过闸桩：探测/smoke 全答好
            if "app-server" in cmd:
                return 0, '{"jsonrpc":"2.0","id":0,"result":{}}'
            if "--version" in cmd:
                return 0, "cli 1.2.3"
            return 0, ""
        cp.default_ssh = fake_ssh
        try:
            t2 = L.create_task("过闸", json.dumps(dict(BASE), ensure_ascii=False))
        finally:
            cp.default_ssh = orig
        row2 = L.conn.execute(
            "SELECT sealed, validation_status FROM dispatch_contracts"
            " WHERE task_id=?", (t2,)).fetchone()
        assert row2["sealed"] == 1 and row2["validation_status"] == "valid"
        # env 未启用 → 原样放行（既有测试/内部链路零影响）
        os.environ.pop("LEDGER_CONTRACT_PREFLIGHT", None)
        t3 = L.create_task("未启用", json.dumps(dict(BASE)))
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM dispatch_contracts WHERE task_id=?",
            (t3,)).fetchone()["c"] == 0
        L.close()
        ok("入口硬闸：skip→Draft+审计 / 过闸→sealed / env 关闭零影响")
    finally:
        os.environ.pop("LEDGER_CONTRACT_PREFLIGHT", None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_adopt_creates_revision():
    """采纳 L1 建议：新 Revision sealed 合同 + 任务回 pending（重跑门禁）。"""
    from ledger.contract_preflight import adopt_artifact, latest_revision
    tmp = Path(tempfile.mkdtemp(prefix="preflight-adopt-"))
    L = Ledger(tmp / "ledger.db")
    try:
        t = L.create_task("T", json.dumps(dict(
            BASE, allowed_paths=["tests/test_preflight.py"])))
        L.transition_task(t, "pending", actor_type="planner")
        from ledger.contract_preflight import register_contract
        register_contract(L.conn, t, dict(BASE), revision=1, sealed=True,
                          validation_status="valid")
        for st in ("dispatched", "running", "reviewing"):
            L.transition_task(t, st, actor_type="planner")
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, kind, uri,"
            " meta_json, created_at) VALUES ('a1', ?,"
            " 'contract_fix_suggestion', '', ?, '2026-01-01')",
            (t, json.dumps({"field": "allowed_paths", "adopted": 0,
                            "suggestions": [{"bad": "tests/test_preflight.py",
                                             "candidates":
                                                 ["ledger/tests/test_preflight.py"]}]},
                           ensure_ascii=False)))
        # 采纳时 preflight 用假 ssh：新路径存在
        ssh = make_ssh(exists={"ledger/tests/test_preflight.py"})
        res = adopt_artifact(L.conn, "a1", preflight_ssh=ssh)
        assert res["ok"], res
        assert res["revision"] == 2 and latest_revision(L.conn, t) == 2
        c = json.loads(L.get_task(t)["contract"])
        assert c["allowed_paths"] == ["ledger/tests/test_preflight.py"]
        row = L.conn.execute(
            "SELECT sealed, revision FROM dispatch_contracts"
            " WHERE task_id=? ORDER BY revision DESC LIMIT 1", (t,)).fetchone()
        assert row["sealed"] == 1 and row["revision"] == 2
        assert L.get_task(t)["status"] == "pending"
        # inbox 卡：采纳后不再出现
        from ledger.contract_preflight import inbox_contract_suggestions
        assert inbox_contract_suggestions(L.conn) == []
        ok("采纳修正：Revision 2 sealed + 任务回 pending + inbox 卡清除")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_inc_prefix_depth()
    test_inc_g0_missing_file()
    test_inc_allowed_missing_dir_g1_misjudge()
    test_inc_host_repo_mismatch()
    test_inc_g0_cd_main_clone_l0()
    test_hash_mismatch_rejected()
    test_gate_infra_error_artifacts()
    test_infra_error_does_not_burn_budget()
    test_entry_gate_reject_no_task()
    test_entry_gate_skip_draft_and_seal()
    test_adopt_creates_revision()
    print(f"\nFIX-19 contract preflight 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
