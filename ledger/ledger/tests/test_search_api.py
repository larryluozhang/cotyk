"""SEARCH-1 全局搜索 API 验收：三源检索、相关性排序、kind 过滤、limit。"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class SearchApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        ledger = Ledger(self.db)
        ledger.create_task("修复登录超时", "普通合同：无关键词命中")
        ledger.create_task("普通任务标题", "合同里提到登录超时的细节")
        ledger.close()
        conn = sqlite3.connect(self.db)
        idea_content = ("想法：登录超时体验需要优化，"
                        + "上下文铺垫" * 20 + "，结尾")
        conn.execute(
            "INSERT INTO ideas (id, content, source, created_at, status)"
            " VALUES ('idea-1', ?, 'test',"
            " '2026-11-18T10:00:00+08:00', 'inbox')", (idea_content,))
        conn.execute(
            "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
            " aggregate_version, event_type, actor_type, occurred_at,"
            " recorded_at, payload_json)"
            " VALUES ('evt-1', 'task', 't1', 1, 'task.created', 'system',"
            " '2026-11-18T09:00:00+08:00', '2026-11-18T09:00:00+08:00',"
            " '{\"note\": \"登录超时相关事件\"}')")
        conn.commit()
        conn.close()
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
        else:
            os.environ["LEDGER_DB"] = self.old_db
        self.tmp.cleanup()

    def search(self, **params):
        response = self.client.get("/api/v1/search", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_three_sources_and_ranking_title_first(self):
        data = self.search(q="登录超时")
        kinds = {h["kind"] for h in data["items"]}
        self.assertEqual(kinds, {"task", "idea", "event"})
        self.assertEqual(data["items"][0]["kind"], "task")
        self.assertEqual(data["items"][0]["title"], "修复登录超时")
        self.assertEqual(data["items"][0]["score"], 2)
        self.assertTrue(all(set(h) >= {"kind", "id", "title", "snippet",
                                       "target", "updated_at"}
                            for h in data["items"]))
        for hit in data["items"]:
            if hit["kind"] == "task" and hit["id"] != data["items"][0]["id"]:
                self.assertEqual(hit["score"], 1)
                self.assertIn("合同正文命中", hit["snippet"])

    def test_kind_filter(self):
        self.assertEqual(
            {h["kind"] for h in self.search(q="登录超时", kind="idea")["items"]},
            {"idea"})
        self.assertEqual(
            {h["kind"] for h in self.search(q="登录超时", kind="event")["items"]},
            {"event"})
        self.assertEqual(self.search(q="登录超时", kind="task")["count"], 2)

    def test_limit_cap_and_snippet_context(self):
        data = self.search(q="登录超时", limit=1)
        self.assertEqual(len(data["items"]), 1)
        idea = next(h for h in self.search(q="登录超时", kind="idea")["items"])
        self.assertIn("…", idea["snippet"])
        self.assertEqual(idea["target"], "idea:idea-1")

    def test_bad_requests(self):
        self.assertEqual(
            self.client.get("/api/v1/search").status_code, 422)
        self.assertEqual(
            self.client.get("/api/v1/search", params={"q": "  "}).status_code,
            400)
        self.assertEqual(self.client.get(
            "/api/v1/search", params={"q": "x", "kind": "bogus"}).status_code,
            400)


if __name__ == "__main__":
    unittest.main()
