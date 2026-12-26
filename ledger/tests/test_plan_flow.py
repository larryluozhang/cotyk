"""Tests for ledger.plan_flow (T6a 计划审批流，stdlib unittest，裸跑可过)。

临时库 + 注入 mock：reviewer LLM 注入、notify 注入捕获、
ssh 探测 mock（禁真 ssh/真网关/真通知）。禁开 repo 内 data/task-ledger.db。
"""

import copy
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import plan_flow
from ledger.core import Ledger

REPO = "/Users/cherrot/task-ledger"


def _make_db(path: str) -> None:
    led = Ledger(path)  # 建基础表 + 自动 migrate_up（含 approval_token 列）
    led.close()


def _valid_plan(plan_id="P-T6A01", revision=1):
    return {
        "plan_id": plan_id,
        "revision": revision,
        "objective": "T6a 计划审批流闭环验证：两 stage 顺序物化",
        "mode": "M2",
        "risk": "low",
        "stages": [
            {
                "key": "s1", "stage_id": "s1",
                "backend": "claude", "host": "mac", "repo": REPO,
                "allowed_paths": ["ledger/"], "prompt": "stage one",
                "depends_on": [],
            },
            {
                "key": "s2", "stage_id": "s2",
                "backend": "claude", "host": "mac", "repo": REPO,
                "allowed_paths": ["tests/"], "prompt": "stage two",
                "depends_on": [{"stage": "s1", "condition": "gates_passed"}],
            },
        ],
        "defaults": {
            "judge": "kimi", "gates": ["G0", "G1"], "branch_base": "main",
            "g0_command": "true", "repo": REPO,
        },
        "global_constraints": {"max_parallelism": 1},
    }


def _review_ok(prompt):
    return json.dumps({"verdict": "pass", "summary": "ok", "findings": []},
                      ensure_ascii=False)


class PlanFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "ledger.db")
        _make_db(self.db)
        self.notified = []
        self.notify = self.notified.append
        patcher = mock.patch("ledger.plan_gate._ssh_probe_repo",
                             return_value=(True, True))
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---------- helpers ----------
    _REGISTRY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "resource_registry_fixture.json")

    def _submit(self, plan=None, **kw):
        kw.setdefault("registry_path", self._REGISTRY)
        return plan_flow.submit_plan(
            plan or _valid_plan(), actor="test", db=self.db,
            review_llm=_review_ok, notify=self.notify, **kw)

    def _conn(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        return conn

    def _plan_row(self, plan_id="P-T6A01"):
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
        finally:
            conn.close()

    # ---------- 提交 → awaiting_approval ----------
    def test_submit_persists_run_mode_column(self):
        for mode in ("manual", "scheduled", "auto"):
            plan = _valid_plan(plan_id=f"P-RM-{mode}", revision=1)
            plan["run_mode"] = mode
            if mode == "scheduled":
                plan["run_at"] = "2026-12-27T10:00:00+08:00"
            self._submit(plan)
            row = self._plan_row(plan_id=f"P-RM-{mode}")
            self.assertEqual(row["run_mode"], mode)
        plan = _valid_plan(plan_id="P-RM-DEFAULT", revision=1)
        plan["run_mode"] = "bogus"
        self._submit(plan)
        self.assertEqual(self._plan_row(plan_id="P-RM-DEFAULT")["run_mode"], "manual")

    def test_submit_valid_m2_reaches_awaiting_approval(self):
        r = self._submit()
        self.assertEqual(r["status"], "awaiting_approval")
        self.assertEqual(r["gate_overall"], "pass")
        self.assertEqual(r["reviewer_verdict"], "pass")
        row = self._plan_row()
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertTrue(row["approval_token"])
        conn = self._conn()
        try:
            types = {r["validator_type"] for r in conn.execute(
                "SELECT validator_type FROM plan_validations WHERE plan_id=?",
                (r["plan_id"],))}
            self.assertIn("rule", types)
            self.assertIn("llm_reviewer", types)
        finally:
            conn.close()
        self.assertTrue(any("待审批" in t for t in self.notified))

    def test_gate_reject_no_reviewer(self):
        plan = _valid_plan()
        plan["stages"][1]["host"] = "146"  # (146, claude) 合法，但 repo 不在 146
        plan["stages"][1]["repo"] = "/nope/repo"
        r = self._submit(plan)
        self.assertEqual(r["status"], "rejected")
        self.assertEqual(r["gate_overall"], "reject")
        self.assertIsNone(r["reviewer_verdict"])
        row = self._plan_row()
        self.assertEqual(row["status"], "rejected")
        conn = self._conn()
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM plan_validations WHERE plan_id=? AND"
                " validator_type='llm_reviewer'", (plan["plan_id"],)).fetchone()[0]
            self.assertEqual(n, 0)
        finally:
            conn.close()

    # ---------- 批准/幂等 ----------
    def test_approve_materializes_idempotent(self):
        r = self._submit()
        token = r["approval_token"]
        a1 = plan_flow.approve_plan("P-T6A01", token, actor="test",
                                    db=self.db, notify=self.notify)
        self.assertEqual(a1["status"], "materialized")
        self.assertEqual(a1["task_count"], 2)
        conn = self._conn()
        try:
            tasks = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE plan_id=? AND"
                " plan_revision=1", ("P-T6A01",)).fetchone()[0]
            self.assertEqual(tasks, 2)
            deps = conn.execute(
                "SELECT COUNT(*) FROM task_dependencies td"
                " JOIN tasks pre ON pre.task_id=td.predecessor_task_id"
                " WHERE pre.plan_id='P-T6A01'").fetchone()[0]
            self.assertEqual(deps, 1)
        finally:
            conn.close()
        a2 = plan_flow.approve_plan("P-T6A01", token, actor="test",
                                    db=self.db, notify=self.notify)
        self.assertTrue(a2.get("idempotent"))
        self.assertEqual(a2["stage_tasks"], a1["stage_tasks"])
        self.assertTrue(any("已批准并物化" in t for t in self.notified))

    def test_approve_preserves_submission_events_and_placeholder(self):
        submitted = self._submit()
        conn = self._conn()
        try:
            before = dict(conn.execute(
                "SELECT * FROM plans WHERE plan_id='P-T6A01'").fetchone())
            events_before = [dict(r) for r in conn.execute(
                "SELECT * FROM events WHERE aggregate_type='plan'"
                " AND aggregate_id='P-T6A01' ORDER BY aggregate_version")]
        finally:
            conn.close()

        result = plan_flow.approve_plan(
            "P-T6A01", submitted["approval_token"], actor="test",
            db=self.db, notify=self.notify)

        self.assertEqual(result["task_count"], 2)
        conn = self._conn()
        try:
            after = dict(conn.execute(
                "SELECT * FROM plans WHERE plan_id='P-T6A01'").fetchone())
            event_history = [dict(r) for r in conn.execute(
                "SELECT event_id, event_type, aggregate_version FROM events"
                " WHERE aggregate_type='plan' AND aggregate_id='P-T6A01'"
                " ORDER BY aggregate_version")]
        finally:
            conn.close()
        self.assertEqual(after["created_by"], before["created_by"])
        self.assertEqual(after["created_at"], before["created_at"])
        self.assertEqual(after["approval_token"], before["approval_token"])
        self.assertEqual(after["approved_by"], "test")
        self.assertIsNotNone(after["approved_at"])
        self.assertEqual(len(event_history), 5)
        self.assertEqual([e["event_id"] for e in events_before],
                         [e["event_id"] for e in
                          event_history[:len(events_before)]])
        for expected, actual in zip((
                "plan_proposed", "plan_reviewed", "plan_awaiting_approval",
                "plan_approved", "plan_materialized"), event_history):
            self.assertEqual(actual["event_type"], expected)
        self.assertEqual([e["aggregate_version"] for e in event_history],
                         [1, 2, 3, 4, 5])

    def test_materialization_failure_rolls_back_and_can_retry(self):
        submitted = self._submit()
        token = submitted["approval_token"]
        conn = self._conn()
        try:
            plan_before = dict(conn.execute(
                "SELECT * FROM plans WHERE plan_id='P-T6A01'").fetchone())
            events_before = [dict(r) for r in conn.execute(
                "SELECT * FROM events WHERE aggregate_type='plan'"
                " AND aggregate_id='P-T6A01' ORDER BY aggregate_version")]
        finally:
            conn.close()

        create_task_row = Ledger._create_task_row

        def fail_after_first_task(c, *args, **kwargs):
            create_task_row(c, *args, **kwargs)
            if kwargs.get("stage_key") == "s1":
                raise sqlite3.OperationalError("injected mid-materialize failure")

        with mock.patch.object(Ledger, "_create_task_row",
                               side_effect=fail_after_first_task):
            with self.assertRaisesRegex(sqlite3.OperationalError,
                                        "injected mid-materialize failure"):
                plan_flow.approve_plan("P-T6A01", token, actor="test",
                                       db=self.db, notify=self.notify)

        conn = self._conn()
        try:
            plan_after = dict(conn.execute(
                "SELECT * FROM plans WHERE plan_id='P-T6A01'").fetchone())
            events_after = [dict(r) for r in conn.execute(
                "SELECT * FROM events WHERE aggregate_type='plan'"
                " AND aggregate_id='P-T6A01' ORDER BY aggregate_version")]
            task_count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE plan_id='P-T6A01'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(plan_after, plan_before)
        self.assertEqual(plan_after["status"], "awaiting_approval")
        self.assertEqual(plan_after["approval_token"], token)
        self.assertEqual(events_after, events_before)
        self.assertEqual(task_count, 0)

        retried = plan_flow.approve_plan("P-T6A01", token, actor="test",
                                         db=self.db, notify=self.notify)
        self.assertEqual(retried["status"], "materialized")
        self.assertEqual(retried["task_count"], 2)
        self.assertEqual(self._plan_row()["status"], "materialized")

    # ---------- 错 token / 歧义前缀 ----------
    def test_wrong_token_no_state_change(self):
        r = self._submit()
        token_error_calls = [
            (lambda: plan_flow.approve_plan("P-T6A01", "badtoken",
                                            actor="test", db=self.db,
                                            notify=self.notify)),
            (lambda: plan_flow.reject_plan("P-T6A01", "badtoken", "x",
                                           actor="test", db=self.db,
                                           notify=self.notify)),
            (lambda: plan_flow.revise_plan("P-T6A01", "badtoken", "x",
                                           actor="test", db=self.db,
                                           notify=self.notify)),
        ]
        for fn in token_error_calls:
            with self.assertRaises(plan_flow.PlanFlowError) as cm:
                fn()
            self.assertEqual(cm.exception.code, 403)
        self.assertEqual(self._plan_row()["status"], "awaiting_approval")

    def test_ambiguous_prefix(self):
        plan2 = _valid_plan(plan_id="P-T6A02")
        plan2["objective"] = "独立计划：前缀解析歧义验证"
        self._submit(_valid_plan())
        self._submit(plan2)
        with self.assertRaises(plan_flow.PlanFlowError) as cm:
            plan_flow.approve_plan("P-T6A", "whatever", db=self.db,
                                   notify=self.notify)
        self.assertEqual(cm.exception.code, 409)

    # ---------- 拒绝 / 改计划 ----------
    def test_reject_plan(self):
        r = self._submit()
        token = r["approval_token"]
        out = plan_flow.reject_plan("P-T6A01", token, "风险太高", actor="test",
                                    db=self.db, notify=self.notify)
        self.assertEqual(out["status"], "rejected")
        row = self._plan_row()
        self.assertEqual(row["status"], "rejected")
        self.assertIsNone(row["approval_token"])
        events = self._events("plan_rejected")
        self.assertTrue(events)
        self.assertTrue(any("已拒绝" in t for t in self.notified))

    def test_revise_plan_back_to_proposed(self):
        r = self._submit()
        token = r["approval_token"]
        out = plan_flow.revise_plan("P-T6A01", token, "改小步", actor="test",
                                    db=self.db, notify=self.notify)
        self.assertEqual(out["status"], "proposed")
        row = self._plan_row()
        self.assertEqual(row["status"], "proposed")
        self.assertIsNone(row["approval_token"])
        self.assertEqual(self._events("plan_revise_requested"),
                         ["plan_revise_requested"])
        self.assertTrue(any("改计划请求已收到" in t for t in self.notified))

    def _events(self, event_type):
        conn = self._conn()
        try:
            return [r["event_type"] for r in conn.execute(
                "SELECT event_type FROM events WHERE aggregate_type='plan'"
                " AND event_type=? AND aggregate_id='P-T6A01'", (event_type,))]
        finally:
            conn.close()

    # ---------- 2026-11-24：depends_on 结构门禁回归（提交期拒，不再活到物化） ----------
    def test_string_depends_on_rejected_at_submit(self):
        """2026-11-24 两次实证：depends_on 写成 ["s1"] 时全过 H0-H6，
        到批准物化期 plan_compiler 才炸 -> HTTP 500。回归断言：提交期
        即被 H0 拒，落 rejected 且不产生任何 task/dependency 行。"""
        plan = _valid_plan(plan_id="P-T6A-DEPS1")
        plan["stages"][1]["depends_on"] = ["s1"]  # 字符串项（爆炸形态）
        r = self._submit(plan)
        self.assertEqual(r["status"], "rejected")
        self.assertEqual(r["gate_overall"], "reject")
        row = self._plan_row("P-T6A-DEPS1")
        self.assertEqual(row["status"], "rejected")
        conn = self._conn()
        try:
            rules = conn.execute(
                "SELECT result_json FROM plan_validations WHERE plan_id=?"
                " AND validator_type='rule'", ("P-T6A-DEPS1",)).fetchall()
            self.assertTrue(rules)
            h0_rows = [json.loads(r["result_json"]) for r in rules
                       if json.loads(r["result_json"]).get("gate") == "H0"]
            self.assertTrue(h0_rows, "H0 validation row missing")
            h0 = h0_rows[0]
            self.assertTrue(any(
                c["id"] == "h0.dep_not_dict" and c["status"] == "reject"
                and "s2" in c["detail"] and "str" in c["detail"]
                for c in h0["checks"]), json.dumps(h0, ensure_ascii=False))
            # 关键回归：提交期被拒，绝不活到物化期（无 task/依赖行）
            n_tasks = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE plan_id='P-T6A-DEPS1'"
            ).fetchone()[0]
            n_deps = conn.execute(
                "SELECT COUNT(*) FROM task_dependencies WHERE plan_id="
                "'P-T6A-DEPS1'").fetchone()[0]
            self.assertEqual((n_tasks, n_deps), (0, 0))
            # 门禁拒绝时 reviewer 不跑（无需 LLM 即可拒）
            n_llm = conn.execute(
                "SELECT COUNT(*) FROM plan_validations WHERE plan_id="
                "'P-T6A-DEPS1' AND validator_type='llm_reviewer'"
            ).fetchone()[0]
            self.assertEqual(n_llm, 0)
        finally:
            conn.close()

    # ---------- inbox 计划卡 ----------
    def test_inbox_plan_card_fields(self):
        r = self._submit()
        conn = self._conn()
        try:
            cards = plan_flow.inbox_plan_cards(conn)
        finally:
            conn.close()
        card = next(c for c in cards if c["plan_id"] == "P-T6A01")
        self.assertEqual(card["kind"], "plan_approval")
        for field in ("plan_prefix", "objective", "mode", "risk",
                      "stage_count", "gate_overall", "reviewer_verdict",
                      "findings_counts", "approval_token"):
            self.assertIn(field, card)
        self.assertEqual(card["stage_count"], 2)
        self.assertEqual(card["gate_overall"], "pass")
        self.assertEqual(card["reviewer_verdict"], "pass")
        self.assertEqual(card["approval_token"], r["approval_token"])

    # ---------- 重复提交同 id 多 revision 不歧义（唯一 awaiting） ----------
    def test_prefix_prefers_single_awaiting(self):
        self._submit(_valid_plan(plan_id="P-T6A09", revision=1))
        self._submit(_valid_plan(plan_id="P-T6A09", revision=2))
        # rev1 被 rev2 提交后仍在 awaiting？不——两次提交均 awaiting，故歧义
        with self.assertRaises(plan_flow.PlanFlowError):
            plan_flow.approve_plan("P-T6A09", "x", db=self.db,
                                   notify=self.notify)

    def test_migration_adds_token_column_idempotent(self):
        conn = self._conn()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
            self.assertIn("approval_token", cols)
            from ledger.plan_layer import migrate_up
            migrate_up(conn)  # 再跑一遍不炸
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
