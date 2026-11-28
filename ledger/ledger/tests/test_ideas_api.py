"""BE-1 创意箱 API 与 Owner Inbox 扩展验收。"""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger
from ledger.ideas import migrate_up


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class IdeasApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        self.ledger.close()
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"  # CP-AUTH-01 单测关鉴权
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
            if self.old_auth is None:
                os.environ.pop("LEDGER_API_AUTH", None)
            else:
                os.environ["LEDGER_API_AUTH"] = self.old_auth
        else:
            os.environ["LEDGER_DB"] = self.old_db
        self.tmp.cleanup()

    def add_idea(self, content="原始  创意", source="test"):
        response = self.client.post("/api/v1/ideas",
                                    json={"content": content, "source": source})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["idea"]

    def test_create_preserves_text_and_filters_status(self):
        content = "  留\n原始格式  "
        idea = self.add_idea(content)
        self.assertEqual(idea["content"], content)
        self.assertEqual(idea["source"], "test")
        self.assertEqual(idea["status"], "inbox")
        self.assertIsNone(idea["linked_task_id"])
        self.assertIsNone(idea["note"])
        self.assertTrue(idea["created_at"].endswith("+08:00"))
        self.assertEqual(self.client.get(
            "/api/v1/ideas?status=inbox").json()["count"], 1)
        self.assertEqual(self.client.get(
            "/api/v1/ideas?status=rejected").json()["count"], 0)

    def test_keep_merge_reject_batch_actions(self):
        for action, status in (("keep", "triaged"), ("merge", "triaged"),
                               ("reject", "rejected")):
            with self.subTest(action=action):
                ids = [self.add_idea(action + str(i))["id"] for i in range(2)]
                response = self.client.post("/api/v1/ideas/triage",
                                            json={"ids": ids, "action": action})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["ok"])
                self.assertIsNone(response.json()["task_id"])
                self.assertEqual([i["status"] for i in response.json()["items"]],
                                 [status, status])
                # 已分诊条目不能重复生成任务或再次改写状态。
                retry = self.client.post("/api/v1/ideas/triage",
                                         json={"ids": ids, "action": action})
                self.assertEqual(retry.status_code, 409)

    def test_plan_triage_requires_dossier_and_goes_to_fix26_no_task(self):
        # IDEA-CORE-01：plan 分诊 = Owner 确认 → FIX-26 计划草稿，不直接建 Task。
        ids = [self.add_idea("实现甲")["id"], self.add_idea("实现乙")["id"]]
        denied = self.client.post(
            "/api/v1/ideas/triage", json={"ids": ids, "action": "plan"})
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertIn("Dossier", denied.json()["detail"])
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        conn.close()
        # 补齐 Dossier 后重试：进入 FIX-26 plans，仍无 Task。
        dossier = {"original_idea": "x", "real_problem": "y", "tradeoffs": {},
                   "constraints_and_sources": {"sources": ["s"]},
                   "open_questions": {}, "acceptance_direction": {"a": 1},
                   "readiness_assessment": "ready"}
        for idea_id in ids:
            finalize = self.client.post(
                f"/api/v1/ideas/{idea_id}/discussion/finalize",
                json={"dossier": dossier})
            self.assertEqual(finalize.status_code, 200, finalize.text)
        response = self.client.post(
            "/api/v1/ideas/triage", json={"ids": ids, "action": "plan"})
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertTrue(all(i["status"] == "planned" and i["linked_task_id"] is None
                            for i in items))
        self.assertTrue(all(i["linked_plan_id"] for i in items))
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        plans = conn.execute("SELECT plan_id, status FROM plans ORDER BY created_at"
                             ).fetchall()
        conn.close()
        self.assertEqual(len(plans), 2)
        self.assertEqual({p["plan_id"] for p in plans},
                         {i["linked_plan_id"] for i in items})

    def test_inbox_triage_seven_day_threshold_and_session_block(self):
        fresh = self.add_idea("fresh")["id"]
        old = self.add_idea("old")["id"]
        triaged = self.add_idea("triaged")["id"]
        conn = sqlite3.connect(self.db)
        old_time = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        conn.execute("UPDATE ideas SET created_at=? WHERE id=?", (old_time, old))
        conn.execute("UPDATE ideas SET status='triaged', created_at=? WHERE id=?",
                     (old_time, triaged))
        # FIX-18 的生产建表入口是 SessionAllocator；测试只准备该数据源。
        conn.execute("CREATE TABLE IF NOT EXISTS session_blocks ("
                     " id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,"
                     " binding_id TEXT, reason_code TEXT NOT NULL,"
                     " evidence_json TEXT NOT NULL DEFAULT '{}',"
                     " created_at TEXT NOT NULL, UNIQUE(task_id, reason_code))")
        conn.execute("INSERT INTO session_blocks (task_id, binding_id, reason_code,"
                     " created_at) VALUES (?,?,?,?)",
                     ("missing-task", "binding", "STALE_SCHEDULER", old_time))
        conn.commit()
        conn.close()
        inbox = self.client.get("/api/v1/inbox").json()
        triage_cards = [i for i in inbox["items"] if i["kind"] == "ideas_triage"]
        self.assertEqual(len(triage_cards), 1)
        self.assertEqual(triage_cards[0]["count"], 1)
        self.assertEqual(triage_cards[0]["action"], "去分诊")
        self.assertEqual(inbox["counts"]["ideas_triage"], 1)
        self.assertEqual(len([i for i in inbox["items"]
                              if i["kind"] == "session_block"]), 1)
        self.client.post("/api/v1/ideas/triage",
                         json={"ids": [fresh, old], "action": "reject"})
        self.assertEqual(self.client.get("/api/v1/inbox").json()[
            "counts"]["ideas_triage"], 0)

    def test_inbox_uses_plan_approval_kind(self):
        now = datetime.now(timezone.utc).isoformat()
        plan = {"plan_id": "PLANBE1", "objective": "审批计划", "stages": []}
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO plans (plan_id, revision, objective, mode, risk,"
                     " status, plan_json, plan_hash, approval_token, created_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("PLANBE1", 1, "审批计划", "M0", "low", "awaiting_approval",
                      json.dumps(plan), "hash", "token", now))
        conn.commit()
        conn.close()
        inbox = self.client.get("/api/v1/inbox").json()
        # FIX-20261120-1：kind 改单数 plan_approval（客户端 ownerInboxGroup
        # 按单数分类，复数会落异常桶）
        cards = [i for i in inbox["items"] if i["kind"] == "plan_approval"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["plan_id"], "PLANBE1")
        # counts 键仍是历史复数 plan_approvals（api.py 未随 kind 改名），
        # 但值就是单数卡的数量
        self.assertEqual(inbox["counts"]["plan_approvals"], 1)

    def test_migration_is_idempotent_on_bare_connection(self):
        conn = sqlite3.connect(":memory:")
        migrate_up(conn)
        migrate_up(conn)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(ideas)")]
        self.assertEqual(columns, ["id", "content", "source", "created_at",
                                   "status", "linked_task_id", "note",
                                   "context_anchor", "anchor_version",
                                   "active_discussion_id",
                                   "discussion_session_id",
                                   "latest_context_package_id",
                                   "latest_dossier_artifact_id",
                                   "linked_plan_id"])
        conn.close()


if __name__ == "__main__":
    unittest.main()
