"""取消级联清理 + 直修终止（2026-12-05 backlog/cancel-cascade-cleanup）。

覆盖：
1. cancel_task 级联：在途 attempt 停会话（桥侧 :delete）、open/approved
   MR 全部 revoke、rework_feedback 清理、幂等审计事件；
2. revoke 只针对 open/approved——merged/revoked 历史行不动；
3. mark_upstream_resolved 幂等 + _maybe_rework 短路（自动返工停止）；
4. 回归锚点：无 upstream_resolved 标记时返工流程照常（正常二审拒因
   流程由 test_rework_feedback / test_fix18_rework_redispatch 覆盖）。
"""
import json
import uuid
from datetime import datetime, timezone

import pytest

from ledger import Ledger
from ledger.retry import RetryManager


def _now():
    return datetime.now(timezone.utc).isoformat()


class FakeBridge:
    def __init__(self):
        self.deleted = []
        self.aborted = []

    def create_worktree_session(self, repo, dispatch_id):
        return "s1"

    def get_worktree(self, sid):
        return {"ws_id": "w", "path": "/wt", "branch": "b"}

    def send_prompt(self, sid, text, permission_mode="manual"):
        pass

    def sessions(self):
        return []

    def session_info(self, sid):
        return {"busy": False, "updated_at": ""}

    def busy(self, sid):
        return False

    def abort(self, sid):
        self.aborted.append(sid)

    def delete_session(self, sid):
        self.deleted.append(sid)

    def last_text(self, sid, n=30):
        return ""


@pytest.fixture
def env(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    bridge = FakeBridge()
    rm = RetryManager(ledger, {"h": bridge}, notify=lambda _: None)
    rm.session_allocator.guard_scheduler()
    contract = {"repo": "/r", "prompt": "干活", "host": "h",
                "target_branch": "main"}
    task_id = ledger.create_task("cascade", json.dumps(contract))
    ledger.transition_task(task_id, "pending", actor_type="planner")
    yield ledger, rm, bridge, task_id
    ledger.close()


def _mk_mr(ledger, task_id, attempt_id, status="open"):
    ledger.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"mr-{uuid.uuid4().hex[:8]}", task_id, attempt_id,
         "sha", "main", "base", "ch", status, _now(), _now()))


def _mk_attempt(ledger, task_id, no, prior=None):
    if prior:
        ledger.conn.execute(
            "UPDATE attempts SET status='completed' WHERE attempt_id=?",
            (prior,))
    aid = ledger.create_attempt(task_id, dispatch_id=f"{task_id}:a{no}")
    ledger.conn.execute(
        "UPDATE attempts SET session_key=?, host_id='h', workspace_id='w',"
        " status='running', version=2 WHERE attempt_id=?",
        (f"s{no}", aid))
    return aid


def test_cancel_task_cascades_sessions_mrs_feedback(env):
    ledger, rm, bridge, t = env
    a1 = _mk_attempt(ledger, t, 1)
    a2 = _mk_attempt(ledger, t, 2, prior=a1)
    ledger.transition_task(t, "dispatched", actor_type="d")
    ledger.transition_task(t, "running", actor_type="d")
    _mk_mr(ledger, t, a1, status="open")
    _mk_mr(ledger, t, a2, status="approved")
    _mk_mr(ledger, t, a2, status="merged")       # 历史：不动
    _mk_mr(ledger, t, a2, status="revoked")      # 历史：不动
    ledger.conn.execute(
        "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
        " uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, t, a1, "rework_feedback", "",
         json.dumps({"comments": ["x"]}), _now()))

    assert rm.cancel_task(t, reason="plan_changed", actor="human") == "cancelled"
    assert ledger.get_task(t)["status"] == "cancelled"
    assert ledger.get_attempt(a1)["status"] == "completed"   # 历史 attempt 不动
    assert ledger.get_attempt(a2)["status"] == "cancelled"
    assert sorted(bridge.deleted) == ["s1", "s2"], "在途 attempt 会话须 :delete"
    rows = ledger.conn.execute(
        "SELECT status FROM merge_requests WHERE task_id=? ORDER BY status",
        (t,)).fetchall()
    statuses = [r["status"] for r in rows]
    assert statuses.count("revoked") == 3, "open/approved 全 revoke，历史行不动"
    assert "open" not in statuses and "approved" not in statuses
    assert not ledger.conn.execute(
        "SELECT 1 FROM artifacts WHERE task_id=? AND kind='rework_feedback'",
        (t,)).fetchone(), "rework_feedback 须清理"
    ev = ledger.conn.execute(
        "SELECT payload_json FROM events WHERE aggregate_type='task'"
        " AND aggregate_id=? AND event_type='task.cancel_cascade'",
        (t,)).fetchone()
    assert ev, "级联清理须写审计事件"
    payload = json.loads(ev["payload_json"])
    assert payload["sessions_stopped"] == 2
    assert payload["mrs_revoked"] == 2
    assert payload["rework_feedback_cleared"] == 1
    # 幂等：重复级联不重复写事件
    rm.cancel_cascade(t, reason="again")
    assert ledger.conn.execute(
        "SELECT COUNT(*) c FROM events WHERE aggregate_id=? AND"
        " event_type='task.cancel_cascade'", (t,)).fetchone()["c"] == 1


