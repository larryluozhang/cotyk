"""H7 plan/task dedup: normalization, threshold, force and terminal compatibility."""
import copy
import concurrent.futures
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import threading
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import plan_flow
from ledger.core import Ledger, LedgerError
from ledger.plan_dedup import (find_duplicate_plan, normalize_objective,
                               objective_similarity)
from scripts import dispatch_cli
from tests.test_plan_flow import _review_ok, _valid_plan


class ObjectiveDedupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "ledger.db"
        Ledger(self.db).close()
        patcher = mock.patch("ledger.plan_gate._ssh_probe_repo",
                             return_value=(True, True))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _submit(self, objective="店小虾淘宝多店支持改造", plan_id="P-ORIGINAL",
                force_dup=False):
        plan = _valid_plan(plan_id=plan_id)
        plan["objective"] = objective
        return plan_flow.submit_plan(plan, actor="test", db=self.db,
                                     review_llm=_review_ok, notify=lambda *_: None,
                                     force_dup=force_dup)

    def test_synonym_rewrite_is_rejected_and_detail_points_to_existing_plan(self):
        first = self._submit()
        self.assertEqual(first["status"], "awaiting_approval")
        second = self._submit("店小虾淘宝多店支持改造工作", plan_id="P-REWORD")
        self.assertEqual(second["status"], "rejected")
        gate = next(g for g in second["gate"]["gates"] if g["gate"] == "H7")
        check = gate["checks"][0]
        self.assertEqual(check["status"], "reject")
        self.assertIn("plan_id=P-ORIGINAL", check["detail"])
        self.assertIn("similarity=", check["detail"])
        self.assertGreater(objective_similarity(
            "店小虾淘宝多店支持改造", "店小虾淘宝多店支持改造工作"), 0.85)

    def test_prefix_width_whitespace_and_parenthetical_annotation_are_ignored(self):
        self.assertEqual(
            normalize_objective("FIX-20261123： 店小虾（多店）改造"),
            normalize_objective("disp-a1b2c3d4 店小虾改造"))
        self._submit("FIX-20261123： 店小虾（多店）改造")
        second = self._submit("disp-a1b2c3d4 店小虾改造", plan_id="P-PREFIX")
        self.assertEqual(second["status"], "rejected")

    def test_force_dup_allows_and_audits(self):
        self._submit()
        forced = self._submit("店小虾淘宝多店支持改造工作", plan_id="P-FORCED",
                              force_dup=True)
        self.assertEqual(forced["status"], "awaiting_approval")
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT payload_json FROM events WHERE aggregate_type='plan'"
                " AND aggregate_id='P-FORCED' AND event_type='plan_dedup_forced'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(json.loads(row["payload_json"])["duplicate"]["id"],
                         "P-ORIGINAL")

    def test_materialized_plan_with_all_terminal_tasks_does_not_block(self):
        first = _valid_plan()
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            now = "2026-11-23T00:00:00+00:00"
            conn.execute(
                "INSERT INTO plans (plan_id,revision,schema_version,objective,mode,"
                "risk,status,plan_json,plan_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("P-DONE", 1, 1, first["objective"], "M2", "low", "materialized",
                 json.dumps(first), "hash", now))
            conn.execute(
                "INSERT INTO tasks (task_id,title,contract,contract_hash,plan_id,"
                "plan_revision,stage_key,status,created_at,updated_at) VALUES"
                " ('done-task',?,'{}','hash','P-DONE',1,'s1','merged',?,?)",
                (first["objective"], now, now))
            conn.commit()
            self.assertIsNone(find_duplicate_plan(conn, first))
        finally:
            conn.close()

    def test_concurrent_same_objective_only_one_submission_is_accepted(self):
        barrier = threading.Barrier(2)

        def submit(plan_id):
            barrier.wait()
            return self._submit(plan_id=plan_id)

        with mock.patch.object(plan_flow, "_run_reviewer", return_value={
                "verdict": "pass", "summary": "ok", "findings": [],
                "recommendation": ""}):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = [f.result() for f in [
                    pool.submit(submit, "P-CONCURRENT-A"),
                    pool.submit(submit, "P-CONCURRENT-B")]]
        self.assertEqual(sorted(r["status"] for r in results),
                         ["awaiting_approval", "rejected"])

    def test_direct_duplicate_force_and_audit(self):
        ledger = Ledger(self.db)
        existing = ledger.create_task("FIX-100：店小虾多店改造", "{}")
        ledger.transition_task(existing, "pending", actor_type="test")
        ledger.close()
        self._run_direct("disp-deadbeef 店小虾多店改造", expect_error=True)
        self._run_direct("disp-deadbeef 店小虾多店改造", force=True)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
            audit = conn.execute(
                "SELECT payload_json FROM events WHERE event_type='task.dedup_forced'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(json.loads(audit[0])["duplicate"]["id"], existing)

    def test_task_level_dedup_at_create_task_entry(self):
        """任务级 H7：同 objective 两次 create_task，第二次拒并指向第一单。"""
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (task_id,title,contract,contract_hash,status,"
            " created_at,updated_at) VALUES ('t-existing','店小虾淘宝多店改造',"
            " '{}','hash','pending','2026-11-23T00:00:00+00:00',"
            " '2026-11-23T00:00:00+00:00')")
        conn.commit()
        conn.close()
        ledger = Ledger(self.db)
        with self.assertRaisesRegex(LedgerError, "H7 重复任务") as ctx:
            ledger.create_task("店小虾淘宝多店改造工作", "{}")
        self.assertIn("task_id=t-existing", str(ctx.exception))
        # 拒单不产生新任务行
        self.assertEqual(
            ledger.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_task_level_force_dup_bypasses_and_audits(self):
        """force_dup 旁路且写 task.dedup_forced 审计（aggregate_id=新任务）。"""
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO tasks (task_id,title,contract,contract_hash,status,"
            " created_at,updated_at) VALUES ('t-existing','店小虾淘宝多店改造',"
            " '{}','hash','pending','2026-11-23T00:00:00+00:00',"
            " '2026-11-23T00:00:00+00:00')")
        conn.commit()
        conn.close()
        ledger = Ledger(self.db)
        second = ledger.create_task("店小虾淘宝多店改造工作", "{}",
                                    force_dup=True, actor="test-forcer")
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT payload_json FROM events WHERE aggregate_type='task'"
                " AND aggregate_id=? AND event_type='task.dedup_forced'",
                (second,)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["duplicate"]["id"], "t-existing")
        self.assertEqual(payload["force_dup_actor"], "test-forcer")

    def test_feishu_dispatch_sentence_dedup_reply(self):
        """对话补派（feishu_dispatch）：近义直派被拒并指向已有任务；force_dup 旁路。"""
        ledger = Ledger(self.db)
        first = ledger.create_task("店小虾淘宝多店改造", "{}",
                                   actor="feishu_dispatch")

        class _Bot:
            def recent_messages(self):
                # 飞书 recent_messages 返回新→旧，tick 里 reversed 成旧→新
                return [
                    {"message_id": "m2",
                     "body": {"content": json.dumps(
                         {"text": "force_dup：店小虾淘宝多店改造工作"},
                         ensure_ascii=False)}},
                    {"message_id": "m1",
                     "body": {"content": json.dumps(
                         {"text": "自动：店小虾淘宝多店改造工作"},
                         ensure_ascii=False)}},
                ]

            def send(self, text):
                self.replies.append(text)

        # 不真调网关：expand 直接返回固定合同（title 归一化后与已有任务同 objective）
        def _expand(sentence):
            return {"title": sentence, "backend": "claude", "host": "146",
                    "repo": "/tmp/repo", "prompt": "p", "g0_command": "true"}

        from ledger.feishu_dispatch import FeishuDispatch
        bot = _Bot()
        bot.replies = []
        work_ledger = Ledger(self.db)
        fd = FeishuDispatch(work_ledger, bot, dispatched_path=Path(self.tmp.name) / "seen.json",
                            plan_db=self.db, expand=_expand)
        # tick 会 sleep poll_seconds（默认 30s）；测试里把它压成 0
        fd.poll_seconds = 0
        fd._save_seen([])
        fd.tick()
        [reject_reply, force_reply] = bot.replies
        self.assertIn("H7 重复任务", reject_reply)
        self.assertIn(first, reject_reply)  # 拒绝指向已有任务单号
        self.assertIn("force_dup", reject_reply)
        self.assertIn("✅ 已派 T-", force_reply)
        conn = sqlite3.connect(self.db)
        try:
            n_forced = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='task.dedup_forced'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n_forced, 1)

    def _run_direct(self, title, force=False, expect_error=False):
        argv = ["--title", title, "--backend", "claude", "--host", "146",
                "--repo", "/tmp/repo", "--prompt", "test contract", "--gates", "G1",
                "--direct"]
        if force:
            argv.append("--force-dup")
        with mock.patch.object(sys, "argv", ["dispatch_cli.py", *argv]), \
                mock.patch.object(dispatch_cli, "default_db", return_value=self.db), \
                mock.patch.object(dispatch_cli, "load_dispatch_token", return_value="test"), \
                mock.patch.object(dispatch_cli, "check_dispatch_token", return_value={
                    "principal_id": "test", "grant_id": "grant", "capabilities": []}):
            if expect_error:
                with self.assertRaisesRegex(LedgerError, "H7 重复任务"):
                    dispatch_cli.main()
            else:
                dispatch_cli.main()


if __name__ == "__main__":
    unittest.main(verbosity=2)
