"""P2 统一 Recovery Controller 验收测试（backlog/p2-recovery-controller.md）。

覆盖合同验收矩阵：
1. 双恢复互斥：steering 唤醒与意图续接同 attempt 并发触发，只一个在途执行；
2. 等待四分类各自策略：WAIT_MACHINE 宽限不催 / WAIT_HUMAN 不催进 inbox /
   WAIT_EXTERNAL 重试预算 / YIELDED 可安全接管续跑；
3. 恢复预算：每 attempt 每触发类别限 N 次，超限升级 blocked + 审计事件；
4. 死会话接管重水合：分支有新提交 → 不判死，转 completed 走门禁 +
   recovery_takeover 事件；
5. recovery_id 幂等：重复触发直接返回在途记录，不双发 prompt。

运行：python3 -m pytest ledger/tests/test_recovery_controller_p2.py -q
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.recovery_controller import (
    RECOVERY_BUDGET, TRIGGER_CONTINUE_NUDGE, TRIGGER_STEERING_WAKE,
    TRIGGER_TAKEOVER, TRIGGER_WAIT_EXTERNAL, WAIT_EXTERNAL, WAIT_HUMAN,
    WAIT_MACHINE, WAIT_UNKNOWN, YIELDED, RecoveryController, recovery_id_of)


class FakeBridge:
    """最小桥假件：session_info/send_prompt 可编排。"""

    def __init__(self, *, busy=True, waiting_for=None, alive=True):
        self._busy = busy
        self._waiting_for = waiting_for
        self._alive = alive
        self.sent: list[tuple[str, str]] = []

    def session_info(self, sid):
        if not self._alive:
            raise ConnectionError("session dead")
        return {"busy": self._busy, "waiting_for": self._waiting_for}

    def send_prompt(self, sid, text, **kw):
        self.sent.append((sid, text))

    def busy(self, sid):
        if not self._alive:
            raise ConnectionError("bridge down")
        return self._busy


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


def make_task(L: Ledger) -> str:
    contract = json.dumps({"repo": "/tmp/repo", "prompt": "p",
                           "backend": "claude", "host": "mac"})
    tid = L.create_task("t", contract, force_dup=True)
    L.transition_task(tid, "pending", actor_type="human")
    L.transition_task(tid, "dispatched", actor_type="dispatcher")
    return tid


def make_attempt(L: Ledger, tid: str, n: int = 1) -> str:
    aid = L.create_attempt(tid, backend="claude", dispatch_id=f"{tid}:a{n}")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    L.conn.execute(
        "UPDATE attempts SET session_key=?, host_id=? WHERE attempt_id=?",
        ("sess-1", "mac", aid))
    return aid


def make_controller(L: Ledger, bridge: FakeBridge, **kw) -> RecoveryController:
    kw.setdefault("has_commits", lambda att: False)
    return RecoveryController(L, {"mac": bridge}, notify=lambda t: None, **kw)


class TestMutexAndIdempotency(unittest.TestCase):
    """验收 1 + 5：双恢复互斥 与 recovery_id 幂等。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.bridge = FakeBridge(busy=False)   # 空闲，可接收唤醒
        self.ctl = make_controller(self.L, self.bridge)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def test_double_recovery_mutex(self):
        """同一 attempt 触发 steering 唤醒后，意图续接并发到达：
        只有一个获得执行权（started），另一个挂起 superseded（mutex_held）。"""
        r1 = self.ctl.recover(self.aid, TRIGGER_STEERING_WAKE, prompt="wake")
        self.assertEqual(r1["outcome"], "started")
        r2 = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="nudge")
        self.assertEqual(r2["outcome"], "mutex_held")
        self.assertEqual(r2["inflight_trigger"], TRIGGER_STEERING_WAKE)
        # 只发了一次 prompt（在途动作独占执行权）
        self.assertEqual(len(self.bridge.sent), 1)
        # superseded 登记可审计
        row = self.L.conn.execute(
            "SELECT status FROM recovery_attempt_actions"
            " WHERE recovery_id=?", (r2["recovery_id"],)).fetchone()
        self.assertEqual(row["status"], "superseded")

    def test_recovery_id_idempotent(self):
        """重复触发（同 attempt 同原因同代次）直接返回在途记录，不双发。"""
        self.bridge._busy = True   # 机器等待：恢复可发起（非 HUMAN 红线）
        r1 = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="go")
        self.assertEqual(r1["outcome"], "started")
        rid = r1["recovery_id"]
        self.assertEqual(rid, recovery_id_of(self.aid, TRIGGER_CONTINUE_NUDGE, 1))
        # 重复触发同类别：幂等命中在途记录
        r2 = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="go")
        self.assertEqual(r2["outcome"], "inflight_duplicate")
        self.assertEqual(r2["recovery_id"], rid)
        self.assertEqual(len(self.bridge.sent), 1)   # 不双发
        # 收尾后下一代次可再发起（预算内）
        self.ctl.finish_recovery(rid, ok=True)
        r3 = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="go")
        self.assertEqual(r3["outcome"], "started")
        self.assertNotEqual(r3["recovery_id"], rid)


