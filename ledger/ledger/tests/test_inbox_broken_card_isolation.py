"""坏卡隔离（2026-11-26 二审返工回归）：inbox 任一卡构建失败 → 该卡降级
为 kind=broken_card 占位卡（detail 含原始异常摘要），其余卡正常，
meta.broken_cards 计数客户端可见；含 g15_stale 真实行回归（防 Row.get 病灶）。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest \
    ledger/tests/test_inbox_broken_card_isolation.py -q
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from fastapi.testclient import TestClient
    import ledger.api as api_mod
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger
from ledger.change_risk import ensure_pipeline_schema


def _mk_mr(L, mr_id, task_title, *, risk_report=None, anomaly_flags=None,
           g15_expires="2099-01-01T00:00:00+00:00"):
    """造 approved+g15_blocked MR（g15 卡数据源），字段可分别注坏。"""
    t = L.create_task(task_title, json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, g15_token, g15_expires_at, risk_tier, risk_report,"
        " anomaly_flags, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mr_id, t, aid, "shaHEAD|fp", "main", "shaBASE", "sha256:x",
         "approved", "blocked", "tok-" + mr_id[:4], g15_expires,
         "critical", risk_report, anomaly_flags,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return t, aid, mr_id


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class BrokenCardIsolationTest(unittest.TestCase):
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

    def test_broken_cards_isolated_placeholder_and_meta(self):
        """字段缺失/JSON 损坏/None 三种坏卡混入正常卡：
        正常卡全出、坏卡占位、broken_cards=3、端点不抛异常。"""
        # 正常卡 1：字段齐全
        _mk_mr(self.ledger, "mrgood0000000000000000000000000001", "正常单",
               risk_report=json.dumps({"tier": "critical", "hits": [
                   {"check": "path_scope", "severity": "high",
                    "detail": "越界"}]}))
        # 坏卡 A（字段缺失）：risk_report JSON 是数组 → .get 抛 AttributeError
        _mk_mr(self.ledger, "mrbad00000000000000000000000000001", "坏卡A",
               risk_report=json.dumps(["not", "a", "dict"]))
        # 坏卡 B（JSON 损坏）：anomaly_flags 非法 JSON → json.loads 抛
        _mk_mr(self.ledger, "mrbad00000000000000000000000000002", "坏卡B",
               risk_report=json.dumps({"hits": []}),
               anomaly_flags="{not-json")
        # 坏卡 C（None）：anomaly_flags='null' → json.loads 得 None →
        # 客户端遍历 anomaly_flags 即炸（卡片字段 None 视为坏卡）
        _mk_mr(self.ledger, "mrbad00000000000000000000000000003", "坏卡C",
               risk_report=json.dumps({"hits": []}),
               anomaly_flags="null")
        self.ledger.conn.commit()

        r = self.client.get("/api/v1/inbox")
        self.assertEqual(r.status_code, 200, r.text)  # 不抛异常
        body = r.json()
        items = body["items"]
        good = [i for i in items if i["kind"] == "g15_approval"]
        broken = [i for i in items if i["kind"] == "broken_card"]
        # 正常卡全出
        self.assertEqual(len(good), 1)
        self.assertEqual(good[0]["task_title"], "正常单")
        self.assertEqual(good[0]["anomaly_flags"], [])
        # 坏卡占位 ×3，origin_kind 回标、detail 带异常摘要
        self.assertEqual(len(broken), 3)
        for card in broken:
            self.assertEqual(card["origin_kind"], "g15_approval")
            self.assertEqual(card["severity"], "high")
            self.assertIn(":", card["detail"])  # "ExcType: msg"
            self.assertTrue(card.get("task_id"))
        # meta.broken_cards 计数客户端可见
        self.assertEqual(body["meta"]["broken_cards"], 3)

    def test_g15_stale_real_rows_no_row_get_regression(self):
        """g15_stale 查询返回真实 sqlite3.Row 时端点 200 且卡数正确
        （防 Row.get AttributeError 病灶回归）。"""
        _mk_mr(self.ledger, "mrstale0000000000000000000000000001", "滞留单",
               risk_report=json.dumps({"hits": []}),
               g15_expires="2000-01-01T00:00:00+00:00")  # 早已过期 → stale
        _mk_mr(self.ledger, "mrfresh0000000000000000000000000001", "新鲜单",
               risk_report=json.dumps({"hits": []}),
               g15_expires="2099-01-01T00:00:00+00:00")  # 未过期 → 不 stale
        self.ledger.conn.commit()

        r = self.client.get("/api/v1/inbox")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        stale = [i for i in body["items"] if i["kind"] == "g15_stale"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["task_title"], "滞留单")
        self.assertEqual(body["counts"]["g15_stale"], 1)
        self.assertEqual(body["meta"]["broken_cards"], 0)
        # 两张 g15_approval 正常卡不受影响
        self.assertEqual(body["counts"]["g15_approvals"], 2)

    def test_section_level_failure_degrades_to_placeholder(self):
        """整个 section 数据源抛异常 → 单张占位卡，不再静默为空。"""
        _mk_mr(self.ledger, "mrgood0000000000000000000000000002", "正常单",
               risk_report=json.dumps({"hits": []}))
        self.ledger.conn.commit()
        with mock.patch("ledger.plan_flow.inbox_plan_cards",
                        side_effect=RuntimeError("plans boom")):
            r = self.client.get("/api/v1/inbox")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        broken = [i for i in body["items"] if i["kind"] == "broken_card"]
        self.assertEqual(len(broken), 1)
        self.assertEqual(broken[0]["origin_kind"], "plan_approval")
        self.assertIn("RuntimeError", broken[0]["detail"])
        self.assertIn("plans boom", broken[0]["detail"])
        self.assertEqual(body["meta"]["broken_cards"], 1)
        # 其余 section 正常
        self.assertEqual(body["counts"]["g15_approvals"], 1)


if __name__ == "__main__":
    unittest.main()
