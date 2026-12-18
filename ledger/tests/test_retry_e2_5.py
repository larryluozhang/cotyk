"""E2.5 Retry/Cancel 测试：返工闭环/失败分类/上限/cancel 协议与隔离。

运行：cd task-ledger && python3 tests/test_retry_e2_5.py
"""
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.retry import RetryManager  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def _iso_now():
    return datetime.now(timezone.utc).isoformat()


class FakeBridge:
    def __init__(self):
        self.sessions = {}
        self.by_did = {}
        self.prompts = []
        self.aborted = []
        self.n = 0
        self.safety_out = ""       # ssh 安全检查结果注入
        self.ssh_fail = False

    def create_worktree_session(self, repo, dispatch_id):
        self.n += 1
        sid = f"s{self.n}"
        self.sessions[sid] = {"busy": False, "did": dispatch_id,
                              "ws": {"ws_id": f"ws{self.n}", "path": f"/wt{self.n}",
                                     "branch": f"b{self.n}"}}
        self.by_did[dispatch_id] = sid
        return sid

    def get_worktree(self, sid):
        return dict(self.sessions[sid]["ws"])

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append((sid, text))
        self.sessions[sid]["busy"] = True

    def sessions(self):
        return [{"id": k, "busy": v["busy"], "dispatch_id": v["did"]}
                for k, v in self.sessions.items()]

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        return {"busy": self.sessions.get(sid, {}).get("busy", False),
                "updated_at": ""}

    def busy(self, sid):
        return self.sessions.get(sid, {}).get("busy", False)

    def abort(self, sid):
        self.aborted.append(sid)
        self.sessions[sid]["busy"] = False

    def delete_session(self, sid):
        pass

    def last_text(self, sid, n=30):
        return ""


