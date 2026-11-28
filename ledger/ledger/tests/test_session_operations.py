"""The twelve specification scenarios, including crash windows, turn keys and fencing."""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from ledger.gates import GateRunner
from ledger.session_allocator import SessionAllocator
from ledger.session_policy import Decision, ProbeStatus
from ledger.session_repository import IdempotencyConflict, SchedulerFenced, SessionConflict
from ledger.tests.test_session_control_plane import FakeBridge, SessionControlPlaneFixture


class SessionOperationsTests(SessionControlPlaneFixture):
    def test_bridge_crash_replays_original_binding_and_key_without_recreate(self):
        self.bridge.lose_response = True
        self.bridge.reconcile_unknown = True
        result = self.allocate()
        self.assertEqual(result.binding["state"], "UNKNOWN")
        restarted = SessionAllocator(self.ledger, {"146": self.bridge},
                                     scheduler_id=self.allocator.scheduler_id,
                                     fencing_token=self.allocator.fencing_token)
        for restart_tick in range(10):
            replayed = restarted.ensure_session(self.task_id, self.attempt_id)
            self.assertEqual(replayed.binding["id"], result.binding["id"])
            self.assertEqual(replayed.binding["idempotency_key"], result.binding["idempotency_key"])
        self.assertEqual(len(self.bridge.requests), 1)
        self.bridge.reconcile_unknown = False
        self.assertEqual(restarted.ensure_session(self.task_id, self.attempt_id).session_id, "session-1")
        self.assertEqual(len(self.bridge.requests), 1)

    def test_creation_lease_expires_to_unknown_never_relaunches(self):
        target = self.allocator._route(self.contract)[1]
        binding, reserved = self.allocator.repository.reserve(
            self.ledger.get_task(self.task_id), self.ledger.get_attempt(self.attempt_id),
            target, "FIRST_SESSION", {})
        self.allocator._claim_scheduler()
        self.allocator.repository.start_creation(binding["id"], binding["version"],
            request={"idempotency_key": binding["idempotency_key"], "request_hash": binding["request_hash"]},
            scheduler_id=self.allocator.scheduler_id, epoch=self.allocator.fencing_token)
        self.ledger.conn.execute("UPDATE task_sessions SET create_lease_until=? WHERE id=?",
                                 ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), binding["id"]))
        self.bridge.reconcile_unknown = True
        result = self.allocate()
        self.assertEqual(result.binding["state"], "UNKNOWN")
        self.assertEqual(result.decision, Decision.RECONCILE)
        self.assertEqual(len(self.bridge.requests), 0)
        self.assertEqual(self.allocate().binding["id"], binding["id"])

    def test_unstarted_intent_resumes_once_with_its_original_key(self):
        target = self.allocator._route(self.contract)[1]
        binding, reserved = self.allocator.repository.reserve(
            self.ledger.get_task(self.task_id), self.ledger.get_attempt(self.attempt_id),
            target, "FIRST_SESSION", {})
        result = self.allocate()
        self.assertTrue(result.ready, result)
        self.assertEqual(result.binding["id"], binding["id"])
        self.assertEqual(result.binding["idempotency_key"], binding["idempotency_key"])
        self.assertEqual(len(self.bridge.requests), 1)

    def test_same_attempt_turn_key_submits_only_once_after_restart(self):
        allocation = self.allocate()
        self.allocator.bind_attempt(allocation, self.ledger.get_attempt(self.attempt_id), self.contract)
        turns = [self.allocator.submit_turn(allocation, self.attempt_id, "one prompt")
                 for duplicate_number in range(10)]
        self.assertEqual(len({turn["idempotency_key"] for turn in turns}), 1)
        self.assertEqual(turns[0]["idempotency_key"], f"{allocation.binding['id']}:{self.attempt_id}:turn:1")
        self.assertEqual(len(self.bridge.prompts), 1)
        restarted = SessionAllocator(self.ledger, {"146": self.bridge},
                                     scheduler_id=self.allocator.scheduler_id,
                                     fencing_token=self.allocator.fencing_token)
        restarted.submit_turn(allocation, self.attempt_id, "one prompt")
        self.assertEqual(len(self.bridge.prompts), 1)

    def test_same_turn_key_different_content_conflicts_and_audits(self):
        allocation = self.allocate()
        self.allocator.bind_attempt(allocation, self.ledger.get_attempt(self.attempt_id), self.contract)
        self.allocator.submit_turn(allocation, self.attempt_id, "first")
        with self.assertRaises(IdempotencyConflict):
            self.allocator.submit_turn(allocation, self.attempt_id, "different")
        self.assertEqual(len(self.bridge.prompts), 1)
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='session.idempotency_conflict'").fetchone()[0], 1)

    def test_lost_turn_response_unknown_blocks_next_turn(self):
        allocation = self.allocate()
        self.allocator.bind_attempt(allocation, self.ledger.get_attempt(self.attempt_id), self.contract)
        submit = self.bridge.send_prompt

        def lose_turn_response(session_id, prompt, **kwargs):
            submit(session_id, prompt, **kwargs)
            raise TimeoutError("turn accepted, response lost")

        self.bridge.send_prompt = lose_turn_response
        with self.assertRaises(TimeoutError):
            self.allocator.submit_turn(allocation, self.attempt_id, "first")
        turn = self.allocator.repository.pending_turn(allocation.binding["id"])
        self.assertEqual(turn["state"], "UNKNOWN")
        self.allocator.submit_turn(allocation, self.attempt_id, "first")
        self.assertEqual(len(self.bridge.prompts), 1)
        with self.assertRaises(SessionConflict):
            self.allocator.submit_turn(allocation, self.attempt_id, "second", sequence=2)
        self.assertEqual(len(self.bridge.prompts), 1)

    def test_stale_scheduler_epoch_blocks_creation_after_new_leader(self):
        self.allocator._claim_scheduler()
        old_epoch = self.allocator.fencing_token
        self.ledger.conn.execute("UPDATE session_scheduler_leases SET lease_until=?",
                                 ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        new_allocator = SessionAllocator(self.ledger, {"146": self.bridge}, scheduler_id="new-scheduler")
        new_allocator._claim_scheduler()
        self.assertGreater(new_allocator.fencing_token, old_epoch)
        stale = self.allocate()
        self.assertEqual(stale.decision, Decision.BLOCK)
        self.assertEqual(stale.reason_code, "STALE_SCHEDULER")
        self.assertEqual(len(self.bridge.requests), 0)
        result = new_allocator.ensure_session(self.task_id, self.attempt_id)
        self.assertTrue(result.ready)
        self.assertEqual(self.bridge.requests[0]["fencing_token"], new_allocator.fencing_token)

    def test_old_creation_owner_cannot_launch_after_takeover(self):
        allocation = self.allocate()
        request = self.bridge.requests[0]
        self.ledger.conn.execute("UPDATE session_scheduler_leases SET lease_until=?",
                                 ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        self.allocator.repository.acquire_scheduler("new-scheduler")
        with self.assertRaises(SchedulerFenced):
            self.allocator.repository.assert_creation(allocation.binding["id"],
                                                       self.allocator.scheduler_id, request["fencing_token"])

    def test_worktree_replacement_requires_termination_before_rotation(self):
        first = self.allocate()
        contract = {**self.contract, "workspace_identity": "replacement-worktree"}
        self.ledger.conn.execute("UPDATE tasks SET contract=? WHERE task_id=?",
                                 (json.dumps(contract), self.task_id))
        blocked = self.allocate()
        self.assertEqual(blocked.decision, Decision.BLOCK)
        self.assertEqual(blocked.reason_code, "WORKSPACE_MISMATCH")
        self.assertEqual(len(self.bridge.requests), 1)
        contract["session_rotation_authorized"] = True
        self.ledger.conn.execute("UPDATE tasks SET contract=? WHERE task_id=?", (json.dumps(contract), self.task_id))
        terminated = self.allocate()
        self.assertEqual(terminated.binding["state"], "RELEASED")
        self.assertEqual(terminated.binding["id"], first.binding["id"])
        replacement = self.allocate()
        self.assertEqual(replacement.binding["generation"], 2)
        self.assertEqual(replacement.binding["create_reason_code"], "WORKSPACE_ROTATION")

    def test_soft_deleted_session_tombstone_never_rebinds(self):
        first = self.allocate()
        self.bridge.probe_status = ProbeStatus.NOT_FOUND
        terminated = self.allocate()
        self.assertEqual(terminated.binding["state"], "RELEASED")
        self.bridge._create_session = lambda request: first.session_id
        result = self.allocate()
        self.assertFalse(result.ready)
        self.assertEqual(result.binding["state"], "UNKNOWN")
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM task_sessions WHERE session_id=? AND state!='RELEASED'",
            (first.session_id,)).fetchone()[0], 0)

    def test_creation_request_is_persisted_before_side_effect(self):
        result = self.allocate()
        request = json.loads(result.binding["create_request_json"])
        self.assertEqual(request, self.bridge.requests[0])
        self.assertEqual(request["reason_code"], "FIRST_SESSION")
        self.assertEqual(request["idempotency_key"], f"{self.task_id}:1")
        self.assertEqual(result.binding["create_owner"], self.allocator.scheduler_id)
        self.assertEqual(result.binding["create_fencing_token"], self.allocator.fencing_token)

    def test_long_gate_can_reacquire_only_its_own_expired_scheduler_lease(self):
        self.allocate()
        old_epoch = self.allocator.fencing_token
        self.ledger.conn.execute("UPDATE session_scheduler_leases SET lease_until=?",
                                 ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        self.assertTrue(self.allocator.guard_scheduler())
        self.assertGreater(self.allocator.fencing_token, old_epoch)
        self.assertEqual(len(self.bridge.requests), 1)

    def test_crash_after_binding_before_prompt_recovers_one_turn(self):
        from ledger.dispatch import Dispatcher
        allocation = self.allocate()
        self.allocator.bind_attempt(allocation, self.ledger.get_attempt(self.attempt_id), self.contract)
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        self.ledger.transition_task(self.task_id, "dispatched", actor_type="test")
        self.ledger.transition_task(self.task_id, "running", actor_type="test")
        dispatcher = Dispatcher(self.ledger, {"146": self.bridge}, notify=lambda message: None)
        dispatcher.session_allocator = self.allocator
        for retry_number in range(10):
            dispatcher._dispatch(self.task_id)
        self.assertEqual(len(self.bridge.requests), 1)
        self.assertEqual(len(self.bridge.prompts), 1)

    def test_workspace_query_failure_retains_binding_unknown_and_does_not_prompt(self):
        query = self.bridge.get_worktree

        def fail_query(session_id):
            raise ConnectionError("query failed")

        self.bridge.get_worktree = fail_query
        unknown = self.allocate()
        self.assertEqual(unknown.binding["state"], "UNKNOWN")
        self.assertEqual(unknown.reason_code, "WORKSPACE_UNCONFIRMED")
        self.assertEqual(len(self.bridge.requests), 1)
        self.bridge.get_worktree = query
        reconciled = self.allocate()
        self.assertTrue(reconciled.ready, reconciled)
        self.assertEqual(len(self.bridge.requests), 1)

    def test_pending_generation_rejects_changed_creation_request_hash(self):
        target = self.allocator._route(self.contract)[1]
        binding, reserved = self.allocator.repository.reserve(
            self.ledger.get_task(self.task_id), self.ledger.get_attempt(self.attempt_id),
            target, "FIRST_SESSION", {})
        self.ledger.conn.execute("UPDATE tasks SET contract_hash='different-contract' WHERE task_id=?",
                                 (self.task_id,))
        result = self.allocate()
        self.assertEqual(result.decision, Decision.BLOCK)
        self.assertEqual(result.binding["id"], binding["id"])
        self.assertEqual(len(self.bridge.requests), 0)
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='session.idempotency_conflict'").fetchone()[0], 1)

    def test_route_rotation_terminates_on_original_bridge_not_new_target(self):
        self.allocate()
        codex = FakeBridge()
        codex.backend = "codex"
        codex.base = "fake://146/codex"
        codex.confirm_termination = False
        self.allocator.bridges["146:codex"] = codex
        contract = {**self.contract, "session_rotation_authorized": True}
        self.ledger.conn.execute("UPDATE tasks SET contract=? WHERE task_id=?", (json.dumps(contract), self.task_id))
        terminated = self.allocate()
        self.assertEqual(terminated.binding["state"], "RELEASED")
        replacement = self.allocate()
        self.assertEqual(replacement.binding["backend"], "codex")
        self.assertEqual(replacement.binding["create_reason_code"], "ROUTE_ROTATION")
        self.assertEqual(len(codex.requests), 1)

    def test_recovery_of_zombie_stales_attempt_then_new_generation_dispatches(self):
        from ledger.dispatch import Dispatcher
        dispatcher = Dispatcher(self.ledger, {"146": self.bridge}, notify=lambda message: None)
        dispatcher.session_allocator = self.allocator
        dispatcher.retry.session_allocator = self.allocator
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        dispatcher._dispatch(self.task_id)
        self.bridge.records["session-1"]["busy"] = False
        self.bridge.probe_status = ProbeStatus.NO_ROLLOUT
        dispatcher.recover()
        self.assertEqual(self.ledger.get_attempt(self.attempt_id)["status"], "stale")
        self.assertEqual(self.ledger.get_task(self.task_id)["status"], "failed")
        dispatcher.retry.tick()
        dispatcher._dispatch(self.task_id)
        newest = self.ledger.latest_attempt(self.task_id)
        self.assertEqual(newest["attempt_no"], 2)
        self.assertEqual(newest["status"], "running")
        self.assertEqual(self.allocator.repository.latest(self.task_id)["generation"], 2)

    def test_continue_nudges_use_distinct_durable_turns_and_stop_at_two(self):
        from ledger.dispatch import Dispatcher
        dispatcher = Dispatcher(self.ledger, {"146": self.bridge}, notify=lambda message: None)
        dispatcher.session_allocator = self.allocator
        dispatcher._has_commits = lambda attempt: False
        dispatcher.recovery_controller._has_commits = dispatcher._has_commits
        completed = []
        dispatcher._complete_attempt = completed.append
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        dispatcher._dispatch(self.task_id)
        dispatcher._watch()
        for finish_number in range(3):
            self.bridge.records["session-1"]["busy"] = False
            dispatcher._watch()
        turns = list(self.ledger.conn.execute(
            "SELECT turn_sequence FROM session_turns WHERE attempt_id=? ORDER BY turn_sequence",
            (self.attempt_id,)))
        self.assertEqual([turn[0] for turn in turns], [1, 2, 3])
        self.assertEqual(len(self.bridge.prompts), 3)
        self.assertEqual(completed, [self.attempt_id])
        self.assertEqual(self.ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='attempt.continue_nudge'").fetchone()[0], 2)


class GateLifecycleIntegrationTests(SessionControlPlaneFixture):
    def test_g2_verdict_contract_and_sha_rules_are_unchanged(self):
        allocation = self.allocate()
        self.allocator.bind_attempt(allocation, self.ledger.get_attempt(self.attempt_id), self.contract)
        self.ledger.transition_attempt(self.attempt_id, "completed", actor_type="test")
        judge = FakeBridge()
        judge.backend = "codex"
        judge.base = "fake://mac/codex"
        judge.last_text = lambda session_id: "VERDICT: PASS\nreviewed"
        bridges = {"146": self.bridge, "mac:codex": judge}
        self.allocator.bridges = bridges
        runner = GateRunner(self.ledger, bridges, session_allocator=self.allocator,
                            ssh_runner=lambda host, command: (0, "+changed"))
        runner._await_verdict = lambda bridge, session_id: ("PASS", bridge.last_text(session_id))
        result = runner._g2(self.ledger.get_attempt(self.attempt_id), "/worktrees/workspace-1", self.contract)
        self.assertEqual(result[0], 0)
        self.assertIn("G2 verdict: PASS", result[1])
        self.assertEqual(len(judge.requests), 1)
        self.assertFalse(judge.requests[0]["metadata"]["worktree"])
        self.assertEqual(len(self.bridge.requests), 1)
        self.assertEqual(self.allocator.repository.active(self.task_id)["id"], allocation.binding["id"])


if __name__ == "__main__":
    unittest.main()
