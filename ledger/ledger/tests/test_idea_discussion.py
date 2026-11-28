"""IDEA-CORE-01 单测：语境锚 / Context Resolver / 讨论会话 / Dossier / FIX-26 接口。

三样本（冻结决策 §3.3）在此脚本化：
A. 主控执行 COTYK 时捕获店小虾 idea → 路由到店小虾线不进主控
B. COTYK lineage 空闲 → in_place
C. lineage 忙碌 > 120s → 自动 Context-Pack
"""
import json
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


class FakeBridge:
    """最小桥桩：session 状态与消息查询均可编程。"""

    def __init__(self):
        self.sessions = {}          # sid -> {"busy": bool, "messages": [...]}
        self.created = []           # 建会话请求记录
        self.prompts = []           # (sid, idempotency_key, permission_mode)
        self.next_id = 100

    def session_info(self, sid):
        if sid not in self.sessions:
            raise KeyError(sid)
        return dict(self.sessions[sid])

    def _create_session(self, request):
        self.created.append(request)
        sid = f"s{self.next_id}"
        self.next_id += 1
        self.sessions[sid] = {"busy": False, "messages": []}
        return sid

    def send_prompt(self, sid, text, permission_mode="manual", *,
                    idempotency_key=None, fencing_token=None):
        self.prompts.append((sid, idempotency_key, permission_mode))
        self.sessions[sid]["messages"].append({"role": "user", "text": text})

    def _req(self, method, path):
        if method == "GET" and "/messages" in path:
            parts = path.split("/")
            sid = parts[parts.index("sessions") + 1]
            return {"code": 0, "data": {"items": [
                {"role": m["role"], "content": [{"type": "text", "text": m["text"]}]}
                for m in reversed(self.sessions[sid]["messages"])]}}
        return {"code": 0, "data": {}}


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class IdeaDiscussionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        ledger = Ledger(self.db)
        ledger.close()
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.bridge = FakeBridge()
        import ledger.api as api_module
        self._old_factory = api_module._discussion_bridge_factory
        api_module._discussion_bridge_factory = lambda: self.bridge
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        import ledger.api as api_module
        api_module._discussion_bridge_factory = self._old_factory
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
        else:
            os.environ["LEDGER_DB"] = self.old_db
        self.tmp.cleanup()

    # ---------- 桩：把 anchor 绑到 FakeBridge 会话 ----------

    def bind_lineage(self, idea_id, task_id, project_id, *, busy=False,
                     state="ACTIVE", messages_readable=True):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "UPDATE ideas SET context_anchor=? WHERE id=?",
            (json.dumps({"project_id": project_id,
                         "conversation_lineage_id": task_id}), idea_id))
        conn.commit()
        conn.execute("INSERT INTO tasks (task_id, title, contract, contract_hash,"
                     " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                     (task_id, "lineage", "{}", "h",
                      "2026-11-20T00:00:00+08:00", "2026-11-20T00:00:00+08:00"))
        released = ("2026-11-20T00:00:00+08:00", "OWNER_RESET") \
            if state == "RELEASED" else (None, None)
        conn.execute("INSERT INTO task_sessions (id, task_id, session_id, generation,"
                     " state, backend, host_id, idempotency_key, create_reason_code,"
                     " create_evidence_json, resolved_target_json,"
                     " target_fingerprint, request_hash, created_at, updated_at,"
                     " released_at, terminal_reason_code)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (f"b-{task_id}", task_id, f"sess-{task_id}", 1, state,
                      "codex", "mac", f"{task_id}:1", "FIRST_SESSION", "{}", "{}",
                      "fp", "rh", "2026-11-20T00:00:00+08:00",
                      "2026-11-20T00:00:00+08:00", *released))
        conn.commit()
        conn.close()
        self.bridge.sessions[f"sess-{task_id}"] = {
            "busy": busy,
            "messages": [{"role": "user", "text": "历史消息 " + task_id}] * 3
            } if messages_readable else {"busy": busy, "messages": []}
        return f"sess-{task_id}"

    def add_idea(self, content, source="test"):
        r = self.client.post("/api/v1/ideas", json={"content": content,
                                                    "source": source})
        return r.json()["idea"]["id"]

    def start(self, idea_id, project_id=None, wait=0):
        body = {"steering_wait_seconds": wait}
        if project_id:
            body["project_id"] = project_id
        return self.client.post(f"/api/v1/ideas/{idea_id}/discussion", json=body)

    # ---------- 样本 B：lineage 空闲 → in_place ----------

    def test_sample_b_idle_lineage_routes_in_place(self):
        idea_id = self.add_idea("权限设计方案")
        sess = self.bind_lineage(idea_id, "task-cotyk", "cotyk", busy=False)
        r = self.start(idea_id)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["route"]["decision"], "in_place")
        self.assertEqual(r.json()["session_id"], sess)
        # 幂等键注入原会话；permission_mode=plan（只读边界）
        self.assertEqual(self.bridge.prompts[0][0], sess)
        self.assertEqual(self.bridge.prompts[0][2], "plan")
        self.assertIn("idea:", self.bridge.prompts[0][1])
        # GET 透出
        view = self.client.get(f"/api/v1/ideas/{idea_id}").json()["idea"]
        self.assertEqual(view["discussion_session_id"], sess)
        self.assertEqual(view["status"], "discussing")
        self.assertIsNotNone(view["context_anchor"])

    # ---------- 样本 A：主控忙碌，捕获其他项目 idea → 不进主控 ----------

    def test_sample_a_busy_master_does_not_take_other_project_idea(self):
        idea_id = self.add_idea("店小虾客服排班想法", source="dianxiaoxia")
        # 主控 COTYK 会话忙碌
        self.bind_lineage(idea_id, "task-cotyk-main", "cotyk-main", busy=True)
        r = self.start(idea_id, project_id="dianxiaoxia", wait=0)
        self.assertEqual(r.status_code, 200, r.text)
        route = r.json()["route"]
        # 忙碌 + wait=0 → 排队超时自动降级 Context-Pack；项目为店小虾，不进主控
        self.assertEqual(route["decision"], "context_pack")
        self.assertEqual(route["project_id"], "dianxiaoxia")
        # 独立会话经桥创建（不伪造 Task/Attempt）
        created = self.bridge.created[0]
        self.assertEqual(created["idempotency_key"],
                         f"idea:{idea_id}:discussion:1")
        self.assertEqual(created["owner_type"], "idea")
        self.assertEqual(created["owner_id"], idea_id)
        self.assertTrue(created["metadata"]["readonly"])
        # 未向主控会话注入任何 steering（新会话的 turn1 不算）
        master_sid = "sess-task-cotyk-main"
        self.assertFalse([p for p in self.bridge.prompts if p[0] == master_sid])
        # package 已落 artifacts 且可追溯
        view = self.client.get(f"/api/v1/ideas/{idea_id}").json()["idea"]
        self.assertTrue(view["latest_context_package_id"])

    # ---------- 样本 C：lineage 忙碌超 120s → 自动 Context-Pack ----------

    def test_sample_c_busy_over_timeout_falls_back_context_pack(self):
        idea_id = self.add_idea("神学作业整理")
        self.bind_lineage(idea_id, "task-theology", "theology", busy=True)
        r = self.start(idea_id, wait=0)  # 测试里 0 秒代表超时
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["route"]["decision"], "context_pack")
        self.assertTrue(r.json()["route"]["wait_timed_out"])
        # 转移标记：队列恢复后不得重复注入
        view = self.client.get(f"/api/v1/ideas/{idea_id}").json()["idea"]
        self.assertEqual(view["context_anchor"]["discussion_transferred_to"],
                         "context_pack")

    # ---------- 幂等与回退 ----------

    def test_duplicate_discussion_click_reuses_session(self):
        idea_id = self.add_idea("重复点击测试")
        self.bind_lineage(idea_id, "task-idle", "cotyk", busy=False)
        first = self.start(idea_id)
        second = self.start(idea_id)
        self.assertTrue(second.json().get("idempotent_reuse"))
        self.assertEqual(first.json()["discussion_id"],
                         second.json()["discussion_id"])
        self.assertEqual(len(self.bridge.created), 0)  # 未新建独立会话

    def test_gc_session_history_readable_falls_back_context_pack(self):
        idea_id = self.add_idea("GC 回退测试")
        self.bind_lineage(idea_id, "task-gc", "cotyk", state="RELEASED",
                          messages_readable=True)
        r = self.start(idea_id)
        self.assertEqual(r.json()["route"]["decision"], "context_pack")
        self.assertTrue(r.json()["context_package_id"])

    def test_gc_session_history_lost_uses_snapshot_route(self):
        idea_id = self.add_idea("快照兜底测试")
        self.bind_lineage(idea_id, "task-dead", "cotyk", state="RELEASED",
                          messages_readable=False)
        r = self.start(idea_id)
        self.assertEqual(r.json()["route"]["decision"], "snapshot")
        self.assertIsNone(r.json().get("session_id"))

    def test_unbound_idea_inherits_capture_source_before_default(self):
        idea_id = self.add_idea("店小虾页面捕获", source="dianxiaoxia")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE ideas SET context_anchor=? WHERE id=?",
                     (json.dumps({"origin_project_id": "dianxiaoxia"}), idea_id))
        conn.commit()
        conn.close()
        r = self.start(idea_id)
        self.assertEqual(r.json()["route"]["decision"], "context_pack")
        self.assertEqual(r.json()["route"]["project_id"], "dianxiaoxia")
        self.assertFalse(r.json()["route"]["inferred"])

    def test_unbound_no_clue_defaults_cotyk_main_marked_inferred(self):
        idea_id = self.add_idea("全局入口无线索")
        r = self.start(idea_id)
        route = r.json()["route"]
        self.assertEqual(route["project_id"], "cotyk-main")
        self.assertTrue(route["inferred"])

    # ---------- Dossier ----------

    DOSSIER = {
        "original_idea": "做一个排班助手",
        "real_problem": "客服排班靠手排，冲突频发",
        "tradeoffs": {"chosen": "规则引擎", "rejected": "纯人工"},
        "constraints_and_sources": {
            "依据和来源": ["origin:sess-x:3", "memo:M-1"],
            "尚未核实的信息": ["人员预算"],
        },
        "open_questions": {"items": ["预算是否够"]},
        "acceptance_direction": {"g0": "排班冲突为零"},
        "readiness_assessment": "ready",
    }

    def test_finalize_dossier_versioned_and_idempotent(self):
        idea_id = self.add_idea("排班助手")
        self.bind_lineage(idea_id, "task-x", "dianxiaoxia", busy=True)
        self.start(idea_id)  # busy + wait=0 → 自动降 Context-Pack，产生 package
        first = self.client.post(f"/api/v1/ideas/{idea_id}/discussion/finalize",
                                 json={"dossier": dict(self.DOSSIER)})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["idempotent"])
        self.assertEqual(first.json()["version"], 1)
        self.assertEqual(first.json()["readiness"]["readiness"], "ready")
        second = self.client.post(f"/api/v1/ideas/{idea_id}/discussion/finalize",
                                  json={"dossier": dict(self.DOSSIER)})
        self.assertEqual(second.json()["idempotent"], True)
        # 不同内容 → 新版本，不可覆盖
        changed = dict(self.DOSSIER, real_problem="冲突更严重")
        third = self.client.post(f"/api/v1/ideas/{idea_id}/discussion/finalize",
                                 json={"dossier": changed})
        self.assertEqual(third.json()["version"], 2)
        conn = sqlite3.connect(self.db)
        rows = conn.execute(
            "SELECT version, content_hash FROM artifacts"
            " WHERE artifact_type='idea_dossier' ORDER BY version").fetchall()
        meta = json.loads(conn.execute(
            "SELECT meta_json FROM artifacts WHERE artifact_type='idea_dossier'"
            " AND version=1").fetchone()[0])
        conn.close()
        self.assertEqual([r[0] for r in rows], [1, 2])
        # 元数据带 package / source_refs / missing_sources
        self.assertTrue(meta["context_package_id"])
        self.assertTrue(meta["source_refs"])
        self.assertTrue(meta["missing_sources"] or meta["source_refs"])
        self.assertIn("尚未核实的信息", meta["content"]["constraints_and_sources"])
        # 事件链
        conn = sqlite3.connect(self.db)
        events = [r[0] for r in conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='idea'"
            " AND aggregate_id=? ORDER BY aggregate_version", (idea_id,))]
        conn.close()
        self.assertIn("idea.discussion_started", events)
        self.assertIn("idea.discussion_routed", events)
        self.assertIn("idea.dossier_published", events)
        self.assertIn("idea.readiness_assessed", events)

    def test_finalize_missing_section_rejected(self):
        idea_id = self.add_idea("缺节拒绝")
        bad = {k: v for k, v in self.DOSSIER.items() if k != "acceptance_direction"}
        r = self.client.post(f"/api/v1/ideas/{idea_id}/discussion/finalize",
                             json={"dossier": bad})
        self.assertEqual(r.status_code, 400)
        self.assertIn("acceptance_direction", r.json()["detail"])

    # ---------- Plan：FIX-26 接入，绝不直接建 Task ----------

    def test_plan_requires_owner_confirm_then_goes_to_fix26(self):
        idea_id = self.add_idea("转 Plan 测试")
        self.bind_lineage(idea_id, "task-p", "dianxiaoxia")
        self.start(idea_id)
        self.client.post(f"/api/v1/ideas/{idea_id}/discussion/finalize",
                         json={"dossier": dict(self.DOSSIER)})
        # 未确认 → 403，且绝不产生 Task
        denied = self.client.post(f"/api/v1/ideas/{idea_id}/plan",
                                  json={"owner_confirmed": False})
        self.assertEqual(denied.status_code, 403)
        conn = sqlite3.connect(self.db)
        tasks_before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        conn.close()
        # Owner 确认 → FIX-26 plans 行，仍无 Task
        ok = self.client.post(f"/api/v1/ideas/{idea_id}/plan",
                              json={"owner_confirmed": True})
        self.assertEqual(ok.status_code, 200, ok.text)
        plan_id = ok.json()["plan_id"]
        self.assertTrue(plan_id)
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
                         tasks_before)
        plan = dict(conn.execute("SELECT * FROM plans WHERE plan_id=?",
                                 (plan_id,)).fetchone())
        plan_json = json.loads(plan["plan_json"])
        events = [r[0] for r in conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='idea'"
            " AND aggregate_id=?", (idea_id,))]
        conn.close()
        self.assertEqual(plan_json["source_idea_id"], idea_id)
        self.assertTrue(plan_json["source_dossier_id"])
        self.assertIn("idea.plan_requested", events)
        # GET 透出 linked_plan_id 与就绪评估
        view = self.client.get(f"/api/v1/ideas/{idea_id}").json()["idea"]
        self.assertEqual(view["linked_plan_id"], plan_id)
        self.assertEqual(view["readiness_assessment"]["readiness"], "ready")

    def test_plan_without_dossier_rejected_no_task(self):
        idea_id = self.add_idea("无 dossier 转 plan")
        r = self.client.post(f"/api/v1/ideas/{idea_id}/plan",
                             json={"owner_confirmed": True})
        self.assertEqual(r.status_code, 409)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM tasks t JOIN ideas i ON i.linked_task_id ="
            " t.task_id").fetchone()[0], 0)
        conn.close()

    # ---------- Context Package 三段式 ----------

    def test_context_package_three_part_composition(self):
        idea_id = self.add_idea("三段式组装")
        anchor = {"project_id": "dianxiaoxia",
                  "conversation_lineage_id": "task-3part",
                  "origin_refs": [{"session_id": "sess-x", "turn": 3,
                                   "text": "原始决策：排班规则引擎"}],
                  "repo_ids": []}
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE ideas SET context_anchor=? WHERE id=?",
                     (json.dumps(anchor), idea_id))
        conn.commit()
        conn.execute("INSERT INTO tasks (task_id, title, contract, contract_hash,"
                     " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                     ("task-3part", "t", "{}", "h", "2026-11-20T00:00:00+08:00",
                      "2026-11-20T00:00:00+08:00"))
        conn.execute("INSERT INTO task_sessions (id, task_id, session_id, generation,"
                     " state, backend, host_id, idempotency_key, create_reason_code,"
                     " create_evidence_json, resolved_target_json,"
                     " target_fingerprint, request_hash, created_at, updated_at)"
                     " VALUES ('b-3','task-3part','sess-3',1,'ACTIVE','codex','mac',"
                     "'task-3part:1','FIRST_SESSION','{}','{}','fp','rh',"
                     "'2026-11-20T00:00:00+08:00','2026-11-20T00:00:00+08:00')")
        conn.commit()
        conn.close()
        self.bridge.sessions["sess-3"] = {
            "busy": True,  # busy + wait=0 → 走 Context-Pack，产出 package
            "messages": [{"role": "user" if i % 2 == 0 else "assistant",
                          "text": f"消息{i} " + "字" * 200}
                         for i in range(40)]}
        r = self.start(idea_id)
        package_id = r.json()["context_package_id"]
        conn = sqlite3.connect(self.db)
        meta = json.loads(conn.execute(
            "SELECT meta_json FROM artifacts WHERE artifact_id=?",
            (package_id,)).fetchone()[0])
        conn.close()
        package = meta["content"]
        self.assertEqual(package["origin_turns"][0]["text"],
                         "原始决策：排班规则引擎")
        # 最近消息按完整消息边界截取，不超窗太多、不截断单条
        total = sum(len(m["text"]) for m in package["recent_messages"])
        self.assertLessEqual(total, 15000 + 400)
        self.assertTrue(package["recent_messages"][-1]["text"].endswith("字" * 200))
        # memos 存储默认缺失（provider 接口待外部注入）→ 降级并显式标记
        self.assertEqual(package["context_confidence"], "degraded")
        self.assertIn("memos:memos_store_unavailable",
                      package["missing_sources"])
        self.assertIn("session:sess-3", package["source_refs"])
        # pinned memos 全带 + 普通 top5 由 provider 接口决定（默认标缺失）
        self.assertIn("memos:memos_store_unavailable",
                      package["missing_sources"])

    def test_pinned_memos_unlimited_normal_top5(self):
        from ledger.idea_context import assemble_context_package, RouteDecision
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        idea_row = {"id": "i1", "content": "c", "context_anchor": None,
                    "source": "s", "status": "inbox"}
        provider = lambda conn, row: {
            "pinned": [{"id": f"P{i}", "text": "决策"} for i in range(3)],
            "normal": [{"id": f"N{i}", "text": "笔记"} for i in range(9)],
            "missing": []}
        package = assemble_context_package(
            conn, idea_row, RouteDecision("inferred_default", None,
                                          "cotyk-main", None, "test"),
            memos_provider=provider)
        self.assertEqual(len(package["pinned_memos"]), 3)      # 全带
        self.assertEqual(len(package["normal_memos_top5"]), 5)  # 恰好 top5


if __name__ == "__main__":
    unittest.main()