def test_mark_upstream_resolved_stops_rework(env):
    ledger, rm, bridge, t = env
    aid = ledger.create_attempt(t, dispatch_id=f"{t}:a1")
    ledger.transition_task(t, "dispatched", actor_type="d")
    ledger.transition_task(t, "failed", actor_type="d")
    ledger.conn.execute(
        "UPDATE attempts SET status='failed', version=2 WHERE attempt_id=?",
        (aid,))
    assert rm.mark_upstream_resolved(t, reason="owner fixed directly") is True
    assert rm.mark_upstream_resolved(t) is False, "重复标记幂等"
    rm._maybe_rework(t, json.dumps({"max_attempts": 3, "max_reworks": 2}))
    assert ledger.get_task(t)["status"] == "failed", "上游已解决→不自动返工"
    assert ledger.conn.execute(
        "SELECT 1 FROM events WHERE event_type='task.upstream_resolved'"
        " AND aggregate_id=?", (t,)).fetchone()


def test_without_marker_rework_still_runs(env):
    ledger, rm, bridge, t = env
    aid = ledger.create_attempt(t, dispatch_id=f"{t}:a1")
    ledger.transition_task(t, "dispatched", actor_type="d")
    ledger.transition_task(t, "failed", actor_type="d")
    ledger.conn.execute(
        "UPDATE attempts SET status='failed', version=2 WHERE attempt_id=?",
        (aid,))
    assert rm.upstream_resolved(t) is False
    rm._maybe_rework(t, json.dumps({"max_attempts": 3, "max_reworks": 2}))
    assert ledger.get_task(t)["status"] == "pending", "无标记→正常走重派"


# ---------- HTTP 层（app 直连库路径，无 bridge 实例） ----------
import os
import unittest
from pathlib import Path as _Path

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None

from ledger import auth as ledger_auth


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class CancelCascadeApiTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(prefix="cancel-cascade-api-")
        self.db = _Path(self.tmp.name) / "ledger.db"
        ledger = Ledger(self.db)
        ledger_auth.migrate_up(ledger.conn)
        self._old_signing = os.environ.get("LEDGER_SIGNING_KEY")
        os.environ["LEDGER_SIGNING_KEY"] = str(_Path(self.tmp.name) / "signing.key")
        ledger_auth.ensure_signing_key(_Path(self.tmp.name) / "signing.key")
        grant = ledger_auth.create_grant(
            ledger.conn, principal_id="owner:test", principal_type="owner",
            capability=["task.cancel", "task.dispatch", "admin.ops"])
        self.token = ledger_auth.issue_capability_token(
            ledger.conn, grant["grant_id"])
        self._old_db = os.environ.get("LEDGER_DB")
        self._old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_DB"] = str(self.db)
        os.environ["LEDGER_API_AUTH"] = "1"
        self.ledger = ledger
        self.client = TestClient(create_app())
        self.addCleanup(self._restore)
        contract = {"repo": "/r", "prompt": "干活", "host": "h",
                    "target_branch": "main"}
        self.task_id = ledger.create_task("api-cascade", json.dumps(contract))
        ledger.transition_task(self.task_id, "pending", actor_type="planner")
        self.attempt_id = ledger.create_attempt(
            self.task_id, dispatch_id=f"{self.task_id}:a1")
        self._mr("open", task_id=self.task_id)
        self._feedback(self.task_id)

    def _restore(self):
        self.client.close()
        for key, prev in (("LEDGER_DB", self._old_db),
                          ("LEDGER_API_AUTH", self._old_auth),
                          ("LEDGER_SIGNING_KEY", self._old_signing)):
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        self.tmp.cleanup()

    def _mr(self, status, task_id=None):
        import uuid as _uuid
        self.ledger.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"mr-{_uuid.uuid4().hex[:8]}", task_id or self.task_id,
             self.attempt_id, "sha", "main", "base", "ch", status,
             _now(), _now()))
        self.ledger.conn.commit()

    def _feedback(self, task_id):
        import uuid as _uuid
        self.ledger.conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind,"
            " uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (_uuid.uuid4().hex, task_id, self.attempt_id,
             "rework_feedback", "",
             json.dumps({"comments": ["x"]}), _now()))
        self.ledger.conn.commit()

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def test_app_cancel_cascades_mrs_and_feedback(self):
        r = self.client.post(
            f"/api/v1/tasks/{self.task_id[:8]}/action",
            json={"action": "cancel"}, headers=self._headers())
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        mr = self.ledger.conn.execute(
            "SELECT status FROM merge_requests WHERE task_id=?",
            (self.task_id,)).fetchone()
        assert mr["status"] == "revoked", "app 取消路径 MR 须 revoke"
        assert not self.ledger.conn.execute(
            "SELECT 1 FROM artifacts WHERE task_id=?"
            " AND kind='rework_feedback'", (self.task_id,)).fetchone()
        ev = self.ledger.conn.execute(
            "SELECT 1 FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.cancel_cascade'",
            (self.task_id,)).fetchone()
        assert ev, "app 取消路径须写级联审计事件"

    def test_upstream_resolved_endpoint_idempotent(self):
        r = self.client.post(
            f"/api/v1/tasks/{self.task_id[:8]}/upstream-resolved",
            json={"reason": "owner 直修直合 main"}, headers=self._headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True and body["upstream_resolved"] is True
        assert body["was_already_marked"] is False
        r2 = self.client.post(
            f"/api/v1/tasks/{self.task_id[:8]}/upstream-resolved",
            json={"reason": ""}, headers=self._headers())
        assert r2.status_code == 200, r2.text
        assert r2.json()["was_already_marked"] is True, "重复标记幂等"
        n = self.ledger.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.upstream_resolved'",
            (self.task_id,)).fetchone()["c"]
        assert n == 1, "重复标记不得重复写事件"
