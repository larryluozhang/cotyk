"""FIX-12 deterministic lifecycle regression suite; no network or external CLI."""
from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path

from ledger import Ledger
from ledger.bridge_client import BridgeClient
from ledger.dispatch import Dispatcher
from ledger.session_allocator import SessionAllocator
from ledger.session_policy import CreateReason, Decision, ProbeResult, ProbeStatus

ROOT = Path(__file__).resolve().parents[2]


class FakeBridge:
    backend = "claude"
    base = "fake://146/claude"
    session_store_namespace = "fake-claude-store"
    cli_major_version = "1"
    adapter_protocol_version = "1"

    def __init__(self):
        self.records = {}
        self.requests = []
        self.prompts = []
        self.unavailable = False
        self.lose_response = False
        self.reconcile_unknown = False
        self.confirm_termination = True
        self.probe_status = ProbeStatus.RESUMABLE

    def _create_session(self, request):
        if self.unavailable:
            raise ConnectionError("bridge down")
        self.requests.append(request)
        session_id = f"session-{len(self.records) + 1}"
        self.records[session_id] = {"request": request, "busy": False}
        if self.lose_response:
            raise TimeoutError("CLI created; response lost")
        return session_id

    def get_worktree(self, session_id):
        return {"ws_id": "workspace-1", "path": "/worktrees/workspace-1", "branch": "bridge/one"}

    def probe_session(self, binding):
        if self.unavailable:
            raise ConnectionError("bridge down")
        record = self.records.get(binding.get("session_id"))
        status = self.probe_status
        if record and record["busy"]:
            status = ProbeStatus.IN_PROGRESS
        return ProbeResult(status, binding.get("session_id"), {
            "worker_confirmed_stopped": False, "persistent_state_valid": True,
        })

    def reconcile_session(self, binding):
        if self.unavailable:
            raise ConnectionError("bridge down")
        if self.reconcile_unknown:
            return ProbeResult(ProbeStatus.UNKNOWN)
        for session_id, record in self.records.items():
            if record["request"]["idempotency_key"] == binding["idempotency_key"]:
                return self.probe_session({**binding, "session_id": session_id})
        return ProbeResult(ProbeStatus.UNKNOWN)

    def terminate_session(self, binding):
        return {"worker_confirmed_stopped": self.confirm_termination,
                "process_group_checked": True}

    def send_prompt(self, session_id, text, permission_mode="manual", **kwargs):
        self.prompts.append((session_id, text))
        self.records[session_id]["busy"] = True

    def find_by_dispatch_id(self, dispatch_id):
        # dispatch 注册表（桥侧持久幂等索引）——FakeBridge 无注册表，恒未命中
        return None

    def session_info(self, session_id):
        return {"backend": self.backend, "busy": self.records[session_id]["busy"],
                "persistent_state_valid": True}

    def busy(self, session_id):
        return self.records[session_id]["busy"]


class SessionControlPlaneFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "ledger" / "tests")
        self.addCleanup(self.temp.cleanup)
        self.ledger = Ledger(Path(self.temp.name) / "ledger.db")
        self.addCleanup(self.ledger.close)
        self.bridge = FakeBridge()
        self.allocator = SessionAllocator(self.ledger, {"146": self.bridge})
        self.contract = {"repo": "/repo", "prompt": "implement", "host": "146", "backend": "codex"}
        self.task_id = self.ledger.create_task("test", json.dumps(self.contract))
        self.attempt_id = self.ledger.create_attempt(self.task_id, dispatch_id=f"{self.task_id}:a1")

    def allocate(self, **kwargs):
        return self.allocator.ensure_session(self.task_id, self.attempt_id, **kwargs)


