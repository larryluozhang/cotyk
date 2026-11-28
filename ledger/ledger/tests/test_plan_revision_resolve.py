"""FIX-29 验收测试：前缀解析排除终态 revision（disp-337026a9 事故形态）。

场景：
- 同 plan_id rejected r1 + materialized r2 → start_plan 解析到 r2；
- 双终态（rejected r1 + rejected r2）→ 报歧义（真正需主控澄清）；
- plan_ops 与 plan_flow 共用解析语义。

运行：python3 -m pytest ledger/tests/test_plan_revision_resolve.py -q
（或 python3 ledger/tests/test_plan_revision_resolve.py）
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import plan_flow, plan_ops
from ledger.core import Ledger

REPO = "/Users/cherrot/task-ledger"


def _make_db(path: str) -> None:
    led = Ledger(path)
    led.close()


def _valid_plan(plan_id="P-F29A", revision=1):
    return {
        "plan_id": plan_id,
        "revision": revision,
        "objective": "FIX-29 前缀解析终态排除验证",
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


class PlanRevisionResolveTest(unittest.TestCase):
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

    def _submit(self, plan):
        return plan_flow.submit_plan(plan, actor="test", db=self.db,
                                     review_llm=_review_ok,
                                     notify=self.notify)

    def _conn(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        return conn

    def _plan_statuses(self, plan_id):
        conn = self._conn()
        try:
            return {row["revision"]: row["status"] for row in conn.execute(
                "SELECT revision, status FROM plans WHERE plan_id=?",
                (plan_id,))}
        finally:
            conn.close()

    def _seed_revisions(self, plan_id):
        """materialized r2 + rejected r1 残留（disp-337026a9 事故形态）。"""
        r = self._submit(_valid_plan(plan_id=plan_id, revision=1))
        plan_flow.reject_plan(plan_id, r["approval_token"], actor="test",
                              db=self.db, notify=self.notify)
        r2 = self._submit(_valid_plan(plan_id=plan_id, revision=2))
        plan_flow.approve_plan(plan_id, r2["approval_token"], actor="test",
                               db=self.db, notify=self.notify)
        self.assertEqual(self._plan_statuses(plan_id),
                         {1: "rejected", 2: "materialized"})
        return r2

    def test_start_plan_resolves_active_revision(self):
        plan_id = "P-F29A"
        r2 = self._seed_revisions(plan_id)
        r = plan_ops.start_plan(plan_id, db=self.db, notify=self.notify)
        self.assertEqual((r["plan_id"], r["revision"]),
                         (plan_id, r2["revision"]))

    def test_all_terminal_revisions_report_ambiguity(self):
        plan_id = "P-F29B"
        r = self._submit(_valid_plan(plan_id=plan_id, revision=1))
        plan_flow.reject_plan(plan_id, r["approval_token"], actor="test",
                              db=self.db, notify=self.notify)
        r2 = self._submit(_valid_plan(plan_id=plan_id, revision=2))
        plan_flow.reject_plan(plan_id, r2["approval_token"], actor="test",
                              db=self.db, notify=self.notify)
        self.assertEqual(self._plan_statuses(plan_id),
                         {1: "rejected", 2: "rejected"})
        conn = self._conn()
        try:
            with self.assertRaises(plan_flow.PlanFlowError) as cm:
                plan_flow._resolve_plan(conn, plan_id)
        finally:
            conn.close()
        self.assertIn("歧义", str(cm.exception))

    def test_ops_resolver_shares_active_priority(self):
        plan_id = "P-F29C"
        r2 = self._seed_revisions(plan_id)
        conn = self._conn()
        try:
            row = plan_ops._resolve_plan(conn, plan_id)
        finally:
            conn.close()
        self.assertEqual(row["revision"], r2["revision"])


if __name__ == "__main__":
    unittest.main()
