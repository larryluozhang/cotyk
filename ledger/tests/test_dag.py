"""T5 DAG v0 测试：Ready 判定 / SHA 快照 / stale 检测 / on_failure block。

纯 stdlib unittest 裸跑可过：临时库构造任务+依赖图，ssh/bridge 全部注入
fake（禁真 ssh 真网关）。

运行：cd task-ledger && python3 tests/test_dag.py
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa: E402
from ledger import dag  # noqa: E402

NOW = "2026-11-15T12:00:00+08:00"


def make_ledger():
    tmp = Path(tempfile.mkdtemp(prefix="dag-test-"))
    return Ledger(tmp / "ledger.db")


def make_task(L, tid, status="pending", plan_id=None, plan_revision=1):
    L.conn.execute(
        "INSERT INTO tasks (task_id, title, contract, contract_hash,"
        " plan_revision, status, version, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, f"task-{tid}", json.dumps({"repo": "/r", "prompt": "p",
                                         "host": "mac"}),
         "h", plan_revision, status, 0, NOW, NOW))
    if plan_id:
        L.conn.execute("UPDATE tasks SET plan_id=? WHERE task_id=?",
                       (plan_id, tid))


def make_dep(L, pre, succ, condition="completed", on_failure="block",
             plan_id=None, plan_revision=1, required_gates=None):
    L.conn.execute(
        "INSERT INTO task_dependencies (dependency_id, plan_id,"
        " plan_revision, predecessor_task_id, successor_task_id,"
        " condition, required_gates, on_failure, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (f"d_{pre}_{succ}", plan_id, plan_revision, pre, succ, condition,
         json.dumps(required_gates or []), on_failure, NOW))


def make_attempt(L, tid, no=1, status="completed", session_key="s1",
                 host_id="mac", ws="ws1"):
    aid = f"{tid}-a{no}"
    L.conn.execute(
        "INSERT INTO attempts (attempt_id, task_id, attempt_no, contract_hash,"
        " dependency_snapshot, session_key, workspace_id, host_id, status,"
        " version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (aid, tid, no, "h", json.dumps({}), session_key, ws, host_id, status,
         1, NOW, NOW))
    return aid


def record_validation(L, aid, gate, status, sha, stale=0, created=NOW):
    import uuid
    L.conn.execute(
        "INSERT INTO validations (validation_id, validation_run_id,"
        " attempt_id, gate, status, subject_sha, evaluator_type,"
        " idempotency_key, stale, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, uuid.uuid4().hex, aid, gate, status, sha, "script",
         f"{uuid.uuid4().hex}", stale, created))


def set_task_status(L, tid, status):
    L.conn.execute("UPDATE tasks SET status=? WHERE task_id=?",
                   (status, tid))


class FakeBridge:
    def __init__(self, worktrees):
        self.worktrees = worktrees  # {session_key: {"path": ...}}

    def get_worktree(self, sid):
        if sid not in self.worktrees:
            raise KeyError(sid)
        return self.worktrees[sid]


def fake_ssh(responses):
    """responses: {(host, cmd 子串): (rc, out)}；未命中返回 (1, '')。"""
    def ssh(host, cmd):
        for (h, frag), (rc, out) in responses.items():
            if host == h and frag in cmd:
                return rc, out
        return 1, ""
    return ssh


class ReadyTests(unittest.TestCase):
    def test_completed_condition(self):
        L = make_ledger()
        make_task(L, "A", status="running")
        make_task(L, "B")
        make_dep(L, "A", "B", condition="completed")
        self.assertFalse(dag.task_ready(L, "B"))
        set_task_status(L, "A", "awaiting_merge")
        self.assertTrue(dag.task_ready(L, "B"))
        set_task_status(L, "A", "merged")
        self.assertTrue(dag.task_ready(L, "B"))

    def test_merged_condition(self):
        L = make_ledger()
        make_task(L, "A", status="running")
        make_task(L, "B")
        make_dep(L, "A", "B", condition="merged")
        self.assertFalse(dag.task_ready(L, "B"))
        set_task_status(L, "A", "awaiting_merge")
        # awaiting_merge 不满足 merged condition
        self.assertFalse(dag.task_ready(L, "B"))
        set_task_status(L, "A", "merged")
        self.assertTrue(dag.task_ready(L, "B"))

    def test_gates_passed_condition(self):
        L = make_ledger()
        make_task(L, "A", status="reviewing")
        make_task(L, "B")
        make_dep(L, "A", "B", condition="gates_passed",
                 required_gates=["G0", "G1"])
        self.assertFalse(dag.task_ready(L, "B"))
        aid = make_attempt(L, "A", status="completed")
        record_validation(L, aid, "G0", "passed", "s1")
        # G1 缺
        self.assertFalse(dag.task_ready(L, "B"))
        record_validation(L, aid, "G1", "passed", "s1")
        self.assertTrue(dag.task_ready(L, "B"))
        # failed 的 attempt 不算当前有效
        set_task_status(L, "A", "running")
        make_attempt(L, "A", no=2, status="failed", session_key="s2")
        self.assertFalse(dag.task_ready(L, "B"))

    def test_gates_passed_latest_non_stale_wins(self):
        L = make_ledger()
        make_task(L, "A", status="reviewing")
        make_task(L, "B")
        make_dep(L, "A", "B", condition="gates_passed",
                 required_gates=["G0"])
        aid = make_attempt(L, "A")
        record_validation(L, aid, "G0", "failed", "s1", created="t1")
        record_validation(L, aid, "G0", "passed", "s2", created="t2")
        self.assertTrue(dag.task_ready(L, "B"))
        record_validation(L, aid, "G0", "failed", "s3", created="t3")
        self.assertFalse(dag.task_ready(L, "B"))

    def test_fan_out_fan_in(self):
        L = make_ledger()
        make_task(L, "A", status="running")
        for t in ("B", "C", "D"):
            make_task(L, t)
        make_dep(L, "A", "B", condition="completed")
        make_dep(L, "A", "C", condition="completed")
        make_dep(L, "B", "D", condition="merged")
        make_dep(L, "C", "D", condition="merged")
        self.assertFalse(dag.task_ready(L, "B"))
        self.assertFalse(dag.task_ready(L, "C"))
        self.assertFalse(dag.task_ready(L, "D"))
        set_task_status(L, "A", "merged")
        # 传播顺序：B/C 先 ready，D 仍被 B/C 阻塞
        self.assertTrue(dag.task_ready(L, "B"))
        self.assertTrue(dag.task_ready(L, "C"))
        self.assertFalse(dag.task_ready(L, "D"))
        set_task_status(L, "B", "merged")
        self.assertFalse(dag.task_ready(L, "D"))
        set_task_status(L, "C", "merged")
        self.assertTrue(dag.task_ready(L, "D"))

    def test_unsatisfied_dependencies_reported(self):
        L = make_ledger()
        make_task(L, "A", status="running")
        make_task(L, "B")
        make_dep(L, "A", "B", condition="merged")
        unmet = dag.unsatisfied_dependencies(L, "B")
        self.assertEqual(len(unmet), 1)
        self.assertEqual(unmet[0]["predecessor_task_id"], "A")


class SnapshotTests(unittest.TestCase):
    def test_upstream_sha_prefers_merge_request(self):
        L = make_ledger()
        make_task(L, "A", status="merged")
        make_task(L, "B")
        make_dep(L, "A", "B")
        make_attempt(L, "A")  # 有 completed attempt，但 MR 优先
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES ('mr1','A','A-a1','shaMR|statushash','main','','h',"
            "'open',?,?)", (NOW, NOW))
        got = dag.upstream_shas(L, "B", bridges={}, ssh=fake_ssh({}))
        self.assertEqual(got, [("A", "shaMR")])

    def test_upstream_sha_via_worktree_fake(self):
        L = make_ledger()
        make_task(L, "A", status="merged")
        make_task(L, "B")
        make_dep(L, "A", "B")
        att = make_attempt(L, "A", host_id="mac:kimi")
        got = dag.upstream_shas(
            L, "B",
            bridges={"mac:kimi": FakeBridge({"s1": {"path": "/wt/a"}})},
            ssh=fake_ssh({("mac", "rev-parse HEAD"): (0, "shaWT\n")}))
        self.assertEqual(got, [("A", "shaWT")])
        # 无 bridge / 无 ssh / 查不到 → 跳过该前驱，返回空列表
        self.assertEqual(dag.upstream_shas(L, "B", bridges={}, ssh=None), [])
        self.assertEqual(
            dag.upstream_shas(L, "B",
                              bridges={"mac": FakeBridge({})},
                              ssh=fake_ssh({})), [])

    def test_snapshot_written_with_empty_sha_fallback(self):
        L = make_ledger()
        make_task(L, "A", status="running")
        make_task(L, "B")
        make_dep(L, "A", "B")
        snap = json.loads(dag.dependency_snapshot(L, "B", bridges={}, ssh=None))
        self.assertEqual(snap["snapshot_version"], 1)
        self.assertEqual(snap["dependencies"],
                         [{"task_id": "A", "condition": "completed",
                           "sha": ""}])

    def test_stale_detected_on_sha_advance(self):
        L = make_ledger()
        make_task(L, "A", status="merged")
        make_task(L, "B", status="reviewing")
        make_dep(L, "A", "B")
        make_attempt(L, "B", no=1)
        L.conn.execute(
            "UPDATE attempts SET dependency_snapshot=? WHERE attempt_id='B-a1'",
            (json.dumps({"snapshot_version": 1,
                         "dependencies": [{"task_id": "A",
                                           "condition": "completed",
                                           "sha": "oldSHA"}]}),))
        # 上游 sha 前进 → stale（MR 外键需上游 attempt 存在）
        make_attempt(L, "A", no=1)
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES ('mrA','A','A-a1','newSHA|x','main','','h','open',?,?)",
            (NOW, NOW))
        stale = dag.stale_check(L, "B", bridges={}, ssh=fake_ssh({}))
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["task_id"], "A")
        self.assertEqual(stale[0]["snapshot_sha"], "oldSHA")
        self.assertEqual(stale[0]["current_sha"], "newSHA")
        # sha 未变 → 不 stale
        L.conn.execute(
            "UPDATE merge_requests SET head_sha='oldSHA|x'"
            " WHERE merge_request_id='mrA'")
        self.assertEqual(dag.stale_check(L, "B", bridges={}, ssh=fake_ssh({})),
                         [])

    def test_old_attempt_without_snapshot_not_stale(self):
        L = make_ledger()
        make_task(L, "A", status="merged")
        make_task(L, "B", status="reviewing")
        make_dep(L, "A", "B")
        make_attempt(L, "B", no=1)
        # create_attempt 默认快照无 dependencies 键 → 视为无快照
        make_attempt(L, "A", no=1)
        L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES ('mrA','A','A-a1','newSHA|x','main','','h','open',?,?)",
            (NOW, NOW))
        self.assertEqual(dag.stale_check(L, "B", bridges={}, ssh=fake_ssh({})),
                         [])

    def test_snapshot_empty_sha_not_stale(self):
        L = make_ledger()
        make_task(L, "A", status="merged")
        make_task(L, "B", status="reviewing")
        make_dep(L, "A", "B")
        make_attempt(L, "B", no=1)
        L.conn.execute(
            "UPDATE attempts SET dependency_snapshot=? WHERE attempt_id='B-a1'",
            (json.dumps({"snapshot_version": 1,
                         "dependencies": [{"task_id": "A",
                                           "condition": "completed",
                                           "sha": ""}]}),))
        self.assertEqual(dag.stale_check(L, "B", bridges={}, ssh=None), [])


class FailureBlockTests(unittest.TestCase):
    def test_block_writes_dependency_blocked_once(self):
        L = make_ledger()
        make_task(L, "A", status="running")
        make_task(L, "B")
        make_dep(L, "A", "B", on_failure="block")
        # 前驱未失败：无事件
        self.assertEqual(dag.propagate_failure(L), [])
        set_task_status(L, "A", "failed")
        fired = dag.propagate_failure(L)
        self.assertEqual(fired, ["B"])
        n = L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE aggregate_type='task'"
            " AND aggregate_id='B' AND event_type='dependency_blocked'"
        ).fetchone()["c"]
        self.assertEqual(n, 1)
        payload = json.loads(L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id='B'"
            " AND event_type='dependency_blocked'").fetchone()["payload_json"])
        self.assertEqual(payload["predecessor_task_id"], "A")
        self.assertEqual(payload["on_failure"], "block")
        # 后继保持 pending；重复 tick 不重复写
        self.assertEqual(L.get_task("B")["status"], "pending")
        self.assertEqual(dag.propagate_failure(L), [])

    def test_cancelled_predecessor_also_blocks(self):
        L = make_ledger()
        make_task(L, "A", status="cancelled")
        make_task(L, "B")
        make_dep(L, "A", "B")
        self.assertEqual(dag.propagate_failure(L), ["B"])

    def test_continue_with_warning_only_notifies(self):
        L = make_ledger()
        make_task(L, "A", status="failed")
        make_task(L, "B")
        make_dep(L, "A", "B", on_failure="continue_with_warning")
        notes = []
        fired = dag.propagate_failure(L, notify=notes.append)
        self.assertEqual(fired, ["B"])
        self.assertEqual(len(notes), 1)
        # 不自动放行：后继状态未动
        self.assertEqual(L.get_task("B")["status"], "pending")


class EventTests(unittest.TestCase):
    def test_record_event_dedup(self):
        L = make_ledger()
        make_task(L, "A")
        self.assertTrue(dag.record_event(L, "A", "dependency_wait_started",
                                         {"unsatisfied": []}))
        self.assertFalse(dag.record_event(L, "A", "dependency_wait_started",
                                          {"unsatisfied": []}))
        self.assertTrue(dag.record_event(L, "A", "task_released", {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
