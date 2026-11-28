"""REASSIGN-CONSISTENCY（2026-11-24 事故档 manual-reassign-unknown-binding）三件套+端到端：

1. 静态/运行期改派的 host/backend/repo 整组一致写（route 解析后 repo 按目标
   主机注册表路径联动）——杜绝"路由指向 mac 而 repo 保持 146 本地路径"的错位；
2. reconciler 对 UNKNOWN+CREATE_NOT_LOCATED 重试上限（10 次/24h），超限转
   QUARANTINED 并出 inbox 卡"待人工"——杜绝无限静默退避（曾搁浅 22 小时）；
3. 运行期改派 reassign_node_runtime：合同联动 + 旧 attempt 标 stale +
   旧绑定 RELEASED（终止码 OWNER_ROUTE_REASSIGN 登记创建白名单）+ 事件留痕；
4. 端到端：运行期改派 → 绑定释放（旧 attempt stale、槽位让出、白名单放行）
   → ensure_session 重派成功。

运行：python3 -m pytest ledger/tests/test_reassign_consistency_20261124.py -q
（或 python3 ledger/tests/test_reassign_consistency_20261124.py）
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import plan_ops
from ledger.plan_compiler import materialize
from ledger.session_allocator import SessionAllocator
from ledger.session_policy import (CreateReason, Decision, SessionState,
                                   TERMINAL_REASON_TO_CREATE_REASON)
from ledger.session_reconciler import (CREATE_NOT_LOCATED_RETRY_LIMIT,
                                       CREATE_NOT_LOCATED_WINDOW_HOURS,
                                       PROBE_EVENT, SessionReconciler)
from ledger.tests.test_session_control_plane import (FakeBridge,
                                                     SessionControlPlaneFixture)

MAC_REPO = "/Users/cherrot/task-ledger"
REPO_146 = "/home/larry/task-ledger"

REGISTRY = {
    "hosts": {"mac": {"ssh": "mac"}, "146": {"ssh": "146"}},
    "repos": {"mac": [MAC_REPO], "146": [REPO_146]},
}


def write_registry(tmp: str) -> str:
    path = Path(tmp) / "resource_registry.json"
    path.write_text(json.dumps(REGISTRY), encoding="utf-8")
    return str(path)


def make_plan(plan_id: str) -> dict:
    return {
        "plan_id": plan_id, "revision": 1, "objective": "t", "mode": "M1",
        "risk": "low",
        "stages": [{
            "key": "stage-a", "backend": "claude", "host": "mac",
            "allowed_paths": ["./"], "prompt": "do a",
            "contract_overrides": {"judge": "g0+g1", "gates": ["G0", "G1"],
                                   "repo": MAC_REPO, "branch_base": "main",
                                   "g0_command": "true"},
        }],
    }


def get_task_contract(db: str, task_id: str) -> dict:
    conn = plan_ops._connect(db)
    try:
        row = conn.execute("SELECT contract FROM tasks WHERE task_id=?",
                           (task_id,)).fetchone()
        return json.loads(row["contract"]) if row else {}
    finally:
        conn.close()


def first_event_payload(db: str, event_type: str) -> dict:
    conn = plan_ops._connect(db)
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE event_type=? ORDER BY"
            " recorded_at LIMIT 1", (event_type,)).fetchone()
        return json.loads(row["payload_json"]) if row else {}
    finally:
        conn.close()


class ReassignConsistencyWriteTest(unittest.TestCase):
    """① 整组一致写：route 解析后 contract.repo 按目标主机注册表路径同步。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.registry = write_registry(self.tmp)

    def materialize_plan(self, plan_id):
        db = str(Path(self.tmp) / f"{plan_id}.db")
        result = materialize(make_plan(plan_id), db)
        return db, result["stage_tasks"]["stage-a"]

    def test_static_reassign_syncs_repo_to_target_host(self):
        db, task_id = self.materialize_plan("PRC1")
        # 事故路径反演：改派 146 时 repo 必须跟着换到 146 注册表路径，
        # 而不是保持 mac 的 /Users/cherrot/...（mac 工人在 146 跑不起来）。
        plan_ops.reassign_node("PRC1", "stage-a", "146:claude", db=db,
                               registry_path=self.registry)
        contract = get_task_contract(db, task_id)
        self.assertEqual(contract["host"], "146")
        self.assertEqual(contract["backend"], "claude")
        self.assertEqual(contract["repo"], REPO_146)

    def test_static_reassign_keeps_repo_when_host_unchanged(self):
        db, task_id = self.materialize_plan("PRC2")
        # 同主机换 backend：repo 不变（注册表默认 = 原路径）。
        plan_ops.reassign_node("PRC2", "stage-a", "mac:codex", db=db,
                               registry_path=self.registry)
        contract = get_task_contract(db, task_id)
        self.assertEqual((contract["host"], contract["backend"]),
                         ("mac", "codex"))
        self.assertEqual(contract["repo"], MAC_REPO)

    def test_reassign_event_logged_with_route(self):
        db, _ = self.materialize_plan("PRC3")
        plan_ops.reassign_node("PRC3", "stage-a", "146:codex", db=db,
                               registry_path=self.registry)
        payload = first_event_payload(db, "plan_node_reassigned")
        self.assertEqual(payload["assigned_route"], "146:codex")


