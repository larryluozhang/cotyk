"""AUTO-2 验收测试（规格书 docs/autonomy-v1.0-spec.md §1/§5）。

- 额度墙集成：quota 失败 → recovery 接管挂起（不烧 attempt）→ 幂等 →
  窗口到期自动复活；
- 三 scope 熔断器：CLOSED→OPEN→HALF_OPEN→CLOSED 状态机 + 渐进重开；
- Retry Budget：80/20 日预算窗口、SQLite 持久化重启不清零、耗尽停返工；
- 成本归集：claude/codex/kimi 三源 + cost_confidence 三档 + zcode quota_unit。

运行：python3 -m pytest ledger/tests/test_autonomy2_recovery_budget.py -q
（或 python3 ledger/tests/test_autonomy2_recovery_budget.py）
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.budget import (RetryBudget, collect_claude_usage, collect_codex_usage,
                           collect_kimi_usage, sync_costs, today_cst)
from ledger.circuit_breakers import CircuitBreakers
from ledger.recovery import ShadowRecoveryController, DDL_CIRCUIT_BREAKERS


class _PlainAllocator:
    """测试假 allocator：guarded 转换退化为裸 transition_task
    （reject-feedback-01 之后 retry/recovery 依赖 transition_task_guarded）。"""
    def __init__(self, ledger):
        self.L = ledger
    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


def make_task(L: Ledger, backend="claude") -> str:
    contract = json.dumps({"repo": "/tmp/repo", "prompt": "p",
                           "backend": backend, "host": "mac"})
    tid = L.create_task("t", contract, force_dup=True)
    L.transition_task(tid, "pending", actor_type="human")
    return tid


def fail_attempt(L: Ledger, tid: str, exit_reason: str) -> str:
    aid = L.create_attempt(tid, backend="claude", dispatch_id=f"{tid}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET exit_reason=? WHERE attempt_id=?",
                   (exit_reason, aid))
    L.transition_attempt(aid, "failed", actor_type="dispatcher",
                         payload={"reason": "infra"})
    L.transition_task(tid, "dispatched", actor_type="dispatcher")
    return aid


class QuotaWallTest(unittest.TestCase):
    """验收场景：模拟 quota 失败 → 挂起不烧 attempt → 窗口到自动复活。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.tid = make_task(self.L)
        self.aid = fail_attempt(self.L, self.tid,
                                "exit 1: 429 quota exceeded (usage limit)")
        self.rc = ShadowRecoveryController(self.L, notify=lambda t: None)
        self.rc.session_allocator = _PlainAllocator(self.L)

    def test_quota_suspend_no_attempt_burn(self):
        self.L.transition_task(self.tid, "failed", actor_type="dispatcher")
        self.rc.tick()
        task = self.L.get_task(self.tid)
        # 任务回 pending 且带 hold_until；不创建新 attempt
        self.assertEqual(task["status"], "pending")
        self.assertTrue(task["hold_until"])
        self.assertEqual(self.L.conn.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=?",
            (self.tid,)).fetchone()["c"], 1)
        # failure_records active + recovery_actions 幂等键
        fr = self.L.conn.execute(
            "SELECT status, failure_class FROM failure_records"
            " WHERE task_id=?", (self.tid,)).fetchone()
        self.assertEqual(fr["status"], "active")
        self.assertEqual(fr["failure_class"], "quota_exhausted")
        act = self.L.conn.execute(
            "SELECT idempotency_key, status FROM recovery_actions"
            " WHERE action='suspend_until_reset'").fetchone()
        self.assertIn(":suspend_until_reset:0", act["idempotency_key"])
        self.assertEqual(act["status"], "done")

    def test_idempotent_restart_no_double_execution(self):
        self.L.transition_task(self.tid, "failed", actor_type="dispatcher")
        self.rc.tick()
        n = self.L.conn.execute(
            "SELECT COUNT(*) c FROM recovery_actions WHERE"
            " action='suspend_until_reset'").fetchone()["c"]
        self.rc.tick()  # 模拟调度器崩溃重启后再 tick
        self.assertEqual(self.L.conn.execute(
            "SELECT COUNT(*) c FROM recovery_actions WHERE"
            " action='suspend_until_reset'").fetchone()["c"], n, 1)

    def test_window_expiry_auto_revive(self):
        self.L.transition_task(self.tid, "failed", actor_type="dispatcher")
        self.rc.tick()
        self.assertTrue(self.rc.hold_active(self.tid))
        # 窗口到期：hold_until 置为过去 → 不再挂起，调度器可重派（自动复活）
        past = (datetime.now(timezone.utc)
                - timedelta(minutes=1)).isoformat()
        self.L.conn.execute("UPDATE tasks SET hold_until=? WHERE task_id=?",
                            (past, self.tid))
        self.assertFalse(self.rc.hold_active(self.tid))
        self.assertIn(self.tid, self.L.ready_tasks())

    def test_provider_backoff_no_attempt_burn(self):
        tid2 = make_task(self.L)
        aid2 = fail_attempt(self.L, tid2, "503 upstream server error")
        self.L.transition_task(tid2, "failed", actor_type="dispatcher")
        self.rc.tick()
        t = self.L.get_task(tid2)
        self.assertEqual(t["status"], "pending")
        self.assertTrue(t["hold_until"])
        self.assertEqual(self.L.conn.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=?",
            (tid2,)).fetchone()["c"], 1)