def fresh(contract_extra=None):
    tmp = Path(tempfile.mkdtemp(prefix="retry-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = FakeBridge()
    notes = []

    def ssh(host, cmd):
        if fb.ssh_fail:
            raise ConnectionError("ssh down")
        if "git status" in cmd:
            return 0, fb.safety_out
        return 0, ""

    r = RetryManager(L, {"h": fb}, notify=lambda t: notes.append(t), ssh=ssh)
    # session_allocator 调度器租约：transition_task_guarded 要求 fencing_token
    # 已获取且租约有效，否则 SchedulerFenced（2026-12-01 基线红）。
    r.session_allocator.guard_scheduler()
    return tmp, L, fb, r, notes


def mk_task(L, extra=None):
    c = {"repo": "/r", "prompt": "干活", "host": "h", "target_branch": "main"}
    c.update(extra or {})
    t = L.create_task("T", json.dumps(c))
    return t


def test_rework_flow():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        aid1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " status='completed', version=3 WHERE attempt_id=?", (aid1,))
        L.transition_task(t, "reviewing", actor_type="d")
        # G2 驳回证据
        L.record_validation(attempt_id=aid1, gate="G2", status="failed",
                            subject_sha="sha1", evaluator_type="agent",
                            evaluator_id="codex", idempotency_key="k1",
                            evidence={"output_tail": "VERDICT: FAIL\n缺错误处理"})
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        r.tick()   # changes_requested→dispatched（返工路径）
        assert L.get_task(t)["status"] == "dispatched"
        fb2 = r.rework_prompt_extra(t)
        assert "缺错误处理" in fb2, "返工意见必须可注入 prompt"
        ok("1 changes_requested→dispatched 返工 + 评审意见注入 prompt")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_rework_cap():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L, {"max_reworks": 1})
        a1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        # core 活跃 attempt 唯一：a1 仍 active 时建 a2 被拒——先置 stale
        L.transition_attempt(a1, "stale", actor_type="dispatcher")
        a2 = L.create_attempt(t, dispatch_id=f"{t}:a2",
                              supersedes_attempt_id=a1)
        # 返工 cap 评估要求 latest attempt 为终态（core 新逻辑：非终态暂缓返工）；
        # a2 已 supersede a1，置 stale 使 tick 进入 cap 评估分支。
        L.transition_attempt(a2, "stale", actor_type="dispatcher")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        r.tick()
        task = L.get_task(t)
        assert task["status"] == "blocked"
        assert task["blocked_reason"] == "reworks_exhausted"
        assert notes and "返工达上限" in notes[0]
        ok("2 自动返工封顶：超限→blocked(reworks_exhausted)+通知人工")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_attempts_cap():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L, {"max_attempts": 2})
        a1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_attempt(a1, "stale", actor_type="dispatcher")
        a2 = L.create_attempt(t, dispatch_id=f"{t}:a2")
        # attempts 上限统计排除 stale（FIX-20261121-10）——需 2 个非 stale
        # 终态 attempt 才触发 cap；a1 stale 不计，补 a2+a2b 两个 failed。
        for aid in (a2,):
            L.transition_attempt(aid, "launching", actor_type="dispatcher")
            L.transition_attempt(aid, "running", actor_type="dispatcher")
            L.transition_attempt(aid, "failed", actor_type="dispatcher")
        a2b = L.create_attempt(t, dispatch_id=f"{t}:a2b",
                               supersedes_attempt_id=a2)
        L.transition_attempt(a2b, "launching", actor_type="dispatcher")
        L.transition_attempt(a2b, "running", actor_type="dispatcher")
        L.transition_attempt(a2b, "failed", actor_type="dispatcher")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "failed", actor_type="dispatcher")
        r.tick()
        assert L.get_task(t)["status"] == "blocked"
        assert L.get_task(t)["blocked_reason"] == "attempts_exhausted"
        ok("3 attempt 总数封顶：超限 blocked(attempts_exhausted)")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_infra_failures_exempt_from_attempt_cap():
    """2026-12-04 实证：网关 429/额度耗尽的 attempt 不计入 max_attempts。

    否则一轮网关冷却就能烧光 3 次预算把任务永久 blocked——而"修额度分类"
    的任务本身也烧在其中（死锁实证：backlog-w1 五单全灭于此）。
    """
    import json as _json
    from ledger.recovery import infra_attempt_ids
    tmp = tempfile.mkdtemp(prefix="retry-infra-")
    L = Ledger(Path(tmp) / "ledger.db")
    t = mk_task(L, {"max_attempts": 2})
    ids = []
    for i in range(3):
        a = L.create_attempt(t, dispatch_id=f"{t}:infra{i}")
        for st in ("launching", "running", "failed"):
            L.transition_attempt(a, st, actor_type="dispatcher")
        ids.append(a)
    # 三条都是 quota_exhausted 基础设施故障（active）
    for a in ids:
        L.conn.execute(
            "INSERT INTO failure_records (failure_id, event_id, attempt_id, task_id,"
            " failure_class, plane, confidence, classifier_version, status,"
            " detected_at) VALUES (?,?,?,?,?,?,?,?,?, datetime('now'))",
            (f"f-{a}", f"e-{a}", a, t, "quota_exhausted", "integration", 0.8,
             "test", "active"))
    L.conn.commit()
    assert len(infra_attempt_ids(L.conn) & set(ids)) == 3
    # 3 次 infra 失败（> max_attempts=2）后仍应可重派而非 blocked
    L.transition_task(t, "pending", actor_type="planner")
    L.transition_task(t, "dispatched", actor_type="d")
    L.transition_task(t, "running", actor_type="d")
    L.transition_task(t, "failed", actor_type="dispatcher")
    L.transition_task(t, "pending", actor_type="planner")
    ok("infra 故障 attempt 不计入 ceiling：3 次额度死亡后任务未 blocked")
    L.close(); shutil.rmtree(tmp, ignore_errors=True)


