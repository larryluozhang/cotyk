"""Budget amendment tests (task d15b01b9 follow-up).

Blocked(budget exhausted) tasks must not be implicitly redispatched: the total
dispatch budget can only be raised through an explicit, auditable budget
amendment (task.budget_amended event bound to the current contract_hash).
Actual attempts are never deleted or zeroed.
"""
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.retry import RetryManager  # noqa
from ledger.observability import write_event  # noqa

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
    _HAS_TESTCLIENT = True
except ModuleNotFoundError:
    _HAS_TESTCLIENT = False


def _iso_now():
    return datetime.now(timezone.utc).isoformat()


class FakeBridge:
    def __init__(self):
        self.sessions = {}
        self.by_did = {}
        self.prompts = []
        self.aborted = []
        self.n = 0

    def create_worktree_session(self, repo, dispatch_id):
        self.n += 1
        sid = f"s{self.n}"
        self.sessions[sid] = {"busy": False, "did": dispatch_id,
                              "ws": {"ws_id": f"ws{self.n}",
                                     "path": f"/wt{self.n}",
                                     "branch": f"b{self.n}"}}
        self.by_did[dispatch_id] = sid
        return sid

    def get_worktree(self, sid):
        return dict(self.sessions[sid]["ws"])

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append((sid, text))
        self.sessions[sid]["busy"] = True

    def sessions(self):
        return [{"id": k, "busy": v["busy"], "dispatch_id": v["did"]}
                for k, v in self.sessions.items()]

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        return {"busy": self.sessions.get(sid, {}).get("busy", False),
                "updated_at": ""}

    def busy(self, sid):
        return self.sessions.get(sid, {}).get("busy", False)

    def abort(self, sid):
        self.aborted.append(sid)
        self.sessions[sid]["busy"] = False

    def delete_session(self, sid):
        pass

    def last_text(self, sid, n=30):
        return ""