class CircuitBreakerTest(unittest.TestCase):
    """验收场景：OPEN → HALF_OPEN → CLOSED 状态机 + 渐进重开。"""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(DDL_CIRCUIT_BREAKERS)
        self.notes = []
        self.cb = CircuitBreakers(self.conn,
                                  notify=lambda t: self.notes.append(t),
                                  base_cooldown_s=100.0)

    def _fail3(self, scope_type="backend", key="claude"):
        for _ in range(3):
            self.cb.record_failure(scope_type, key)

    def test_opens_after_3_consecutive_infra_failures(self):
        self.cb.record_failure("backend", "claude")
        self.cb.record_failure("backend", "claude")
        self.assertEqual(self.cb.state("backend", "claude"), "CLOSED")
        self.cb.record_failure("backend", "claude")
        self.assertEqual(self.cb.state("backend", "claude"), "OPEN")
        self.assertFalse(self.cb.allow("backend", "claude"))

    def test_open_to_half_open_probe_then_closed(self):
        self._fail3()
        # 冷却未到：不放行
        self.assertFalse(self.cb.allow("backend", "claude"))
        # 冷却到期 → HALF_OPEN 放 1 个探测
        self.conn.execute(
            "UPDATE circuit_breakers SET opened_at=? WHERE scope_key='claude'",
            ((datetime.now(timezone.utc)
              - timedelta(seconds=101)).isoformat(),))
        self.assertTrue(self.cb.allow("backend", "claude"))
        self.assertEqual(self.cb.state("backend", "claude"), "HALF_OPEN")
        # 探测在途（60s 租约内）→ 后续拒绝（防恢复风暴）
        self.assertFalse(self.cb.allow("backend", "claude"))
        # 探测成功 → CLOSED
        self.cb.record_success("backend", "claude")
        self.assertEqual(self.cb.state("backend", "claude"), "CLOSED")
        self.assertEqual(tuple(self.conn.execute(
            "SELECT failure_count, open_count FROM circuit_breakers"
            " WHERE scope_key='claude'").fetchone()), (0, 0))

    def test_half_open_probe_failure_reopens_progressively(self):
        self._fail3()
        self.conn.execute(
            "UPDATE circuit_breakers SET opened_at=?, state='HALF_OPEN',"
            " half_open_at=? WHERE scope_key='claude'",
            ((datetime.now(timezone.utc)
              - timedelta(seconds=101)).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        self.cb.record_failure("backend", "claude")
        self.assertEqual(self.cb.state("backend", "claude"), "OPEN")
        # 渐进：第二次 open 冷却翻倍（100 → 200s）
        self.conn.execute(
            "UPDATE circuit_breakers SET opened_at=? WHERE scope_key='claude'",
            ((datetime.now(timezone.utc)
              - timedelta(seconds=150)).isoformat(),))
        self.assertFalse(self.cb.allow("backend", "claude"))

    def test_success_resets_counter(self):
        self.cb.record_failure("backend", "claude")
        self.cb.record_failure("backend", "claude")
        self.cb.record_success("backend", "claude")
        self.cb.record_failure("backend", "claude")
        self.assertEqual(self.cb.state("backend", "claude"), "CLOSED")

    def test_three_scopes_independent(self):
        self._fail3("backend", "codex")
        self.assertFalse(self.cb.allow("backend", "codex"))
        self.assertTrue(self.cb.allow("provider", "codex"))
        self.assertTrue(self.cb.allow("task", "task-x"))


class RetryBudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.b = RetryBudget(self.L.conn, notify=lambda t: None, daily_usd=10)

    def test_80_20_shares(self):
        # 新任务份额 $8：没超；重试份额 $2：$3 即超
        self.b.record_cost("claude", "s1", cost_usd=7.9, kind="new",
                           cost_confidence="measured")
        self.assertTrue(self.b.check("new"))
        self.assertTrue(self.b.check("retry"))
        self.b.record_cost("claude", "s2", cost_usd=3.0, kind="retry",
                           cost_confidence="measured")
        self.assertFalse(self.b.check("retry"))
        self.assertTrue(self.b.check("new"))

    def test_persisted_across_restart_and_day_bucket(self):
        self.b = RetryBudget(self.L.conn, notify=lambda t: None, daily_usd=20)
        self.b.record_cost("claude", "s1", cost_usd=9.0, kind="new",
                           cost_confidence="measured")
        # 重启：新实例、同一 SQLite → 不清零
        b2 = RetryBudget(self.L.conn, notify=lambda t: None, daily_usd=20)
        self.assertAlmostEqual(b2.spent("new"), 9.0)
        # 跨日翻窗：昨天花超（18 > 20*0.8），今天归零（9 < 16）
        b2.record_cost("claude", "s0", cost_usd=18.0, kind="new",
                       cost_confidence="measured", day="2026-01-01")
        self.assertFalse(b2.check("new", day="2026-01-01"))
        self.assertTrue(b2.check("new"))

    def test_kind_auto_from_attempt_no(self):
        tid = make_task(self.L)
        aid = self.L.create_attempt(tid, backend="claude",
                                    dispatch_id=f"{tid}:a1")
        self.b.record_cost("claude", "sess-a", attempt_id=aid, cost_usd=1.0,
                           cost_confidence="measured")
        self.L.transition_attempt(aid, "launching", actor_type="dispatcher")
        self.L.transition_attempt(aid, "failed", actor_type="dispatcher")
        aid2 = self.L.create_attempt(tid, backend="claude",
                                     supersedes_attempt_id=aid,
                                     dispatch_id=f"{tid}:a2")
        self.b.record_cost("claude", "sess-b", attempt_id=aid2, cost_usd=1.0,
                           cost_confidence="measured")
        rows = {r["session_ref"]: r["kind"] for r in self.L.conn.execute(
            "SELECT session_ref, kind FROM resource_usage")}
        self.assertEqual(rows, {"sess-a": "new", "sess-b": "retry"})

    def test_retry_exhausted_blocks_rework_keeps_scene(self):
        from ledger.retry import RetryManager
        from types import SimpleNamespace
        from ledger.session_policy import Decision
        fake = SimpleNamespace(ensure_session=lambda *a, **k: SimpleNamespace(
            decision=Decision.REUSE))
        fake.transition_task_guarded = lambda tid, to, **kw: \
            self.L.transition_task(tid, to, **kw)
        tid = make_task(self.L)
        aid = self.L.create_attempt(tid, backend="claude",
                                    dispatch_id=f"{tid}:a1")
        self.L.transition_attempt(aid, "launching", actor_type="dispatcher")
        self.L.transition_attempt(aid, "failed", actor_type="dispatcher")
        self.L.transition_task(tid, "dispatched", actor_type="dispatcher")
        self.L.transition_task(tid, "failed", actor_type="dispatcher")
        self.b.record_cost("claude", "s1", cost_usd=3.0, kind="retry",
                           cost_confidence="measured")
        notes = []
        rm = RetryManager(self.L, {}, notify=lambda t: notes.append(t),
                          budget=self.b, session_allocator=fake)
        rm.tick()
        t = self.L.get_task(tid)
        self.assertEqual(t["status"], "blocked")
        self.assertEqual(t["blocked_reason"], "retry_budget_exhausted")
        # 保留现场：attempt 未被取消
        self.assertEqual(self.L.get_attempt(aid)["status"], "failed")

    def test_retry_available_auto_reworks(self):
        from ledger.retry import RetryManager
        from types import SimpleNamespace
        from ledger.session_policy import Decision
        fake = SimpleNamespace(ensure_session=lambda *a, **k: SimpleNamespace(
            decision=Decision.REUSE))
        fake.transition_task_guarded = lambda tid, to, **kw: \
            self.L.transition_task(tid, to, **kw)
        tid = make_task(self.L)
        aid = self.L.create_attempt(tid, backend="claude",
                                    dispatch_id=f"{tid}:a1")
        self.L.transition_attempt(aid, "launching", actor_type="dispatcher")
        self.L.transition_attempt(aid, "failed", actor_type="dispatcher")
        self.L.transition_task(tid, "dispatched", actor_type="dispatcher")
        self.L.transition_task(tid, "failed", actor_type="dispatcher")
        rm = RetryManager(self.L, {}, notify=lambda t: None, budget=self.b,
                          session_allocator=fake)
        rm.tick()
        self.assertEqual(self.L.get_task(tid)["status"], "pending")


class CostCollectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.L = make_ledger(str(self.tmp))

    def test_collect_claude_codex_kimi(self):
        cj = self.tmp / "claude" / "proj" / "sess-abc.jsonl"
        cj.parent.mkdir(parents=True)
        cj.write_text("\n".join([
            json.dumps({"message": {"usage": {"input_tokens": 100,
                                              "output_tokens": 50}}}),
            json.dumps({"message": {"usage": {"input_tokens": 30,
                                              "output_tokens": 20}}}),
            "not json",
        ]))
        ro = self.tmp / "codex" / "rollout-2026.jsonl"
        ro.parent.mkdir(parents=True)
        ro.write_text("\n".join([
            json.dumps({"payload": {"type": "token_count",
                                    "info": {"input_tokens": 200,
                                             "output_tokens": 10}}}),
            json.dumps({"type": "event_msg", "payload": {
                "type": "token_count", "total_token_usage": {
                    "input_tokens": 5, "output_tokens": 5}}}),
        ]))
        kj = self.tmp / "kimi" / "sess-k" / "usage.json"
        kj.parent.mkdir(parents=True)
        kj.write_text(json.dumps({"quota_units": 12.5,
                                  "input_tokens": 0, "output_tokens": 0}))
        claude = collect_claude_usage(self.tmp / "claude")
        self.assertEqual(len(claude), 1)
        self.assertEqual(claude[0]["input_tokens"], 130)
        self.assertEqual(claude[0]["output_tokens"], 70)
        self.assertEqual(claude[0]["cost_confidence"], "estimated")
        codex = collect_codex_usage(self.tmp / "codex")
        self.assertEqual(codex[0]["input_tokens"], 205)
        kimi = collect_kimi_usage(self.tmp / "kimi")
        self.assertEqual(kimi[0]["quota_units"], 12.5)
        self.assertIsNone(kimi[0]["cost_usd"])          # 免费窗不记钱
        self.assertEqual(kimi[0]["cost_confidence"], "unknown")

    def test_sync_costs_attributes_via_session_key(self):
        tid = make_task(self.L)
        aid = self.L.create_attempt(tid, backend="claude",
                                    dispatch_id=f"{tid}:a1",
                                    )
        self.L.conn.execute(
            "UPDATE attempts SET session_key='sess-abc' WHERE attempt_id=?",
            (aid,))
        d = self.tmp / "claude" / "sess-abc.jsonl"
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_text(json.dumps({"message": {"usage": {
            "input_tokens": 1000000, "output_tokens": 100000}}}))
        n = sync_costs(self.L.conn, claude_root=self.tmp / "claude")
        self.assertEqual(n, 1)
        r = self.L.conn.execute(
            "SELECT task_id, attempt_id, kind, cost_confidence,"
            " cost_usd FROM resource_usage").fetchone()
        self.assertEqual(r["task_id"], tid)
        self.assertEqual(r["attempt_id"], aid)
        self.assertEqual(r["kind"], "new")
        self.assertEqual(r["cost_confidence"], "estimated")
        self.assertAlmostEqual(r["cost_usd"], 4.5, places=6)  # 1M*$3+0.1M*$15
        # 幂等：重跑不翻倍
        sync_costs(self.L.conn, claude_root=self.tmp / "claude")
        self.assertEqual(self.L.conn.execute(
            "SELECT COUNT(*) c FROM resource_usage").fetchone()["c"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
