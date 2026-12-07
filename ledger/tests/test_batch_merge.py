"""Tests for ledger.batch_merge (T6b 批组整批，stdlib unittest，裸跑可过)。

临时库 + 直接建 materialized 计划/任务/MR（禁开 repo 内 data/task-ledger.db，
禁真 ssh/真通知）。覆盖：就绪事件+token 快照、inbox 批量卡、批组批准、
head_sha 漂移拒绝、token 错/前缀歧义拒绝、readiness 破坏作废、per_mr 不受影响。
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import batch_merge
from ledger.core import Ledger

NOW = "2026-01-01T00:00:00+00:00"


def _mk_db(path):
    led = Ledger(path)  # 建基础表 + migrate_up（含 batch_token/batch_mrs 列）
    led.close()
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit，避免占写锁
    conn.row_factory = sqlite3.Row
    return conn


def _mk_plan_task_mr(L, plan_id="P-BM01", revision=1, stage="s1", n=1,
                     with_plan=True, head="shaHEAD", mr_suffix=""):
    """建一个 materialized 计划下 n 个 awaiting_merge 任务 + open MR。"""
    if with_plan and stage == "s1":
        L.conn.execute(
            "INSERT INTO plans (plan_id, revision, objective, mode, risk,"
            " status, plan_json, plan_hash, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (plan_id, revision, "批组测试", "M1", "low", "materialized",
             json.dumps({"plan_id": plan_id, "stages": []}),
             "sha256:test", "test", NOW))
    t = L.create_task(f"任务 {stage}", json.dumps({"repo": "/r", "prompt": "p",
                                                  "host": "h"}),
                     force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="d")
    L.transition_task(t, "running", actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " workspace_id='w1', status='completed', version=3"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="d")
    L.transition_task(t, "awaiting_merge", actor_type="d")
    if with_plan:
        L.conn.execute(
            "UPDATE tasks SET plan_id=?, plan_revision=?, stage_key=?"
            " WHERE task_id=?", (plan_id, revision, stage, t))
    mr = "mr" + stage + mr_suffix + "0" * (29 - len(stage) - len(mr_suffix))
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, head, "main", "shaBASE", "sha256:x", "open", NOW, NOW))
    return t, mr


class BatchMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "ledger.db")
        self.conn = _mk_db(self.db)
        self.L = Ledger(self.db)
        self.notified = []
        self.notify = self.notified.append

    def tearDown(self):
        self.L.close()
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ready_plan(self, plan_id="P-BM01", n=3):
        for i in range(n):
            _mk_plan_task_mr(self.L, plan_id=plan_id, stage=f"s{i + 1}")
        batch_merge.evaluate_batches(self.L, notify=self.notify)

    def _plan_row(self, plan_id="P-BM01"):
        return self.conn.execute(
            "SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()

    def _mr_statuses(self):
        return {r["merge_request_id"]: r["status"] for r in self.conn.execute(
            "SELECT merge_request_id, status FROM merge_requests")}

    def _events(self, event_type, plan_id="P-BM01"):
        return [r["event_type"] for r in self.conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='plan'"
            " AND event_type=? AND aggregate_id=?", (event_type, plan_id))]

    # ---------- 就绪 → token + 快照 + 事件 + 通知 ----------
    def test_ready_generates_token_snapshot_event_notify(self):
        self._ready_plan()
        row = self._plan_row()
        self.assertTrue(row["batch_token"])
        snap = json.loads(row["batch_mrs"])
        self.assertEqual(len(snap), 3)
        for s in snap:
            self.assertIn("mr_id", s)
            self.assertEqual(s["head_sha"], "shaHEAD")
        self.assertEqual(self._events("plan_batch_ready"), ["plan_batch_ready"])
        self.assertTrue(any("批量合并待审批" in t and "P-BM01" in t
                            for t in self.notified))
        # 幂等：再 tick 不重复生成/不重发
        before = row["batch_token"]
        batch_merge.evaluate_batches(self.L, notify=self.notify)
        self.assertEqual(self._plan_row()["batch_token"], before)
        self.assertEqual(self._events("plan_batch_ready"), ["plan_batch_ready"])
        self.assertEqual(len([t for t in self.notified
                              if "批量合并待审批" in t]), 1)

    # ---------- inbox 批量卡 ----------
    def test_inbox_batch_card(self):
        self._ready_plan()
        cards = batch_merge.inbox_batch_cards(self.conn)
        card = next(c for c in cards if c["plan_id"] == "P-BM01")
        self.assertEqual(card["kind"], "batch_merge")
        self.assertEqual(card["mr_count"], 3)
        self.assertEqual(len(card["mrs"]), 3)
        self.assertTrue(all(m["sha_consistent"] for m in card["mrs"]))
        self.assertEqual(card["batch_token"], self._plan_row()["batch_token"])
        self.assertIn("mr_prefix", card["mrs"][0])
        self.assertIn("title", card["mrs"][0])

    # ---------- 批组批准 → 全 MR approved ----------
    def test_approve_batch_sets_all_approved(self):
        self._ready_plan()
        token = self._plan_row()["batch_token"]
        r = batch_merge.approve_batch("P-BM01", token, actor="test",
                                      db=self.db, notify=self.notify)
        self.assertEqual(r["approved_count"], 3)
        st = self._mr_statuses()
        self.assertTrue(all(v == "approved" for v in st.values()))
        self.assertEqual(self._events("plan_batch_approved"),
                         ["plan_batch_approved"])
        # 幂等：重复批组同 token 不重复置，也不报错
        r2 = batch_merge.approve_batch("P-BM01", token, actor="test",
                                       db=self.db, notify=self.notify)
        self.assertEqual(r2["approved_count"], 0)
        self.assertEqual(len(r2["skipped"]), 3)
        self.assertTrue(all(v == "approved" for v in self._mr_statuses().values()))

    # ---------- head_sha 漂移 → 拒绝且不置 approved ----------
    def test_head_sha_drift_rejected(self):
        self._ready_plan()
        token = self._plan_row()["batch_token"]
        tampered = self.conn.execute(
            "SELECT merge_request_id FROM merge_requests LIMIT 1").fetchone()[0]
        self.conn.execute(
            "UPDATE merge_requests SET head_sha='shaTAMPER'"
            " WHERE merge_request_id=?", (tampered,))
        with self.assertRaises(batch_merge.BatchMergeError) as cm:
            batch_merge.approve_batch("P-BM01", token, actor="test",
                                      db=self.db, notify=self.notify)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn(tampered[:8], cm.exception.detail)
        st = self._mr_statuses()
        self.assertTrue(all(v == "open" for v in st.values()))

    # ---------- token 错 / 前缀歧义 ----------
    def test_wrong_token_rejected(self):
        self._ready_plan()
        with self.assertRaises(batch_merge.BatchMergeError) as cm:
            batch_merge.approve_batch("P-BM01", "badtoken", actor="test",
                                      db=self.db, notify=self.notify)
        self.assertEqual(cm.exception.code, 403)
        self.assertTrue(all(v == "open" for v in self._mr_statuses().values()))

    def test_ambiguous_prefix_rejected(self):
        for idx, pid in enumerate(("P-BM01", "P-BM011")):
            _mk_plan_task_mr(self.L, plan_id=pid, stage="s1",
                             mr_suffix=f"p{idx}")
            batch_merge.evaluate_batches(self.L, notify=self.notify)
        with self.assertRaises(batch_merge.BatchMergeError) as cm:
            batch_merge.approve_batch("P-BM01", "whatever", actor="test",
                                      db=self.db, notify=self.notify)
        self.assertEqual(cm.exception.code, 409)

    def test_wrong_prefix_not_found(self):
        self._ready_plan()
        with self.assertRaises(batch_merge.BatchMergeError) as cm:
            batch_merge.approve_batch("P-NOPE", "x", actor="test",
                                      db=self.db, notify=self.notify)
        self.assertEqual(cm.exception.code, 404)

    # ---------- readiness 破坏 → token 作废 ----------
    def test_readiness_broken_revokes_token(self):
        self._ready_plan()
        token = self._plan_row()["batch_token"]
        tid = self.conn.execute(
            "SELECT task_id FROM tasks WHERE plan_id='P-BM01' LIMIT 1"
        ).fetchone()["task_id"]
        self.conn.execute(
            "UPDATE tasks SET status='running' WHERE task_id=?", (tid,))
        batch_merge.evaluate_batches(self.L, notify=self.notify)
        row = self._plan_row()
        self.assertIsNone(row["batch_token"])
        self.assertIsNone(row["batch_mrs"])
        self.assertEqual(self._events("plan_batch_revoked"),
                         ["plan_batch_revoked"])
        with self.assertRaises(batch_merge.BatchMergeError):
            batch_merge.approve_batch("P-BM01", token, actor="test",
                                      db=self.db, notify=self.notify)
        # 恢复就绪 → 重新生成新 token
        self.conn.execute(
            "UPDATE tasks SET status='awaiting_merge' WHERE task_id=?", (tid,))
        batch_merge.evaluate_batches(self.L, notify=self.notify)
        row = self._plan_row()
        self.assertTrue(row["batch_token"])
        self.assertNotEqual(row["batch_token"], token)

    def test_new_extra_mr_breaks_snapshot(self):
        self._ready_plan()
        token = self._plan_row()["batch_token"]
        # 给计划内某任务再塞一个 open MR（不在快照里，任务仍属计划）
        tid = self.conn.execute(
            "SELECT task_id FROM tasks WHERE plan_id='P-BM01' LIMIT 1"
        ).fetchone()["task_id"]
        # core 拒绝 awaiting_merge/reviewing 状态再建 attempt——fixture 先回退
        # 到 running 建第二个 attempt，再恢复 awaiting_merge（模拟同任务
        # 第二个 MR 的合法前置态）。
        self.conn.execute(
            "UPDATE tasks SET status='running' WHERE task_id=?", (tid,))
        aid = self.L.create_attempt(tid, dispatch_id=f"{tid}:a2")
        self.conn.execute(
            "UPDATE tasks SET status='awaiting_merge' WHERE task_id=?", (tid,))
        self.conn.execute(
            "UPDATE attempts SET status='completed', version=3"
            " WHERE attempt_id=?", (aid,))
        self.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES ('mrextra0000000000000000000000',?,?, 'shaNEW',"
            " 'main','shaBASE','sha256:x','open',?,?)",
            (tid, aid, NOW, NOW))
        batch_merge.evaluate_batches(self.L, notify=self.notify)
        row = self._plan_row()
        self.assertEqual(self._events("plan_batch_revoked"),
                         ["plan_batch_revoked"])
        # 作废后同一 tick 重新生成新 token（新快照含 extra MR）
        self.assertTrue(row["batch_token"])
        self.assertNotEqual(row["batch_token"], token)
        snap_ids = {s["mr_id"] for s in json.loads(row["batch_mrs"])}
        self.assertIn("mrextra0000000000000000000000", snap_ids)

    # ---------- 完成路径 ----------
    def test_all_merged_completes(self):
        self._ready_plan()
        token = self._plan_row()["batch_token"]
        batch_merge.approve_batch("P-BM01", token, actor="test",
                                  db=self.db, notify=self.notify)
        self.conn.execute(
            "UPDATE merge_requests SET status='merged'")
        batch_merge.evaluate_batches(self.L, notify=self.notify)
        row = self._plan_row()
        self.assertIsNone(row["batch_token"])
        self.assertEqual(row["status"], "materialized")
        self.assertEqual(self._events("plan_batch_completed"),
                         ["plan_batch_completed"])
        self.assertTrue(any("批量合并完成" in t for t in self.notified))

    # ---------- per_mr 默认路径不受影响（单 MR 计划 N=1 也有批量卡） ----------
    def test_single_mr_plan_gets_batch_card_n1(self):
        self._ready_plan(n=1)
        cards = batch_merge.inbox_batch_cards(self.conn)
        card = next(c for c in cards if c["plan_id"] == "P-BM01")
        self.assertEqual(card["mr_count"], 1)

    def test_planless_mr_still_notified_per_mr(self):
        # 无计划任务：evaluate_batches 不碰它，merge gate 逐张路径不变
        _mk_plan_task_mr(self.L, with_plan=False, stage="x1")
        batch_merge.evaluate_batches(self.L, notify=self.notify)
        self.assertFalse(any("批组" in t for t in self.notified))
        row = self.conn.execute(
            "SELECT approval_token_hash FROM merge_requests").fetchone()
        self.assertIsNone(row["approval_token_hash"])  # 未被批组逻辑动过


if __name__ == "__main__":
    unittest.main()
