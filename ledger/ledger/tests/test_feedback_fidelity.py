"""FIX-FEEDBACK-FIDELITY：拒因、归责、执行位置与多仓验收回归。"""
import json
from ledger import config
from ledger.core import Ledger
from ledger.dispatch import Dispatcher
from ledger.gates import GateRunner
from ledger.retry import RetryManager


class _PlainAllocator:
    """测试假 allocator：guarded 转换退化为裸 transition（reject-feedback-01
    之后 gates/retry 依赖；单测无 scheduler 租约，真 SessionAllocator 必被栅栏）。"""
    def __init__(self, ledger):
        self.L = ledger
    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)
    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, to, **kw)


def _ledger(tmp_path):
    return Ledger(str(tmp_path / "ledger.db"))


def _running_attempt(ledger, contract):
    task_id = ledger.create_task("feedback-fidelity", json.dumps(contract))
    attempt_id = ledger.create_attempt(task_id, backend="codex", dispatch_id="d1")
    ledger.conn.execute(
        "UPDATE attempts SET session_key='session-1',host_id='146:codex',"
        "workspace_id='ws-1' WHERE attempt_id=?", (attempt_id,))
    ledger.transition_attempt(attempt_id, "launching", actor_type="dispatcher")
    ledger.transition_attempt(attempt_id, "running", actor_type="dispatcher")
    for state in ("pending", "dispatched", "running"):
        ledger.transition_task(task_id, state, actor_type="dispatcher")
    return task_id, attempt_id


def _complete(ledger, attempt_id):
    ledger.transition_attempt(attempt_id, "completed", actor_type="dispatcher")
    ledger.transition_task(ledger.get_attempt(attempt_id)["task_id"], "reviewing",
                           actor_type="dispatcher")


class MacSessionBridge:
    def get_worktree(self, sid):
        # Registered bridge checkout: the dispatcher used to stop here.
        return {"path": "/mnt/stale/146-ws", "branch": "bridge/session-1"}

    def session_info(self, sid):
        return {"metadata": {"execution_host": "mac",
                             "worktree_path": "/Users/worker/shim/ws-1",
                             "backend": "codex"}}


def test_scope_rejection_is_faithful_and_stops_redispatch(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    task_id, attempt_id = _running_attempt(ledger, {
        "repo": "/srv/kimi-mobile-app", "prompt": "change app only", "host": "146",
        "gates": ["G1"], "allowed_paths": ["app/"]})
    _complete(ledger, attempt_id)
    monkeypatch.setattr(config, "BRIDGE_BASE", "http://bridge.invalid", raising=False)
    monkeypatch.setattr(config, "BRIDGE_TOKEN", "test-only", raising=False)
    calls = []

    def ssh(host, command):
        calls.append((host, command))
        if "diff --name-only" in command:
            return 0, "app/Main.kt\nscripts/plan_detail_smoke.py\n"
        if "rev-parse HEAD" in command:
            return 0, "head-sha\nstatus-hash\n"
        if "rev-parse --git-dir" in command:
            return 0, ".git\n"
        raise AssertionError(command)

    gate = GateRunner(ledger, {}, notify=lambda _: None, ssh_runner=ssh)
    gate.session_allocator = _PlainAllocator(ledger)
    gate.tick()
    evidence = json.loads(ledger.conn.execute(
        "SELECT evidence_json FROM validations WHERE attempt_id=? AND gate='G1'",
        (attempt_id,)).fetchone()["evidence_json"])
    assert evidence["failure_class"] == "contract_violation"
    assert evidence["failure_domain"] == "CONTRACT"
    assert evidence["invalid_paths"] == ["scripts/plan_detail_smoke.py"]
    assert ledger.get_task(task_id)["status"] == "blocked"
    feedback = json.loads(ledger.conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND kind='rework_feedback'"
        " ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()["meta_json"])
    comment = feedback["comments"][0]
    assert "scripts/plan_detail_smoke.py" in comment
    assert "empty_delivery" not in comment
    RetryManager(ledger, {}, notify=lambda _: None,
                 session_allocator=_PlainAllocator(ledger)).tick()
    assert ledger.get_task(task_id)["status"] == "blocked"


def test_cumulative_delivery_uses_registered_mac_execution_location(tmp_path):
    ledger = _ledger(tmp_path)
    _, attempt_id = _running_attempt(ledger, {
        "repo": "/home/larry/task-ledger", "prompt": "work", "host": "146",
        "target_branch": "main"})
    calls = []

    def ssh(host, command):
        calls.append((host, command))
        return 0, "3\n"

    dispatcher = Dispatcher(ledger, {"146:codex": MacSessionBridge()},
                            notify=lambda _: None, ssh=ssh)
    assert dispatcher._cumulative_delivery(ledger.get_attempt(attempt_id)) is True
    assert len(calls) == 1
    assert calls[0][0] == "mac"
    assert "/Users/worker/shim/ws-1" in calls[0][1]
    assert "/mnt/stale/146-ws" not in calls[0][1]


def test_android_contract_repo_is_used_for_validation(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    contract = {"repo": "/srv/kimi-mobile-android", "prompt": "Android change",
                "host": "mac", "gates": ["G1"], "allowed_paths": ["app/"],
                "target_branch": "main"}
    task_id, attempt_id = _running_attempt(ledger, contract)
    ledger.conn.execute("UPDATE attempts SET host_id='mac:codex' WHERE attempt_id=?",
                        (attempt_id,))
    _complete(ledger, attempt_id)
    monkeypatch.setattr(config, "BRIDGE_BASE", "http://bridge.invalid", raising=False)
    monkeypatch.setattr(config, "BRIDGE_TOKEN", "test-only", raising=False)
    calls = []

    def ssh(host, command):
        calls.append((host, command))
        if "diff --name-only" in command:
            return 0, "app/src/main/Main.kt\n"
        if "rev-parse HEAD" in command:
            return 0, "android-head\nstatus-hash\n"
        if "rev-parse --git-dir" in command:
            return 0, ".git\n"
        if "rev-parse main" in command:
            assert "/srv/kimi-mobile-android" in command
            assert "task-ledger" not in command
            return 0, "android-base\n"
        raise AssertionError(command)

    gate = GateRunner(ledger, {"mac:codex": MacSessionBridge()},
                      notify=lambda _: None, ssh_runner=ssh)
    gate.session_allocator = _PlainAllocator(ledger)
    gate.tick()
    assert ledger.get_task(task_id)["status"] == "awaiting_merge"
    mr = ledger.conn.execute("SELECT * FROM merge_requests WHERE task_id=?",
                             (task_id,)).fetchone()
    assert mr["target_base_sha"] == "android-base"
    assert any(host == "mac" and "/Users/worker/shim/ws-1" in command
               and "origin/main" in command for host, command in calls)
    assert any("/srv/kimi-mobile-android" in command and "rev-parse main" in command
               for _, command in calls)
