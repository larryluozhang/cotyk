"""MRG-LOOP-20261208-1：交付 head 口径统一 + candidate/分支 rebase 成果采用。

运行：cd task-ledger && python3 tests/test_head_unification.py

病灶（DEP-GATE-01 bf501895 实证，2026-12-08）：门禁建 MR 时 head 只取
attempt worktree tip；工人把 rebase 成果推到分支而 worktree 未同步 →
MR 拿旧 head 反复撞新 main，merge_conflict 循环三次。主控手动改 MR head
会被 _revoke_stale_approvals 判漂移撤销（防篡机制正确，人工抢修路不通）。

本测试锁三条口径：
1. resolve_delivery_head：worktree 优先 / worktree 回收后退分支 / 三源不一致
   时 mismatch 上报；
2. GateRunner 建 MR 用统一后的 head，并落 delivery_head_mismatch 审计；
3. MergeGate 旧 head 真冲突时，采用分支上 tree 等价的 rebase 成果解除
   merge_conflict；tree 不等价（内容变了）绝不借道。
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.gates import GateRunner, resolve_delivery_head  # noqa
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


def make_repo(tmp, with_branch=True, conflicting_main=False):
    """main + bridge/test 两分支；bridge/test 在 c0 之上加一个提交。

    main 随后**再前进一个提交**（c1）——rebase 后 base 变化、sha 必然变。
    conflicting_main=True 时 main 改动与交付同名文件（真冲突场景，
    用于验证「分支上已 rebase 的成果被采用」）。
    """
    root = Path(tmp)
    origin, work = root / "origin.git", root / "work"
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


def local_ssh(repo):
    def ssh(host, cmd):
        p = subprocess.run(["bash", "-c", cmd], cwd=str(repo),
                           capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr
    return ssh


# ---------- 1) resolve_delivery_head 三源判定 ----------
def test_head_worktree_wins():
    with tempfile.TemporaryDirectory(prefix="hu-1-") as d:
        origin, work, c0, c1, head = make_repo(d)
        # 独立 worktree 检出交付分支（真实管道里 worktree 就在工人分支上）
        wt = Path(d) / "wt-deliver"
        git(work, "worktree", "add", "-q", str(wt), "bridge/test")
        r = resolve_delivery_head(local_ssh(work), "", str(work),
                                  wt_path=str(wt), branch="bridge/test",
                                  declared=head)
        assert r["sha"] == head and r["source"] == "worktree", r
        assert r["mismatch"] is False, r
        ok("worktree tip 可读 → 以 worktree 为准，三源一致不报 mismatch")


def test_head_branch_fallback():
    with tempfile.TemporaryDirectory(prefix="hu-2-") as d:
        origin, work, c0, c1, head = make_repo(d)
        # worktree 已回收（路径不存在）→ 退到分支 tip
        r = resolve_delivery_head(local_ssh(work), "", str(work),
                                  wt_path=str(Path(d) / "gone"),
                                  branch="bridge/test", declared=c0)
        assert r["sha"] == head, r
        assert r["source"] == "branch", r
        assert r["mismatch"] is True, "声明 c0 与分支 tip 不同应报 mismatch"
        ok("worktree 回收 → 退到分支 tip，且声明的旧 sha 触发 mismatch")


def test_head_declared_fallback():
    with tempfile.TemporaryDirectory(prefix="hu-3-") as d:
        origin, work, c0, c1, head = make_repo(d)
        r = resolve_delivery_head(local_ssh(work), "", str(work),
                                  wt_path="", branch="", declared=c0)
        assert r["sha"] == c0 and r["source"] == "declared", r
        ok("worktree/分支都读不到 → 退回交付声明（不误判漂移）")


# ---------- 2) GateRunner 建 MR 用统一 head ----------
class FakeBridge:
    def __init__(self, branch):
        self.branch = branch

    def get_worktree(self, sid):
        return {"path": "", "base": "", "branch": self.branch}


def test_gate_mr_uses_unified_head():
    with tempfile.TemporaryDirectory(prefix="hu-4-") as d:
        origin, work, c0, c1, head = make_repo(d)
        L = Ledger(Path(tempfile.mkdtemp(prefix="hu-db-")) / "ledger.db")
        notes = []

        def ssh(host, cmd):
            if "diff --name-only" in cmd:
                return 0, "deliver.txt\n"
            if "rev-parse main" in cmd or "merge-base" in cmd:
                return 0, f"{c0}\n"
            p = subprocess.run(["bash", "-c", cmd], cwd=str(work),
                               capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr

        g = GateRunner(L, {"h": FakeBridge("bridge/test")},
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
        # 关键：worktree 路径不存在（已回收），branch 指向真实交付分支
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " status='completed', version=3, workspace_id='ws1'"
                       " WHERE attempt_id=?", (aid,))
        L.transition_task(t, "reviewing", actor_type="dispatcher")
        g.tick()
        mr = L.conn.execute("SELECT * FROM merge_requests WHERE task_id=?",
                            (t,)).fetchone()
        assert mr is not None, notes
        assert mr["head_sha"] == head, (mr["head_sha"], head)
        ok("worktree 回收时建 MR 用分支 tip（不再绑死已消失的 worktree）")


# ---------- 3) MergeGate 采用 rebase 成果 ----------
def test_merge_gate_adopts_rebased_head():
    with tempfile.TemporaryDirectory(prefix="hu-5-") as d:
        origin, work, c0, c1, head = make_repo(d, conflicting_main=True)
        # 造 rebase 成果：把交付重放到新 main（保留交付内容，冲突取工人侧）
        git(work, "checkout", "-q", "bridge/test")
        subprocess.run(["git", "-C", str(work), "rebase", "main"],
                       capture_output=True, text=True)
        if (work / "deliver.txt").exists() is False or True:
            # rebase 可能停在冲突：取工人侧内容后继续
            if subprocess.run(["git", "-C", str(work), "status", "--porcelain"],
                              capture_output=True, text=True).stdout.strip():
                (work / "deliver.txt").write_text("delivered")
                git(work, "add", ".")
                env = {"GIT_EDITOR": "true"}
                subprocess.run(["git", "-C", str(work), "rebase", "--continue"],
                               capture_output=True, text=True, env={**__import__("os").environ, **env})
        rebased = git(work, "rev-parse", "HEAD")
        assert rebased != head, "rebase 后 sha 必须变化"
        assert git(work, "merge-base", "HEAD", "origin/main") == c1, "必须已基于新 main"
        L = Ledger(Path(tempfile.mkdtemp(prefix="hu-db2-")) / "ledger.db")
        notes = []

        def ssh(host, cmd):
            p = subprocess.run(["bash", "-c", cmd], cwd=str(work),
                               capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr

        g = MergeGate(L, notify=lambda t: notes.append(t), ssh=ssh,
                      bridges={"h": FakeBridge("bridge/test")})
        contract = {"repo": str(work), "prompt": "p", "host": "h",
                    "target_branch": "main"}
        t = L.create_task("T", json.dumps(contract))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w1', status='completed', version=3"
                       " WHERE attempt_id=?", (aid,))
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "awaiting_merge", actor_type="d")
        L.transition_task(t, "blocked", actor_type="d",
                          payload={"blocked_reason": "merge_conflict"})
        # 旧 head：rebase 前的 sha（与当前 main 冲突/需重放），MR 记旧 base
        mr = "mr" + "1" * 29
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr, t, aid, head, "main", c0, "sha256:x", "merge_conflict",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        g.tick()
        row = L.conn.execute("SELECT status, head_sha FROM merge_requests"
                             " WHERE merge_request_id=?", (mr,)).fetchone()
        assert row["head_sha"] == rebased, (row["head_sha"], rebased)
        assert row["status"] in ("approved", "merged", "s0_failed"), row["status"]
        ev = L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='merge_head_adopted'", (mr,)).fetchone()
        assert ev, "缺 head 采用审计 event"
        payload = json.loads(ev["payload_json"])
        assert payload["old_head"] == head and payload["new_head"] == rebased
        ok("旧 head 冲突 → 采用分支上 tree 等价的 rebase 成果 + 审计 event")


def test_merge_gate_refuses_non_equivalent_tree():
    with tempfile.TemporaryDirectory(prefix="hu-6-") as d:
        origin, work, c0, c1, head = make_repo(d)
        # 分支上再改内容（tree 与 MR head 不等价）→ 不许借道
        git(work, "checkout", "-q", "bridge/test")
        (work / "deliver.txt").write_text("different content")
        git(work, "add", ".")
        git(work, "commit", "-qm", "content change")
        L = Ledger(Path(tempfile.mkdtemp(prefix="hu-db3-")) / "ledger.db")

        def ssh(host, cmd):
            p = subprocess.run(["bash", "-c", cmd], cwd=str(work),
                               capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr

        g = MergeGate(L, notify=lambda t: None, ssh=ssh,
                      bridges={"h": FakeBridge("bridge/test")})
        contract = {"repo": str(work), "prompt": "p", "host": "h",
                    "target_branch": "main"}
        t = L.create_task("T", json.dumps(contract))
        L.transition_task(t, "pending", actor_type="planner")
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w1', status='completed', version=3"
                       " WHERE attempt_id=?", (aid,))
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "awaiting_merge", actor_type="d")
        L.transition_task(t, "blocked", actor_type="d",
                          payload={"blocked_reason": "merge_conflict"})
        mr = "mr" + "2" * 29
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr, t, aid, head, "main", c0, "sha256:x", "merge_conflict",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        g.tick()
        row = L.conn.execute("SELECT head_sha FROM merge_requests"
                             " WHERE merge_request_id=?", (mr,)).fetchone()
        assert row["head_sha"] == head, "内容不等价时绝不改 head"
        ok("tree 不等价（内容有变）→ 拒绝借道，保持原 head 走人工")


def test_stale_head_redelivery_blocked():
    """短 attempt 交付与上条 merge_conflict MR 相同的 head → 拦住转 blocked。"""
    with tempfile.TemporaryDirectory(prefix="hu-7-") as d:
        origin, work, c0, c1, head = make_repo(d)
        L = Ledger(Path(tempfile.mkdtemp(prefix="hu-db4-")) / "ledger.db")
        notes = []

        def ssh(host, cmd):
            if "diff --name-only" in cmd:
                return 0, "deliver.txt\n"
            if "rev-parse main" in cmd or "merge-base" in cmd:
                return 0, f"{c1}\n"
            p = subprocess.run(["bash", "-c", cmd], cwd=str(work),
                               capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr

        g = GateRunner(L, {"h": FakeBridge("bridge/test")},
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
        # 历史上有 merge_conflict MR，head 就是当前分支 tip（工人没出新进展）
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("mr" + "3" * 29, t, aid, head, "main", c0, "sha256:x",
             "merge_conflict", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"))
        g.tick()
        assert L.get_task(t)["status"] == "blocked", L.get_task(t)["status"]
        ev = L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? AND"
            " event_type='delivery_stale_head_blocked'", (t,)).fetchone()
        assert ev, "缺 stale head 拦截审计 event"
        assert json.loads(ev["payload_json"])["head_sha"] == head
        # 不得再建第二条 MR（旧 head 复活被拦住）
        n = L.conn.execute("SELECT COUNT(*) c FROM merge_requests WHERE task_id=?",
                           (t,)).fetchone()["c"]
        assert n == 1, f"不应新建 MR，当前 {n} 条"
        ok("短 attempt 携旧 head 交付 → 转 blocked + 审计 event，不复活 MR")


def test_dirty_worktree_block_detection():
    """主克隆脏工作区被误判成内容冲突 → 无限重验循环（47845877 实证）。"""
    f = MergeGate._is_dirty_worktree_block
    assert f("error: Your local changes to the following files would be"
             " overwritten by merge:\n\thooks/kimi-memos-sync/memos-sync.mjs")
    assert f("error: The following untracked working tree files would be"
             " overwritten by merge:\n\ttests/test_kimi_recall.py")
    assert not f("CONFLICT (content): Merge conflict in a.py\n"
                 "Automatic merge failed; fix conflicts and then commit")
    assert not f("fatal: Not possible to fast-forward, aborting.")
    assert not f("")
    ok("脏工作区（local changes / untracked）识别为环境态，真冲突不误判")


if __name__ == "__main__":
    test_head_worktree_wins()
    test_head_branch_fallback()
    test_head_declared_fallback()
    test_gate_mr_uses_unified_head()
    test_merge_gate_adopts_rebased_head()
    test_merge_gate_refuses_non_equivalent_tree()
    test_stale_head_redelivery_blocked()
    test_dirty_worktree_block_detection()
    print(f"\n{len(PASS)} passed")
