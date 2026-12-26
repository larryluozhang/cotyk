"""recover() 空交付护栏回归测试（v0.12.25，W2-A attempt #7 误收卷事故）。

运行：cd task-ledger && python3 -m pytest tests/test_recover_idle_guard.py -q
"""
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from ledger import Ledger  # noqa: E402
from ledger.bridge_client import BridgeClient  # noqa: E402
from ledger.core import LedgerError  # noqa: E402
from ledger.dispatch import Dispatcher  # noqa: E402


class RecoverBridge:
    def __init__(self):
        self.sessions = {}
        self.by_did = {}
        self.prompts = []
        self.info_updated_at = ""
        self.busy_map = {}
        self.n = 0

    def _create_session(self, request):
        meta = request["metadata"]
        self.n += 1
        sid = f"s{self.n}"
        self.sessions[sid] = {
            "busy": False,
            "ws": {"ws_id": f"ws{self.n}", "branch": f"bridge/{self.n}",
                   "path": f"/tmp/ws{self.n}"},
        }
        self.by_did[meta["dispatch_id"]] = sid
        return sid

    def get_worktree(self, sid):
        return dict(self.sessions[sid]["ws"])

    def send_prompt(self, sid, text, permission_mode="manual", **kw):
        self.prompts.append((sid, text))
        self.busy_map[sid] = True
        self.sessions[sid]["busy"] = True

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        if sid not in self.sessions:
            raise KeyError(sid)
        return {
            "backend": "claude",
            "busy": self.busy_map.get(sid, self.sessions[sid]["busy"]),
            "updated_at": self.info_updated_at,
        }

    def busy(self, sid):
        return self.session_info(sid)["busy"]


def make_dispatcher(ssh_out="0\n"):
    tmp = Path(tempfile.mkdtemp(prefix="recover-guard-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = RecoverBridge()
    contract = {"repo": "/tmp/repo", "prompt": "do x", "backend": "claude",
                "host": "fake"}
    tid = L.create_task("t", json.dumps(contract))
    L.transition_task(tid, "pending", actor_type="planner")
    notes = []
    d = Dispatcher(L, {"fake": fb}, notify=lambda t: notes.append(t),
                   ssh=lambda h, c: (0, ssh_out))
    d.monitor._ssh = d._ssh
    d.tick()
    aid = L.latest_attempt(tid)["attempt_id"]
    sid = L.get_attempt(aid)["session_key"]
    fb.busy_map[sid] = False
    fb.sessions[sid]["busy"] = False
    old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    L.conn.execute("UPDATE attempts SET started_at=? WHERE attempt_id=?",
                   (old, aid))
    return tmp, L, d, fb, tid, aid, sid


def nudge_count(L, aid):
    return L.conn.execute(
        "SELECT COUNT(*) c FROM events WHERE aggregate_id=?"
        " AND event_type='attempt.continue_nudge'", (aid,)).fetchone()["c"]


def test_recent_activity_never_settles_when_busy_misreported():
    tmp, L, d, fb, tid, aid, sid = make_dispatcher(ssh_out="0\n")
    try:
        fb.info_updated_at = datetime.now(timezone.utc).isoformat()
        d.recover()
        att = L.get_attempt(aid)
        assert att["status"] == "running", att["status"]
        assert L.get_task(tid)["status"] == "running"
        assert nudge_count(L, aid) == 0
        assert len(fb.prompts) == 1, "近 300s 仍有转录活动时不得催办或收卷"
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_idle_no_commits_nudges_first_instead_of_completing():
    tmp, L, d, fb, tid, aid, sid = make_dispatcher(ssh_out="0\n")
    try:
        fb.info_updated_at = ""
        d.recover()
        att = L.get_attempt(aid)
        assert att["status"] == "running", att["status"]
        assert L.get_task(tid)["status"] == "running"
        assert nudge_count(L, aid) == 1
        assert fb.prompts, "应向原会话发补交 nudge"
        assert att["session_key"] == sid

        fb.busy_map[sid] = False
        fb.sessions[sid]["busy"] = False
        d._nudge_continue = lambda att_, n, **kw: False
        d.recover()
        assert L.get_attempt(aid)["status"] == "running", "nudge 未发出不得收卷"
        assert L.get_task(tid)["status"] == "running"
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_settle_allowed_only_after_nudge_budget_exhausted():
    tmp, L, d, fb, tid, aid, sid = make_dispatcher(ssh_out="0\n")
    try:
        fb.info_updated_at = ""
        completed = []
        d._complete_attempt = lambda a: completed.append(a)
        for _ in range(2):
            fb.busy_map[sid] = False
            fb.sessions[sid]["busy"] = False
            d.recover()
            assert completed == []
        assert nudge_count(L, aid) == 2, f"nudges={nudge_count(L, aid)} prompts={len(fb.prompts)}"

        fb.busy_map[sid] = False
        d.recover()
        assert completed == [aid], "nudge 满 2 次仍无提交且无活跃才允许走 _complete_attempt"
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_branch_with_commits_settles_without_waiting_for_nudges():
    tmp, L, d, fb, tid, aid, sid = make_dispatcher(ssh_out="2\n")
    try:
        fb.info_updated_at = (datetime.now(timezone.utc)
                              - timedelta(seconds=900)).isoformat()
        completed = []
        d._complete_attempt = lambda a: completed.append(a)
        d.recover()
        assert completed == [aid]
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_launching_idle_past_grace_also_guarded():
    tmp, L, d, fb, tid, aid, sid = make_dispatcher(ssh_out="0\n")
    try:
        L.conn.execute("UPDATE attempts SET status='launching' WHERE attempt_id=?",
                       (aid,))
        fb.info_updated_at = ""
        d.recover()
        att = L.get_attempt(aid)
        assert att["status"] == "running"
        assert L.get_task(tid)["status"] == "running"
        assert nudge_count(L, aid) == 1
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_client_busy_uses_session_endpoint(monkeypatch):
    client = BridgeClient("http://bridge.invalid", "tok")
    calls = []

    def fake_req(method, path, body=None):
        calls.append((method, path))
        return {"code": 0, "data": {"id": "s1", "busy": True}}

    monkeypatch.setattr(client, "_req", fake_req)
    assert client.busy("s1") is True
    assert calls == [("GET", "/api/v1/sessions/s1")]

    monkeypatch.setattr(client, "_req",
                        lambda m, p, body=None: {"code": 0, "data": {"id": "s1", "busy": False}})
    assert client.busy("s1") is False

    monkeypatch.setattr(client, "_req",
                        lambda m, p, body=None: {"code": 0, "data": {"id": "s1"}})
    with pytest.raises(LedgerError):
        client.busy("s1")

    def raise_err(m, p, body=None):
        raise LedgerError("session not found")

    monkeypatch.setattr(client, "_req", raise_err)
    with pytest.raises(LedgerError):
        client.busy("missing-sid")