class TestWaitKindPolicies(unittest.TestCase):
    """验收 2：等待四分类各自策略。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def _ctl(self, bridge):
        return make_controller(self.L, bridge)

    def test_wait_machine_grace_no_nudge(self):
        """WAIT_MACHINE：busy 干活中，tick 宽限不催。"""
        bridge = FakeBridge(busy=True)
        ctl = self._ctl(bridge)
        att = self.L.get_attempt(self.aid)
        kind = ctl.classify_wait_kind(att, busy=True, snapshot_changed=True)
        self.assertEqual(kind, WAIT_MACHINE)
        # 该催/该等策略在 tick 路径生效（WAIT_MACHINE 宽限不催）
        out = ctl.tick_attempt(self.aid, busy=True, snapshot_changed=True,
                               nudge_prompt="nudge")
        self.assertEqual(out["action"], "grace")
        self.assertEqual(bridge.sent, [])   # 宽限不催

    def test_wait_human_no_nudge_inbox_visible(self):
        """WAIT_HUMAN：审批/输入等待绝不催，写 inbox 可见性事件。"""
        bridge = FakeBridge(busy=True, waiting_for="approval")
        ctl = self._ctl(bridge)
        att = self.L.get_attempt(self.aid)
        kind = ctl.classify_wait_kind(att, busy=True, snapshot_changed=False)
        self.assertEqual(kind, WAIT_HUMAN)
        r = ctl.recover(self.aid, TRIGGER_STEERING_WAKE, prompt="wake")
        self.assertEqual(r["outcome"], "wait_blocked")
        self.assertEqual(bridge.sent, [])
        ev = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='attempt.wait_human_visible'", (self.tid,)).fetchone()
        self.assertIsNotNone(ev)
        self.assertEqual(json.loads(ev["payload_json"])["wait_kind"], WAIT_HUMAN)

    def test_wait_external_retry_with_budget(self):
        """WAIT_EXTERNAL：bridge 不可达 → 分类外部等待；恢复走重试预算。"""
        bridge = FakeBridge(alive=False)   # 桥不可达
        ctl = self._ctl(bridge)
        att = self.L.get_attempt(self.aid)
        kind = ctl.classify_wait_kind(att, busy=None, snapshot_changed=False)
        self.assertEqual(kind, WAIT_EXTERNAL)
        # 桥恢复后重试可发起（占用预算）；会话已空闲（让出）→ 非 HUMAN 红线
        bridge._alive = True
        bridge._busy = False
        att = self.L.get_attempt(self.aid)
        ctl.classify_wait_kind(att, busy=False, snapshot_changed=False)
        r = ctl.recover(self.aid, TRIGGER_WAIT_EXTERNAL, prompt="retry")
        self.assertEqual(r["outcome"], "started")
        # 重试发起后分类随桥信号刷新（空闲让出）；外部等待分类已被消费记录
        self.assertEqual(ctl.wait_kind_of(self.aid), YIELDED)
        row = self.L.conn.execute(
            "SELECT trigger_kind FROM recovery_attempt_actions"
            " WHERE attempt_id=? AND status='inflight'", (self.aid,)).fetchone()
        self.assertEqual(row["trigger_kind"], TRIGGER_WAIT_EXTERNAL)

    def test_yielded_safe_takeover_resume(self):
        """YIELDED：工人主动让出（不忙且无进展）→ 可安全接管续跑。"""
        bridge = FakeBridge(busy=False)
        ctl = self._ctl(bridge)
        att = self.L.get_attempt(self.aid)
        kind = ctl.classify_wait_kind(att, busy=False, snapshot_changed=False)
        self.assertEqual(kind, YIELDED)
        r = ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="resume")
        self.assertEqual(r["outcome"], "started")
        self.assertEqual(len(bridge.sent), 1)


class TestRecoveryBudget(unittest.TestCase):
    """验收 3：预算耗尽升级 blocked + 审计。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.bridge = FakeBridge(busy=False)
        self.ctl = make_controller(self.L, self.bridge)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def test_budget_exhaustion_escalates_blocked(self):
        """每触发类别限 N 次；超限升级 blocked 并写审计事件。"""
        for i in range(RECOVERY_BUDGET):
            r = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="go")
            self.assertEqual(r["outcome"], "started")
            self.ctl.finish_recovery(r["recovery_id"], ok=False)
        self.assertEqual(self.ctl.budget_used(self.aid, TRIGGER_CONTINUE_NUDGE),
                         RECOVERY_BUDGET)
        # 第 N+1 次：预算耗尽
        r = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="go")
        self.assertEqual(r["outcome"], "budget_exhausted")
        self.assertEqual(r["used"], RECOVERY_BUDGET)
        # task 升级 blocked
        self.assertEqual(self.L.get_task(self.tid)["status"], "blocked")
        # 审计事件落账
        ev = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='recovery.budget_exhausted'",
            (self.tid,)).fetchone()
        self.assertIsNotNone(ev)
        payload = json.loads(ev["payload_json"])
        self.assertEqual(payload["trigger_kind"], TRIGGER_CONTINUE_NUDGE)
        self.assertEqual(payload["budget"], RECOVERY_BUDGET)
        # 其他触发类别预算独立（不连带封禁）
        r2 = self.ctl.recover(self.aid, TRIGGER_STEERING_WAKE, prompt="wake")
        self.assertEqual(r2["outcome"], "started")


