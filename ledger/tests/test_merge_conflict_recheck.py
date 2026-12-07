"""FIX-CONFLICT-RECHECK：merge_conflict 误标加固测试。

运行：cd task-ledger && python3 tests/test_merge_conflict_recheck.py
场景（合同验收三条）：
1. add-add 真冲突（双方加同名文件不同内容）→ 保持 merge_conflict
2. 基线漂移但新增文件不重叠 → 自动解除回 approved + 审计 event
3. 重验限流：5 分钟内两次触发只干跑一次
"""
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _git_supports_merge_tree_write_tree() -> bool:
    """merge-tree --write-tree 需 git ≥2.38（环境前置，非产品逻辑）。"""
    try:
        out = subprocess.run(["git", "--version"], capture_output=True,
                             text=True).stdout
        m = re.search(r"(\d+)\.(\d+)", out)
        return bool(m) and (int(m.group(1)), int(m.group(2))) >= (2, 38)
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _git_supports_merge_tree_write_tree(),
    reason="git <2.38 不支持 merge-tree --write-tree（环境前置，非产品 bug）")
from ledger import Ledger  # noqa
from ledger.merge_gate import MergeGate  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  \u2713 {name}")


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {args}: {p.stderr}")
    return p.stdout.strip()


def build_repo_conflict(tmp):
    """add-add 真冲突仓：head 与 main 各自新增同名文件不同内容。"""
    origin = tmp / "origin.git"
    work = tmp / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    git(work, "config", "user.email", "t@t")
    git(work, "config", "user.name", "t")
    git(work, "branch", "-m", "main")
    (work / "base.txt").write_text("base")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c0")
    c0 = git(work, "rev-parse", "HEAD")
    (work / "seed.txt").write_text("seed")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c1")
    c1 = git(work, "rev-parse", "HEAD")          # fork 点
    git(work, "checkout", "-qb", "bridge/test")
    (work / "conflict.txt").write_text("worker")
    git(work, "add", ".")
    git(work, "commit", "-qm", "head")
    head = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "main")
    (work / "conflict.txt").write_text("mainline")
    git(work, "add", ".")
    git(work, "commit", "-qm", "main-advance")
    git(work, "push", "-q", "origin", "main")
    return origin, work, c0, c1, head


def build_repo_clean(tmp):
    """基线漂移但新增文件不重叠仓：head 加 file_b，main 加 file_c。"""
    origin = tmp / "origin2.git"
    work = tmp / "work2"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    git(work, "config", "user.email", "t@t")
    git(work, "config", "user.name", "t")
    git(work, "branch", "-m", "main")
    (work / "base.txt").write_text("base")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c0")
    c0 = git(work, "rev-parse", "HEAD")
    (work / "seed.txt").write_text("seed")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c1")
    c1 = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-qb", "bridge/test")
    (work / "file_b.txt").write_text("b")
    git(work, "add", ".")
    git(work, "commit", "-qm", "head")
    head = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "main")
    (work / "file_c.txt").write_text("c")
    git(work, "add", ".")
    git(work, "commit", "-qm", "main-advance")
    git(work, "push", "-q", "origin", "main")
    return origin, work, c0, c1, head


def make_gate(repo, now):
    L = Ledger(Path(tempfile.mkdtemp(prefix="rc-test-")) / "ledger.db")
    notes = []
    calls = {"merge_tree": 0}

    def ssh(host, cmd):
        if "merge-tree" in cmd:
            calls["merge_tree"] += 1
        p = subprocess.run(["bash", "-c", cmd], cwd=str(repo),
                           capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    g = MergeGate(L, notify=lambda t: notes.append(t), ssh=ssh,
                  bridges={}, now=now)
    return L, g, notes, calls


def mk_conflict_mr(L, repo, head, stale_base):
    t = L.create_task("T", json.dumps({"repo": str(repo), "prompt": "p",
                                       "host": "h",
                                       "target_branch": "main"}))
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
    mr = "mr" + "0" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, head, "main", stale_base, "sha256:x",
         "merge_conflict", "2026-01-01T00:00:00+00:00",
         "2026-01-01T00:00:00+00:00"))
    return t, mr


def test_true_conflict_kept():
    with tempfile.TemporaryDirectory(prefix="rc-tc-") as d:
        origin, work, c0, c1, head = build_repo_conflict(Path(d))
        L, g, notes, calls = make_gate(work, lambda: time.time())
        t, mr = mk_conflict_mr(L, work, head, c0)   # stale base → 触发重验
        g.tick()
        row = L.conn.execute("SELECT status FROM merge_requests"
                             " WHERE merge_request_id=?", (mr,)).fetchone()
        assert row["status"] == "merge_conflict", row["status"]
        assert calls["merge_tree"] == 1, calls
        task = L.get_task(t)
        assert task["status"] == "blocked"
        ok("真冲突保持 merge_conflict 且任务仍 blocked")


def test_false_conflict_resolved():
    with tempfile.TemporaryDirectory(prefix="rc-fc-") as d:
        origin, work, c0, c1, head = build_repo_clean(Path(d))
        L, g, notes, calls = make_gate(work, lambda: time.time())
        t, mr = mk_conflict_mr(L, work, head, c0)   # stale base → 触发重验
        g.tick()
        row = L.conn.execute("SELECT status FROM merge_requests"
                             " WHERE merge_request_id=?", (mr,)).fetchone()
        assert row["status"] == "approved", row["status"]
        assert calls["merge_tree"] == 1, calls
        task = L.get_task(t)
        assert task["status"] == "awaiting_merge", task["status"]
        ev = L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? AND"
            " event_type='merge_conflict_recheck_resolved'", (mr,)).fetchone()
        assert ev, "缺审计 event"
        payload = json.loads(ev["payload_json"])
        assert payload["recheck_head"] == head
        assert payload["recheck_base"] == c1 and payload["recheck_main"] == c1
        assert payload["recorded_target_base_sha"] == c0
        ok("假冲突自动解除回 approved + 三 sha 审计 event + 任务回 awaiting_merge")


def test_rate_limit():
    with tempfile.TemporaryDirectory(prefix="rc-rl-") as d:
        origin, work, c0, c1, head = build_repo_conflict(Path(d))
        clock = {"t": time.time()}
        L, g, notes, calls = make_gate(work, lambda: clock["t"])
        t, mr = mk_conflict_mr(L, work, head, c0)
        g.tick()
        assert calls["merge_tree"] == 1
        g.tick()
        assert calls["merge_tree"] == 1, "5 分钟内不应重复干跑"
        clock["t"] += 301
        g.tick()
        assert calls["merge_tree"] == 2, "过限流窗口后应重验"
        ok("限流：5 分钟内两次触发只干跑一次，超窗后重验")


if __name__ == "__main__":
    test_true_conflict_kept()
    test_false_conflict_resolved()
    test_rate_limit()
    print(f"\n{len(PASS)} passed")