class RuntimeReassignTest(unittest.TestCase):
    """③ 运行期改派：联动合同 + 释放旧绑定 + 旧 attempt 标 stale + 事件留痕。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.registry = write_registry(self.tmp)
        db = str(Path(self.tmp) / "rt.db")
        result = materialize(make_plan("PRT"), db)
        self.db = db
        self.task_id = result["stage_tasks"]["stage-a"]
        plan_ops.start_plan("PRT", db=db)

    def test_runtime_reassign_releases_binding_and_marks_attempt_stale(self):
        conn = plan_ops._connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE tasks SET status='running' WHERE task_id=?",
                (self.task_id,))
            conn.execute(
                "INSERT INTO attempts (attempt_id, task_id, status,"
                " attempt_no, dispatch_id, contract_hash, dependency_snapshot,"
                " created_at, updated_at)"
                " VALUES ('att-1', ?, 'running', 1, 'd1', 'sha256:x', '{}',"
                " ?, ?)",
                (self.task_id, plan_ops._now(), plan_ops._now()))
            conn.execute(
                "INSERT INTO task_sessions (id, task_id, session_id, state,"
                " backend, host_id, generation, idempotency_key,"
                " create_reason_code, create_evidence_json,"
                " resolved_target_json, target_fingerprint, request_hash,"
                " created_for_attempt_id, version, created_at, updated_at)"
                " VALUES ('bind-1', ?, 'sess-1', 'ACTIVE', 'claude', 'mac',"
                " 1, ? || ':1', 'ROUTE_ROTATION', '{}', '{}', 'fp', 'rh',"
                " 'att-1', 1, ?, ?)",
                (self.task_id, self.task_id,
                 plan_ops._now(), plan_ops._now()))
            conn.execute("COMMIT")
        finally:
            conn.close()

        r = plan_ops.reassign_node_runtime("PRT", "stage-a", "146:claude",
                                           db=self.db,
                                           registry_path=self.registry)
        self.assertTrue(r["runtime"])
        self.assertEqual(r["bindings_released"], ["bind-1"])

        # 合同整组一致写：host/backend/repo 同步到 146。
        contract = get_task_contract(self.db, self.task_id)
        self.assertEqual((contract["host"], contract["backend"],
                          contract["repo"]),
                         ("146", "claude", REPO_146))
        # 任务回到 pending：调度器下一 tick 重派。
        conn = plan_ops._connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT status FROM tasks WHERE task_id=?",
                (self.task_id,)).fetchone()["status"], "pending")
            # 旧 attempt 标 stale，旧绑定 RELEASED（唯一索引坑位让出）。
            self.assertEqual(conn.execute(
                "SELECT status FROM attempts WHERE attempt_id='att-1'"
            ).fetchone()["status"], "stale")
            binding = conn.execute(
                "SELECT state, terminal_reason_code FROM task_sessions"
                " WHERE id='bind-1'").fetchone()
            self.assertEqual(binding["state"], SessionState.RELEASED.value)
            self.assertEqual(binding["terminal_reason_code"],
                             "OWNER_ROUTE_REASSIGN")
        finally:
            conn.close()
        # 事件留痕：新路由落事件。
        payload = first_event_payload(self.db, "plan_node_reassigned")
        self.assertEqual(payload["assigned_route"], "146:claude")
        self.assertTrue(payload["runtime"])

    def test_runtime_reassign_rejects_unstarted_plan(self):
        # 独立物化一张未启动计划：runtime 入口必须 409（静态/双路径防混淆）
        db = str(Path(self.tmp) / "unstarted.db")
        materialize(make_plan("PUN"), db)
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.reassign_node_runtime("PUN", "stage-a", "146:claude",
                                           db=db, registry_path=self.registry)
        self.assertEqual(ctx.exception.code, 409)

    def test_owner_route_reassign_in_create_reason_whitelist(self):
        """释放终止码登记白名单 → 释放后调度器可按 ROUTE_ROTATION 重建。"""
        self.assertEqual(
            TERMINAL_REASON_TO_CREATE_REASON["OWNER_ROUTE_REASSIGN"],
            CreateReason.ROUTE_ROTATION)


class ReconcilerRetryLimitTest(SessionControlPlaneFixture):
    """② UNKNOWN+CREATE_NOT_LOCATED 重试上限 → QUARANTINED + inbox 卡。"""

    def setUp(self):
        super().setUp()
        self.notes = []
        self.reconciler = SessionReconciler(
            self.ledger, {"146": self.bridge}, session_allocator=self.allocator,
            notify=self.notes.append)

    def _unknown_create_not_located(self):
        """制造 UNKNOWN + CREATE_NOT_LOCATED：create 响应丢失且桥查无 dispatch。"""
        self.bridge.lose_response = True
        result = self.allocate()
        self.assertEqual(result.binding["state"], SessionState.UNKNOWN.value)
        return result.binding

    def _seed_probes(self, binding_id: str, count: int, *,
                     first_at: datetime | None = None):
        """种 N 条 CREATE_NOT_LOCATED 探针事件。

        aggregate_version 从该 binding 已有事件最大版本之后起编——events 上
        (aggregate_type, aggregate_id, aggregate_version) 有唯一索引，从 1
        起编会撞 allocator 已写的事件。
        """
        base = (first_at or datetime.now(timezone.utc))
        next_version = self.ledger.conn.execute(
            "SELECT COALESCE(MAX(aggregate_version), 0) + 1 FROM events"
            " WHERE aggregate_type='session' AND aggregate_id=?",
            (binding_id,)).fetchone()[0]
        for i in range(count):
            at = (base + timedelta(minutes=i)).isoformat()
            self.ledger.conn.execute(
                "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
                " aggregate_version, event_type, actor_type, occurred_at,"
                " recorded_at, payload_json, idempotency_key) VALUES"
                " (?,?,?,?,?,?,?,?,?,?)",
                (f"e{i}", "session", binding_id, next_version + i, PROBE_EVENT,
                 "system", at, at,
                 json.dumps({"probe_status": "UNKNOWN",
                             "evidence": {"reason": "CREATE_NOT_LOCATED"}}),
                 f"seed:probe:{binding_id}:{i + 1}"))
        self.ledger.conn.commit()

    def test_below_limit_keeps_backoff_no_quarantine(self):
        binding = self._unknown_create_not_located()
        self._seed_probes(binding["id"], CREATE_NOT_LOCATED_RETRY_LIMIT - 1)
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions.get("quarantined"), 0)
        fresh = self.allocator.repository.get(binding["id"])
        self.assertEqual(fresh["state"], SessionState.UNKNOWN.value)

    def test_exceeds_limit_quarantines_and_writes_inbox_card(self):
        binding = self._unknown_create_not_located()
        self._seed_probes(binding["id"], CREATE_NOT_LOCATED_RETRY_LIMIT)
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions.get("quarantined"), 1)
        fresh = self.allocator.repository.get(binding["id"])
        self.assertEqual(fresh["state"], SessionState.QUARANTINED.value)
        # inbox 卡幂等事件（api /inbox 投影为 kind=session_quarantine）。
        row = self.ledger.conn.execute(
            "SELECT payload_json, idempotency_key FROM events WHERE"
            " event_type='session.quarantine_inbox_card' AND aggregate_id=?",
            (binding["id"],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["idempotency_key"],
                         f"session_quarantine:{binding['id']}")
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["kind"], "session_quarantine")
        self.assertEqual(payload["severity"], "high")
        self.assertEqual(payload["task_id"], self.task_id)
        self.assertIn("人工", payload["suggested_action"])
        # 再 tick 不重复出卡（幂等）。
        self.reconciler.reconcile_stale()
        count = self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE"
            " event_type='session.quarantine_inbox_card'").fetchone()[0]
        self.assertEqual(count, 1)

    def test_old_first_probe_window_exceeds_immediately(self):
        """首探在 24h 窗口外（存量 UNKNOWN）→ 一次 tick 即转 QUARANTINED。"""
        binding = self._unknown_create_not_located()
        old = datetime.now(timezone.utc) - timedelta(
            hours=CREATE_NOT_LOCATED_WINDOW_HOURS + 1)
        self._seed_probes(binding["id"], 1, first_at=old)
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions.get("quarantined"), 1)

    def test_other_unknown_reasons_not_quarantined(self):
        """非 CREATE_NOT_LOCATED 的 UNKNOWN（如 EXISTING 绑定查询失败）不受影响。"""
        result = self.allocate()  # ACTIVE + RESUMABLE
        self.allocator.repository.transition(
            result.binding["id"], SessionState.UNKNOWN,
            expected_state=result.binding["state"],
            expected_version=result.binding["version"],
            event_type="session.probe_unknown",
            payload={"evidence": {"reason": "BACKEND_LOOKUP_FAILED"}})
        binding = self.allocator.repository.get(result.binding["id"])
        self._seed_probes(binding["id"], CREATE_NOT_LOCATED_RETRY_LIMIT)
        # 把种子证据改回非 CREATE_NOT_LOCATED。
        self.ledger.conn.execute(
            "UPDATE events SET payload_json=? WHERE aggregate_type='session'"
            " AND aggregate_id=? AND event_type=?",
            (json.dumps({"probe_status": "UNKNOWN",
                         "evidence": {"reason": "BACKEND_LOOKUP_FAILED"}}),
             binding["id"], PROBE_EVENT))
        self.ledger.conn.commit()
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions.get("quarantined"), 0)
        self.assertEqual(self.allocator.repository.get(binding["id"])["state"],
                         SessionState.UNKNOWN.value)


class RuntimeReassignEndToEndTest(SessionControlPlaneFixture):
    """④ 端到端：运行期改派 → 绑定释放 → 重派成功（新合同路由生效）。"""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.registry = write_registry(self.tmp)
        self.db = str(Path(self.tmp) / "e2e.db")
        result = materialize(make_plan("PE2E"), self.db)
        self.task_id = result["stage_tasks"]["stage-a"]
        # 用端到端库的任务替换 fixture 任务：allocator/attempt 都挂到它上面。
        self.ledger.close()
        self.ledger = None  # 防误用；E2E 用 plan_ops 连接直接驱动
        plan_ops.start_plan("PE2E", db=self.db)
        conn = plan_ops._connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE tasks SET status='running' WHERE task_id=?",
                         (self.task_id,))
            conn.execute(
                "INSERT INTO attempts (attempt_id, task_id, status, attempt_no,"
                " dispatch_id, contract_hash, dependency_snapshot, created_at,"
                " updated_at) VALUES ('e2e-att-1', ?, 'running', 1, 'd1',"
                " 'sha256:x', '{}', ?, ?)",
                (self.task_id, plan_ops._now(), plan_ops._now()))
            conn.execute(
                "INSERT INTO task_sessions (id, task_id, session_id, state,"
                " backend, host_id, generation, idempotency_key,"
                " create_reason_code, create_evidence_json,"
                " resolved_target_json, target_fingerprint, request_hash,"
                " created_for_attempt_id, version, created_at, updated_at)"
                " VALUES ('e2e-bind-1', ?, 'sess-1', 'ACTIVE', 'claude',"
                " 'mac', 1, ? || ':1', 'ROUTE_ROTATION', '{}', '{}', 'fp',"
                " 'rh', 'e2e-att-1', 1, ?, ?)",
                (self.task_id, self.task_id,
                 plan_ops._now(), plan_ops._now()))
            conn.execute("COMMIT")
        finally:
            conn.close()
        # 调度器侧 allocator 直连端到端库（bridge 表只放新路由）。
        from ledger.core import Ledger
        self.e2e_ledger = Ledger(Path(self.db))
        self.addCleanup(self.e2e_ledger.close)
        self.bridge = FakeBridge()
        self.allocator = SessionAllocator(self.e2e_ledger,
                                          {"146": self.bridge})

    def test_reassign_release_redispatch_success(self):
        # ① 运行期改派：146:claude。
        r = plan_ops.reassign_node_runtime("PE2E", "stage-a", "146:claude",
                                           db=self.db,
                                           registry_path=self.registry)
        self.assertEqual(r["bindings_released"], ["e2e-bind-1"])
        # ② 绑定释放校验：旧 attempt stale、旧绑定 RELEASED（白名单终止码）。
        attempt = self.e2e_ledger.get_attempt("e2e-att-1")
        self.assertEqual(attempt["status"], "stale")
        binding = self.allocator.repository.get("e2e-bind-1")
        self.assertEqual(binding["state"], SessionState.RELEASED.value)
        # ③ 重派成功：allocator 按新合同（146:claude）重建会话并派发。
        attempt2 = self.e2e_ledger.create_attempt(
            self.task_id, dispatch_id="d2")
        result = self.allocator.ensure_session(self.task_id, attempt2)
        self.assertEqual(result.decision, Decision.CREATE)
        self.assertTrue(result.ready, result)
        self.assertEqual(result.binding["state"], SessionState.ACTIVE.value)
        self.assertEqual(result.binding["create_reason_code"],
                         "ROUTE_ROTATION")
        self.assertEqual(self.bridge.requests[-1]["metadata"]["cwd"],
                         REPO_146)
        # 旧绑定唯一索引坑位已让出：新绑定是全新 generation。
        self.assertNotEqual(result.binding["id"], "e2e-bind-1")
        self.assertEqual(result.binding["generation"], 2)


class ReassignApiTest(unittest.TestCase):
    """API 层冒烟：reassign 路由分流 + runtime 端点 + inbox quarantine 卡。

    LEDGER_DB 指向临时库 + LEDGER_API_AUTH=0（测试开关，见 api._auth_enabled）。
    """

    @classmethod
    def setUpClass(cls):
        try:
            from fastapi.testclient import TestClient
            from ledger.api import create_app
        except ModuleNotFoundError:
            raise unittest.SkipTest("fastapi 不可用")
        cls.tmp = tempfile.mkdtemp()
        cls.db = str(Path(cls.tmp) / "api.db")
        import os
        cls._old_env = {k: os.environ.get(k) for k in
                        ("LEDGER_DB", "LEDGER_API_AUTH", "LEDGER_REGISTRY_PATH")}
        os.environ["LEDGER_DB"] = cls.db
        os.environ["LEDGER_API_AUTH"] = "0"
        os.environ["LEDGER_REGISTRY_PATH"] = write_registry(cls.tmp)
        result = materialize(make_plan("PAPI"), cls.db)
        cls.task_id = result["stage_tasks"]["stage-a"]
        cls.client = TestClient(create_app())

    @classmethod
    def tearDownClass(cls):
        import os
        for key, value in cls._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_reassign_endpoint_and_runtime_endpoint(self):
        # 未启动：静态改派成功，合同 repo 按目标主机注册表同步
        # （LEDGER_REGISTRY_PATH 指向临时注册表，见 setUpClass）。
        resp = self.client.post(
            "/api/v1/plans/PAPI/nodes/stage-a/reassign",
            json={"assigned_route": "146:claude"})
        self.assertEqual(resp.status_code, 200, resp.text)
        contract = get_task_contract(self.db, self.task_id)
        self.assertEqual(contract["repo"], REPO_146)

        # 已启动 + 任务 pending：同端点分流到 runtime（旧行为 409 消除）。
        plan_ops.start_plan("PAPI", db=self.db)
        self.assertEqual(get_task_contract(self.db, self.task_id), contract)
        conn = plan_ops._connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE tasks SET status='pending' WHERE task_id=?",
                         (self.task_id,))
            conn.execute("COMMIT")
        finally:
            conn.close()
        resp = self.client.post(
            "/api/v1/plans/PAPI/nodes/stage-a/reassign",
            json={"assigned_route": "mac:claude"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["runtime"], resp.json())

        # 显式 runtime 端点幂等 no-op。
        resp = self.client.post(
            "/api/v1/plans/PAPI/nodes/stage-a/reassign-runtime",
            json={"assigned_route": "mac:claude"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json().get("idempotent_noop"), resp.json())

    def test_inbox_projects_quarantine_cards(self):
        # HOTFIX 2026-11-25 新语义：终态（cancelled/merged/completed）任务的
        # 隔离卡不再出卡；活跃任务的隔离卡仍正常投影。
        plan_ops.start_plan("PAPI", db=self.db)
        conn = plan_ops._connect(self.db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO tasks (task_id, title, contract,"
                         " contract_hash, status, created_at, updated_at)"
                         " VALUES ('t-done', '终态任务', '{}', 'h',"
                         " 'cancelled', ?, ?)",
                         (plan_ops._now(), plan_ops._now()))
            conn.execute("INSERT INTO tasks (task_id, title, contract,"
                         " contract_hash, status, created_at, updated_at)"
                         " VALUES ('t-live', '示例任务', '{}', 'h',"
                         " 'pending', ?, ?)",
                         (plan_ops._now(), plan_ops._now()))
            for eid, bind, tid, title in (
                    ("q1", "qbind", "t-done", "终态任务"),
                    ("q2", "qbind2", "t-live", "示例任务")):
                conn.execute(
                    "INSERT INTO events (event_id, aggregate_type,"
                    " aggregate_id, aggregate_version, event_type,"
                    " actor_type, occurred_at, recorded_at, payload_json,"
                    " idempotency_key) VALUES"
                    f" ('{eid}', 'session', '{bind}', 1,"
                    " 'session.quarantine_inbox_card',"
                    " 'system', ?, ?, ?, ?)",
                    (plan_ops._now(), plan_ops._now(), json.dumps(
                        {"kind": "session_quarantine", "severity": "high",
                         "task_id": tid, "task_title": title,
                         "binding_id": bind,
                         "reason_code":
                             "CREATE_NOT_LOCATED_RETRY_LIMIT_EXCEEDED",
                         "suggested_action": "人工处置",
                         "quarantined_at": plan_ops._now()}),
                     f"session_quarantine:{bind}"))
            conn.execute("COMMIT")
        finally:
            conn.close()
        resp = self.client.get("/api/v1/inbox")
        self.assertEqual(resp.status_code, 200, resp.text)
        cards = [i for i in resp.json()["items"]
                 if i.get("kind") == "session_quarantine"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["task_id"], "t-live")
        self.assertEqual(cards[0]["reason_code"],
                         "CREATE_NOT_LOCATED_RETRY_LIMIT_EXCEEDED")
        self.assertEqual(cards[0]["task_title"], "示例任务")


if __name__ == "__main__":
    unittest.main()
