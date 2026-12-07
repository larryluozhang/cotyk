"""缺陷 1 验收：POST /api/v1/mr/{prefix}/reject 真事务（先验后写）。

回归背景（2026-11-25 两次 500 实证，backlog/mr-reject-txn-and-rework-race）：
旧实现先 UPDATE merge_requests SET status=revoked 落库，再验证据链
（request_changes → validate_evidence）；三源缺失 EvidenceChainError 500 时
revoked 已提交不回滚——MR 已死、任务停在 awaiting_merge 的中间态，
HOTFIX _mr_reject_restore 只能事后补救。现改为先验后写：token/MR 状态/
任务状态/证据链校验全部前置纯读；通过后 MR revoked + owner_reject 决策 +
任务联动在同一事务 commit，任何失败整体 ROLLBACK、零写入。

验收断言（owner 立项验收单）：证据链失败时 MR 状态不变（模拟并断言）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest tests/test_mr_reject_txn.py -q
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:                      # pragma: no cover
    TestClient = None

from ledger import Ledger
from ledger.merge_gate import _hash
from ledger.change_risk import ensure_pipeline_schema


def _blocked_mr(L, task_status="awaiting_merge"):
    """造 approved+g15_blocked MR + 对应状态任务（awaiting_merge 等二审拒）。"""
    t = L.create_task("MR reject 事务验收 " + os.urandom(4).hex(), json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    if task_status != "awaiting_merge":
        L.transition_task(t, task_status, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    mr = "mr" + "7" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, g15_token_hash, g15_expires_at, risk_tier, risk_report,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaHEAD|fp", "main", "shaBASE", "sha256:x",
         "approved", "blocked", _hash("tok-rj"), "2099-01-01T00:00:00+00:00",
         "high", "{}", "2026-01-01T00:00:00+00:00",
         "2026-01-01T00:00:00+00:00"))
    L.conn.commit()
    return t, aid, mr


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class MrRejectTxnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mr-reject-txn-")
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        ensure_pipeline_schema(self.ledger.conn)
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"   # CP-AUTH-01 单测关鉴权
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        self.ledger.close()
        for key, prev in (("LEDGER_DB", self.old_db),
                          ("LEDGER_API_AUTH", self.old_auth)):
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        self.tmp.cleanup()

    def _snapshot(self):
        mr = dict(self.ledger.conn.execute(
            "SELECT status, g15_status FROM merge_requests").fetchone())
        dec = self.ledger.conn.execute(
            "SELECT COUNT(*) c FROM merge_decisions"
            " WHERE decision='owner_reject'").fetchone()["c"]
        return mr, dec

    # ---------- 验收 1：证据链失败时 MR 状态不变（模拟并断言） ----------
    def test_evidence_chain_failure_leaves_mr_untouched(self):
        t, aid, mr = _blocked_mr(self.ledger)
        before_mr, before_dec = self._snapshot()
        before_task = self.ledger.get_task(t)["status"]
        r = self.client.post(f"/api/v1/mr/{mr[:8]}/reject", json={
            "reason": "二审拒绝：护栏未整改", "token": "tok-rj"})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIn("三源", r.json()["detail"])
        after_mr, after_dec = self._snapshot()
        self.assertEqual(after_mr, before_mr,
                         "证据链失败后 MR 状态被改动（非事务残留）")
        self.assertEqual(after_mr["status"], "approved")
        self.assertEqual(after_mr["g15_status"], "blocked")
        self.assertEqual(after_dec, before_dec, "失败路径落了 owner_reject 决策")
        self.assertEqual(self.ledger.get_task(t)["status"], before_task,
                         "证据链失败后任务状态被改动")
        # 无 task.changes_requested 事件残留
        ev = self.ledger.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.changes_requested'",
            (t,)).fetchone()["c"]
        self.assertEqual(ev, 0)

    # ---------- 验收 2：force 透传紧急通道 → 单事务落地 ----------
    def test_force_bypasses_chain_and_commits_atomically(self):
        t, aid, mr = _blocked_mr(self.ledger)
        r = self.client.post(f"/api/v1/mr/{mr[:8]}/reject", json={
            "reason": "紧急打回：三条返工要求", "token": "tok-rj",
            "force": True})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["mr_status"], "revoked")
        self.assertEqual(body["task_status"], "changes_requested")
        mr_row = self.ledger.conn.execute(
            "SELECT status FROM merge_requests WHERE merge_request_id=?",
            (mr,)).fetchone()
        self.assertEqual(mr_row["status"], "revoked")
        # owner_reject 决策 + forced 证据快照落库（同事务）
        dec = self.ledger.conn.execute(
            "SELECT evidence FROM merge_decisions"
            " WHERE decision='owner_reject'").fetchone()
        self.assertIsNotNone(dec)
        self.assertTrue(json.loads(dec["evidence"])["forced"])
        ev = self.ledger.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.changes_requested'",
            (t,)).fetchone()
        self.assertIsNotNone(ev, "任务联动事件未落")
        payload = json.loads(ev["payload_json"])
        self.assertTrue(payload["forced"])
        self.assertEqual(payload["reason"], "紧急打回：三条返工要求")

    # ---------- 验收 3：cancelled 结局同样单事务 ----------
    def test_cancelled_outcome_single_txn(self):
        t, aid, mr = _blocked_mr(self.ledger, task_status="blocked")
        r = self.client.post(f"/api/v1/mr/{mr[:8]}/reject", json={
            "reason": "取消任务", "token": "tok-rj", "outcome": "cancelled"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task_status"], "cancelled")
        mr_row = self.ledger.conn.execute(
            "SELECT status FROM merge_requests WHERE merge_request_id=?",
            (mr,)).fetchone()
        self.assertEqual(mr_row["status"], "revoked")

    # ---------- 验收 4：非法输入零写入 ----------
    def test_bad_token_and_unknown_prefix_no_write(self):
        t, aid, mr = _blocked_mr(self.ledger)
        r = self.client.post(f"/api/v1/mr/{mr[:8]}/reject", json={
            "reason": "x", "token": "wrong"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/v1/mr/nosuchprefix9/reject", json={
            "reason": "x", "token": "tok-rj"})
        self.assertEqual(r.status_code, 404)
        after_mr, after_dec = self._snapshot()
        self.assertEqual(after_mr["status"], "approved")
        self.assertEqual(after_dec, 0)


if __name__ == "__main__":
    unittest.main()
