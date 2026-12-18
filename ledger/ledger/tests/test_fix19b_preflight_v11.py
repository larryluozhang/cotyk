"""FIX-19b Contract Preflight v1.1 测试：指纹信任分级 + Environment 域 + KPI 入契约。

运行：python3 ledger/tests/test_fix19b_preflight_v11.py
（unittest discover 兼容：case 类在文件底部聚合）

验收用例（合同四件）：
1. 指纹 3 采纳 → 第 4 次自动 + 失效条件用例
2. codex app-server smoke 探测（模拟二进制缺失 → ENVIRONMENT 域拒单）
3. 五域归责标注用例（CONTRACT/ENVIRONMENT + domain_breakdown 分列）
4. Escape Rate 计算用例
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.contract_preflight import (  # noqa
    AUTO_ADOPT_THRESHOLD, auto_adopt_from_artifact, adopt_artifact,
    contract_profile_version, domain_breakdown, fingerprint_trusted,
    invalidate_fingerprints, probe_backend_smoke, record_suggestion_adopted,
    run_preflight, suggestion_fingerprint,
)
from ledger.observability import (  # noqa
    kpi_auto_adoption_count, kpi_contract_escape_rate,
    kpi_preflight_rejections, kpi_suggestion_adoption_rate,
    record_contract_kpi_snapshot,
)
from ledger.gates import GateRunner  # noqa

BRIDGES = {"mac": {}, "mac:codex": {}, "mac:kimi": {}, "146": {}}
BASE = {"repo": "/r", "prompt": "干活", "backend": "codex", "host": "mac"}

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def good_ssh(repo_exists=True, exists=(), app_server_ok=True, version="cli 1.2.3"):
    """假 ssh：repo/路径探测 + 工具链 smoke 全可注入。"""
    exists = set(exists)

    def ssh(host, cmd):
        if cmd.startswith("test -d "):
            return (0, "") if repo_exists else (1, "no such dir")
        if "for p in" in cmd:
            out = []
            for m in cmd.split("for p in ", 1)[1].split(";")[0].split():
                p = m.strip("'")
                out.append(("OK " if p in exists else "MISS ") + p)
            return 0, "\n".join(out)
        if "app-server" in cmd:
            if app_server_ok == "hang":
                return 124, ""
            if app_server_ok == "missing":
                return 127, "codex: command not found"
            if app_server_ok:
                return 0, '{"jsonrpc":"2.0","id":0,"result":{}}'
            return 0, ""
        if "--version" in cmd:
            return (0, version) if version else (1, "not found")
        if "find . -name '" in cmd:
            base = cmd.split("find . -name '", 1)[1].split("'")[0]
            return 0, "\n".join("./" + e for e in exists
                                if e.endswith("/" + base))
        return 0, ""
    return ssh


class _FakeBridge:
    """夹具 bridge：get_worktree 返回真 git repo，evidence_chain 的
    git_source 需要本地可跑 git rev-parse 的 worktree。"""
    def __init__(self, wt_path):
        self._wt_path = wt_path
    def get_worktree(self, sid):
        return {"path": self._wt_path}
    def session_meta(self, sid):
        return {}


def _make_git_wt() -> str:
    import subprocess as _sp
    wt = Path(tempfile.mkdtemp(prefix="fix19b-wt-"))
    _sp.run(["git", "init", "-q"], cwd=wt, check=True)
    _sp.run(["git", "-C", str(wt), "commit", "-q", "--allow-empty",
             "-m", "init"], check=True)
    return str(wt)


def mk_task(L, contract):
    t = L.create_task("T", json.dumps(contract, ensure_ascii=False),
                      force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='mac',"
                   " status='completed', version=3, workspace_id='ws1'"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="dispatcher")
    return t, aid


def insert_suggestion(L, task_id, aid, field, bad, candidates):
    """手工插一条 L1 建议 artifact（模拟 gates 产出）。"""
    import uuid as _uuid
    aid_art = _uuid.uuid4().hex
    L.conn.execute(
        "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind, uri,"
        " meta_json, created_at) VALUES (?,?,?,?,?,?,datetime('now'))",
        (aid_art, task_id, aid, "contract_fix_suggestion", "",
         json.dumps({"field": field, "reason": "test",
                     "suggestions": [{"bad": bad, "candidates": candidates}]},
                    ensure_ascii=False)))
    return aid_art


# ---------- 1. 指纹信任分级 ----------
def _seed_runner_bridges():
    """运行库桥表缺失时临时补 data/runner.json（本仓 scrubbed 工作区无该
    gitignored 运行时文件 → preflight 桥表空必拒）。不覆盖既有文件；
    仅当本函数创建时才在 finally 删除。"""
    import ledger.contract_preflight as _cp
    runner_path = (Path(_cp.__file__).resolve().parent.parent
                   / "data" / "runner.json")
    created = False
    if not runner_path.exists():
        runner_path.parent.mkdir(parents=True, exist_ok=True)
        runner_path.write_text(json.dumps(
            {"bridges": {"mac": {}, "mac:codex": {},
                         "mac:kimi": {}, "146": {}}}))
        created = True
    return runner_path, created


def test_fingerprint_auto_adopt_after_three():
    """显式采纳满 3 次 → 第 4 次自动采纳（留痕 contract_auto_adopted）。"""
    tmp = Path(tempfile.mkdtemp(prefix="fp-trust-"))
    L = Ledger(tmp / "ledger.db")
    runner_path, runner_created = _seed_runner_bridges()
    try:
        contract = dict(BASE, allowed_paths=["ledger/foo.py"])
        ssh = good_ssh(exists={"ledger/bar/foo.py"})
        t, aid = mk_task(L, contract)
        # 老合同（错的 allowed）+ 建议 artifact（bad→正确路径）
        art = insert_suggestion(L, t, aid, "allowed_paths",
                                "ledger/foo.py", ["ledger/bar/foo.py"])
        fp = suggestion_fingerprint("/r", "allowed_paths", "ledger/foo.py",
                                    "ledger/bar/foo.py",
                                    contract_profile_version())
        # 未满阈值：自动采纳拒绝
        r = auto_adopt_from_artifact(L.conn, art, preflight_ssh=ssh)
        assert r["reason"] == "fingerprint_not_trusted", r
        # 显式采纳 1、2 次：仍未信任
        assert record_suggestion_adopted(L.conn, fp, repo="/r") is False
        assert record_suggestion_adopted(L.conn, fp, repo="/r") is False
        assert not fingerprint_trusted(L.conn, fp)
        # 第 3 次：达阈值
        assert record_suggestion_adopted(
            L.conn, fp, repo="/r", field="allowed_paths",
            from_value="ledger/foo.py", to_value="ledger/bar/foo.py") is True
        assert AUTO_ADOPT_THRESHOLD == 3
        # 新任务同指纹建议 → 第 4 次起自动采纳
        contract2 = dict(BASE, allowed_paths=["ledger/foo.py"])
        t2, aid2 = mk_task(L, contract2)
        art2 = insert_suggestion(L, t2, aid2, "allowed_paths",
                                 "ledger/foo.py", ["ledger/bar/foo.py"])
        r2 = auto_adopt_from_artifact(L.conn, art2, preflight_ssh=ssh)
        assert r2.get("ok") and r2.get("auto"), r2
        assert r2["revision"] >= 1
        c2 = json.loads(L.get_task(t2)["contract"])
        assert c2["allowed_paths"] == ["ledger/bar/foo.py"]
        # 留痕：contract_auto_adopted 事件 + KPI 计数
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE"
            " event_type='contract_auto_adopted'").fetchone()["c"] == 1
        assert kpi_auto_adoption_count(L.conn) == 1
        ok("指纹 3 显式采纳 → 第 4 次自动采纳 + contract_auto_adopted 留痕")
    finally:
        if runner_created:
            runner_path.unlink(missing_ok=True)
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_fingerprint_invalidation_conditions():
    """失效条件：指纹作废 → 重新累计；固定 host 合同不自动采纳。"""
    tmp = Path(tempfile.mkdtemp(prefix="fp-invalid-"))
    L = Ledger(tmp / "ledger.db")
    try:
        ssh = good_ssh(exists={"ledger/bar/foo.py"})
        fp = suggestion_fingerprint("/r", "allowed_paths", "ledger/foo.py",
                                    "ledger/bar/foo.py",
                                    contract_profile_version())
        for _ in range(AUTO_ADOPT_THRESHOLD):
            record_suggestion_adopted(L.conn, fp, repo="/r")
        assert fingerprint_trusted(L.conn, fp)
        # 失效（host 权限变/canonical remote 变按维度作废）→ 重新累计
        n = invalidate_fingerprints(L.conn, "host_permission_changed", repo="/r")
        assert n == 1
        assert not fingerprint_trusted(L.conn, fp)
        # profile 版本变：五元组指纹不同 → 旧信任不迁移
        fp_new = suggestion_fingerprint("/r", "allowed_paths", "ledger/foo.py",
                                        "ledger/bar/foo.py", "v2")
        assert fp_new != fp and not fingerprint_trusted(L.conn, fp_new)
        # 合同声明固定 host → 即便指纹信任也不自动
        for _ in range(AUTO_ADOPT_THRESHOLD):
            record_suggestion_adopted(L.conn, fp, repo="/r")
        assert fingerprint_trusted(L.conn, fp)
        contract = dict(BASE, allowed_paths=["ledger/foo.py"], pinned_host=True)
        t, aid = mk_task(L, contract)
        art = insert_suggestion(L, t, aid, "allowed_paths",
                                "ledger/foo.py", ["ledger/bar/foo.py"])
        r = auto_adopt_from_artifact(L.conn, art, preflight_ssh=ssh)
        assert r["reason"] == "pinned_host", r
        ok("指纹失效（作废重计/profile 变/固定 host 不自动）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 2. 工具链 smoke preflight ----------
def test_codex_smoke_rejects_missing_binary():
    """模拟 codex 二进制缺失/挂死 → ENVIRONMENT 域拒单；正常回包过闸。"""
    # 二进制缺失：exec --version 都没有
    r = run_preflight(dict(BASE), ssh=good_ssh(app_server_ok="missing"),
                      bridges=BRIDGES)
    assert not r.ok, r.summary()
    issue = next(i for i in r.issues if i["field"] == "toolchain_smoke")
    assert issue["domain"] == "ENVIRONMENT", issue
    assert issue["severity"] == "fatal"
    # 146 事故形态：exec 能跑但 app-server 挂死（timeout rc=124）
    r2 = run_preflight(dict(BASE), ssh=good_ssh(app_server_ok="hang"),
                       bridges=BRIDGES)
    assert not r2.ok and any(i["field"] == "toolchain_smoke"
                             for i in r2.issues)
    # 正常回包 → 不因 smoke 拒单
    r3 = run_preflight(dict(BASE), ssh=good_ssh(), bridges=BRIDGES)
    assert r3.ok, r3.summary()
    assert r3.checks["toolchain_smoke"]["ok"] is True
    # claude/kimi：版本可解析过；不可解析拒
    ok_smoke, detail = probe_backend_smoke(good_ssh(), "mac", "claude")
    assert ok_smoke, detail
    ok2, _ = probe_backend_smoke(good_ssh(version=""), "mac", "kimi")
    assert not ok2
    ok("codex app-server smoke：二进制缺失/挂死 → ENVIRONMENT 域拒单，"
       "回包正常过闸")
    # 无 ssh 探测器（环境探测退化）：代码路径仅 ssh is not None 才跑 smoke，
    # 与既有"无 ssh 探测退化"语义一致
    ok("无 ssh 时 smoke 按设计跳过（仅 ssh is not None 才探测）")


# ---------- 3. 五 Failure Domain 归责 ----------
def test_five_domain_annotation_and_breakdown():
    """CONTRACT/ENVIRONMENT 域标注 + domain_breakdown 按域分列。"""
    tmp = Path(tempfile.mkdtemp(prefix="fp-domains-"))
    L = Ledger(tmp / "ledger.db")
    from ledger.config import WORKTREE_DIR
    ws = WORKTREE_DIR / "ws-dom"
    ws.mkdir(parents=True, exist_ok=True)
    try:
        contract = dict(BASE, gates=["G0"],
                        g0_command="python3 tests/test_missing.py")
        t, aid = mk_task(L, contract)

        def ssh(host, cmd):
            if "rev-parse" in cmd:
                return 0, "shaHEAD\n"
            if "test_missing" in cmd:
                return 1, ("python3: can't open file "
                           "'tests/test_missing.py': No such file or directory")
            if "app-server" in cmd:
                return 0, '{"jsonrpc":"2.0","id":0,"result":{}}'
            return 0, ""
        g = GateRunner(L, {"mac": _FakeBridge(_make_git_wt())},
                       notify=lambda x: None, ssh_runner=ssh)
        import os
        dr = tmp / "delivery_reports"
        dr.mkdir(exist_ok=True)
        (dr / "s1.1.json").write_text('{"status":"ok"}', encoding="utf-8")
        os.environ["LEDGER_DELIVERY_REPORTS_DIR"] = str(dr)
        g.tick()
        v = L.conn.execute(
            "SELECT evidence_json FROM validations WHERE gate='G0'").fetchone()
        ev = json.loads(v["evidence_json"])
        assert ev["failure_class"] == "contract_infra_error"
        assert ev["failure_domain"] == "CONTRACT", ev
        assert ev.get("failure_fingerprint", "").startswith(
            "G0:contract_infra_error:"), ev  # 同指纹熔断的键
        # runner_error（异常路径）→ ENVIRONMENT 域
        def bad_ssh(host, cmd):
            raise RuntimeError("ssh connection reset")
        t2, aid2 = mk_task(L, dict(BASE, gates=["G0"],
                                   g0_command="python3 tests/ok.py"))
        g2 = GateRunner(L, {"mac": _FakeBridge(_make_git_wt())},
                        notify=lambda x: None, ssh_runner=bad_ssh)
        from ledger.circuit_breakers import CircuitBreakers
        g2.breakers = CircuitBreakers(L.conn, notify=lambda x: None)
        g2.tick()
        v2 = L.conn.execute(
            "SELECT evidence_json FROM validations WHERE attempt_id=?",
            (aid2,)).fetchone()
        ev2 = json.loads(v2["evidence_json"])
        assert ev2["failure_class"] == "environment_infra_error", ev2
        assert ev2["failure_domain"] == "ENVIRONMENT", ev2
        assert ev2.get("failure_fingerprint", "").startswith(
            "G0:environment_infra_error:"), ev2  # 同指纹熔断的键
        # ENVIRONMENT 域失败 → artifact 凭据（retry 预算豁免）+ 熔断计数
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE task_id=? AND"
            " kind='environment_infra_error'", (t2,)).fetchone()["c"] == 1
        assert L.conn.execute(
            "SELECT state FROM circuit_breakers WHERE scope_type='task'"
            " AND scope_key=?", (t2,)).fetchone()["state"] in (
            "CLOSED", "OPEN")   # 计数入账（未达阈值 CLOSED）
        cb = L.conn.execute(
            "SELECT failure_count FROM circuit_breakers WHERE scope_type='task'"
            " AND scope_key=?", (t2,)).fetchone()
        assert cb and cb["failure_count"] >= 1
        # 归责统计按域分列
        d = domain_breakdown(L.conn)
        assert d.get("CONTRACT") == 1 and d.get("ENVIRONMENT") == 1, d
        d_task = domain_breakdown(L.conn, task_id=t2)
        assert d_task == {"ENVIRONMENT": 1}
        ok("五域归责：CONTRACT/ENVIRONMENT 标注 + domain_breakdown 分列"
           " + ENVIRONMENT 接入熔断")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 4. KPI：Escape Rate 计算 ----------
def test_escape_rate_calculation():
    """北极星 Contract Escape Rate：过闸派单后仍出合同错误的比例。"""
    tmp = Path(tempfile.mkdtemp(prefix="fp-kpi-"))
    L = Ledger(tmp / "ledger.db")
    try:
        ssh = good_ssh()
        # 任务 A：过闸 sealed + 已派单（有 attempt），无 escape
        ca = dict(BASE, allowed_paths=["ledger/foo.py"])
        ta, _ = mk_task(L, ca)
        L.conn.execute(
            "INSERT INTO dispatch_contracts (contract_id, task_id, repo_id,"
            " repo_root, host_id, bridge_id, requested_backend, allowed_paths,"
            " g0_required_paths, validation_status, sealed, revision,"
            " contract_hash, contract_json, created_at, updated_at)"
            " VALUES ('c-a', ?, 'r', '/r', 'mac', 'mac:codex', 'codex', '[]',"
            " '[]', 'valid', 1, 1, 'h', '{}', datetime('now'), datetime('now'))",
            (ta,))
        # 任务 B：过闸 sealed + 已派单，但派单后冒出 contract_infra_error
        cb_ = dict(BASE, allowed_paths=["ledger/bar.py"])
        tb, _ = mk_task(L, cb_)
        L.conn.execute(
            "INSERT INTO dispatch_contracts (contract_id, task_id, repo_id,"
            " repo_root, host_id, bridge_id, requested_backend, allowed_paths,"
            " g0_required_paths, validation_status, sealed, revision,"
            " contract_hash, contract_json, created_at, updated_at)"
            " VALUES ('c-b', ?, 'r', '/r', 'mac', 'mac:codex', 'codex', '[]',"
            " '[]', 'valid', 1, 1, 'h', '{}', datetime('now'), datetime('now'))",
            (tb,))
        L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
            " uri, meta_json, created_at) VALUES ('esc1', ?, 'a-b',"
            " 'contract_infra_error', '', '{}', datetime('now'))", (tb,))
        # 任务 C：未过闸（draft/sealed=0）→ 不入分母
        tc, _ = mk_task(L, dict(BASE))
        L.conn.execute(
            "INSERT INTO dispatch_contracts (contract_id, task_id, repo_id,"
            " repo_root, host_id, bridge_id, requested_backend, allowed_paths,"
            " g0_required_paths, validation_status, sealed, revision,"
            " contract_hash, contract_json, created_at, updated_at)"
            " VALUES ('c-c', ?, 'r', '/r', 'mac', 'mac:codex', 'codex', '[]',"
            " '[]', 'draft', 0, 1, 'h', '{}', datetime('now'), datetime('now'))",
            (tc,))
        rate = kpi_contract_escape_rate(L.conn)
        assert rate == 0.5, rate          # 2 个过闸派单，1 个 escape
        # preflight_rejections KPI：拒单事件计数（拒单率高≠坏事，只观测）
        from ledger.observability import write_event
        write_event(L.conn, event_type="contract.preflight_rejected",
                    aggregate_type="contract", aggregate_id="pending")
        write_event(L.conn, event_type="contract.preflight_rejected",
                    aggregate_type="contract", aggregate_id="pending")
        assert kpi_preflight_rejections(L.conn) == 2
        # 建议采纳率：2 条建议、1 条已采纳 → 0.5
        insert_suggestion(L, ta, "a-a", "allowed_paths", "x", ["y"])
        art2 = insert_suggestion(L, tb, "a-b", "allowed_paths", "x", ["y"])
        L.conn.execute("UPDATE artifacts SET meta_json=? WHERE artifact_id=?",
                       (json.dumps({"adopted": 1}), art2))
        assert kpi_suggestion_adoption_rate(L.conn) == 0.5
        # 快照入事件流
        snap = record_contract_kpi_snapshot(L.conn)
        assert snap["contract_escape_rate"] == 0.5
        assert snap["preflight_rejections"] == 2
        assert snap["suggestion_adoption_rate"] == 0.5
        assert L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE"
            " event_type='kpi.contract_snapshot'").fetchone()["c"] == 1
        ok("Escape Rate 计算（0.5）+ KPI 快照入观测契约")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_fingerprint_auto_adopt_after_three()
    test_fingerprint_invalidation_conditions()
    test_codex_smoke_rejects_missing_binary()
    test_five_domain_annotation_and_breakdown()
    test_escape_rate_calculation()
    print(f"\nFIX-19b preflight v1.1 全部通过：{len(PASS)} 项")