class TestTakeoverRehydrate(unittest.TestCase):
    """验收 4：死会话接管重水合。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def test_dead_session_with_commits_taken_over(self):
        """会话死但分支有新提交 → 不判死，接管重建 + recovery_takeover 事件。"""
        bridge = FakeBridge(alive=False)
        completed = []
        ctl = make_controller(
            self.L, bridge,
            has_commits=lambda att: True,     # 分支有新提交（交付事实）
            session_allocator=None)
        ctl.session_allocator = _FakeAllocator(self.L)
        result = ctl.takeover_and_rehydrate(
            self.aid, complete_attempt=lambda a: completed.append(a))
        self.assertTrue(result["taken_over"])
        # 以交付物为准重建：attempt 结果由 complete_attempt 回调收卷
        self.assertEqual(completed, [self.aid])
        # recovery_takeover 事件 + 重水合上下文
        ev = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='recovery_takeover'", (self.tid,)).fetchone()
        self.assertIsNotNone(ev)
        payload = json.loads(ev["payload_json"])
        self.assertEqual(payload["rehydrate"]["contract_repo"], "/tmp/repo")
        self.assertIn("recovery_history", payload["rehydrate"])
        # 接管动作落账（trigger=recovery_takeover）
        row = self.L.conn.execute(
            "SELECT trigger_kind, status FROM recovery_attempt_actions"
            " WHERE attempt_id=?", (self.aid,)).fetchone()
        self.assertEqual(row["trigger_kind"], TRIGGER_TAKEOVER)
        self.assertEqual(row["status"], "done")

    def test_dead_session_without_commits_not_taken_over(self):
        """无交付事实：不接管（调用方继续原判死路径，保守方向）。"""
        bridge = FakeBridge(alive=False)
        ctl = make_controller(self.L, bridge, has_commits=lambda att: False)
        result = ctl.takeover_and_rehydrate(self.aid)
        self.assertFalse(result["taken_over"])
        self.assertEqual(result["reason"], "no_delivery_evidence")


class _FakeAllocator:
    """guarded 转换退化为裸 transition（与 autonomy2 测试同款假件）。"""

    def __init__(self, ledger):
        self.L = ledger

    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, to, **kw)

    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)


class TestTickPolicies(unittest.TestCase):
    """tick 按 wait_kind 采取不同策略（端到端策略面）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def test_tick_machine_grace(self):
        bridge = FakeBridge(busy=True)
        ctl = make_controller(self.L, bridge)
        out = ctl.tick_attempt(self.aid, busy=True, snapshot_changed=True,
                               nudge_prompt="nudge")
        self.assertEqual(out["action"], "grace")
        self.assertEqual(bridge.sent, [])

    def test_tick_human_inbox_visible(self):
        bridge = FakeBridge(busy=True, waiting_for="input")
        ctl = make_controller(self.L, bridge)
        out = ctl.tick_attempt(self.aid, busy=True, snapshot_changed=False,
                               nudge_prompt="nudge")
        self.assertEqual(out["action"], "inbox_visible")
        self.assertEqual(bridge.sent, [])

    def test_tick_yielded_recovers(self):
        bridge = FakeBridge(busy=False)
        ctl = make_controller(self.L, bridge)
        out = ctl.tick_attempt(self.aid, busy=False, snapshot_changed=False,
                               nudge_prompt="resume")
        self.assertTrue(out["action"].startswith("recover_"))
        self.assertEqual(len(bridge.sent), 1)

    def test_tick_unknown_bounded_diagnosis(self):
        bridge = FakeBridge(busy=False)
        bridge.session_info = lambda sid: None   # 会话信息缺失
        ctl = make_controller(self.L, bridge)
        out = ctl.tick_attempt(self.aid, busy=False, snapshot_changed=False,
                               nudge_prompt="nudge")
        self.assertEqual(out["wait_kind"], WAIT_UNKNOWN)
        self.assertEqual(out["action"], "bounded_diagnosis")
        self.assertEqual(bridge.sent, [])


