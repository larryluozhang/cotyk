"""APPROVAL-DELEGATION：批2 委托审批单测（2026-11-24）。

覆盖验收路径：
1. 委托批2 落库：delegated_by=owner + diff 亲验材料 → 200 +
   merge_decisions.decision='g15_delegated_approve'（审计含 diff 亲验摘要）
2. 升级路径分流（三类全部走通）：
   a. anomaly_flags 非空且确认理由不充分 → 409 转人工
   b. LLM REJECT + 亲验红线（llm_redline 声明）→ 409 转人工
   c. owner 单任务红线（agent_main_redlines）→ 409 转人工；撤回红线后放行
3. 撤回事件：owner 收回 g15_batch2 → realm 事件 + 立即生效（409）；
   restore 后恢复
4. 审计报表：/api/v1/delegation/audit 列 MR/审查者/亲验摘要/确认耗时

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_approval_delegation.py -q
"""
import json
import os
import sqlite3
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
from ledger import approval_delegation as ad
from ledger.change_risk import ensure_pipeline_schema
from ledger.merge_gate import _hash

VENV_FLAGS = [{"flag": "env_dir_delivery",
               "detail": "路径含环境目录: .venv-spike/lib/x.py"}]


def _mk_task(L):
    t = L.create_task("委托批2任务", json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    return t, aid


def _mk_blocked_mr(L, t, aid, mrid, tok, anomaly_flags=None):
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, g15_token, g15_token_hash, g15_expires_at, risk_tier,"
        " anomaly_flags, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mrid, t, aid, f"{mrid}|fp", "main", "shaBASE", "sha256:x",
         "approved", "blocked", tok, _hash(tok),
         "2099-01-01T00:00:00+00:00", "high",
         json.dumps(anomaly_flags, ensure_ascii=False)
         if anomaly_flags is not None else None,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    L.conn.commit()
    return mrid


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class DelegationApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        ensure_pipeline_schema(self.ledger.conn)
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"
        self.client = TestClient(create_app())
        self.t, self.aid = _mk_task(self.ledger)
        self.mr = _mk_blocked_mr(self.ledger, self.t, self.aid,
                                 "mr" + "1" * 29, "tok2")

    def tearDown(self):
        self.client.close()
        self.ledger.close()
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
        else:
            os.environ["LEDGER_DB"] = self.old_db
        if self.old_auth is None:
            os.environ.pop("LEDGER_API_AUTH", None)
        else:
            os.environ["LEDGER_API_AUTH"] = self.old_auth
        self.tmp.cleanup()

    def _conn(self):
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        return c

    def _approve(self, mr=None, **kw):
        payload = {"mr_prefix": (mr or self.mr)[:8], "token": "tok2",
                   "kind": "g15_approval", "delegated_by": "owner",
                   "actor": "agent:main",
                   "diff_text": "+new\n-old\n", "files": [["M", "a.py"]]}
        payload.update(kw)
        return self.client.post("/api/v1/approve", json=payload)

    # ---------- 1) 委托批2 落库：g15_delegated_approve + diff 亲验摘要 ----------
    def test_delegated_approve_records_decision_with_diff_review(self):
        r = self._approve()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["decision"], "g15_delegated_approve")
        self.assertEqual(r.json()["actor"], "agent:main")
        c = self._conn()
        row = c.execute("SELECT g15_status FROM merge_requests").fetchone()
        dec = c.execute("SELECT * FROM merge_decisions WHERE"
                        " decision='g15_delegated_approve'").fetchone()
        c.close()
        self.assertEqual(row["g15_status"], "approved")
        ev = json.loads(dec["evidence"])
        self.assertEqual(ev["approved_by"], "agent:main")
        self.assertEqual(ev["delegation"]["delegated_by"], "owner")
        self.assertEqual(ev["diff_review"]["files_total"], 1)
        self.assertEqual(ev["diff_review"]["added_lines"], 1)
        self.assertEqual(ev["diff_review"]["removed_lines"], 1)
        self.assertTrue(ev["diff_review"]["diff_sha256"])
        self.assertEqual(ev["channel"], "agent")

    # ---------- 委托缺 diff 亲验材料 → 409（无亲验不委托） ----------
    def test_delegated_approve_without_diff_rejected(self):
        r = self._approve(diff_text=None, files=None)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("亲验", r.json()["detail"])

    # ---------- delegated_by 非 owner → 403 ----------
    def test_delegated_by_not_owner_rejected(self):
        r = self._approve(delegated_by="dispatcher")
        self.assertEqual(r.status_code, 403, r.text)

    # ---------- 2a) 升级路径：anomaly 理由不充分 → 409 转人工 ----------
    def test_escalation_anomaly_without_sufficient_note(self):
        mr = _mk_blocked_mr(self.ledger, self.t, self.aid,
                            "mr" + "2" * 29, "tokA", VENV_FLAGS)
        # 异常单 + 无 confirm_note：先撞 APPROVAL-ANOMALY 闸门（409）
        r = self._approve(mr=mr, token="tokA")
        self.assertEqual(r.status_code, 409, r.text)
        # 带了 confirm_anomaly=true 但 note 不足 10 字：同样 409
        r = self._approve(mr=mr, token="tokA", confirm_anomaly=True,
                          confirm_note="看过了")
        self.assertEqual(r.status_code, 409, r.text)
        # 充分理由 → 放行且审计含 anomaly_confirmed + diff_review
        r = self._approve(mr=mr, token="tokA", confirm_anomaly=True,
                          confirm_note="已人工核实 .venv-spike 为合同依赖快照")
        self.assertEqual(r.status_code, 200, r.text)
        c = self._conn()
        dec = c.execute("SELECT evidence FROM merge_decisions WHERE"
                        " decision='g15_delegated_approve' AND"
                        " merge_request_id=?", (mr,)).fetchone()
        c.close()
        ev = json.loads(dec["evidence"])
        self.assertIn("anomaly_confirmed", ev)
        self.assertIn("diff_review", ev)

    # ---------- 2b) 升级路径：LLM REJECT + 亲验红线 → 409 转人工 ----------
    def test_escalation_llm_reject_redline(self):
        r = self._approve(llm_redline="diff 内含硬编码凭证，LLM 已判 REJECT")
        self.assertEqual(r.status_code, 409, r.text)
        kinds = [e["kind"] for e in r.json()["detail"]["escalations"]]
        self.assertIn("llm_reject_redline", kinds)
        # 库内状态不变（仍 blocked）
        c = self._conn()
        row = c.execute("SELECT g15_status FROM merge_requests").fetchone()
        c.close()
        self.assertEqual(row["g15_status"], "blocked")

    # ---------- 2c) 升级路径：owner 单任务红线 → 409；撤回红线后放行 ----------
    def test_escalation_owner_redline_and_revoke(self):
        rid = ad.add_redline(self.ledger.conn, f"task:{self.t}",
                             "ledger 仓 main 直接推送红线", "owner")
        r = self._approve()
        self.assertEqual(r.status_code, 409, r.text)
        kinds = [e["kind"] for e in r.json()["detail"]["escalations"]]
        self.assertIn("owner_redline", kinds)
        # owner 撤回该条红线（realm 事件 + 红线表 revoked_at）→ 放行
        r = self.client.post("/api/v1/delegation/revoke", json={
            "scope": f"redline:{rid}", "reason": "owner 撤回该红线"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self._approve()
        self.assertEqual(r.status_code, 200, r.text)

    # ---------- 3) 撤回事件：收回 g15_batch2 → 409；restore 恢复 ----------
    def test_revoke_delegation_blocks_then_restore(self):
        r = self.client.post("/api/v1/delegation/revoke", json={
            "scope": "g15_batch2", "reason": "抽查发现亲验质量下降"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["revoked"])
        # realm 事件已落
        c = self._conn()
        ev = c.execute("SELECT event_type, actor_type, payload_json FROM"
                       " events WHERE aggregate_type='realm' AND"
                       " event_type='approval_delegation.revoked'").fetchone()
        c.close()
        self.assertIsNotNone(ev)
        self.assertEqual(json.loads(ev["payload_json"])["scope"], "g15_batch2")
        # 委托批2 立即被拒
        r = self._approve()
        self.assertEqual(r.status_code, 409, r.text)
        kinds = [e["kind"] for e in r.json()["detail"]["escalations"]]
        self.assertIn("delegation_revoked", kinds)
        # restore 后恢复
        r = self.client.post("/api/v1/delegation/revoke", json={
            "scope": "g15_batch2", "reason": "流程已整改，恢复委托",
            "restore": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["revoked"])
        r = self._approve()
        self.assertEqual(r.status_code, 200, r.text)

    # ---------- 4) 审计报表：MR/审查者/亲验摘要/确认耗时 ----------
    def test_audit_report_lists_delegated_approvals(self):
        # 先落一条 g15_block 参照点（确认耗时 = 批2 − 阻断卡）
        self.ledger.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("md-x-g15_block-1", self.mr, self.t, "g15_block", "high",
             "change-risk/v1", "shaHEAD", "shaBASE", "{}",
             "2026-01-01T00:00:00+00:00"))
        self.ledger.conn.commit()
        r = self._approve()
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/api/v1/delegation/audit")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["count"], 1)
        item = body["items"][0]
        self.assertEqual(item["merge_request_id"], self.mr)
        self.assertEqual(item["reviewer"], "agent:main")
        self.assertEqual(item["diff_review"]["files_head"], ["a.py"])
        self.assertIsNotNone(item["confirmation_elapsed_s"])
        self.assertGreater(item["confirmation_elapsed_s"], 0)
        self.assertFalse(body["delegation_revoked"])

    # ---------- 人工批2（无 delegated_by）不受委托政策影响 ----------
    def test_manual_approve_unaffected(self):
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": self.mr[:8], "token": "tok2",
            "kind": "g15_approval"})
        self.assertEqual(r.status_code, 200, r.text)
        c = self._conn()
        dec = c.execute("SELECT decision FROM merge_decisions WHERE"
                        " merge_request_id=?", (self.mr,)).fetchone()
        c.close()
        self.assertEqual(dec["decision"], "g15_manual_override")


class DelegationUnitTest(unittest.TestCase):
    """纯函数/纯查询层：升级理由、摘要、撤回回放。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        ensure_pipeline_schema(self.ledger.conn)
        self.t, self.aid = _mk_task(self.ledger)
        self.mr = _mk_blocked_mr(self.ledger, self.t, self.aid,
                                 "mr" + "9" * 29, "tokZ")

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_escalation_reasons_clean_mr_empty(self):
        row = self.ledger.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (self.mr,)).fetchone()
        reasons = ad.escalation_reasons(self.ledger.conn, row, task={},
                                        anomaly_flags=[], confirm_note=None)
        self.assertEqual(reasons, [])

    def test_diff_summary_counts(self):
        s = ad.build_diff_summary("+a\n+b\n-c\n ctx", [("M", "x.py")], 2)
        self.assertEqual(s["added_lines"], 2)
        self.assertEqual(s["removed_lines"], 1)
        self.assertEqual(s["files_head"], ["x.py"])

    def test_record_delegated_approve_requires_summary(self):
        row = self.ledger.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (self.mr,)).fetchone()
        with self.assertRaises(ValueError):
            ad.record_delegated_approve(
                self.ledger.conn, row, actor="agent:main", diff_summary={},
                confirm_note=None, anomaly_flags=[], policy_version="v1")

    def test_revoke_replay_latest_wins(self):
        ad.record_delegation_revoke(self.ledger.conn, scope="g15_batch2",
                                    actor="owner", reason="先收回")
        self.assertTrue(ad.is_delegation_revoked(self.ledger.conn))
        ad.record_delegation_revoke(self.ledger.conn, scope="g15_batch2",
                                    actor="owner", reason="再恢复",
                                    restore=True)
        self.assertFalse(ad.is_delegation_revoked(self.ledger.conn))


if __name__ == "__main__":
    unittest.main()