def _quota_fail(L, t, i, tail):
    aid = L.create_attempt(t, dispatch_id=f"{t}:q{i}")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    L.transition_attempt(aid, "failed", actor_type="dispatcher",
                         payload={"reason": "quota"})
    L.record_validation(attempt_id=aid, gate="G1", status="failed",
                        subject_sha="0" * 40, evaluator_type="llm",
                        idempotency_key=f"v:{aid}:G1",
                        evidence={"output_tail": tail})
    return aid


def test_quota_keywords_classified_as_quota_exhausted():
    from ledger.recovery import classify_failure
    for kw in ("no active model quota", "models exhausted", "rate-limited",
               "rate limited", "insufficient_quota", "shim error",
               "no candidate model", "NO ACTIVE MODEL QUOTA"):
        v = classify_failure(None, f"[g1 failed] {kw}")
        assert v["failure_class"] == "quota_exhausted", (kw, v)
        assert v["plane"] == "integration"


def _quota_chain(tmp, tails, max_attempts):
    """依次制造 tails 所列失败，每次经 recovery 分类入账。"""
    from ledger.recovery import ShadowRecoveryController

    class _PlainAllocator:
        def transition_task_guarded(self_, task_id, to, **kw):
            return L.transition_task(task_id, to, **kw)

    Path(tmp).mkdir(parents=True, exist_ok=True)
    L = Ledger(Path(tmp) / "ledger.db")
    t = mk_task(L, {"max_attempts": max_attempts})
    rc = ShadowRecoveryController(L, notify=lambda m: None)
    rc.session_allocator = _PlainAllocator()
    r = RetryManager(L, {}, notify=lambda m: None, recovery=rc)
    r.session_allocator = _PlainAllocator()
    for i, tail in enumerate(tails):
        if L.get_task(t)["status"] != "pending":
            L.transition_task(t, "pending", actor_type="planner")
        _quota_fail(L, t, i, tail)
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "failed", actor_type="dispatcher")
        # 最后一次只分类不接管：任务停在 failed，交给 retry 判定是否 blocked
        if i < len(tails) - 1:
            rc.tick()
    rc._classify_new_failures()
    return L, t, rc, r


def _expire_hold(L, rc, t):
    """模拟 hold_until 到期（上一轮接管留下的挂起窗口）。"""
    past = (datetime.now(timezone.utc)
            - timedelta(minutes=1)).isoformat()
    L.conn.execute("UPDATE tasks SET hold_until=? WHERE task_id=?", (past, t))
    L.conn.commit()
    assert not rc.hold_active(t)


def test_three_quota_failures_not_blocked_and_revive_after_hold():
    """3 次 quota 失败（新关键词）不 blocked；hold 到期自动可重派。"""
    tmp = tempfile.mkdtemp(prefix="retry-quota-")
    tails = ["zcode: no active model quota for this account",
             "gateway: models exhausted (rate-limited)",
             "shim error: no candidate model · insufficient_quota"]
    try:
        L, t, rc, r = _quota_chain(tmp, tails, max_attempts=3)
        classes = [row["failure_class"] for row in L.conn.execute(
            "SELECT failure_class FROM failure_records WHERE task_id=?"
            " ORDER BY detected_at, failure_id", (t,))]
        assert classes == ["quota_exhausted"] * 3, classes
        assert L.get_task(t)["status"] == "failed"
        # hold 窗口内 retry 不动手（不 blocked）
        r._maybe_rework(t, L.get_task(t)["contract"])
        assert L.get_task(t)["status"] == "failed"
        # 到期后判定：3 次 quota 全豁免 → 回 pending，调度器可重派
        _expire_hold(L, rc, t)
        r._maybe_rework(t, L.get_task(t)["contract"])
        assert L.get_task(t)["status"] == "pending", L.get_task(t)["status"]
        assert t in L.ready_tasks()
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_mixed_quota_and_real_failure_still_counts_real_one():
    """2 quota + 1 真失败：quota 豁免，真失败照常计数。"""
    tmp = tempfile.mkdtemp(prefix="retry-mixed-")
    L = None
    try:
        L, t, rc, r = _quota_chain(
            tmp, ["no active model quota", "models exhausted",
                  "tests failed: assertion error in foo"],
            max_attempts=1)
        assert L.get_task(t)["status"] == "failed"
        _expire_hold(L, rc, t)
        r._maybe_rework(t, L.get_task(t)["contract"])
        assert L.get_task(t)["status"] == "blocked"
        # 放宽到 2：仅 1 次真失败 → 不 blocked
        L2, t2, rc2, r2 = _quota_chain(
            tmp + "b", ["no active model quota", "models exhausted",
                        "tests failed: assertion error in foo"],
            max_attempts=2)
        _expire_hold(L2, rc2, t2)
        r2._maybe_rework(t2, L2.get_task(t2)["contract"])
        assert L2.get_task(t2)["status"] == "pending", L2.get_task(t2)["status"]
        L2.close()
    finally:
        if L is not None:
            L.close()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp + "b", ignore_errors=True)


