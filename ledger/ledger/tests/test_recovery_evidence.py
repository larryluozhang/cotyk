"""RC-03 投影验收：三源归并、直存、事务原子性、幂等与证据不可变。"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger.core import Ledger
from ledger.recovery_decisions import (
    ST_EVIDENCE_READY, ST_PENDING, ST_PROPOSED,
    ConcurrencyError, create_decision, rebuild_projection,
)
from ledger.recovery_evidence import (
    INLINE_MAX_BYTES, EvidenceSnapshotError, assemble_evidence,
    load_recovery_evidence, snapshot_recovery_evidence,
)


@pytest.fixture()
def ledger(tmp_path):
    L = Ledger(tmp_path / "ledger.db")
    yield L
    L.close()


def _decision(L):
    decision_id, created = create_decision(
        L.conn, task_id="T-1", task_version=7, trigger_source="blocked",
        attempt_id="A-1", idempotency_key="T-1:A-1:failure-1")
    assert created
    return decision_id


def _evidence(**changes):
    value = assemble_evidence(
        task_id="T-1", contract_version=7,
        delivery_report={"parse_status": "PARTIAL",
                         "evidence_status": "UNVERIFIED",
                         "report": {"ROOT_CAUSE": "bridge timeout",
                                    "VALIDATION": "NOT_RUN"}},
        gate_results={"G0": {"status": "failed", "validation_id": "v0"},
                      "G1": {"status": "passed", "validation_id": "v1"}},
        git_facts={"branch": "bridge/t1", "head_sha": "a" * 40,
                   "commits_ahead": 1},
        provenance={"delivery_report": "BRIDGE_EXTRACTION",
                    "gates": "LEDGER_VALIDATIONS", "git": "GIT_READ"})
    value.update(changes)
    return value


def test_three_sources_preserved_with_provenance_and_version(ledger):
    decision_id = _decision(ledger)
    evidence = _evidence()
    result = snapshot_recovery_evidence(ledger.conn, decision_id, evidence)
    assert result["created"] is True
    assert 0 < result["bytes"] < INLINE_MAX_BYTES
    assert load_recovery_evidence(ledger.conn, result["artifact_id"]) == evidence
    assert evidence["delivery_report"]["parse_status"] == "PARTIAL"
    assert evidence["delivery_report"]["report"]["VALIDATION"] == "NOT_RUN"
    assert set(evidence["gates"]) == {"G0", "G1"}
    assert evidence["git"]["commits_ahead"] == 1

    row = ledger.conn.execute(
        "SELECT r.status, r.evidence_sha256, r.evidence_json, a.task_id,"
        " a.attempt_id, a.kind, a.uri, a.meta_json FROM recovery_decisions r"
        " JOIN artifacts a ON a.artifact_id=? WHERE r.decision_id=?",
        (result["artifact_id"], decision_id)).fetchone()
    assert row["status"] == ST_EVIDENCE_READY
    assert row["evidence_sha256"] == result["sha256"]
    assert row["task_id"] == "T-1" and row["attempt_id"] == "A-1"
    assert row["kind"] == "recovery_evidence"
    assert row["uri"].startswith("ledger://recovery-evidence/")
    meta = json.loads(row["meta_json"])
    assert meta["content"] == evidence
    assert meta["provenance"]["git"] == "GIT_READ"
    assert meta["contract_version"] == 7


def test_artifact_event_and_projection_commit_together(ledger):
    decision_id = _decision(ledger)
    ledger.conn.execute(
        "CREATE TRIGGER fail_rc03_event BEFORE INSERT ON events WHEN"
        " NEW.event_type='RECOVERY_EVIDENCE_SNAPSHOT_STORED'"
        " BEGIN SELECT RAISE(ABORT, 'injected event crash'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected event crash"):
        snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    ledger.conn.execute("DROP TRIGGER fail_rc03_event")
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0
    row = ledger.conn.execute(
        "SELECT status, evidence_json, evidence_sha256 FROM recovery_decisions"
        " WHERE decision_id=?", (decision_id,)).fetchone()
    assert row["status"] == "CREATED"
    assert row["evidence_json"] is None and row["evidence_sha256"] is None
    assert ledger.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?"
        " AND event_type LIKE 'RECOVERY_EVIDENCE%'", (decision_id,)).fetchone()[0] == 0


def test_projection_failure_rolls_back_artifact_and_event(ledger):
    decision_id = _decision(ledger)
    ledger.conn.execute(
        "CREATE TRIGGER fail_rc03_projection BEFORE UPDATE ON recovery_decisions"
        " BEGIN SELECT RAISE(ABORT, 'injected projection crash'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected projection crash"):
        snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    ledger.conn.execute("DROP TRIGGER fail_rc03_projection")
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0
    assert ledger.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?"
        " AND event_type='RECOVERY_EVIDENCE_SNAPSHOT_STORED'",
        (decision_id,)).fetchone()[0] == 0


def test_identical_retry_is_idempotent_and_replay_matches(ledger):
    decision_id = _decision(ledger)
    evidence = _evidence()
    first = snapshot_recovery_evidence(ledger.conn, decision_id, evidence)
    before = ledger.conn.execute(
        "SELECT updated_at FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()[0]
    second = snapshot_recovery_evidence(ledger.conn, decision_id, evidence)
    assert second == {**first, "created": False}
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 1
    assert ledger.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?",
        (decision_id,)).fetchone()[0] == 3  # triggered + snapshot + evidence_ready
    assert ledger.conn.execute(
        "SELECT updated_at FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()[0] == before
    assert rebuild_projection(ledger.conn, decision_id) == {
        "status": ST_EVIDENCE_READY, "drifted": False}


def test_changed_evidence_appends_new_artifact_without_mutating_original(ledger):
    decision_id = _decision(ledger)
    first = snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    original = load_recovery_evidence(ledger.conn, first["artifact_id"])
    changed = _evidence()
    changed["git"] = {**changed["git"], "commits_ahead": 2}
    second = snapshot_recovery_evidence(ledger.conn, decision_id, changed)
    assert second["artifact_id"] != first["artifact_id"]
    assert second["sha256"] != first["sha256"]
    assert load_recovery_evidence(ledger.conn, first["artifact_id"]) == original
    assert load_recovery_evidence(ledger.conn, second["artifact_id"]) == changed
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 2
    assert ledger.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?"
        " AND event_type='RECOVERY_EVIDENCE_SNAPSHOT_STORED'",
        (decision_id,)).fetchone()[0] == 2
    assert ledger.conn.execute(
        "SELECT evidence_sha256 FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()[0] == second["sha256"]


@pytest.mark.parametrize("operation", [
    "UPDATE artifacts SET meta_json='{}', sha256='bad'",
    "DELETE FROM artifacts",
])
def test_database_enforces_evidence_immutability(ledger, operation):
    decision_id = _decision(ledger)
    evidence = _evidence()
    result = snapshot_recovery_evidence(ledger.conn, decision_id, evidence)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        ledger.conn.execute(operation + " WHERE artifact_id=?",
                            (result["artifact_id"],))
    assert load_recovery_evidence(ledger.conn, result["artifact_id"]) == evidence


def test_pending_can_receive_evidence_without_model_call(ledger):
    from ledger.recovery_decisions import record_model_unavailable
    decision_id = _decision(ledger)
    record_model_unavailable(ledger.conn, decision_id, "429")
    snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    assert rebuild_projection(ledger.conn, decision_id)["status"] == ST_EVIDENCE_READY
    assert ledger.conn.execute(
        "SELECT status FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()[0] != ST_PENDING


def test_pending_after_ready_reemits_ready_event_for_replay(ledger):
    from ledger.recovery_decisions import record_model_unavailable
    decision_id = _decision(ledger)
    snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    record_model_unavailable(ledger.conn, decision_id, "429")
    changed = _evidence()
    changed["git"]["head_sha"] = "b" * 40
    snapshot_recovery_evidence(ledger.conn, decision_id, changed)
    assert ledger.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?"
        " AND event_type='RECOVERY_EVIDENCE_READY'", (decision_id,)).fetchone()[0] == 2
    assert rebuild_projection(ledger.conn, decision_id) == {
        "status": ST_EVIDENCE_READY, "drifted": False}


def test_snapshot_after_proposal_requires_new_decision(ledger):
    from ledger.recovery_decisions import record_proposal
    decision_id = _decision(ledger)
    snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    record_proposal(ledger.conn, decision_id, proposed_action="NO_ACTION")
    with pytest.raises(EvidenceSnapshotError, match="新 decision"):
        snapshot_recovery_evidence(ledger.conn, decision_id, _evidence())
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 1


def test_stale_task_version_and_identity_are_rejected(ledger):
    decision_id = _decision(ledger)
    with pytest.raises(ConcurrencyError):
        snapshot_recovery_evidence(ledger.conn, decision_id, _evidence(),
                                   expected_task_version=6)
    with pytest.raises(EvidenceSnapshotError, match="task_id"):
        snapshot_recovery_evidence(ledger.conn, decision_id,
                                   _evidence(task_id="T-other"))
    with pytest.raises(EvidenceSnapshotError, match="contract_version"):
        snapshot_recovery_evidence(ledger.conn, decision_id,
                                   _evidence(contract_version=8))
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_oversize_is_rejected_not_truncated(ledger):
    decision_id = _decision(ledger)
    evidence = _evidence()
    evidence["git"]["output"] = "x" * INLINE_MAX_BYTES
    with pytest.raises(EvidenceSnapshotError, match="不得静默截断"):
        snapshot_recovery_evidence(ledger.conn, decision_id, evidence)
    assert ledger.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


def test_missing_provenance_and_gates_remain_explicit(ledger):
    with pytest.raises(EvidenceSnapshotError, match="provenance"):
        assemble_evidence(task_id="T", contract_version=1, delivery_report=None,
                          gate_results={}, git_facts={}, provenance="")
    evidence = assemble_evidence(
        task_id="T", contract_version=1, delivery_report=None,
        gate_results={"G0": {"status": "NOT_AVAILABLE"}}, git_facts={},
        provenance="SYNTHETIC_RECONSTRUCTION")
    assert evidence["delivery_report"] is None
    assert evidence["gates"] == {"G0": {"status": "NOT_AVAILABLE"}, "G1": None}
    assert evidence["provenance"] == "SYNTHETIC_RECONSTRUCTION"


def test_legacy_raw_db_migration_also_installs_immutability(tmp_path):
    from ledger.recovery_decisions import migrate_up
    conn = sqlite3.connect(tmp_path / "raw.db")
    conn.executescript((Path(__file__).resolve().parent.parent / "schema.sql").read_text())
    migrate_up(conn)
    migrate_up(conn)
    conn.execute(
        "INSERT INTO artifacts (artifact_id, kind, uri, meta_json, artifact_type,"
        " created_at) VALUES ('old-evidence', 'recovery_evidence', 'ledger://x',"
        " '{}', 'recovery_evidence_snapshot', '2026-11-22T00:00:00Z')")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("DELETE FROM artifacts WHERE artifact_id='old-evidence'")
