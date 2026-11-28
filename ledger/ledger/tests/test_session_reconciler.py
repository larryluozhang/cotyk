"""FIX-17 Zombie Reconciler tests: three spec scenarios + legacy backend + backoff/idempotency."""
from __future__ import annotations

import json
import unittest

from ledger.session_policy import ProbeStatus, SessionState
from ledger.session_reconciler import PROBE_EVENT, SessionReconciler
from ledger.tests.test_session_control_plane import FakeBridge, SessionControlPlaneFixture


class ReconcilerFixture(SessionControlPlaneFixture):
    def setUp(self):
        super().setUp()
        self.notes = []
        self.reconciler = SessionReconciler(
            self.ledger, {"146": self.bridge}, session_allocator=self.allocator,
            notify=self.notes.append)

    def mark_stale(self, binding_id: str) -> None:
        self.ledger.conn.execute(
            "UPDATE task_sessions SET last_progress_at='2020-01-01T00:00:00+00:00'"
            " WHERE id=?", (binding_id,))


class SessionReconcilerTests(ReconcilerFixture):
    def test_scenario_a_resumable_unknown_recovers_to_active(self):
        self.bridge.lose_response = True
        self.bridge.reconcile_unknown = True
        self.allocate()
        binding = self.allocator.repository.active(self.task_id)
        self.assertEqual(binding["state"], "UNKNOWN")
        self.mark_stale(binding["id"])
        self.bridge.lose_response = False
        self.bridge.reconcile_unknown = False
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions["reconciled"], 1)
        recovered = self.allocator.repository.active(self.task_id)
        self.assertEqual(recovered["state"], SessionState.ACTIVE.value)
        self.assertEqual(recovered["session_id"], "session-1")
        self.assertEqual(len(self.bridge.requests), 1)

    def test_scenario_c_confirmed_invalid_terminates_and_releases_once(self):
        result = self.allocate()
        self.mark_stale(result.binding["id"])
        self.bridge.probe_status = ProbeStatus.NO_ROLLOUT
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions["terminated"], 1)
        binding = self.allocator.repository.get(result.binding["id"])
        self.assertEqual(binding["state"], SessionState.RELEASED.value)
        self.assertEqual(binding["terminal_reason_code"], "NO_ROLLOUT")
        notes_before = len(self.notes)
        self.reconciler.reconcile_stale()
        self.assertEqual(len(self.notes), notes_before)
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='session.tombstoned'"
            " AND aggregate_id=?", (binding["id"],)).fetchone()[0], 1)

    def test_scenario_b_stuck_suspect_keeps_backoff_and_notifies_once(self):
        result = self.allocate()
        binding = self.allocator.repository.get(result.binding["id"])
        self.allocator.repository.transition(
            binding["id"], SessionState.SUSPECT, expected_state=binding["state"],
            expected_version=binding["version"], event_type="session.suspected",
            payload={"reason": "test"})
        self.bridge.probe_status = ProbeStatus.UNKNOWN
        self.reconciler.reconcile_stale()
        self.assertEqual(self.allocator.repository.get(binding["id"])["state"],
                         SessionState.SUSPECT.value)
        stuck_notes = [n for n in self.notes if "对账存疑" in n]
        self.assertEqual(len(stuck_notes), 1)
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions["kept"], 0)
        self.assertEqual([n for n in self.notes if "对账存疑" in n], stuck_notes)

    def test_unresolved_backend_resolves_via_bridge_evidence_and_reactivates(self):
        target = self.allocator._route(self.contract)[1]
        binding, reserved = self.allocator.repository.reserve(
            self.ledger.get_task(self.task_id), self.ledger.get_attempt(self.attempt_id),
            {**target, "cli_adapter": "unresolved"}, "LEGACY_MIGRATION", {},
            legacy_session_id="legacy-1")
        self.assertEqual(binding["backend"], "unresolved")
        self.assertEqual(binding["state"], SessionState.UNKNOWN.value)
        self.bridge.session_info = lambda session_id: {"metadata": {"resolved_backend": "claude"}}
        self.reconciler.reconcile_stale()
        resolved = self.allocator.repository.get(binding["id"])
        self.assertEqual(resolved["backend"], "claude")
        self.assertEqual(resolved["state"], SessionState.ACTIVE.value)
        self.assertTrue(any("解析实际 backend=claude" in note for note in self.notes))

    def test_backoff_suppresses_repeated_probes_within_window(self):
        result = self.allocate()
        binding = self.allocator.repository.get(result.binding["id"])
        self.allocator.repository.transition(
            binding["id"], SessionState.SUSPECT, expected_state=binding["state"],
            expected_version=binding["version"], event_type="session.suspected",
            payload={"reason": "test"})
        self.bridge.probe_status = ProbeStatus.UNKNOWN
        self.reconciler.reconcile_stale()
        probes_after_first = self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?", (PROBE_EVENT,)).fetchone()[0]
        self.assertEqual(probes_after_first, 1)
        self.reconciler.reconcile_stale()
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type=?", (PROBE_EVENT,)).fetchone()[0],
            probes_after_first)

    def test_same_tick_twice_has_no_side_effects(self):
        result = self.allocate()
        self.mark_stale(result.binding["id"])
        self.bridge.probe_status = ProbeStatus.UNKNOWN
        first = self.reconciler.reconcile_stale()
        binding = self.allocator.repository.get(result.binding["id"])
        version = binding["version"]
        events_before = self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        second = self.reconciler.reconcile_stale()
        self.assertEqual(second, {k: 0 for k in first})
        self.assertEqual(self.allocator.repository.get(result.binding["id"])["version"], version)
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0], events_before)


class ReconcilerRedLineTests(ReconcilerFixture):
    def test_active_attempt_blocks_auto_release(self):
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        from ledger.dispatch import Dispatcher
        dispatcher = Dispatcher(self.ledger, {"146": self.bridge}, notify=lambda message: None)
        dispatcher.session_allocator = self.allocator
        dispatcher._dispatch(self.task_id)
        binding = self.allocator.repository.active(self.task_id)
        self.mark_stale(binding["id"])
        self.bridge.probe_status = ProbeStatus.NO_ROLLOUT
        actions = self.reconciler.reconcile_stale()
        self.assertEqual(actions["terminated"], 0)
        self.assertEqual(self.allocator.repository.get(binding["id"])["state"],
                         SessionState.ACTIVE.value)


if __name__ == "__main__":
    unittest.main()
