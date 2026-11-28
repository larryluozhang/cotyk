"""G15-LLM-A：审批卡附 LLM 预审意见（inbox payload llm_review 字段）。

验收：critical 复核过后，inbox g15_approval 卡含 llm_review
（verdict/理由/model_id）；未复核过的卡不带该字段（旧客户端兼容）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_g15_llm_inbox.py -q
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
from ledger.change_risk import ensure_pipeline_schema
from ledger.merge_gate import _hash


def _blocked_mr(L, mr_id, risk_tier="critical"):
    t = L.create_task("LLM 预审任务", json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    report = {"tier": risk_tier, "blocking": True,
              "hits": [{"check": "binary", "severity": "high",
                        "detail": "引入二进制"}],
              "passed": [], "sha256": "x"}
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, g15_token_hash, g15_expires_at, risk_tier, risk_report,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mr_id, t, aid, "shaHEAD|fp", "main", "shaBASE", "sha256:x",
         "approved", "blocked", _hash("tok2"), "2099-01-01T00:00:00+00:00",
         risk_tier, json.dumps(report, ensure_ascii=False),
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return t, aid


def _record_judge(L, mr_id, task_id, verdict="APPROVE", reason="无红线",
                  model_id="kimi-k2.8", is_precheck=True):
    """直接落一条 llm_g15_judge 审计（模拟 merge_gate 复核后状态）。"""
    L.conn.execute(
        "INSERT INTO merge_decisions (decision_id, merge_request_id,"
        " task_id, decision, tier, policy_version, head_sha, base_sha,"
        " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"md-{mr_id[:8]}-llm_g15_judge-abc1", mr_id, task_id,
         "llm_g15_judge", "critical", "g1.5-v1.0", "shaHEAD", "shaBASE",
         json.dumps({"verdict": verdict, "reason": reason,
                     "model_id": model_id, "fail_closed": False,
                     "error": None, "elapsed_s": 1.23,
                     "is_precheck": is_precheck,
                     "suggested_action": None}, ensure_ascii=False),
         "2026-01-01T00:00:01+00:00"))


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class G15LlmInboxTest(unittest.TestCase):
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

    def test_g15_card_carries_llm_review(self):
        t, aid = _blocked_mr(self.ledger, "mr" + "4" * 30, "critical")
        _record_judge(self.ledger, "mr" + "4" * 30, t)
        self.ledger.conn.commit()
        inbox = self.client.get("/api/v1/inbox").json()
        card = next(i for i in inbox["items"] if i["kind"] == "g15_approval")
        review = card["llm_review"]
        self.assertEqual(review["verdict"], "APPROVE")
        self.assertEqual(review["reason"], "无红线")
        self.assertEqual(review["model_id"], "kimi-k2.8")
        self.assertTrue(review["is_precheck"])
        # 卡其余字段不受影响
        self.assertEqual(card["risk_tier"], "critical")
        self.assertTrue(card["g15_token"])

    def test_card_without_judge_has_no_llm_review(self):
        _blocked_mr(self.ledger, "mr" + "5" * 30, "critical")
        self.ledger.conn.commit()
        inbox = self.client.get("/api/v1/inbox").json()
        card = next(i for i in inbox["items"] if i["kind"] == "g15_approval")
        self.assertNotIn("llm_review", card)

    def test_merge_approval_card_carries_llm_review_when_judged(self):
        # high 复核过但 open（常规审批卡）同样附预审意见
        t, aid = _blocked_mr(self.ledger, "mr" + "6" * 30, "high")
        self.ledger.conn.execute(
            "UPDATE merge_requests SET status='open', g15_status='pass'"
            " WHERE merge_request_id=?", ("mr" + "6" * 30,))
        _record_judge(self.ledger, "mr" + "6" * 30, t, verdict="REJECT",
                      reason="越界路径", model_id="glm-5.3-flash",
                      is_precheck=False)
        self.ledger.conn.commit()
        inbox = self.client.get("/api/v1/inbox").json()
        card = next(i for i in inbox["items"] if i["kind"] == "merge_approval")
        review = card["llm_review"]
        self.assertEqual(review["verdict"], "REJECT")
        self.assertEqual(review["reason"], "越界路径")
        self.assertFalse(review["is_precheck"])


if __name__ == "__main__":
    unittest.main()