class TestSteerInProgressTurn(unittest.TestCase):
    """steer 仅用于进行中 turn：已完成 turn 只能 turn/start 新开。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.bridge = FakeBridge(busy=False)
        self.ctl = make_controller(self.L, self.bridge)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def _insert_turn(self, state: str, seq: int = 1) -> str:
        import uuid as _u
        key = _u.uuid4().hex
        binding_id = f"binding-{self.tid}-{seq}"
        # task_sessions FK：先建会话绑定行（幂等，同 binding 不重建）
        self.L.conn.execute(
            "INSERT OR IGNORE INTO task_sessions"
            " (id, task_id, session_id, generation, state, backend, host_id,"
            "  idempotency_key, create_reason_code, create_evidence_json,"
            "  resolved_target_json, target_fingerprint, request_hash,"
            "  create_fencing_token, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),"
            "         datetime('now'))",
            (binding_id, self.tid, f"sess-{seq}", seq, "ACTIVE", "claude",
             "mac", f"{self.tid}:{seq}", "FIRST_SESSION", "{}", "{}",
             "{}", "hash", 1))
        self.L.conn.execute(
            "INSERT INTO session_turns (idempotency_key, binding_id,"
            " attempt_id, delivery_id, turn_sequence, request_hash, state,"
            " fencing_token, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))",
            (key, binding_id, self.aid, f"{self.aid}:d{seq}", seq,
             "hash", state, 1))
        return key

    def test_steer_blocked_on_completed_turn(self):
        """当前 turn 已 COMPLETED → steering 唤醒不再直接 re-steer 同一会话，
        返回 turn_completed（续接须 turn/start 新开）。"""
        self._insert_turn("COMPLETED")
        r = self.ctl.recover(self.aid, TRIGGER_STEERING_WAKE, prompt="wake")
        self.assertEqual(r["outcome"], "turn_completed")
        self.assertEqual(r["turn_state"], "COMPLETED")
        self.assertEqual(self.bridge.sent, [])   # 不注入已完成会话

    def test_steer_allowed_on_in_progress_turn(self):
        """当前 turn SUBMITTED（进行中）→ steering 可正常唤醒。"""
        self._insert_turn("SUBMITTED")
        r = self.ctl.recover(self.aid, TRIGGER_STEERING_WAKE, prompt="wake")
        self.assertEqual(r["outcome"], "started")
        self.assertEqual(len(self.bridge.sent), 1)

    def test_continue_nudge_not_blocked_by_completed_turn(self):
        """已完成 turn 的意图续接不被 steer 闸挡住：continue_nudge 走
        turn/start 新开（submit_turn 建新 turn），符合"只能新开"语义。"""
        self._insert_turn("COMPLETED")
        r = self.ctl.recover(self.aid, TRIGGER_CONTINUE_NUDGE, prompt="go")
        self.assertEqual(r["outcome"], "started")
        self.assertEqual(len(self.bridge.sent), 1)


class TestMonitorDefersSteeringOnCompletedTurn(unittest.TestCase):
    """monitor 静默唤醒遇已完成 turn：turn_completed 让行收卷，不判死不崩。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.bridge = FakeBridge(busy=False)   # _try_recovery 要求会话空闲可唤醒
        from ledger.monitor import Monitor
        self.mon = Monitor(self.L, {"mac": self.bridge}, notify=lambda t: None)
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def _insert_turn(self, state: str, seq: int = 1) -> str:
        import uuid as _u
        key = _u.uuid4().hex
        binding_id = f"mb-{self.tid}-{seq}"
        self.L.conn.execute(
            "INSERT OR IGNORE INTO task_sessions"
            " (id, task_id, session_id, generation, state, backend, host_id,"
            "  idempotency_key, create_reason_code, create_evidence_json,"
            "  resolved_target_json, target_fingerprint, request_hash,"
            "  create_fencing_token, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),"
            "         datetime('now'))",
            (binding_id, self.tid, "sess-1", seq, "ACTIVE", "claude",
             "mac", f"{self.tid}:{seq}", "FIRST_SESSION", "{}", "{}",
             "{}", "hash", 1))
        self.L.conn.execute(
            "INSERT INTO session_turns (idempotency_key, binding_id,"
            " attempt_id, delivery_id, turn_sequence, request_hash, state,"
            " fencing_token, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))",
            (key, binding_id, self.aid, f"{self.aid}:d{seq}", seq,
             "hash", state, 1))
        return key

    def test_try_recovery_defers_when_turn_completed(self):
        """steering 唤醒遇 COMPLETED turn → _try_recovery 返回 True（让行
        收卷流程），不抛 KeyError、不发唤醒 prompt、不判死。"""
        self._insert_turn("COMPLETED")
        out = self.mon._try_recovery(
            self.aid, self.bridge, "sess-1", now=100.0,
            silent_for=999.0, limit=30.0)
        self.assertTrue(out)                       # 让行，不判死
        self.assertEqual(self.bridge.sent, [])     # 不 re-steer 已完成会话
        self.assertEqual(self.L.get_attempt(self.aid)["status"], "running")

    def test_try_recovery_wakes_when_turn_in_progress(self):
        """steering 唤醒遇 SUBMITTED turn（进行中）→ 正常发起唤醒。"""
        self._insert_turn("SUBMITTED")
        out = self.mon._try_recovery(
            self.aid, self.bridge, "sess-1", now=100.0,
            silent_for=999.0, limit=30.0)
        self.assertTrue(out)
        self.assertEqual(len(self.bridge.sent), 1)


