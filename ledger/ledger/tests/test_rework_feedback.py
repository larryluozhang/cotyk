"""rework_feedback 三来源采集（owner/LLM 二审拒因 + task 打回）——
2026-11-25 c0a5729f 三轮返工实证：工人从未收到 owner 拒因。"""
import json
import uuid
from datetime import datetime, timezone

from ledger.core import Ledger
from ledger.retry import RetryManager


def _ledger(tmp_path):
    return Ledger(str(tmp_path / "ledger.db"))


def _now():
    return datetime.now(timezone.utc).isoformat()


def _mk(ledger, tmp_path, with_event=True):
    from ledger.change_risk import ensure_pipeline_schema
    ensure_pipeline_schema(ledger.conn)
    task_id = ledger.create_task("rework-feedback", json.dumps({"x": 1}))
    attempt_id = ledger.create_attempt(task_id, backend="codex", dispatch_id="d1")
    now = _now()
    ledger.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"mr-{uuid.uuid4().hex[:8]}", task_id, attempt_id,
         "sha", "main", "base", "ch", "revoked", now, now))
    mrid = ledger.conn.execute(
        "SELECT merge_request_id FROM merge_requests WHERE task_id=?",
        (task_id,)).fetchone()["merge_request_id"]
    for decision, ev in (
            ("owner_reject", {"reason": "OWNER_REASON_混合批次未修"}),
            ("llm_g15_judge", {"verdict": "REJECT",
                               "reason": "LLM_REASON_证据薄"}),
            ("llm_g15_judge", {"verdict": "APPROVE",
                               "reason": "LLM_SHOULD_NOT_APPEAR"})):
        ledger.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"md-{uuid.uuid4().hex[:8]}", mrid, task_id, decision,
             "critical", "g1.5-v1.0", "h", "b",
             json.dumps(ev, ensure_ascii=False), now))
    if with_event:
        ledger.conn.execute(
            "INSERT INTO events (event_id, aggregate_type, aggregate_id,"
            " aggregate_version, event_type, actor_type, actor_id,"
            " idempotency_key, correlation_id, causation_id, schema_version,"
            " occurred_at, recorded_at, payload_json) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"ev-{uuid.uuid4().hex[:8]}", "task", task_id, 99,
             "task.changes_requested", "human", "app",
             f"ik-{uuid.uuid4().hex[:8]}", None, None, 1, now, now,
             json.dumps({"reason": "TASK_REJECT_REASON_三条返工要求"},
                        ensure_ascii=False)))
    ledger.conn.commit()
    return task_id, attempt_id


def _collect(ledger, task_id, attempt_id):
    rm = RetryManager(ledger, {}, notify=lambda _: None)
    rm._record_rework_feedback(task_id, {"attempt_id": attempt_id})
    row = ledger.conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND"
        " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1",
        (task_id,)).fetchone()
    assert row, "rework_feedback 未写入"
    return json.loads(row["meta_json"])["comments"], rm.rework_prompt_extra(task_id)


def test_owner_llm_reject_and_task_reject_all_collected(tmp_path):
    ledger = _ledger(tmp_path)
    task_id, attempt_id = _mk(ledger, tmp_path)
    comments, prompt = _collect(ledger, task_id, attempt_id)
    blob = "\n".join(comments)
    assert "OWNER_REASON_混合批次未修" in blob
    assert "LLM_REASON_证据薄" in blob
    assert "TASK_REJECT_REASON_三条返工要求" in blob
    assert "LLM_SHOULD_NOT_APPEAR" not in blob  # APPROVE 不得回注
    assert "OWNER_REASON_混合批次未修" in prompt
    assert "TASK_REJECT_REASON_三条返工要求" in prompt


def test_no_sources_no_artifact(tmp_path):
    ledger = _ledger(tmp_path)
    task_id = ledger.create_task("rework-feedback-none", json.dumps({"x": 1}))
    attempt_id = ledger.create_attempt(task_id, backend="codex", dispatch_id="d2")
    rm = RetryManager(ledger, {}, notify=lambda _: None)
    rm._record_rework_feedback(task_id, {"attempt_id": attempt_id})
    row = ledger.conn.execute(
        "SELECT 1 FROM artifacts WHERE task_id=? AND kind='rework_feedback'",
        (task_id,)).fetchone()
    assert row is None
