"""AUTO-3 Candidate/Staging 管道 e2e：G1.5 阻断→app 批2 / candidate→S0→main
/ S0 失败回退 / manifest 与 merge_decisions 落库。

FEISHU-RETIRE：飞书轮询批2 通道已退役，二次批准统一走 app
（POST /api/v1/approve kind=g15_approval；g15_token 经 inbox 卡下发）。

运行：cd task-ledger && PYTHONPATH=. python3 ledger/tests/test_pipeline_e2_7.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.merge_gate import MergeGate, _hash  # noqa

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBridge:
    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "bridge/test", "ws_id": "w1",
                "base": "shaBASE"}


def fresh(contract=None):
    tmp = Path(tempfile.mkdtemp(prefix="pipe-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = FakeBridge()
    notes = []
    t = L.create_task("T", json.dumps(contract or {
        "repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}),
        force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " workspace_id='w1', status='completed', version=3"
                   " WHERE attempt_id=?", (aid,))
    mr = "mr" + "0" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaHEAD|statushash", "main", "shaBASE", "sha256:x",
         "approved", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    g = MergeGate(L, notify=lambda x: notes.append(x), ssh=lambda h, c: (0, ""),
                  bridges={"h": fb}, now=lambda: time.time())
    return tmp, L, fb, g, notes, t, mr


def app_client(db_path):
    os.environ["LEDGER_DB"] = str(db_path)
    os.environ["LEDGER_API_AUTH"] = "0"
    return TestClient(create_app())


class _env_guard:
    """保存/恢复 LEDGER_DB/LEDGER_API_AUTH，防测试间环境泄漏。"""

    def __enter__(self):
        self._old = {k: os.environ.get(k) for k in
                     ("LEDGER_DB", "LEDGER_API_AUTH")}
        return self

    def __exit__(self, *a):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_clean_mr_full_pipeline():
    tmp, L, fb, g, notes, t, mr = fresh()
    try:
        cmds = []
        def ssh(host, cmd):
            cmds.append(cmd)
            if "merge-base --is-ancestor" in cmd:
                return 0, ""
            # FIX-23c：基线校验视为已对齐，不引入漂移
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        g.ssh = ssh
        g._execute_approved()
        row = L.conn.execute("SELECT * FROM merge_requests").fetchone()
        assert row["status"] == "merged", row["status"]
        assert row["g15_status"] == "pass" and row["risk_tier"] == "low"
        assert row["candidate_ref"] == "candidate/" + mr[:8]
        assert any("refs/heads/candidate/mr000000" in c for c in cmds), cmds
        assert any("merge --no-ff candidate/mr000000" in c for c in cmds)
        assert not any("merge --no-ff bridge/test" in c for c in cmds), \
            "裸合 worktree 分支必须绝迹"
        # manifest + merge_decisions
        dm = L.conn.execute("SELECT * FROM deploy_manifests").fetchone()
        # FIX-20a：manifest 落规范化后的纯 commit sha（不再带管道指纹）
        assert dm and dm["commit_sha"] == "shaHEAD" \
            and dm["target"] == "main" and dm["health_status"] == "pending"
        decs = [r["decision"] for r in
                L.conn.execute("SELECT decision FROM merge_decisions")]
        assert decs == ["g15_pass", "merge"], decs
        assert L.get_task(t)["status"] == "merged"
        ok("1 全链路：G1.5 通过→candidate 推送→S0→main 合并+manifest+决策")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_s0_failure_blocks_main():
    tmp, L, fb, g, notes, t, mr = fresh({
        "repo": "/r", "prompt": "p", "host": "h", "target_branch": "main",
        "g0_command": "cd /r && python3 -m py_compile x.py"})
    try:
        cmds = []
        def ssh(host, cmd):
            cmds.append(cmd)
            if "py_compile" in cmd:
                return 1, "SyntaxError: bad file"
            return 0, ""
        g.ssh = ssh
        g._execute_approved()
        row = L.conn.execute("SELECT status, candidate_ref FROM"
                             " merge_requests").fetchone()
        assert row["status"] == "s0_failed", row["status"]
        assert row["candidate_ref"] == "candidate/" + mr[:8]
        assert not any("merge --no-ff" in c for c in cmds), \
            "S0 失败不得执行任何合并"
        assert not any("git push origin main" in c for c in cmds)
        task = L.get_task(t)
        assert task["status"] == "blocked" \
            and task["blocked_reason"] == "s0_failed"
        decs = [r["decision"] for r in
                L.conn.execute("SELECT decision FROM merge_decisions")]
        assert decs == ["g15_pass", "s0_failed"], decs
        assert not L.conn.execute(
            "SELECT * FROM deploy_manifests").fetchone()
        ok("2 S0 验证失败→candidate 固定不动、main 不进、task blocked(s0_failed)")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_high_risk_requires_second_approval():
    if TestClient is None:
        print("  - 3 高风险→app 批2（跳过：缺 fastapi/httpx）")
        return
    tmp, L, fb, g, notes, t, mr = fresh()
    with _env_guard():
        client = app_client(tmp / "ledger.db")
        def ssh(host, cmd):
            if "diff --name-status" in cmd:
                return 0, "M\trequirements.txt"
            if "merge-base --is-ancestor" in cmd:
                return 0, ""
            # FIX-23c：基线校验视为已对齐，不引入漂移
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        g.ssh = ssh
        g._execute_approved()
        row = L.conn.execute("SELECT status, g15_status, risk_tier,"
                             " risk_report FROM merge_requests").fetchone()
        assert row["status"] == "approved" and row["g15_status"] == "blocked"
        assert row["risk_tier"] == "high"
        assert json.loads(row["risk_report"])["blocking"] is True
        assert L.get_task(t)["status"] == "awaiting_merge"  # 不动 main
        assert any("G1.5" in s and "二次批准" in s for s in notes)
        # 错误批准码 → 403 拒绝且仍 blocked
        r = client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "00000000", "kind": "g15_approval"})
        assert r.status_code == 403, r.text
        assert L.conn.execute("SELECT g15_status FROM"
                              " merge_requests").fetchone()["g15_status"] == "blocked"
        # 正确 app 批2 → 解锁并完成管道
        card = next(i for i in client.get("/api/v1/inbox").json()["items"]
                    if i["kind"] == "g15_approval")
        r = client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": card["g15_token"],
            "kind": "g15_approval"})
        assert r.status_code == 200, r.text
        g.tick()
        row = L.conn.execute("SELECT status, g15_status FROM"
                             " merge_requests").fetchone()
        assert row["g15_status"] == "approved" and row["status"] == "merged"
        decs = [r["decision"] for r in
                L.conn.execute("SELECT decision FROM merge_decisions"
                               " ORDER BY created_at")]
        assert "g15_block" in decs and "merge" in decs, decs
        ok("3 高风险→G1.5 阻断+app 批2 解锁；错码 403；override 记账")
        client.close()
    L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_g15_block_survives_sha_drift_to_revoked():
    tmp, L, fb, g, notes, t, mr = fresh()
    try:
        def ssh(host, cmd):
            if "diff --name-status" in cmd:
                return 0, "M\trequirements.txt"
            return 0, ""
        g.ssh = ssh
        g._execute_approved()
        assert L.conn.execute("SELECT g15_status FROM merge_requests"
                              ).fetchone()["g15_status"] == "blocked"
        # SHA 漂移 → _revoke_stale_approvals 应把 approved 撤销
        # FIX-HEADFINGER（2026-11-21）后：completed attempt 只比 commit SHA 段；
        # 本用例 MR head 是 "shaHEAD|statushash" 带指纹格式，_live_head 走
        # 同构格式（sha|fingerprint）才触发漂移判定。
        def ssh2(host, cmd):
            if "rev-parse HEAD" in cmd:
                return 0, "shaNEWHASH\nNEWFINGERPRINT\n"
            # FIX-23c：基线校验视为已对齐（与 _refresh_base 交互一致），
            # 使本用例聚焦"漂移→撤销"而非被 LLM 复核路径干扰
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        g.ssh = ssh2
        g.tick()
        row = L.conn.execute("SELECT status FROM merge_requests").fetchone()
        assert row["status"] == "revoked"
        assert L.get_task(t)["status"] == "reviewing"
        ok("4 G1.5 阻断期 SHA 漂移→批准撤销回 reviewing（不绕过闸）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_clean_mr_full_pipeline()
    test_s0_failure_blocks_main()
    test_high_risk_requires_second_approval()
    test_g15_block_survives_sha_drift_to_revoked()
    print(f"AUTO-3 管道 e2e 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
