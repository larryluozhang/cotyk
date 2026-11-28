"""中间态可见性卡 + lost 复用窗口修复单测（2026-11-27 四案实证）。

覆盖：
1. merge_conflict 卡：MR 卡 merge_conflict 且任务非终态 → high 卡
   （含 mrid/task/冲突详情/建议动作）；任务终态/MR 解除 → 消卡；
2. 等待重派卡：任务 running/dispatched 且最新 attempt 终态超 grace
   → medium 卡；grace 窗口内不出卡；重派成功/任务转态 → 消卡；
3. lost 移出复用窗口：lost attempt 会话死 → 转 stale 新建 attempt
   不复用；会话活 → 保留复用窗口不新建；
4. 终态过滤统一 helper：lost_attempt 卡对终态任务不出卡
   （f7b06c6d 回归）。

运行：cd task-ledger && PYTHONPATH=. python3 tests/test_inbox_midstate_cards.py
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa
from ledger.inbox_cards import (merge_conflict_cards, redispatch_wait_cards,
                                sql_task_not_terminal, task_is_terminal,
                                TERMINAL_TASK_STATES)

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def fresh_db():
    tmp = Path(tempfile.mkdtemp(prefix="midstate-test-"))
    L = Ledger(tmp / "ledger.db")
    return tmp, L


def mk_task(L, title="T", status="pending"):
    t = L.create_task(title, json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}),
        force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    if status != "pending":
        for st in _path_to(status):
            L.transition_task(t, st, actor_type="d")
    return t


def _path_to(status):
    paths = {
        "running": ["dispatched", "running"],
        "dispatched": ["dispatched"],
        "awaiting_merge": ["dispatched", "running", "reviewing",
                           "awaiting_merge"],
        "blocked": ["blocked"],
        "merged": ["dispatched", "running", "reviewing", "awaiting_merge",
                   "merged"],
        "cancelled": ["cancelled"],
    }
    return paths[status]


def mk_attempt(L, t, no=1, status="lost", exit_reason="",
               updated_at=None, session_key="s1", host_id="h"):
    aid = L.create_attempt(t, dispatch_id=f"{t}:a{no}")
    L.conn.execute(
        "UPDATE attempts SET status=?, exit_reason=?, session_key=?,"
        " host_id=?, version=version+1, updated_at=COALESCE(?, updated_at)"
        " WHERE attempt_id=?",
        (status, exit_reason, session_key, host_id, updated_at, aid))
    return aid


def mk_mr(L, t, aid, status="merge_conflict"):
    mr = "mr" + "0" * 29
    now = _iso(datetime.now(timezone.utc))
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaHEAD", "main", "shaBASE", "sha256:x", status,
         now, now))
    return mr


# ---------- 1) merge_conflict 卡 ----------

def test_merge_conflict_card_trigger_and_clear():
    tmp, L = fresh_db()
    try:
        t = mk_task(L)
        aid = mk_attempt(L, t, status="completed")
        for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
            L.transition_task(t, st, actor_type="d")
        mr = mk_mr(L, t, aid, status="merge_conflict")
        # 核验失败原因落 merge_decisions（表由 change_risk 建立）
        from ledger.change_risk import ensure_pipeline_schema
        ensure_pipeline_schema(L.conn)
        L.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("md-x", mr, t, "push_non_fast_forward", "low", "v1",
             "shaHEAD", "shaBASE",
             json.dumps({"output_tail": "hint: Updates were rejected"}),
             _iso(datetime.now(timezone.utc))))

        cards = merge_conflict_cards(L.conn)
        assert len(cards) == 1, f"应出 1 张 merge_conflict 卡: {cards}"
        c = cards[0]
        assert c["kind"] == "merge_conflict" and c["severity"] == "high"
        assert c["merge_request_id"] == mr and c["task_id"] == t
        assert "push_non_fast_forward" in c["conflict_detail"]
        assert "rejected" in c["conflict_detail"]
        assert "approved" in c["suggested_action"]
        ok("merge_conflict 卡：触发含 mrid/task/详情/建议动作")

        # 消卡路径一：MR 重验解除回 approved
        L.conn.execute("UPDATE merge_requests SET status='approved'"
                       " WHERE merge_request_id=?", (mr,))
        assert merge_conflict_cards(L.conn) == []
        # 消卡路径二：任务转终态（owner 直合 SOP 后任务 merged）
        L.conn.execute("UPDATE merge_requests SET status='merge_conflict'"
                       " WHERE merge_request_id=?", (mr,))
        L.conn.execute("UPDATE tasks SET status='merged' WHERE task_id=?", (t,))
        assert merge_conflict_cards(L.conn) == [], "终态任务不得出卡"
        ok("merge_conflict 卡：MR 解除/任务终态自动消卡")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 2) 等待重派卡 ----------

def test_redispatch_wait_card_trigger_grace_and_clear():
    tmp, L = fresh_db()
    try:
        now = datetime.now(timezone.utc)
        old = _iso(now - timedelta(seconds=120))     # 早超 1 tick(20s)
        t = mk_task(L, status="running")
        aid = mk_attempt(L, t, status="lost",
                         exit_reason="attempt_timeout: 撞死线",
                         updated_at=old)

        cards = redispatch_wait_cards(L.conn, grace_seconds=20, now=now)
        assert len(cards) == 1, f"超 grace 应出等待重派卡: {cards}"
        c = cards[0]
        assert c["kind"] == "redispatch_wait" and c["severity"] == "medium"
        assert c["task_id"] == t and c["attempt_id"] == aid
        assert c["dead_attempt_status"] == "lost"
        assert c["death_cause"] == "attempt_timeout"
        assert "tick" in c["expected_redispatch"]
        ok("等待重派卡：running+死 attempt 超 grace 触发，含死因/预计重派")

        # grace 窗口内不出卡（正常判死→重派间隙）
        recent = _iso(now - timedelta(seconds=5))
        L.conn.execute("UPDATE attempts SET updated_at=? WHERE attempt_id=?",
                       (recent, aid))
        assert redispatch_wait_cards(L.conn, grace_seconds=20, now=now) == []
        ok("等待重派卡：grace 窗口内不出卡（不与正常重派间隙抢跑）")

        # 消卡路径一：重派成功（新建 attempt 回非终态）
        L.conn.execute("UPDATE attempts SET updated_at=? WHERE attempt_id=?",
                       (old, aid))
        L.conn.execute("UPDATE attempts SET status='stale' WHERE attempt_id=?",
                       (aid,))
        mk_attempt(L, t, no=2, status="launching")
        assert redispatch_wait_cards(L.conn, grace_seconds=20, now=now) == []
        ok("等待重派卡：重派成功（新 attempt 非终态）自动消卡")

        # 消卡路径二：任务转 blocked（monitor 判死升级）
        L.conn.execute("DELETE FROM attempts WHERE attempt_no=2")
        L.conn.execute("UPDATE attempts SET status='lost' WHERE attempt_id=?",
                       (aid,))
        L.conn.execute("UPDATE tasks SET status='blocked' WHERE task_id=?", (t,))
        assert redispatch_wait_cards(L.conn, grace_seconds=20, now=now) == []
        ok("等待重派卡：任务转态（blocked）自动消卡")

        # 终态任务不出卡（统一 helper 口径）
        L.conn.execute("UPDATE tasks SET status='running' WHERE task_id=?", (t,))
        L.conn.execute("UPDATE tasks SET status='merged' WHERE task_id=?", (t,))
        assert redispatch_wait_cards(L.conn, grace_seconds=20, now=now) == []
        ok("等待重派卡：merged 任务不出卡")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 3) lost 移出复用窗口 ----------

class AliveBridge:
    def __init__(self, alive):
        self.alive = alive
        self.busy_calls = 0

    def busy(self, sid):
        self.busy_calls += 1
        return self.alive

    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "b1", "base": "sha0",
                "commits_ahead": 0, "dirty": False, "untracked": [],
                "files": []}

    def find_by_dispatch_id(self, did):
        return None


def _mk_lost_task(L, fb):
    t = mk_task(L, status="running")
    aid = mk_attempt(L, t, status="lost",
                     exit_reason="attempt_timeout: deadline",
                     session_key="s1", host_id="h")
    return t, aid


def test_lost_dead_session_recycled_to_new_attempt():
    """lost + 死会话 → 转 stale 新建 attempt，绝不复用（c0a5729f 三案）。"""
    tmp = Path(tempfile.mkdtemp(prefix="lost-reuse-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = AliveBridge(alive=False)
    d = Dispatcher(L, {"h": fb}, notify=lambda x: None)
    d._ssh = lambda host, cmd: (0, "")
    try:
        t, aid = _mk_lost_task(L, fb)
        d.session_allocator.guard_scheduler()
        d._dispatch(t)
        old = L.get_attempt(aid)
        assert old["status"] == "stale", \
            f"死会话 lost attempt 应转 stale: {old['status']}"
        latest = L.latest_attempt(t)
        assert latest["attempt_id"] != aid, "必须新建 attempt 不复用"
        assert latest["attempt_no"] == old["attempt_no"] + 1
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt.lost_session_dead'"
            " AND aggregate_id=?", (aid,)).fetchone()
        assert ev, "应落 attempt.lost_session_dead 事件"
        ok("lost 复用窗口：死会话 → stale + 新建 attempt（dispatch_id 递进）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_lost_alive_session_keeps_reuse_window():
    """lost + 活会话（判死误伤）→ 保留复用窗口，不新建不转 stale。"""
    tmp = Path(tempfile.mkdtemp(prefix="lost-alive-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = AliveBridge(alive=True)
    d = Dispatcher(L, {"h": fb}, notify=lambda x: None)
    d._ssh = lambda host, cmd: (0, "")
    try:
        t, aid = _mk_lost_task(L, fb)
        d.session_allocator.guard_scheduler()
        d._dispatch(t)
        att = L.get_attempt(aid)
        assert att["status"] == "lost", f"活会话不得转 stale: {att['status']}"
        assert L.latest_attempt(t)["attempt_id"] == aid, "不得新建 attempt"
        assert fb.busy_calls >= 1, "复用前必须探测会话活性"
        ok("lost 复用窗口：活会话 → 保留复用窗口等收卷，不新建")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 4) 终态过滤统一 helper ----------

def test_terminal_filter_helper_consistency():
    assert task_is_terminal("merged") and task_is_terminal("cancelled")
    assert task_is_terminal("completed") and task_is_terminal("superseded")
    assert not task_is_terminal("running") and not task_is_terminal(None)
    frag = sql_task_not_terminal("t")
    for s in TERMINAL_TASK_STATES:
        assert f"'{s}'" in frag
    assert frag.startswith("t.status NOT IN")
    ok("终态过滤 helper：常量/SQL 片段/Python 判定同源")

    # f7b06c6d 回归：merged 任务的 lost attempt 不出失联卡（投影 SQL 直查）
    tmp, L = fresh_db()
    try:
        t = mk_task(L)
        mk_attempt(L, t, status="lost")
        for st in ("dispatched", "running", "reviewing", "awaiting_merge",
                   "merged"):
            L.transition_task(t, st, actor_type="d")
        rows = L.conn.execute(
            "SELECT a.attempt_id FROM attempts a "
            "JOIN tasks t ON t.task_id=a.task_id "
            "WHERE a.status IN ('suspected','lost')"
            f" AND {sql_task_not_terminal('t')}").fetchall()
        assert rows == [], "终态任务的 lost attempt 不得出失联卡"
        ok("终态过滤 helper：merged 任务 lost attempt 不出卡（f7b06c6d 回归）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_merge_conflict_card_trigger_and_clear()
    test_redispatch_wait_card_trigger_grace_and_clear()
    test_lost_dead_session_recycled_to_new_attempt()
    test_lost_alive_session_keeps_reuse_window()
    test_terminal_filter_helper_consistency()
    print(f"\n中间态可见性卡单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