class TestLeftoverDevServerNotBlockCompletion(unittest.TestCase):
    """反向验收：残留 dev server（会话忙但不产交付）不得阻止完成。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.bridge = FakeBridge(busy=True)   # dev server 挂住会话，busy 恒 True
        self.tid = make_task(self.L)
        self.aid = make_attempt(self.L, self.tid)

    def test_busy_session_with_committed_delivery_taken_over(self):
        """会话忙（残留 dev server）但分支已有交付事实 → 接管重建结果转
        completed，不判死、不阻塞完成；residual busy 不得卡住交付。"""
        completed = []
        ctl = make_controller(
            self.L, self.bridge,
            has_commits=lambda att: True,     # 分支已有新提交（交付事实）
            session_allocator=None)
        ctl.session_allocator = _FakeAllocator(self.L)
        result = ctl.takeover_and_rehydrate(
            self.aid, complete_attempt=lambda a: completed.append(a))
        self.assertTrue(result["taken_over"])
        self.assertEqual(completed, [self.aid])   # 完成不被 busy 阻塞
        self.assertEqual(self.bridge.sent, [])    # 不重发 prompt（非 steer）
        row = self.L.conn.execute(
            "SELECT trigger_kind, status FROM recovery_attempt_actions"
            " WHERE attempt_id=?", (self.aid,)).fetchone()
        self.assertEqual(row["trigger_kind"], TRIGGER_TAKEOVER)
        self.assertEqual(row["status"], "done")


if __name__ == "__main__":
    unittest.main()
