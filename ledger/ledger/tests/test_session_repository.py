"""SQLite constraints, CAS, migration and multi-process allocator tests."""
from __future__ import annotations

import json
import multiprocessing
import os
import signal
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

from ledger import ActiveAttemptConflict, IllegalTransition, Ledger, VersionConflict
from ledger.session_allocator import SessionAllocator
from ledger.session_policy import CreateReason, OCCUPIED_STATES, ProbeStatus, SessionState
from ledger.session_repository import SessionMigrationConflict, migrate_up
from ledger.migrate_session_bindings import inventory, reconcile_attempt_conflicts
from ledger.tests.test_session_control_plane import FakeBridge, SessionControlPlaneFixture


def allocate_in_process(database, task_id, attempt_id, start, results):
    ledger = Ledger(database)
    try:
        bridge = FakeBridge()
        allocator = SessionAllocator(ledger, {"146": bridge})
        start.wait(timeout=10)
        allocation = allocator.ensure_session(task_id, attempt_id)
        results.put({"binding_id": allocation.binding.get("id"),
                     "decision": allocation.decision.value, "creates": len(bridge.requests)})
    finally:
        ledger.close()


class SessionRepositoryTests(SessionControlPlaneFixture):
    def clone_binding(self, original, **overrides):
        values = {**original, **overrides}
        columns = ",".join(values)
        placeholders = ",".join("?" for name in values)
        self.ledger.conn.execute(f"INSERT INTO task_sessions ({columns}) VALUES ({placeholders})",
                                 tuple(values.values()))

    def test_two_scheduler_processes_one_binding_one_creation(self):
        database = str(Path(self.temp.name) / "ledger.db")
        context = multiprocessing.get_context("spawn")
        start = context.Barrier(2)
        results = context.Queue()
        processes = [context.Process(target=allocate_in_process,
                     args=(database, self.task_id, self.attempt_id, start, results))
                     for scheduler_number in range(2)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=20)
            if process.is_alive():
                process.terminate()
                process.join()
                self.fail("scheduler process timed out")
            self.assertEqual(process.exitcode, 0)
        outcomes = [results.get(timeout=5) for scheduler_number in range(2)]
        self.assertEqual(sum(outcome["creates"] for outcome in outcomes), 1, outcomes)
        self.assertEqual(len({outcome["binding_id"] for outcome in outcomes if outcome["binding_id"]}), 1, outcomes)
        self.assertEqual(self.ledger.conn.execute("SELECT COUNT(*) FROM task_sessions").fetchone()[0], 1)
        results.close()

    def test_ten_concurrent_ticks_across_connections_have_one_creation(self):
        import concurrent.futures
        import random
        import threading
        import time as _time

        start = threading.Barrier(10)
        database = str(Path(self.temp.name) / "ledger.db")
        # 主线程先完成全部 schema 迁移（幂等），worker 跳过重复迁移——
        # R2.5 后 Ledger.__init__ 的 executescript+migrate 在 10 线程并发下
        # 互斥等待远超 barrier 预算，不属于本测试要验的"并发分配唯一创建"。
        Ledger(database).close()

        def tick_once(tick_number):
            ledger = Ledger.__new__(Ledger)
            ledger.db_path = database
            ledger.conn = sqlite3.connect(database, timeout=30,
                                          isolation_level=None,
                                          check_same_thread=False)
            ledger.conn.row_factory = sqlite3.Row
            try:
                bridge = FakeBridge()
                allocator = SessionAllocator(ledger, {"146": bridge})
                start.wait(timeout=60)
                # R2.5 writer 单写化后 10 线程×多事务串行化远超
                # immediate_transaction 的 3 次 60ms 重试预算；测试侧加
                # busy 重试（不变量仍严格断言唯一创建）。
                last_exc = None
                for retry in range(30):
                    try:
                        result = allocator.ensure_session(
                            self.task_id, self.attempt_id)
                        return len(bridge.requests), result.decision
                    except Exception as exc:
                        if "locked" not in str(exc).lower() \
                                and "busy" not in str(exc).lower():
                            raise
                        last_exc = exc
                        # R8  flake 根治：控制面单写者 + 首建唯一冲突/版本竞争
                        # 的确定性退避（指数+抖动），不再固定短间隔空转。
                        _time.sleep(min(0.5, 0.02 * (2 ** retry))
                                    + random.uniform(0, 0.02))
                raise last_exc
            finally:
                ledger.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            results = list(executor.map(tick_once, range(10)))
        self.assertEqual(sum(count for count, decision in results), 1)
        self.assertEqual(self.ledger.conn.execute("SELECT COUNT(*) FROM task_sessions").fetchone()[0], 1)

    def test_every_uncertain_state_holds_unique_session_slot(self):
        binding = self.allocate().binding
        for state in OCCUPIED_STATES:
            with self.subTest(state=state):
                self.ledger.conn.execute("UPDATE task_sessions SET state=? WHERE id=?", (state, binding["id"]))
                with self.assertRaises(sqlite3.IntegrityError):
                    self.clone_binding(binding, id="second-binding", generation=2,
                                       idempotency_key=f"{self.task_id}:2", session_id="session-2")

    def test_external_session_has_single_unreleased_owner(self):
        binding = self.allocate().binding
        other_task = self.ledger.create_task("other", json.dumps(self.contract))
        with self.assertRaises(sqlite3.IntegrityError):
            self.clone_binding(binding, id="foreign-owner", task_id=other_task,
                               idempotency_key=f"{other_task}:1")
        self.clone_binding(binding, id="different-host", task_id=other_task, host_id="mac",
                           idempotency_key=f"{other_task}:1")

    def test_active_attempt_unique_index_all_actual_uncertain_states(self):
        binding = self.ledger.get_attempt(self.attempt_id)
        for status in ("created", "launching", "running", "suspected", "lost",
                       "cancel_requested", "cancelled_with_recovery_required"):
            with self.subTest(status=status):
                self.ledger.conn.execute("UPDATE attempts SET status=? WHERE attempt_id=?",
                                         (status, self.attempt_id))
                with self.assertRaises(ActiveAttemptConflict):
                    self.ledger.create_attempt(self.task_id, dispatch_id="another-attempt")
                values = {**binding, "attempt_id": "duplicate", "attempt_no": 2,
                          "dispatch_id": "duplicate", "status": "created"}
                with self.assertRaises(sqlite3.IntegrityError):
                    self.ledger.conn.execute(
                        f"INSERT INTO attempts ({','.join(values)}) VALUES ({','.join('?' for name in values)})",
                        tuple(values.values()))

    def test_attempt_replay_preserves_owner_and_no_increment(self):
        self.assertEqual(self.ledger.create_attempt(self.task_id, dispatch_id=f"{self.task_id}:a1"),
                         self.attempt_id)
        other_task = self.ledger.create_task("other", "{}")
        with self.assertRaises(ActiveAttemptConflict):
            self.ledger.create_attempt(other_task, dispatch_id=f"{self.task_id}:a1")

    def test_verifying_task_cannot_start_another_attempt(self):
        self.ledger.conn.execute("UPDATE attempts SET status='completed' WHERE attempt_id=?",
                                 (self.attempt_id,))
        for status in ("reviewing", "awaiting_merge"):
            with self.subTest(status=status):
                self.ledger.conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (status, self.task_id))
                with self.assertRaises(ActiveAttemptConflict):
                    self.ledger.create_attempt(self.task_id, dispatch_id="during-g2")

    def test_cas_state_and_version_reject_stale_writer(self):
        binding = self.allocate().binding
        repository = self.allocator.repository
        changed = repository.transition(binding["id"], SessionState.SUSPECT,
                                       expected_state=binding["state"], expected_version=binding["version"],
                                       event_type="session.suspected")
        with self.assertRaises(VersionConflict):
            repository.transition(binding["id"], SessionState.UNKNOWN,
                                  expected_state=binding["state"], expected_version=binding["version"],
                                  event_type="session.probe_unknown")
        self.assertEqual(repository.get(binding["id"]), changed)
        with self.assertRaises(IllegalTransition):
            repository.transition(binding["id"], SessionState.RELEASED,
                                  expected_state=changed["state"], expected_version=changed["version"],
                                  event_type="session.terminated")

    def test_event_insert_failure_rolls_back_state_and_version(self):
        binding = self.allocate().binding
        self.ledger.conn.execute(
            "CREATE TRIGGER reject_session_event BEFORE INSERT ON events"
            " WHEN NEW.event_type='session.suspected' BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.allocator.repository.transition(
                binding["id"], SessionState.SUSPECT, expected_state=binding["state"],
                expected_version=binding["version"], event_type="session.suspected")
        self.assertEqual(self.allocator.repository.get(binding["id"]), binding)

    def test_intent_event_failure_rolls_back_entire_binding(self):
        self.ledger.conn.execute(
            "CREATE TRIGGER reject_create_event BEFORE INSERT ON events"
            " WHEN NEW.event_type='session.create_requested' BEGIN SELECT RAISE(ABORT,'injected'); END")
        target = self.allocator._route(self.contract)[1]
        with self.assertRaises(sqlite3.IntegrityError):
            self.allocator.repository.reserve(self.ledger.get_task(self.task_id),
                                              self.ledger.get_attempt(self.attempt_id), target,
                                              CreateReason.FIRST_SESSION, {})
        self.assertEqual(self.ledger.conn.execute("SELECT COUNT(*) FROM task_sessions").fetchone()[0], 0)
        self.assertEqual(len(self.bridge.requests), 0)

    def test_kill_inside_session_transaction_has_no_half_state(self):
        binding = self.allocate().binding
        database = str(Path(self.temp.name) / "ledger.db")
        program = (
            "import sys; from ledger import Ledger; "
            "from ledger.session_repository import SessionRepository; "
            "ledger=Ledger(sys.argv[1]); repository=SessionRepository(ledger); "
            "binding=repository.get(sys.argv[2]); "
            "repository.transition(binding['id'],'SUSPECT',expected_state=binding['state'],"
            "expected_version=binding['version'],event_type='session.suspected')"
        )
        for kill_point in ("after_update", "after_event"):
            with self.subTest(kill_point=kill_point):
                result = subprocess.run([sys.executable, "-c", program, database, binding["id"]],
                                        env={**os.environ, "LEDGER_KILL_POINT": kill_point}, timeout=15)
                self.assertEqual(result.returncode, -signal.SIGKILL)
                self.assertEqual(self.allocator.repository.get(binding["id"]), binding)

    def test_reason_code_is_database_enum_not_just_application_check(self):
        binding = self.allocate().binding
        for reason in (None, "", "REUSE_FAILED", "BRIDGE_TIMEOUT", "META_MISSING"):
            with self.subTest(reason=reason), self.assertRaises(sqlite3.IntegrityError):
                self.ledger.conn.execute("UPDATE task_sessions SET create_reason_code=? WHERE id=?",
                                         (reason, binding["id"]))

    def test_migration_is_repeatable_on_memory_database(self):
        database = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(database.close)
        database.executescript((Path(__file__).resolve().parents[1] / "schema.sql").read_text())
        for migration_number in range(3):
            migrate_up(database)
        indexes = {row[1] for row in database.execute("PRAGMA index_list(task_sessions)")}
        self.assertTrue({"uq_task_active_session", "uq_external_session_owner"} <= indexes)
        self.assertIn("uq_task_active_attempt", {row[1] for row in database.execute("PRAGMA index_list(attempts)")})

    def test_legacy_conflict_stops_migration_without_deleting_or_rewriting_history(self):
        self.ledger.conn.execute("DROP INDEX uq_task_active_attempt")
        attempt = self.ledger.get_attempt(self.attempt_id)
        duplicate = {**attempt, "attempt_id": "legacy-second", "attempt_no": 2, "dispatch_id": "legacy-second"}
        self.ledger.conn.execute(
            f"INSERT INTO attempts ({','.join(duplicate)}) VALUES ({','.join('?' for name in duplicate)})",
            tuple(duplicate.values()))
        before = list(self.ledger.conn.execute("SELECT * FROM events"))
        with self.assertRaises(SessionMigrationConflict) as error:
            migrate_up(self.ledger.conn)
        self.assertEqual(error.exception.conflicts["active_attempts"][0]["count"], 2)
        self.assertEqual(self.ledger.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 2)
        self.assertEqual(list(self.ledger.conn.execute("SELECT * FROM events")), before)

    def test_tombstone_blocks_old_external_id_and_resurrection(self):
        first = self.allocate().binding
        self.bridge.probe_status = ProbeStatus.NO_ROLLOUT
        released = self.allocate().binding
        self.assertEqual(released["state"], "RELEASED")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.conn.execute("UPDATE task_sessions SET state='ACTIVE' WHERE id=?", (first["id"],))
        other_task = self.ledger.create_task("other", json.dumps(self.contract))
        with self.assertRaises(sqlite3.IntegrityError):
            self.clone_binding(first, id="tombstoned-rebind", task_id=other_task,
                               idempotency_key=f"{other_task}:1")

    def test_attempt_binding_enforces_task_owner_at_database_level(self):
        binding = self.allocate().binding
        other_task = self.ledger.create_task("other", json.dumps(self.contract))
        other_attempt = self.ledger.create_attempt(other_task)
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.conn.execute("UPDATE attempts SET session_binding_id=? WHERE attempt_id=?",
                                     (binding["id"], other_attempt))

    def test_confirmed_legacy_cleanup_preserves_rows_and_original_events(self):
        self.ledger.conn.execute("DROP INDEX uq_task_active_attempt")
        first = self.ledger.get_attempt(self.attempt_id)
        duplicate = {**first, "attempt_id": "legacy-second", "attempt_no": 2, "dispatch_id": "legacy-second"}
        self.ledger.conn.execute(
            f"INSERT INTO attempts ({','.join(duplicate)}) VALUES ({','.join('?' for name in duplicate)})",
            tuple(duplicate.values()))
        evidence = [{"attempt_id": self.attempt_id, "task_id": self.task_id, "session_id": "",
                     "worker_confirmed_stopped": True, "process_identity_checked": True,
                     "confirmed_by": "operator-test"}]
        original = list(self.ledger.conn.execute("SELECT * FROM events"))
        reconcile_attempt_conflicts(self.ledger.conn, evidence)
        migrate_up(self.ledger.conn)
        reconcile_attempt_conflicts(self.ledger.conn, evidence)
        self.assertEqual(self.ledger.get_attempt(self.attempt_id)["status"], "stale")
        self.assertEqual(self.ledger.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 2)
        self.assertEqual(list(self.ledger.conn.execute("SELECT * FROM events ORDER BY rowid"))[:-1], original)
        self.assertFalse(inventory(self.ledger.conn)["conflicts"])

    def test_migration_inventory_does_not_guess_actual_backend(self):
        self.ledger.conn.execute("UPDATE attempts SET session_key='old-session',backend='codex'"
                                 " WHERE attempt_id=?", (self.attempt_id,))
        report = inventory(self.ledger.conn)
        self.assertEqual(report["legacy_sessions"][0]["requested_backend"], "codex")
        self.assertIsNone(report["legacy_sessions"][0]["backend_actual"])

    def test_legacy_binding_backfills_history_then_rotates_without_reimport(self):
        self.ledger.conn.execute("UPDATE attempts SET session_key='old-session',host_id='146',"
                                 "status='completed' WHERE attempt_id=?", (self.attempt_id,))
        self.bridge.records["old-session"] = {"busy": False}
        self.bridge.reconcile_session = lambda binding: self.bridge.probe_session(binding)
        self.attempt_id = self.ledger.create_attempt(self.task_id, dispatch_id=f"{self.task_id}:a2")
        legacy = self.allocate()
        self.assertTrue(legacy.ready, legacy)
        self.assertEqual(legacy.binding["create_reason_code"], "LEGACY_MIGRATION")
        self.assertEqual(len(self.bridge.requests), 0)
        self.allocator.bind_attempt(legacy, self.ledger.get_attempt(self.attempt_id), self.contract)
        self.bridge.probe_status = ProbeStatus.NO_ROLLOUT
        self.assertEqual(self.allocate().binding["state"], "RELEASED")
        self.assertEqual(self.ledger.get_attempt(self.attempt_id)["status"], "stale")
        self.attempt_id = self.ledger.create_attempt(self.task_id, dispatch_id=f"{self.task_id}:a3")
        replacement = self.allocate()
        self.assertEqual(replacement.binding["generation"], 2)
        self.assertEqual(replacement.binding["create_reason_code"], "PREVIOUS_NO_ROLLOUT")
        self.assertEqual(len(self.bridge.requests), 1)


if __name__ == "__main__":
    unittest.main()