class SessionControlPlaneTests(SessionControlPlaneFixture):
    def test_repeated_tick_ten_has_one_binding(self):
        allocations = [self.allocate() for tick_index in range(10)]
        self.assertTrue(all(result.ready for result in allocations))
        self.assertEqual(len({result.binding["id"] for result in allocations}), 1)
        self.assertEqual(len(self.bridge.requests), 1)
        self.assertEqual(self.ledger.conn.execute("SELECT COUNT(*) FROM task_sessions").fetchone()[0], 1)

    def test_three_rework_attempts_share_one_session(self):
        bindings = []
        for attempt_number in range(1, 4):
            result = self.allocate()
            self.assertTrue(result.ready, result)
            self.allocator.bind_attempt(result, self.ledger.get_attempt(self.attempt_id), self.contract)
            bindings.append(self.ledger.get_attempt(self.attempt_id)["session_binding_id"])
            self.ledger.transition_attempt(self.attempt_id, "completed", actor_type="test")
            if attempt_number < 3:
                self.attempt_id = self.ledger.create_attempt(
                    self.task_id, dispatch_id=f"{self.task_id}:a{attempt_number + 1}",
                    supersedes_attempt_id=self.attempt_id)
        self.assertEqual(len(set(bindings)), 1)
        self.assertEqual(len(self.bridge.requests), 1)

    def test_zombie_no_rollout_termination_precedes_generation(self):
        first = self.allocate()
        self.bridge.probe_status = ProbeStatus.NO_ROLLOUT
        self.bridge.confirm_termination = False
        for tick_index in range(10):
            result = self.allocate()
            self.assertEqual(result.decision, Decision.RECONCILE)
            self.assertEqual(result.binding["generation"], 1)
        self.assertEqual(len(self.bridge.requests), 1)
        self.bridge.confirm_termination = True
        terminated = self.allocate()
        self.assertEqual(terminated.binding["state"], "RELEASED")
        self.assertEqual(terminated.binding["id"], first.binding["id"])
        replacement = self.allocate()
        self.assertEqual(replacement.binding["generation"], 2)
        self.assertEqual(replacement.binding["create_reason_code"], "PREVIOUS_NO_ROLLOUT")
        events = [row[0] for row in self.ledger.conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='session' ORDER BY rowid")]
        self.assertLess(events.index("session.terminated"),
                        len(events) - 1 - list(reversed(events)).index("session.create_decided"))

    def test_fallback_matches_actual_target_not_contract_alias(self):
        result = self.allocate()
        self.assertEqual(result.binding["backend"], "claude")
        self.assertEqual(json.loads(result.binding["resolved_target_json"])["route_key"], "146")
        self.assertEqual(self.allocate().decision, Decision.REUSE)
        self.assertEqual(len(self.bridge.requests), 1)

    def test_lost_create_response_unknown_blocks_new_creation(self):
        self.bridge.lose_response = True
        self.bridge.reconcile_unknown = True
        first = self.allocate()
        self.assertEqual(first.binding["state"], "UNKNOWN")
        for tick_index in range(10):
            result = self.allocate()
            self.assertEqual(result.decision, Decision.RECONCILE)
            self.assertEqual(result.binding["id"], first.binding["id"])
        self.assertEqual(len(self.bridge.requests), 1)
        self.assertEqual(self.bridge.requests[0]["idempotency_key"], f"{self.task_id}:1")
        self.bridge.reconcile_unknown = False
        reconciled = self.allocate()
        self.assertEqual(reconciled.binding["state"], "ACTIVE")
        self.assertEqual(reconciled.session_id, "session-1")
        self.assertEqual(len(self.bridge.requests), 1)

    def test_bridge_unavailable_defers_without_second_session(self):
        first = self.allocate()
        self.bridge.unavailable = True
        for tick_index in range(10):
            result = self.allocate()
            self.assertEqual(result.decision, Decision.RECONCILE)
            self.assertEqual(result.binding["id"], first.binding["id"])
        self.assertEqual(len(self.bridge.requests), 1)

    def test_dispatch_ten_ticks_one_attempt_one_prompt(self):
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        dispatcher = Dispatcher(self.ledger, {"146": self.bridge}, notify=lambda message: None)
        for tick_index in range(10):
            dispatcher._dispatch(self.task_id)
        self.assertEqual(len(self.bridge.requests), 1)
        self.assertEqual(len(self.bridge.prompts), 1)
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE task_id=?", (self.task_id,)).fetchone()[0], 1)

    def test_reason_code_required_and_transport_validates(self):
        client = BridgeClient("http://invalid", "unused", host_id="146")
        for reason in ("", "REUSE_FAILED", "BRIDGE_TIMEOUT", "UNKNOWN", "META_MISSING"):
            with self.assertRaises(ValueError):
                client._create_session({"reason_code": reason})
        self.assertEqual(self.allocate().binding["create_reason_code"], CreateReason.FIRST_SESSION.value)

    def test_creation_intent_commits_before_bridge_side_effect(self):
        create = self.bridge._create_session

        def inspect_intent(request):
            self.assertFalse(self.ledger.conn.in_transaction)
            binding = self.allocator.repository.get(request["binding_id"])
            self.assertEqual(binding["state"], "ALLOCATING")
            events = {row[0] for row in self.ledger.conn.execute(
                "SELECT event_type FROM events WHERE aggregate_id=?", (request["binding_id"],))}
            self.assertTrue({"session.create_decided", "session.create_requested"} <= events)
            return create(request)

        self.bridge._create_session = inspect_intent
        self.assertTrue(self.allocate().ready)

    def test_static_all_creation_calls_are_allocator_owned(self):
        forbidden = {"create_session", "create_plain_session", "create_worktree_session", "_create_session"}
        for path in (ROOT / "ledger").glob("*.py"):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden:
                    self.assertEqual(path.name, "session_allocator.py", f"unauthorized creation: {path}:{node.lineno}")
                if (isinstance(node.func, ast.Attribute) and node.func.attr == "_req"
                        and len(node.args) >= 2 and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[0].value == "POST" and node.args[1].value == "/api/v1/sessions"):
                    self.assertEqual(path.name, "bridge_client.py")

    def test_invalid_operation_cannot_create_or_fabricate_rotation_reason(self):
        result = self.allocate(operation="terminate")
        self.assertEqual(result.decision, Decision.BLOCK)
        self.assertEqual(result.reason_code, "INVALID_SESSION_OPERATION")
        self.assertEqual(len(self.bridge.requests), 0)

    def test_probe_different_external_id_is_unknown_not_rebound(self):
        first = self.allocate()
        self.bridge.probe_session = lambda binding: ProbeResult(ProbeStatus.RESUMABLE, "foreign-session")
        result = self.allocate()
        self.assertEqual(result.binding["state"], "UNKNOWN")
        self.assertEqual(result.session_id, first.session_id)
        self.assertEqual(len(self.bridge.requests), 1)


if __name__ == "__main__":
    unittest.main()
