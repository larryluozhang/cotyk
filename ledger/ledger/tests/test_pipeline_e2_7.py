"""AUTO-3 Candidate/Staging 管道 e2e：G1.5 阻断→批2 / candidate→S0→main
/ S0 失败回退 / manifest 与 merge_decisions 落库。

运行：cd task-ledger && PYTHONPATH=. python3 ledger/tests/test_pipeline_e2_7.py
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.merge_gate import MergeGate, _hash  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBot:
    def __init__(self):
        self.sent = []
        self.inbox = []

    def send(self, text):
        self.sent.append(text)
        return f"msg-{len(self.sent)}"

    def recent_messages(self, n=30):
        return self.inbox


class FakeBridge:
    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "bridge/test", "ws_id": "w1",
                "base": "shaBASE"}


def fresh(contract=None):
    tmp = Path(tempfile.mkdtemp(prefix="pipe-test-"))
    L = Ledger(tmp / "ledger.db")
    bot, fb = FakeBot(), FakeBridge()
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
    g = MergeGate(L, bot, notify=lambda x: notes.append(x), ssh=lambda h, c: (0, ""),
                  bridges={"h": fb}, now=lambda: time.time())
    return tmp, L, bot, fb, g, notes, t, mr


def extract_token2(card: str) -> str:
    for line in card.splitlines():
        if line.startswith("请回复本群：批2 "):
            return line.split()[-1]
    raise AssertionError("卡片缺 G1.5 批准码: " + card)


def test_clean_mr_full_pipeline():
    tmp, L, bot, fb, g, notes, t, mr = fresh()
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
    tmp, L, bot, fb, g, notes, t, mr = fresh({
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
    tmp, L, bot, fb, g, notes, t, mr = fresh()
    try:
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
        assert any("G1.5" in s and "批2" in s for s in bot.sent)
        # 错误批准码 → 忽略
        token = extract_token2(bot.sent[0])
        bot.inbox.append({"body": {"content": json.dumps(
            {"text": f"批2 {mr[:8]} 00000000"})}, "sender": {"id": "u"}})
        g.tick()
        assert L.conn.execute("SELECT g15_status FROM"
                              " merge_requests").fetchone()["g15_status"] == "blocked"
        # 正确 批2 → 解锁并完成管道
        bot.inbox.append({"body": {"content": json.dumps(
            {"text": f"批2 {mr[:8]} {token}"})}, "sender": {"id": "u2"}})
        g.tick()
        row = L.conn.execute("SELECT status, g15_status FROM"
                             " merge_requests").fetchone()
        assert row["g15_status"] == "approved" and row["status"] == "merged"
        decs = [r["decision"] for r in
                L.conn.execute("SELECT decision FROM merge_decisions"
                               " ORDER BY created_at")]
        assert "g15_block" in decs and "g15_manual_override" in decs \
            and "merge" in decs, decs
        ok("3 高风险→G1.5 阻断+批2 解锁；错码忽略；override 记账")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_g15_block_survives_sha_drift_to_revoked():
    tmp, L, bot, fb, g, notes, t, mr = fresh()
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