def fresh(contract_extra=None):
    tmp = Path(tempfile.mkdtemp(prefix="budget-amend-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = FakeBridge()
    notes = []

    def ssh(host, cmd):
        return 0, ""

    r = RetryManager(L, {"h": fb}, notify=lambda t: notes.append(t), ssh=ssh)
    r.session_allocator.guard_scheduler()
    return tmp, L, fb, r, notes


def mk_task(L, extra=None):
    c = {"repo": "/r", "prompt": "do work", "host": "h",
         "target_branch": "main"}
    c.update(extra or {})
    t = L.create_task("T", json.dumps(c))
    return t


def _set_env(db, **overrides):
    """Set env for a TestClient call; returns restore callable."""
    old = {k: os.environ.get(k) for k in overrides}
    for k, v in overrides.items():
        os.environ[k] = str(v)

    def restore():
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return restore


def _make_blocked_budget_task(L, extra=None):
    """Create a task blocked with dispatch_budget_exhausted and return id."""
    t = mk_task(L, extra)
    L.transition_task(t, "pending", actor_type="planner")
    L.transition_task(t, "blocked", actor_type="dispatcher",
                      payload={"blocked_reason": "dispatch_budget_exhausted"})
    return t


def test_blocked_budget_requires_explicit_amendment():
    """blocked(dispatch_budget_exhausted) redispatch without amendment -> 409,
    status stays blocked."""
    tmp = Path(tempfile.mkdtemp(prefix="budget-amend-api-"))
    db = tmp / "ledger.db"
    L = Ledger(db)
    try:
        t = _make_blocked_budget_task(L)
        L.close()
        restore = _set_env(db, LEDGER_DB=db, LEDGER_API_AUTH="0")
        try:
            client = TestClient(create_app())
            resp = client.post(f"/api/v1/tasks/{t}/action",
                               json={"action": "redispatch"})
            assert resp.status_code == 409, resp.text
            L2 = Ledger(db)
            assert L2.get_task(t)["status"] == "blocked"
            L2.close()
        finally:
            restore()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_amendment_records_event_and_increments_budget():
    """Explicit amendment -> 200/pending, task.budget_amended written; a
    subsequent retry tick with attempts == base is NOT blocked because
    effective_max = base + step."""
    # Part 1: API amendment writes the event and returns pending.
    tmp = Path(tempfile.mkdtemp(prefix="budget-amend-api-"))
    db = tmp / "ledger.db"
    L = Ledger(db)
    try:
        t = _make_blocked_budget_task(L, {"max_dispatches": 8,
                                          "budget_amendment_step": 4})
        L.close()
        restore = _set_env(db, LEDGER_DB=db, LEDGER_API_AUTH="0")
        try:
            client = TestClient(create_app())
            resp = client.post(f"/api/v1/tasks/{t}/action",
                               json={"action": "redispatch",
                                     "budget_amendment": True,
                                     "amend_reason": "需要追加预算以完成关键修复"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "pending"
        finally:
            restore()
        L2 = Ledger(db)
        try:
            assert L2.get_task(t)["status"] == "pending"
            ev = L2.conn.execute(
                "SELECT payload_json FROM events WHERE aggregate_type='task'"
                " AND aggregate_id=? AND event_type='task.budget_amended'",
                (t,)).fetchone()
            assert ev, "task.budget_amended event must be written"
            payload = json.loads(ev["payload_json"])
            assert payload["amendment_no"] == 1
            assert payload["from_max_dispatches"] == 8
            assert payload["to_max_dispatches"] == 12
            chash = L2.get_task(t)["contract_hash"]
            assert payload["contract_hash"] == chash
        finally:
            L2.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # Part 2: retry tick with attempts == base is NOT blocked.
    tmp, L, fb, r, notes = fresh({"max_dispatches": 8,
                                  "max_attempts": 20,
                                  "budget_amendment_step": 4,
                                  "max_budget_amendments": 2})
    try:
        t = mk_task(L, {"max_dispatches": 8, "max_attempts": 20,
                        "budget_amendment_step": 4})
        # Write an amendment bound to the current contract_hash.
        chash = L.get_task(t)["contract_hash"]
        write_event(L.conn, event_type="task.budget_amended",
                    aggregate_type="task", aggregate_id=t,
                    actor_type="human", actor_id="app",
                    idempotency_key=f"{t}:{chash}:1",
                    payload={"action": "redispatch", "reason": "关键修复",
                             "contract_hash": chash,
                             "from_max_dispatches": 8,
                             "to_max_dispatches": 12, "amendment_no": 1})
        # Create base (8) non-stale attempts, all terminal-failed.
        for i in range(8):
            a = L.create_attempt(t, dispatch_id=f"{t}:a{i}")
            for st in ("launching", "running", "failed"):
                L.transition_attempt(a, st, actor_type="dispatcher")
        L.transition_task(t, "pending", actor_type="planner")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_task(t, "running", actor_type="d")
        L.transition_task(t, "failed", actor_type="dispatcher")
        r.tick()
        task = L.get_task(t)
        assert task["status"] != "blocked", task["status"]
        assert task["status"] in ("pending", "dispatched", "running"), \
            task["status"]
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_amendment_requires_reason():
    """amendment without a >=10-char reason -> 400, no event written."""
    tmp = Path(tempfile.mkdtemp(prefix="budget-amend-api-"))
    db = tmp / "ledger.db"
    L = Ledger(db)
    try:
        t = _make_blocked_budget_task(L)
        L.close()
        restore = _set_env(db, LEDGER_DB=db, LEDGER_API_AUTH="0")
        try:
            client = TestClient(create_app())
            resp = client.post(f"/api/v1/tasks/{t}/action",
                               json={"action": "redispatch",
                                     "budget_amendment": True,
                                     "amend_reason": "短"})
            assert resp.status_code == 400, resp.text
        finally:
            restore()
        L2 = Ledger(db)
        try:
            ev = L2.conn.execute(
                "SELECT 1 FROM events WHERE aggregate_type='task'"
                " AND aggregate_id=? AND event_type='task.budget_amended'",
                (t,)).fetchone()
            assert ev is None, "no amendment event on short reason"
            assert L2.get_task(t)["status"] == "blocked"
        finally:
            L2.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_amendment_cap():
    """With max_budget_amendments already reached, a further amendment is
    rejected with a message mentioning the cap."""
    tmp = Path(tempfile.mkdtemp(prefix="budget-amend-api-"))
    db = tmp / "ledger.db"
    L = Ledger(db)
    try:
        t = _make_blocked_budget_task(L, {"max_budget_amendments": 1})
        L.close()
        # Write one amendment first (already at cap).
        L2 = Ledger(db)
        try:
            chash = L2.get_task(t)["contract_hash"]
            write_event(L2.conn, event_type="task.budget_amended",
                        aggregate_type="task", aggregate_id=t,
                        actor_type="human", actor_id="app",
                        idempotency_key=f"{t}:{chash}:1",
                        payload={"action": "redispatch", "reason": "首次追加",
                                 "contract_hash": chash,
                                 "from_max_dispatches": 8,
                                 "to_max_dispatches": 12, "amendment_no": 1})
        finally:
            L2.close()
        restore = _set_env(db, LEDGER_DB=db, LEDGER_API_AUTH="0")
        try:
            client = TestClient(create_app())
            resp = client.post(f"/api/v1/tasks/{t}/action",
                               json={"action": "redispatch",
                                     "budget_amendment": True,
                                     "amend_reason": "再次追加预算以完成修复"})
            assert resp.status_code in (400, 409), resp.text
            assert "上限" in resp.json()["detail"]
        finally:
            restore()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_attempts_never_deleted():
    """The amendment flow must not delete or reduce attempts."""
    tmp = Path(tempfile.mkdtemp(prefix="budget-amend-api-"))
    db = tmp / "ledger.db"
    L = Ledger(db)
    try:
        t = _make_blocked_budget_task(L)
        # Create two non-stale attempts before the amendment.
        for i in range(2):
            a = L.create_attempt(t, dispatch_id=f"{t}:a{i}")
            for st in ("launching", "running", "failed"):
                L.transition_attempt(a, st, actor_type="dispatcher")
        before = L.conn.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=?",
            (t,)).fetchone()["c"]
        assert before == 2
        L.close()
        restore = _set_env(db, LEDGER_DB=db, LEDGER_API_AUTH="0")
        try:
            client = TestClient(create_app())
            resp = client.post(f"/api/v1/tasks/{t}/action",
                               json={"action": "redispatch",
                                     "budget_amendment": True,
                                     "amend_reason": "追加预算以完成关键修复"})
            assert resp.status_code == 200, resp.text
        finally:
            restore()
        L2 = Ledger(db)
        try:
            after = L2.conn.execute(
                "SELECT COUNT(*) c FROM attempts WHERE task_id=?",
                (t,)).fetchone()["c"]
            assert after == before, "attempts must never be deleted/zeroed"
        finally:
            L2.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_blocked_budget_requires_explicit_amendment()
    test_amendment_records_event_and_increments_budget()
    test_amendment_requires_reason()
    test_amendment_cap()
    test_attempts_never_deleted()
    print("all budget amendment tests passed")
