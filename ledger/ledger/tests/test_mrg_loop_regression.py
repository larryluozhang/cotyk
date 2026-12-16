"""MRG-LOOP-20261208-1/-2/-3 回归测试（ledger/tests 可被 pytest 发现）。

根因链（DEP-GATE-01 bf501895，2026-12-08 实证，事件流 17:47/18:14 双案）：
合并门禁建 MR 时 head 只取 attempt worktree tip，工人把 rebase 成果推到
candidate/* 分支而 worktree/工人分支未更新 → MR 拿旧 head 反复撞新 main，
merge_conflict 死循环。

- MRG-LOOP-1：_adopt_rebased_head 现在同时探测工人分支与 candidate/* ref，
  分支 tip 已是基于当前 main 的 rebase 产物则直接采用，不再冲突打回。
- MRG-LOOP-2：批2 批准后、合并前 main 前进（base 漂移）→ _refresh_base
  自动重算 merge-base 并落 merge_base_drift_refreshed 审计，任务不 blocked。
- MRG-LOOP-3：短 attempt 携旧 head 复活 MR 被 _stale_head_redelivery 拦截
  → blocked + delivery_stale_head_blocked 审计，不建第 2 条 MR。

运行：python3 -m pytest ledger/tests/test_mrg_loop_regression.py -q
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.merge_gate import MergeGate  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {args}: {p.stderr}")
    return p.stdout.strip()


def local_ssh(repo):
    def ssh(host, cmd):
        p = subprocess.run(["bash", "-c", cmd], cwd=str(repo),
                           capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr
    return ssh


class StubBridge:
    """返回给定工人分支名的桥（_branch_of 依赖）。"""

    def __init__(self, branch):
        self.branch = branch

    def get_worktree(self, sid):
        return {"branch": self.branch}


def make_repo(tmp: Path, conflicting_main: bool = False):
    """main + bridge/test 两分支；bridge/test 在 c0 之上加一个提交。

    随后 main 前进一个提交 c1。conflicting_main=True 时 main 改动与交付
    同名文件（真冲突场景，验证 candidate/* rebase 成果被采用）。
    """
    origin, work = tmp / "origin.git", tmp / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    git(work, "config", "user.email", "t@t")
    git(work, "config", "user.name", "t")
    git(work, "branch", "-m", "main")
    (work / "base.txt").write_text("base")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c0")
    c0 = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-qb", "bridge/test")
    (work / "deliver.txt").write_text("delivered")
    git(work, "add", ".")
    git(work, "commit", "-qm", "head")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", "bridge/test")
    git(work, "checkout", "-q", "main")
    if conflicting_main:
        (work / "deliver.txt").write_text("mainline version")
    else:
        (work / "mainonly.txt").write_text("main advance")
    git(work, "add", ".")
    git(work, "commit", "-qm", "main-advance")
    c1 = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", "main")
    return origin, work, c0, c1, head


def _finish_task_blocked_merge_conflict(L, t, aid, mr, head, c0):
    """把任务推到 awaiting_merge→blocked(merge_conflict) + 建旧 head MR。"""
    L.transition_task(t, "dispatched", actor_type="d")
    L.transition_task(t, "running", actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " workspace_id='w1', status='completed', version=3"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="d")
    L.transition_task(t, "awaiting_merge", actor_type="d")
    L.transition_task(t, "blocked", actor_type="d",
                      payload={"blocked_reason": "merge_conflict"})
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, head, "main", c0, "sha256:x", "merge_conflict",
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))


def test_mrgl1_adopts_rebased_head_from_candidate_ref():
    """MRG-LOOP-1：rebase 成果在 candidate/* 分支，工人分支未更新 → 采用。"""
    tmp = Path(tempfile.mkdtemp(prefix="mrgl1-"))
    try:
        origin, work, c0, c1, head = make_repo(tmp, conflicting_main=True)
        # 工人分支停在旧 head（与 MR 同）；rebase 成果放到 candidate/rebase
        # 分支（模拟 DEP-GATE-01 场景：工人把 rebase 推 candidate/1609959d）。
        git(work, "checkout", "-q", "bridge/test")
        # 停在旧 head 上再造 candidate/rebase = rebase 到当前 main
        subprocess.run(["git", "-C", str(work), "branch", "candidate/rebase"],
                       capture_output=True, text=True)
        git(work, "checkout", "-q", "candidate/rebase")
        subprocess.run(["git", "-C", str(work), "rebase", "main"],
                       capture_output=True, text=True)
        # 冲突（deliver.txt mainline version）：取交付侧内容后 continue
        if subprocess.run(["git", "-C", str(work), "status", "--porcelain"],
                          capture_output=True, text=True).stdout.strip():
            (work / "deliver.txt").write_text("delivered")
            git(work, "add", ".")
            env = {"GIT_EDITOR": "true"}
            subprocess.run(["git", "-C", str(work), "rebase", "--continue"],
                           capture_output=True, text=True,
                           env={**__import__("os").environ, **env})
        rebased = git(work, "rev-parse", "HEAD")
        assert rebased != head, "rebase 后 sha 必须变化"
        # 工人分支 bridge/test 仍是旧 head
        git(work, "checkout", "-q", "bridge/test")
        assert git(work, "rev-parse", "HEAD") == head
        git(work, "push", "-q", "origin", "candidate/rebase")
        git(work, "checkout", "-q", "main")

        L = Ledger(Path(tempfile.mkdtemp(prefix="mrgl1-db-")) / "ledger.db")
        notes = []
        g = MergeGate(L, notify=lambda t: notes.append(t),
                      ssh=local_ssh(work),
                      bridges={"h": StubBridge("bridge/test")})
        contract = {"repo": str(work), "prompt": "p", "host": "h",
                    "target_branch": "main"}
        t = L.create_task("T", json.dumps(contract))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        mr = "mr" + "1" * 29
        _finish_task_blocked_merge_conflict(L, t, aid, mr, head, c0)
        g.tick()
        row = L.conn.execute("SELECT status, head_sha FROM merge_requests"
                             " WHERE merge_request_id=?", (mr,)).fetchone()
        assert row["head_sha"] == rebased, (row["head_sha"], rebased)
        assert row["status"] == "approved", row["status"]
        ev = L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='merge_head_adopted'", (mr,)).fetchone()
        assert ev, "缺 head 采用审计 event"
        assert json.loads(ev["payload_json"])["source"] == "candidate_rebased"
        assert json.loads(ev["payload_json"])["new_head"] == rebased
        ok("MRG-LOOP-1 candidate/* rebase 成果被采用 + 审计 source=candidate_rebased")
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_mrgl1_refuses_non_equivalent_candidate():
    """MRG-LOOP-1：candidate/* 内容与 MR head 不等价（非纯 rebase）→ 不采用。"""
    tmp = Path(tempfile.mkdtemp(prefix="mrgl1b-"))
    try:
        origin, work, c0, c1, head = make_repo(tmp, conflicting_main=False)
        # candidate/rebase 分支基于新 main 但改了内容（tree 不等价）
        git(work, "checkout", "-qb", "candidate/rebase", "main")
        (work / "deliver.txt").write_text("different content")
        git(work, "add", ".")
        git(work, "commit", "-qm", "content change on candidate")
        git(work, "push", "-q", "origin", "candidate/rebase")
        git(work, "checkout", "-q", "main")

        L = Ledger(Path(tempfile.mkdtemp(prefix="mrgl1b-db-")) / "ledger.db")
        g = MergeGate(L, notify=lambda t: None, ssh=local_ssh(work),
                      bridges={"h": StubBridge("bridge/test")})
        contract = {"repo": str(work), "prompt": "p", "host": "h",
                    "target_branch": "main"}
        t = L.create_task("T", json.dumps(contract))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        mr = "mr" + "2" * 29
        _finish_task_blocked_merge_conflict(L, t, aid, mr, head, c0)
        g.tick()
        row = L.conn.execute("SELECT head_sha FROM merge_requests"
                             " WHERE merge_request_id=?", (mr,)).fetchone()
        assert row["head_sha"] == head, "内容不等价时绝不改 head"
        ok("MRG-LOOP-1 candidate/* 内容不等价 → 拒绝借道")
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_mrgl2_base_drift_refresh_emits_audit():
    """MRG-LOOP-2：批2 后 base 漂移（head 已 rebase 到新 base）→ 自动续批 + 审计。

    模拟「批准后、合并前 merge-base 已离开记录 base」：head 实际已基于
    origin/main 的 c1，但 MR 仍记派单时刻快照 c0 → _refresh_base 重算到 c1
    并写 merge_base_drift_refreshed 审计（事件流可见"续批审计"），任务不
    blocked、合并管道在新基线上续走。
    """
    tmp = Path(tempfile.mkdtemp(prefix="mrgl2-"))
    try:
        origin, work, c0, c1, head = make_repo(tmp, conflicting_main=False)
        L = None
        # head 是 rebase 后的交付（基于 main=c1）；MR 记派单时刻 base=c0（漂移）
        git(work, "checkout", "-q", "bridge/test")
        subprocess.run(["git", "-C", str(work), "rebase", "main"],
                       capture_output=True, text=True)
        head_rebased = git(work, "rev-parse", "HEAD")
        assert head_rebased != head, "rebase 后 head 必须变化"
        assert git(work, "merge-base", "HEAD", "main") == c1
        git(work, "push", "-q", "origin", "+bridge/test:bridge/test")
        git(work, "checkout", "-q", "main")
        L = Ledger(Path(tempfile.mkdtemp(prefix="mrgl2-db-")) / "ledger.db")
        notes = []

        def ssh(host, cmd):
            return local_ssh(work)(host, cmd)

        g = MergeGate(L, notify=lambda t: notes.append(t), ssh=ssh,
                      bridges={"h": StubBridge("bridge/test")})
        contract = {"repo": str(work), "prompt": "p", "host": "h",
                    "target_branch": "main"}
        t = L.create_task("T", json.dumps(contract))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        mr = "mr" + "3" * 29
        # 任务已 awaiting_merge（批2 已过，非 blocked）
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w1', status='completed', version=3"
                       " WHERE attempt_id=?", (aid,))
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "awaiting_merge", actor_type="d")
        # head 是 rebase 后的 c1 后代，但 target_base_sha 记 c0（派单快照，漂移）
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr, t, aid, head_rebased, "main", c0, "sha256:x", "approved",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        # 直接调用 _refresh_base（模拟合并管道起点重算）
        refreshed = g._refresh_base(L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr,)).fetchone())
        assert refreshed["target_base_sha"] == c1, refreshed["target_base_sha"]
        # 任务保持 awaiting_merge（不 blocked）
        assert L.get_task(t)["status"] == "awaiting_merge"
        ev = L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='merge_base_drift_refreshed'", (mr,)).fetchone()
        assert ev, "缺续批审计 event merge_base_drift_refreshed"
        payload = json.loads(ev["payload_json"])
        assert payload["old_base"] == c0 and payload["new_base"] == c1
        ok("MRG-LOOP-2 base 漂移 → 自动续批 + merge_base_drift_refreshed 审计")
    finally:
        if L is not None:
            L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_mrgl3_stale_head_redelivery_blocked():
    """MRG-LOOP-3：短 attempt 携旧 head 交付 → blocked + 审计，不复活 MR。"""
    tmp = Path(tempfile.mkdtemp(prefix="mrgl3-"))
    try:
        origin, work, c0, c1, head = make_repo(tmp)
        L = Ledger(Path(tempfile.mkdtemp(prefix="mrgl3-db-")) / "ledger.db")
        notes = []

        def ssh(host, cmd):
            if "diff --name-only" in cmd:
                return 0, "deliver.txt\n"
            return local_ssh(work)(host, cmd)

        from ledger.gates import GateRunner
        g = GateRunner(L, {"h": StubBridge("bridge/test")},
                       notify=lambda t: notes.append(t), ssh_runner=ssh)
        g.session_allocator.guard_scheduler()
        contract = {"repo": str(work), "prompt": "p", "host": "h",
                    "target_branch": "main", "gates": ["G0"],
                    "g0_command": "true"}
        t = L.create_task("T", json.dumps(contract))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "dispatched", actor_type="dispatcher")
        L.transition_task(t, "running", actor_type="dispatcher")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " status='completed', version=3, workspace_id='ws1'"
                       " WHERE attempt_id=?", (aid,))
        L.transition_task(t, "reviewing", actor_type="dispatcher")
        # 历史 merge_conflict MR，head 就是当前分支 tip（工人无新进展）
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("mr" + "4" * 29, t, aid, head, "main", c0, "sha256:x",
             "merge_conflict", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"))
        g.tick()
        assert L.get_task(t)["status"] == "blocked", L.get_task(t)["status"]
        ev = L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? AND"
            " event_type='delivery_stale_head_blocked'", (t,)).fetchone()
        assert ev, "缺 stale head 拦截审计 event"
        assert json.loads(ev["payload_json"])["head_sha"] == head
        n = L.conn.execute("SELECT COUNT(*) c FROM merge_requests WHERE task_id=?",
                           (t,)).fetchone()["c"]
        assert n == 1, f"不应新建 MR，当前 {n} 条"
        ok("MRG-LOOP-3 短 attempt 携旧 head → blocked + 审计，不复活 MR")
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    # 手动运行：逐个执行并汇总
    failures = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except Exception as e:
                failures += 1
                print(f"  FAIL {name}: {e}")
    print(f"\n{PASS=} failures={failures}")
    sys.exit(1 if failures else 0)
