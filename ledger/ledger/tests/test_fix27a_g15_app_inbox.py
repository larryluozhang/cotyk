"""FIX-27a：G1.5 批2 卡接入 app Inbox（ledger API 侧）。

链路：MR approved+g15_blocked → /inbox 出 kind=g15_approval 卡（含明文
g15_token）→ POST /approve(kind=g15_approval) → g15_status='approved'；
另回归旧客户端（无 kind 字段）审批 merge_approval。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_fix27a_g15_app_inbox.py -q
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger
from ledger.merge_gate import _hash
from ledger.change_risk import ensure_pipeline_schema


def _blocked_mr(L, risk_tier="critical", hits=None):
    """造一个 approved + g15_blocked 的 MR（含 risk_report）。"""
    t = L.create_task("G15 二次批准任务", json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    report = {"tier": risk_tier, "hits": hits or
              [{"check": "path_scope", "severity": "high",
                "detail": "越界路径: etc/passwd"},
               {"check": "secret_scan", "severity": "critical",
                "detail": "命中密钥特征"},
               {"check": "binary", "severity": "high", "detail": "引入二进制"},
               {"check": "other", "severity": "low", "detail": "第四条不进摘要"}],
              "passed": [], "sha256": "x"}
    mr = "mr" + "0" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, g15_token_hash, g15_expires_at, risk_tier, risk_report,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaHEAD|fp", "main", "shaBASE", "sha256:x",
         "approved", "blocked", _hash("tok2"), "2099-01-01T00:00:00+00:00",
         risk_tier, json.dumps(report, ensure_ascii=False),
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return t, aid, mr


def _open_mr(L):
    """造一个 open MR + 明文 approval_token（旧客户端审批回归用）。"""
    t = L.create_task("普通审批任务", json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    mr = "mr" + "1" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaH|fp", "main", "shaB", "sha256:x", "open",
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return mr


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class Fix27aG15AppInboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        ensure_pipeline_schema(self.ledger.conn)
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"  # CP-AUTH-01 单测关鉴权
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        self.ledger.close()
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
            if self.old_auth is None:
                os.environ.pop("LEDGER_API_AUTH", None)
            else:
                os.environ["LEDGER_API_AUTH"] = self.old_auth
        else:
            os.environ["LEDGER_DB"] = self.old_db
        self.tmp.cleanup()

    def _mr_row(self):
        import sqlite3
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        try:
            return c.execute("SELECT * FROM merge_requests").fetchone()
        finally:
            c.close()

    def test_g15_full_chain_block_inbox_approve(self):
        import sqlite3
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        t, aid, mr = _blocked_mr(self.ledger)
        c.close()
        # 1) blocked MR 在 inbox 可见，kind=g15_approval，token/摘要齐全
        inbox = self.client.get("/api/v1/inbox").json()
        self.assertIn("g15_approvals", inbox["counts"])
        card = next(i for i in inbox["items"]
                    if i["kind"] == "g15_approval")
        self.assertEqual(card["mr_prefix"], mr)
        self.assertEqual(card["task_id"], t)
        self.assertEqual(card["head_sha"], "shaHEAD|fp")
        self.assertEqual(card["severity"], "high")
        self.assertEqual(card["risk_tier"], "critical")
        details = [h["check"] for h in card["risk_report"]["hits"]]
        self.assertEqual(details, ["path_scope", "secret_scan", "binary"])
        self.assertTrue(card["g15_expires_at"].endswith("+08:00"))
        token = card["g15_token"]
        self.assertTrue(token)
        # 2) 错 token 403
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "wrong", "kind": "g15_approval"})
        self.assertEqual(r.status_code, 403, r.text)
        # 3) 正确 token → g15_status approved
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": token, "kind": "g15_approval"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["g15"])
        row = self._mr_row()
        self.assertEqual(row["g15_status"], "approved")
        self.assertEqual(row["status"], "approved")
        # 决策留痕
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        dec = c.execute("SELECT * FROM merge_decisions WHERE"
                        " decision='g15_manual_override'").fetchone()
        c.close()
        self.assertIsNotNone(dec)
        self.assertEqual(json.loads(dec["evidence"])["channel"], "app")
        # 4) 幂等：重复提交返回已批准
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": token, "kind": "g15_approval"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["already_approved"])
        # 5) 批准后从 inbox 消失（进入 candidate 管道，app 不再可见）
        inbox = self.client.get("/api/v1/inbox").json()
        self.assertEqual(inbox["counts"]["g15_approvals"], 0)
        self.assertFalse(any(i["kind"] == "g15_approval"
                             for i in inbox["items"]))

    def test_g15_status_mismatch_rejected(self):
        t, aid, mr = _blocked_mr(self.ledger)
        # 非 approved/g15_blocked 状态 → 409
        conn = self.ledger.conn
        conn.execute("UPDATE merge_requests SET status='open'"
                     " WHERE merge_request_id=?", (mr,))
        conn.commit()
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("状态不符", r.json()["detail"])

    def test_g15_expired_rejected(self):
        _, _, mr = _blocked_mr(self.ledger)
        self.ledger.conn.execute(
            "UPDATE merge_requests SET g15_expires_at=?"
            " WHERE merge_request_id=?",
            ("2000-01-01T00:00:00+00:00", mr))
        self.ledger.conn.commit()
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval"})
        self.assertEqual(r.status_code, 410, r.text)

    def test_legacy_approve_without_kind_still_works(self):
        mr = _open_mr(self.ledger)
        inbox = self.client.get("/api/v1/inbox").json()
        card = next(i for i in inbox["items"]
                    if i["kind"] == "merge_approval")
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": card["approval_token"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual(self._mr_row()["status"], "approved")

    def test_unknown_kind_rejected(self):
        _, _, mr = _blocked_mr(self.ledger)
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "nope"})
        self.assertEqual(r.status_code, 400, r.text)


if __name__ == "__main__":
    unittest.main()
