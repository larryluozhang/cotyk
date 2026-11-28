"""RC-11 Limited Auto 动作级熔断器测试（三段验收：熔断/降级/恢复）。

- 熔断：滚动窗口 auto 执行失败率≥阈值（可配）→ OPEN + 通知；
- 降级：OPEN 期间同类动作 proposal 不进 Limited Auto，回落 RC-08
  人工确认（AWAITING_HUMAN + inbox 确认卡 + breaker 状态卡可观测）；
- 恢复：冷却到期 → CANARY 灰度（确定性哈希，默认 10%）→ 连续成功
  达标 → CLOSED 全量恢复 auto；灰度探测失败 → 重开 OPEN。
"""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.core import Ledger  # noqa
from ledger.recovery_auto_breaker import (  # noqa
    CANARY_PERCENT_ENV, CANARY_SUCCESS_ENV, COOLDOWN_ENV, RATE_ENV,
    ST_CANARY, ST_CLOSED, ST_OPEN, WINDOW_ENV, AutoActionBreaker,
    inbox_auto_breaker_cards)
from ledger.recovery_decisions import ST_AWAITING_HUMAN, ST_APPROVED  # noqa
from ledger.recovery_limited_auto import (  # noqa
    GRADUATION_REPORT_ENV, LIMITED_AUTO_ENV)
from ledger.recovery_orchestrator import RecoveryOrchestrator  # noqa
from ledger.recovery_policy_gate import POLICY_ENV, RISK_THRESHOLD_ENV  # noqa


class FakeRouter:
    def __init__(self, text):
        self.text = text

    def route(self, prompt, system=None, risk_tier=None, decision_id=None):
        return unittest.mock.Mock(status="ok", ok=True, text=self.text,
                                  model_id="fake-model", reason=None,
                                  attempts=[], suggested_action=None)


def _proposal(action, risk="low"):
    return json.dumps({"proposed_action": action, "risk": risk,
                       "diagnosis": "d", "confidence": 0.95})


def _graduation_report(ready=True):
    return {"graduation": {"ready": ready, "scenarios_pass": ready,
                           "labels": 10 if ready else 2,
                           "labels_required": 10}}


