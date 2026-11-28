"""IDEA-CORE-01 三样本验收演示（G0）。

冻结决策 §3.3 固定场景 + 附加验收项，全部脚本化输出：
A. 主控执行 COTYK 时捕获店小虾 idea → 路由到店小虾线不进主控
B. COTYK Lineage 空闲 → in_place
C. 神学 Lineage 忙碌 > 120 秒 → 自动 Context-Pack
另验：重复讨论不多开、重复 finalize 不重发、GC 可回退、
无 Owner 转 Plan 绝不产生 Task、讨论会话只读边界（permission_mode=plan）。

运行：python3 scripts/idea_discussion_demo.py
（自足：临时库 + 桩桥，不依赖生产 bridge；也可接真实桥复跑。）
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import ledger.api as api  # noqa: E402
from ledger import Ledger  # noqa: E402


class DemoBridge:
    def __init__(self):
        self.sessions = {}
        self.created = []
        self.prompts = []

    def session_info(self, sid):
        return dict(self.sessions[sid])

    def _create_session(self, request):
        self.created.append(request)
        sid = f"demo-{len(self.created)}"
        self.sessions[sid] = {"busy": False, "messages": []}
        return sid

    def send_prompt(self, sid, text, permission_mode="manual", *,
                    idempotency_key=None, fencing_token=None):
        self.prompts.append((sid, idempotency_key, permission_mode))

    def _req(self, method, path):
        if method == "GET" and "/messages" in path:
            parts = path.split("/")
            sid = parts[parts.index("sessions") + 1]
            return {"code": 0, "data": {"items": [
                {"role": m["role"], "content": [{"type": "text", "text": m["text"]}]}
                for m in reversed(self.sessions.get(sid, {}).get("messages", []))]}}
        return {"code": 0, "data": {"items": []}}


class Demo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "demo.db")
        ledger = Ledger(self.db)
        ledger.close()
        os.environ["LEDGER_DB"] = self.db
        self.bridge = DemoBridge()
        api._discussion_bridge_factory = lambda: self.bridge
        self.client = TestClient(api.create_app())

    def close(self):
        self.client.close()
        self.tmp.cleanup()

    def idea(self, content, source):
        return self.client.post("/api/v1/ideas",
                                json={"content": content, "source": source}
                                ).json()["idea"]["id"]

    def lineage(self, idea_id, task_id, project_id, *, busy, state="ACTIVE"):
        from ledger import db as _db
        conn = _db.connect(self.db, read_only=True)
        conn.execute("INSERT INTO tasks (task_id, title, contract, contract_hash,"
                     " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                     (task_id, task_id, "{}", "h",
                      "2026-11-20T00:00:00+08:00", "2026-11-20T00:00:00+08:00"))
        released = ("2026-11-20T00:00:00+08:00", "OWNER_RESET") \
            if state == "RELEASED" else (None, None)
        conn.execute(
            "INSERT INTO task_sessions (id, task_id, session_id, generation,"
            " state, backend, host_id, idempotency_key, create_reason_code,"
            " create_evidence_json, resolved_target_json, target_fingerprint,"
            " request_hash, created_at, updated_at, released_at,"
            " terminal_reason_code) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"b-{task_id}", task_id, f"sess-{task_id}", 1, state, "codex", "mac",
             f"{task_id}:1", "FIRST_SESSION", "{}", "{}", "fp", "rh",
             "2026-11-20T00:00:00+08:00", "2026-11-20T00:00:00+08:00", *released))
        conn.execute("UPDATE ideas SET context_anchor=? WHERE id=?",
                     (json.dumps({"project_id": project_id,
                                  "conversation_lineage_id": task_id}), idea_id))
        conn.commit()
        conn.close()
        self.bridge.sessions[f"sess-{task_id}"] = {
            "busy": busy,
            "messages": [{"role": "user", "text": f"{project_id} 历史消息"}]}

    def start(self, idea_id, project_id=None, wait=0):
        body = {"steering_wait_seconds": wait}
        if project_id:
            body["project_id"] = project_id
        return self.client.post(f"/api/v1/ideas/{idea_id}/discussion", json=body)

    def view(self, idea_id):
        return self.client.get(f"/api/v1/ideas/{idea_id}").json()["idea"]


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"：{detail}" if detail else ""))
    return ok


def main() -> int:
    results = []
    demo = Demo()
    try:
        print("== 样本 A：COTYK 主控忙碌，捕获店小虾 Idea ==")
        a = demo.idea("店小虾客服排班优化", source="dianxiaoxia")
        demo.lineage(a, "task-cotyk-main", "cotyk-main", busy=True)
        r = demo.start(a, project_id="dianxiaoxia")
        route = r.json()["route"]
        results.append(check("路由到店小虾项目语境", route["project_id"] == "dianxiaoxia",
                             route["project_id"]))
        results.append(check("不进主控（排队超时降 Context-Pack）",
                             route["decision"] == "context_pack"
                             and route["wait_timed_out"], route["decision"]))
        master = "sess-task-cotyk-main"
        results.append(check("主控会话零 steering 注入",
                             not [p for p in demo.bridge.prompts
                                  if p[0] == master]))
        created = demo.bridge.created[0]
        results.append(check("独立会话幂等键 idea:{id}:discussion:{gen}",
                             created["idempotency_key"] == f"idea:{a}:discussion:1",
                             created["idempotency_key"]))
        results.append(check("owner_type=idea（不伪造 Task/Attempt）",
                             created["owner_type"] == "idea"
                             and created["owner_id"] == a))
        results.append(check("只读边界 permission_mode=plan",
                             all(p[2] == "plan" for p in demo.bridge.prompts)))
        results.append(check("无 Task 产生", _task_count_linked(demo, a) == 0))

        print("== 样本 B：COTYK Lineage 空闲 → in_place ==")
        b = demo.idea("COTYK 权限设计方案", source="cotyk")
        demo.lineage(b, "task-cotyk-b", "cotyk", busy=False)
        r = demo.start(b)
        route = r.json()["route"]
        results.append(check("原会话 in_place", route["decision"] == "in_place",
                             route["decision"]))
        results.append(check("继承原讨论（session 直通）",
                             r.json()["session_id"] == "sess-task-cotyk-b"))
        results.append(check("幂等键带 idea 前缀",
                             demo.bridge.prompts[-1][1].startswith(f"idea:{b}:")))
        results.append(check("状态进入 DISCUSSING",
                             demo.view(b)["status"] == "discussing"))

        print("== 样本 C：神学 Lineage 忙碌 > 120 秒 → Context-Pack ==")
        c = demo.idea("神学作业整理助手", source="theology")
        demo.lineage(c, "task-theology", "theology", busy=True)
        r = demo.start(c)  # wait=0 模拟 120s 超时
        route = r.json()["route"]
        results.append(check("自动转 Context-Pack",
                             route["decision"] == "context_pack"
                             and route["wait_timed_out"]))
        results.append(check("不污染其他项目（独立会话）",
                             r.json()["session_id"] not in
                             ("sess-task-theology", master)))
        anchor = demo.view(c)["context_anchor"]
        results.append(check("转移标记防队列恢复重复注入",
                             anchor.get("discussion_transferred_to") == "context_pack"))
    finally:
        demo.close()

    print("== 附加验收 ==")
    demo = Demo()
    try:
        print("  · 重复点击讨论不多开会话")
        d = demo.idea("幂等讨论", source="t")
        demo.lineage(d, "task-d", "cotyk", busy=True)  # 走 Context-Pack 产 package
        r1 = demo.start(d)
        r2 = demo.start(d)
        results.append(check("同 discussion_id 复用",
                             r1.json()["discussion_id"] == r2.json()["discussion_id"]
                             and r2.json().get("idempotent_reuse")))

        print("  · GC 回退（历史可读 → Context-Pack；不可读 → 快照）")
        g1 = demo.idea("GC 可读", source="t")
        demo.lineage(g1, "task-g1", "cotyk", busy=False, state="RELEASED")
        results.append(check("GC 历史可读回退 Context-Pack",
                             demo.start(g1).json()["route"]["decision"]
                             == "context_pack"))
        g2 = demo.idea("GC 不可读", source="t")
        demo.lineage(g2, "task-g2", "cotyk", busy=False, state="RELEASED")
        demo.bridge.sessions["sess-task-g2"] = {"busy": False, "messages": []}
        results.append(check("GC 历史不可取走快照+memos",
                             demo.start(g2).json()["route"]["decision"] == "snapshot"))

        print("  · Dossier 幂等 finalize 与来源追溯")
        dossier = {"original_idea": "x", "real_problem": "y",
                   "tradeoffs": {}, "readiness_assessment": "ready",
                   "constraints_and_sources": {"sources": ["origin:1"]},
                   "open_questions": {}, "acceptance_direction": {"g0": 1}}
        demo.start(d)
        f1 = demo.client.post(f"/api/v1/ideas/{d}/discussion/finalize",
                              json={"dossier": dossier})
        f2 = demo.client.post(f"/api/v1/ideas/{d}/discussion/finalize",
                              json={"dossier": dossier})
        results.append(check("同版本不重发",
                             f2.json()["idempotent"] is True
                             and f1.json()["version"] == 1))
        meta = _dossier_meta(demo, d)
        results.append(check("元数据带 package/source_refs",
                             bool(meta["context_package_id"])
                             and bool(meta["source_refs"])))

        print("  · 无 Owner 确认转 Plan 绝不产生 Task；确认后走 FIX-26")
        denied = demo.client.post(f"/api/v1/ideas/{d}/plan",
                                  json={"owner_confirmed": False})
        results.append(check("未确认 403",
                             denied.status_code == 403, str(denied.status_code)))
        ok = demo.client.post(f"/api/v1/ideas/{d}/plan",
                              json={"owner_confirmed": True})
        results.append(check("确认后产生 plans 行（非 Task）",
                             ok.status_code == 200
                             and _task_count_linked(demo, d) == 0
                             and _plan_exists(demo, ok.json()["plan_id"])))

        print("  · 讨论会话越权测试（写文件/派工应被拒）")
        results.append(check("讨论会话 permission_mode=plan（无写码权限）",
                             all(p[2] == "plan" for p in demo.bridge.prompts)))
        results.append(check("讨论会话 metadata readonly 标记",
                             all(cr.get("metadata", {}).get("readonly")
                                 for cr in demo.bridge.created)))
    finally:
        demo.close()

    passed = sum(results)
    print(f"\nG0 验收：{passed}/{len(results)} PASS")
    return 0 if passed == len(results) else 1


def _task_count_linked(demo, idea_id):
    from ledger import db as _db
    conn = _db.connect(demo.db, read_only=True)
    n = conn.execute("SELECT COUNT(*) FROM tasks t JOIN ideas i"
                     " ON i.linked_task_id = t.task_id WHERE i.id=?",
                     (idea_id,)).fetchone()[0]
    conn.close()
    return n


def _plan_exists(demo, plan_id):
    from ledger import db as _db
    conn = _db.connect(demo.db, read_only=True)
    n = conn.execute("SELECT COUNT(*) FROM plans WHERE plan_id=?",
                     (plan_id,)).fetchone()[0]
    conn.close()
    return bool(n)


def _dossier_meta(demo, idea_id):
    from ledger import db as _db
    conn = _db.connect(demo.db, read_only=True)
    row = conn.execute("SELECT meta_json FROM artifacts WHERE"
                       " artifact_type='idea_dossier' AND owner_id=?",
                       (idea_id,)).fetchone()
    conn.close()
    return json.loads(row[0])


if __name__ == "__main__":
    sys.exit(main())