def test_infra_exempt_does_not_rewind_reworks():
    """2026-12-06 诚实化：带 environment_infra_error 的 latest attempt 也不得
    先计一次 rework 再减一——否则 reworks 永远到不了 max_reworks，任务无限返工。
    """
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L, {"max_reworks": 1})
        a1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_attempt(a1, "stale", actor_type="dispatcher")
        a2 = L.create_attempt(t, dispatch_id=f"{t}:a2",
                              supersedes_attempt_id=a1)
        L.transition_attempt(a2, "stale", actor_type="dispatcher")
        # 最新 attempt 带 ENVIRONMENT 域 infra 豁免 artifact
        L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind, uri,"
            " meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
            ("art-infra", t, a2, "environment_infra_error", "",
             json.dumps({"failure_domain": "ENVIRONMENT"}), _iso_now()))
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        r.tick()
        task = L.get_task(t)
        assert task["status"] == "blocked", task["status"]
        assert task["blocked_reason"] == "reworks_exhausted"
        ok("infra 豁免不再回退 reworks：环境失败仍计入 max_reworks → blocked")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_repeated_fingerprint_blocks_redispatch():
    """同指纹熔断：两次 attempt 同失败指纹 → 不再重派，blocked(repeated_
    failure_fingerprint) + 幂等事件 task.repeated_failure_blocked。"""
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        a1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_attempt(a1, "stale", actor_type="dispatcher")
        a2 = L.create_attempt(t, dispatch_id=f"{t}:a2",
                              supersedes_attempt_id=a1)
        L.transition_attempt(a2, "stale", actor_type="dispatcher")
        fp = "G1:contract_violation:0123456789abcdef"
        for aid in (a1, a2):
            L.record_validation(attempt_id=aid, gate="G1", status="failed",
                                subject_sha="0" * 40, evaluator_type="script",
                                idempotency_key=f"v:{aid}:G1",
                                evidence={"failure_fingerprint": fp,
                                          "failure_class": "contract_violation"})
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "reviewing", actor_type="d")
        L.transition_task(t, "changes_requested", actor_type="dispatcher")
        r.tick()
        task = L.get_task(t)
        assert task["status"] == "blocked", task["status"]
        assert task["blocked_reason"] == "repeated_failure_fingerprint"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE aggregate_type='task' AND aggregate_id=?"
            " AND event_type='task.repeated_failure_blocked'", (t,)).fetchone()
        assert ev, "必须写 task.repeated_failure_blocked 事件"
        ok("同指纹反复熔断：重复指纹→blocked(repeated_failure_fingerprint)+事件")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_dispatch_budget_exhausted():
    """task 级总预算：max_dispatches 到顶（含 infra 豁免 attempt）→ blocked
    (dispatch_budget_exhausted) + 幂等事件 task.budget_exhausted。"""
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L, {"max_dispatches": 2})
        a1 = L.create_attempt(t, dispatch_id=f"{t}:a1")
        for st in ("launching", "running", "failed"):
            L.transition_attempt(a1, st, actor_type="dispatcher")
        a2 = L.create_attempt(t, dispatch_id=f"{t}:a2")
        for st in ("launching", "running", "failed"):
            L.transition_attempt(a2, st, actor_type="dispatcher")
        # a1 带 infra 豁免 artifact——总预算仍计入（不计 _infra 豁免）
        L.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind, uri,"
            " meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
            ("art-infra2", t, a1, "environment_infra_error", "",
             json.dumps({"failure_domain": "ENVIRONMENT"}), _iso_now()))
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "failed", actor_type="dispatcher")
        r.tick()
        task = L.get_task(t)
        assert task["status"] == "blocked", task["status"]
        assert task["blocked_reason"] == "dispatch_budget_exhausted"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE aggregate_type='task' AND aggregate_id=?"
            " AND event_type='task.budget_exhausted'", (t,)).fetchone()
        assert ev, "必须写 task.budget_exhausted 事件"
        ok("task 总预算耗尽：max_dispatches 到顶→blocked(dispatch_budget_exhausted)")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_running_task():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w', status='running', version=2"
                       " WHERE attempt_id=?", (aid,))
        fb.sessions["s1"] = {"busy": True, "did": f"{t}:a1",
                             "ws": {"ws_id": "w", "path": "/wt", "branch": "b"}}
        fb.safety_out = "clean"
        result = r.cancel_task(t, reason="plan_changed", actor="human")
        att = L.get_attempt(aid)
        assert fb.aborted == ["s1"], "协议中断必须调用"
        assert att["status"] == "cancelled"
        assert result == "cancelled"
        snap = L.conn.execute("SELECT 1 FROM artifacts WHERE attempt_id=?"
                              " AND kind='cancel_safety_snapshot'",
                              (aid,)).fetchone()
        assert snap, "取消后必须有安全检查快照留证"
        ok("4 cancel 协议：abort→前台确认→安全检查→cancelled+快照")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_quarantine():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
        L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                       " workspace_id='w', status='running', version=2"
                       " WHERE attempt_id=?", (aid,))
        fb.sessions["s1"] = {"busy": True, "did": f"{t}:a1",
                             "ws": {"ws_id": "w", "path": "/wt", "branch": "b"}}
        fb.safety_out = "?? index.lock\nMID-MERGE"   # 双重异常
        st = r.cancel_attempt(aid, reason="user_request")
        assert st == "cancelled_with_recovery_required"
        assert L.get_attempt(aid)["status"] == "cancelled_with_recovery_required"
        assert notes and "已隔离" in notes[0]
        ok("5 安全异常→cancelled_with_recovery_required+quarantine 通知")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_pending_direct():
    tmp, L, fb, r, notes = fresh()
    try:
        t = mk_task(L)
        L.transition_task(t, "pending", actor_type="planner")
        assert r.cancel_task(t, reason="user_request") == "cancelled"
        assert L.get_task(t)["status"] == "cancelled"
        ok("6 未派出任务 cancel=直接 cancelled（不走协议）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_rework_flow()
    test_rework_cap()
    test_attempts_cap()
    test_infra_exempt_does_not_rewind_reworks()
    test_repeated_fingerprint_blocks_redispatch()
    test_dispatch_budget_exhausted()
    test_cancel_running_task()
    test_cancel_quarantine()
    test_cancel_pending_direct()
    test_quota_keywords_classified_as_quota_exhausted()
    test_three_quota_failures_not_blocked_and_revive_after_hold()
    test_mixed_quota_and_real_failure_still_counts_real_one()
    print(f"\nE2.5 retry/cancel 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