class RecoveryAutoBreaker(unittest.TestCase):
    ACTION = "RECOVER_EXISTING_DELIVERY"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        for k in (POLICY_ENV, RISK_THRESHOLD_ENV, RATE_ENV, WINDOW_ENV,
                  CANARY_PERCENT_ENV, CANARY_SUCCESS_ENV, COOLDOWN_ENV):
            os.environ.pop(k, None)
        os.environ[LIMITED_AUTO_ENV] = "1"
        report = Path(self._tmp.name) / "grad.json"
        report.write_text(json.dumps(_graduation_report()))
        os.environ[GRADUATION_REPORT_ENV] = str(report)
        self.L = Ledger(Path(self._tmp.name) / "ledger.db")
        self.notes = []
        self.orch = RecoveryOrchestrator(
            self.L, notify=self.notes.append, alert=self.notes.append)

    def tearDown(self):
        for k in (POLICY_ENV, RISK_THRESHOLD_ENV, RATE_ENV, WINDOW_ENV,
                  CANARY_PERCENT_ENV, CANARY_SUCCESS_ENV, COOLDOWN_ENV,
                  LIMITED_AUTO_ENV, GRADUATION_REPORT_ENV):
            os.environ.pop(k, None)
        self.L.close()
        self._tmp.cleanup()

    def _task(self, name="t"):
        task_id = self.L.create_task(
            name, json.dumps({"repo": "/r", "prompt": "干活"}))
        self.L.transition_task(task_id, "pending", actor_type="p")
        self.L.transition_task(task_id, "dispatched", actor_type="d")
        self.L.transition_task(task_id, "failed", actor_type="w")
        return task_id

    def _triage_auto(self, task_id, action="RECOVER_EXISTING_DELIVERY",
                     execute_fail=False):
        self.orch.router = FakeRouter(_proposal(action))
        if execute_fail:
            def boom(t, a):
                raise RuntimeError("boom")
            self.orch._perform = boom
        else:
            self.orch._perform = RecoveryOrchestrator._perform.__get__(
                self.orch)
        result = self.orch.triage(
            task_id=task_id, task_version=1,
            evidence={"task_id": task_id, "failure_class": "empty_delivery",
                      "git": {"commits_ahead": 1}}, attempt_id=f"att-{task_id}",
            trigger_source="failure")
        return result

    # ---------- 第一段：熔断 ----------
    def test_trip_on_failure_rate_threshold(self):
        os.environ[WINDOW_ENV] = "4"
        os.environ[RATE_ENV] = "0.5"
        # 4 次 auto 全失败 → 失败率 100% ≥ 50% → OPEN
        for i in range(4):
            task_id = self._task(f"t{i}")
            result = self._triage_auto(task_id, execute_fail=True)
            self.assertEqual(result["verdict"], "auto")
            self.assertEqual(result["status"], "EXECUTION_FAILED")
        b = AutoActionBreaker(self.L.conn)
        self.assertEqual(b.state(self.ACTION), ST_OPEN)
        trips = [n for n in self.notes if "熔断触发" in n]
        self.assertTrue(trips)

    def test_no_trip_below_threshold(self):
        os.environ[WINDOW_ENV] = "4"
        os.environ[RATE_ENV] = "0.5"
        # 4 次 auto 全成功（失败率 0%）→ 不触发
        for i in range(4):
            task_id = self._task(f"ok{i}")
            result = self._triage_auto(task_id)
            self.assertEqual(result["status"], "EXECUTED")
        b = AutoActionBreaker(self.L.conn)
        self.assertEqual(b.state(self.ACTION), ST_CLOSED)

    # ---------- 第二段：降级 ----------
    def test_open_degrades_to_human_confirm(self):
        os.environ[WINDOW_ENV] = "1"
        os.environ[RATE_ENV] = "1.0"
        task_id = self._task("t0")
        result = self._triage_auto(task_id, execute_fail=True)  # 失败 → OPEN
        self.assertEqual(result["status"], "EXECUTION_FAILED")
        b = AutoActionBreaker(self.L.conn)
        self.assertEqual(b.state(self.ACTION), ST_OPEN)
        # 新任务同类 proposal：熔断降级 → 人工确认卡，绝不 auto
        task_id2 = self._task("t1")
        result2 = self._triage_auto(task_id2)
        self.assertNotEqual(result2["verdict"], "auto")
        row = self.L.conn.execute(
            "SELECT status, approval_type FROM recovery_decisions"
            " WHERE decision_id=?", (result2["decision_id"],)).fetchone()
        self.assertEqual(row["status"], ST_AWAITING_HUMAN)
        self.assertNotEqual(row["approval_type"], "auto")
        self.assertTrue(any("熔断降级" in n for n in self.notes))
        cards = [c for c in inbox_auto_breaker_cards(self.L.conn)
                 if c["action_type"] == self.ACTION]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["kind"], "recovery_auto_breaker")
        self.assertEqual(cards[0]["state"], ST_OPEN)
        self.assertEqual(cards[0]["severity"], "high")

    # ---------- 第三段：恢复（灰度 10% → 全量） ----------
    def test_recovery_via_canary_then_full(self):
        os.environ[WINDOW_ENV] = "1"
        os.environ[RATE_ENV] = "1.0"
        os.environ[COOLDOWN_ENV] = "0"
        os.environ[CANARY_SUCCESS_ENV] = "2"
        os.environ[CANARY_PERCENT_ENV] = "100"
        task_id = self._task("t0")
        result = self._triage_auto(task_id, execute_fail=True)  # 失败 → OPEN
        self.assertEqual(result["status"], "EXECUTION_FAILED")
        b = AutoActionBreaker(self.L.conn)
        self.assertEqual(b.state(self.ACTION), ST_OPEN)
        # 冷却到期（=0）：下一次问询转 CANARY（灰度 100% 全放行）
        task_id2 = self._task("t1")
        result2 = self._triage_auto(task_id2)
        self.assertEqual(b.state(self.ACTION), ST_CANARY)
        self.assertTrue(any("OPEN→CANARY" in n for n in self.notes))
        # 灰度连续成功 2 次 → CLOSED 全量恢复
        self.assertEqual(result2["status"], "EXECUTED")
        task_id3 = self._task("t2")
        result3 = self._triage_auto(task_id3)
        self.assertEqual(result3["verdict"], "auto")
        self.assertEqual(result3["status"], "EXECUTED")
        self.assertEqual(b.state(self.ACTION), ST_CLOSED)
        self.assertTrue(any("全量恢复" in n for n in self.notes))
        cards = inbox_auto_breaker_cards(self.L.conn)
        self.assertEqual([c for c in cards
                          if c["action_type"] == self.ACTION], [])

    def test_canary_percent_zero_keeps_manual(self):
        os.environ[WINDOW_ENV] = "1"
        os.environ[RATE_ENV] = "1.0"
        os.environ[COOLDOWN_ENV] = "0"
        os.environ[CANARY_PERCENT_ENV] = "0"
        task_id = self._task("t0")
        result = self._triage_auto(task_id, execute_fail=True)  # 失败 → OPEN
        self.assertEqual(result["status"], "EXECUTION_FAILED")
        b = AutoActionBreaker(self.L.conn)
        task_id2 = self._task("t1")
        result2 = self._triage_auto(task_id2)
        # 灰度 0%：转 CANARY 但不放行，仍人工确认
        self.assertEqual(b.state(self.ACTION), ST_CANARY)
        self.assertNotEqual(result2["verdict"], "auto")
        self.assertEqual(self.L.conn.execute(
            "SELECT status FROM recovery_decisions WHERE decision_id=?",
            (result2["decision_id"],)).fetchone()["status"],
            ST_AWAITING_HUMAN)

    def test_canary_failure_reopens(self):
        os.environ[WINDOW_ENV] = "1"
        os.environ[RATE_ENV] = "1.0"
        os.environ[COOLDOWN_ENV] = "0"
        os.environ[CANARY_PERCENT_ENV] = "100"
        task_id = self._task("t0")
        result = self._triage_auto(task_id, execute_fail=True)  # 失败 → OPEN
        self.assertEqual(result["status"], "EXECUTION_FAILED")
        b = AutoActionBreaker(self.L.conn)
        task_id2 = self._task("t1")
        result2 = self._triage_auto(task_id2)     # 冷却到期 → CANARY
        self.assertEqual(b.state(self.ACTION), ST_CANARY)
        # 灰度探测失败（执行层失败回写）→ 重开
        AutoActionBreaker(self.L.conn, notify=self.notes.append).record_outcome(self.ACTION, success=False, task_id=task_id2)
        self.assertEqual(b.state(self.ACTION), ST_OPEN)
        self.assertTrue(any("灰度探测失败" in n for n in self.notes))
        # 重开后再问询 → 人工（未冷却翻倍到期前）
        os.environ[COOLDOWN_ENV] = "99999"
        task_id3 = self._task("t2")
        result3 = self._triage_auto(task_id3)
        self.assertNotEqual(result3["verdict"], "auto")


if __name__ == "__main__":
    unittest.main()
