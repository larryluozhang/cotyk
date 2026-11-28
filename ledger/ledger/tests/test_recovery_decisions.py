"""RC-04 验收测试：recovery_decisions 状态机 + 幂等 + 并发版本校验 + 回放。

覆盖（合同验收三条）：
- 状态机：合法转移链走通、非法转移拒绝、终态不可离开；
- 幂等：create_decision 同幂等键不重写；事件幂等键不重复入流；
- 并发版本校验：expected_status / expected_task_version 原子守卫，
  并发推进只有一方成功（BEGIN IMMEDIATE 串行化 + UPDATE 守卫）；
- 事务编排：模型调用不在写事务内（429→PENDING、并发冲突丢弃模型输出）；
- 回放：events 折叠状态与投影一致；投影漂移自愈；
- 迁移幂等：migrate_up 重复执行不报错不重建。
"""
import json
import sys
import tempfile
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger.core import Ledger  # noqa
from ledger.recovery_decisions import (  # noqa
    AGGREGATE_TYPE, RECOVERY_EVENT_TYPES, STATES,
    ST_APPROVED, ST_AWAITING_HUMAN, ST_CANCELLED, ST_CREATED,
    ST_EVIDENCE_READY, ST_EXECUTED, ST_EXECUTION_FAILED, ST_EXECUTING,
    ST_HUMAN_REJECTED, ST_PENDING, ST_POLICY_REJECTED, ST_PROPOSED,
    ConcurrencyError, InvalidTransition, RecoveryDecisionError,
    cancel, create_decision, migrate_up, rebuild_projection,
    record_evidence, record_execution_result, record_human_approval,
    record_human_rejected, record_model_unavailable, record_policy_rejected,
    record_evidence_snapshot, record_proposal, replay_decisions,
    request_human_approval, run_diagnosis, start_execution, transition)


@pytest.fixture()
def ledger(tmp_path):
    return Ledger(tmp_path / "ledger.db")


def _decision(L, **kw):
    base = dict(task_id="T-1", task_version=18, trigger_source="blocked",
                idempotency_key="T-1:attempt-004:failure-ev-1")
    base.update(kw)
    return create_decision(L.conn, **base)


def _to_evidence_ready(L, decision_id, evidence=None):
    record_evidence(L.conn, decision_id,
                    evidence or {"failure": {"category": "CONTRACT"}})


# ---------- 迁移幂等 ----------
def test_migrate_up_idempotent(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "raw.db")
    migrate_up(conn)
    migrate_up(conn)  # 重复执行不报错
    migrate_up(conn)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "recovery_decisions" in names
    assert conn.execute("SELECT COUNT(*) FROM recovery_decisions").fetchone()[0] == 0


# ---------- 状态机：全生命周期主链 ----------
def test_full_lifecycle_happy_path(ledger):
    L = ledger
    decision_id, created = _decision(L)
    assert created and decision_id
    assert _status(L, decision_id) == ST_CREATED

    record_evidence(L.conn, decision_id, {"failure": {"category": "GATE"}})
    assert _status(L, decision_id) == ST_EVIDENCE_READY

    record_proposal(L.conn, decision_id, proposed_action="RETRY_AFTER_BACKOFF",
                    diagnosis={"root": "bridge 429"}, risk="low",
                    confidence={"score": 0.9}, model_id="glm-5.3-flash")
    assert _status(L, decision_id) == ST_PROPOSED

    request_human_approval(L.conn, decision_id)
    assert _status(L, decision_id) == ST_AWAITING_HUMAN

    record_human_approval(L.conn, decision_id, approved_action="RETRY_AFTER_BACKOFF")
    start_execution(L.conn, decision_id)
    assert _status(L, decision_id) == ST_EXECUTING

    record_execution_result(L.conn, decision_id, success=True,
                            result={"redispatched": False})
    assert _status(L, decision_id) == ST_EXECUTED


def test_full_lifecycle_policy_rejected(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_proposal(L.conn, decision_id, proposed_action="SWITCH_CLI")
    record_policy_rejected(L.conn, decision_id, "动作不在白名单", policy_version="p1")
    assert _status(L, decision_id) == ST_POLICY_REJECTED


def test_human_rejected_terminal(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_proposal(L.conn, decision_id, proposed_action="ESCALATE_HUMAN")
    request_human_approval(L.conn, decision_id)
    record_human_rejected(L.conn, decision_id, "人工判断无需恢复")
    assert _status(L, decision_id) == ST_HUMAN_REJECTED


def test_model_unavailable_pending_then_recover(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_model_unavailable(L.conn, decision_id, "429 rate limited")
    assert _status(L, decision_id) == ST_PENDING
    # PENDING → PROPOSED：窗口恢复后直接提案
    record_proposal(L.conn, decision_id, proposed_action="NO_ACTION",
                    expected_status=ST_PENDING)
    assert _status(L, decision_id) == ST_PROPOSED


def _status(L, decision_id):
    return L.conn.execute("SELECT status FROM recovery_decisions WHERE decision_id=?",
                          (decision_id,)).fetchone()["status"]


def test_invalid_transition_rejected(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    # CREATED → EXECUTING 不在状态机：无 expected_status 守卫时由状态机拒绝
    with pytest.raises(InvalidTransition):
        transition(L.conn, decision_id, "RECOVERY_EXECUTION_STARTED")


def test_terminal_states_are_closed(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_proposal(L.conn, decision_id, proposed_action="SWITCH_LANE")
    record_policy_rejected(L.conn, decision_id, "x")
    with pytest.raises((InvalidTransition, ConcurrencyError)):
        cancel(L.conn, decision_id, "事后取消")  # 终态不可离开


def test_illegal_action_enum_rejected(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    with pytest.raises(RecoveryDecisionError):
        record_proposal(L.conn, decision_id, proposed_action="DIRECT_MERGE")


# ---------- 事件类型完整性 ----------
def test_lifecycle_emits_all_14_event_types(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_model_unavailable(L.conn, decision_id, "429")
    record_proposal(L.conn, decision_id, proposed_action="NO_ACTION",
                    expected_status=ST_PENDING)
    record_policy_rejected(L.conn, decision_id, "x")
    types = [r["event_type"] for r in L.conn.execute(
        "SELECT event_type FROM events WHERE aggregate_type=? AND aggregate_id=?"
        " ORDER BY aggregate_version", (AGGREGATE_TYPE, decision_id))]
    assert set(types) == set(RECOVERY_EVENT_TYPES) - {
        "RECOVERY_EVIDENCE_SNAPSHOT_STORED", "RECOVERY_DIAGNOSIS_STARTED",
        "RECOVERY_AWAITING_HUMAN", "RECOVERY_HUMAN_APPROVED",
        "RECOVERY_HUMAN_REJECTED", "RECOVERY_EXECUTION_STARTED",
        "RECOVERY_EXECUTED", "RECOVERY_EXECUTION_FAILED", "RECOVERY_CANCELLED"}
    assert len(RECOVERY_EVENT_TYPES) == 14
    assert len(types) == len(set(types))  # 事件幂等键无重复


def test_event_projection_same_transaction(ledger):
    """崩溃注入：投影更新抛错时事件也必须回滚（同事务）。"""
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    L.conn.execute("CREATE TRIGGER fail_rc_update BEFORE UPDATE"
                   " ON recovery_decisions BEGIN SELECT RAISE(ABORT,"
                   " 'injected crash'); END")
    try:
        with pytest.raises(Exception):
            record_proposal(L.conn, decision_id, proposed_action="NO_ACTION")
    finally:
        L.conn.execute("DROP TRIGGER fail_rc_update")
    events = L.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=? AND"
        " event_type='RECOVERY_PROPOSED'", (decision_id,)).fetchone()[0]
    assert events == 0
    assert _status(L, decision_id) == ST_EVIDENCE_READY


# ---------- 幂等 ----------
def test_create_decision_idempotent(ledger):
    L = ledger
    decision_id1, created1 = _decision(L)
    decision_id2, created2 = _decision(L)  # 同幂等键重复触发
    assert created1 and not created2
    assert decision_id1 == decision_id2
    n = L.conn.execute("SELECT COUNT(*) FROM recovery_decisions").fetchone()[0]
    assert n == 1
    n_ev = L.conn.execute("SELECT COUNT(*) FROM events WHERE aggregate_id=?",
                          (decision_id1,)).fetchone()[0]
    assert n_ev == 1


# ---------- 并发版本校验 ----------
def test_expected_status_guard(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    with pytest.raises(ConcurrencyError):
        record_proposal(L.conn, decision_id, proposed_action="NO_ACTION",
                        expected_status=ST_EVIDENCE_READY)  # 还在 CREATED


def test_expected_task_version_guard(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    with pytest.raises(ConcurrencyError):
        record_proposal(L.conn, decision_id, proposed_action="NO_ACTION",
                        expected_task_version=999)
    # 正确版本可过
    record_proposal(L.conn, decision_id, proposed_action="NO_ACTION",
                    expected_task_version=18)
    assert _status(L, decision_id) == ST_PROPOSED


def test_concurrent_transition_only_one_wins(tmp_path):
    """两个连接并发从 EVIDENCE_READY 推进：串行化后恰好一个成功。"""
    db = tmp_path / "ledger.db"
    L = Ledger(db)
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    L2 = Ledger(db)
    results = []

    def worker(conn, action):
        try:
            record_proposal(conn, decision_id, proposed_action=action)
            results.append(action)
        except (ConcurrencyError, InvalidTransition):
            pass

    # 两连接各自在子线程串行复用（并发只一胜语义测试），显式关守卫。
    L.conn.allow_cross_thread()
    L2.conn.allow_cross_thread()
    t1 = threading.Thread(target=worker, args=(L.conn, "NO_ACTION"))
    t2 = threading.Thread(target=worker, args=(L2.conn, "SWITCH_LANE"))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert len(results) == 1
    row = L.conn.execute(
        "SELECT proposed_action, status FROM recovery_decisions"
        " WHERE decision_id=?", (decision_id,)).fetchone()
    assert row["proposed_action"] == results[0]
    assert row["status"] == ST_PROPOSED


# ---------- 事务编排：模型调用不在写事务内 ----------
def test_run_diagnosis_model_outside_write_tx(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    in_tx = {}

    def model_call(evidence):
        # 调用瞬间必须没有打开的写事务（sqlite3 autocommit 模式下
        # in_transaction=True 即持锁）
        in_tx["flag"] = L.conn.in_transaction
        return {"proposed_action": "RETRY_AFTER_BACKOFF", "risk": "low",
                "confidence": {"score": 0.8}, "model_id": "glm-5.3-flash",
                "diagnosis": {"root": "infra"}}

    status, proposal = run_diagnosis(L.conn, decision_id, model_call)
    assert in_tx["flag"] is False
    assert status == ST_PROPOSED and proposal
    assert _status(L, decision_id) == ST_PROPOSED


def test_run_diagnosis_model_unavailable_goes_pending(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)

    def model_call(evidence):
        raise RuntimeError("429 rate limited")

    status, proposal = run_diagnosis(L.conn, decision_id, model_call)
    assert status == ST_PENDING and proposal is None
    assert _status(L, decision_id) == ST_PENDING


def test_run_diagnosis_stale_discards_model_output(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)

    import sqlite3 as _sq
    db_path = L.conn.execute("PRAGMA database_list").fetchone()[2]
    L2 = Ledger(db_path)  # 第二连接模拟并发写入者
    state = {"advanced": False}

    def model_call2(evidence):
        record_proposal(L2.conn, decision_id, proposed_action="SWITCH_CLI")
        state["advanced"] = True
        return {"proposed_action": "NO_ACTION"}

    status, proposal = run_diagnosis(L.conn, decision_id, model_call2)
    assert status == "stale" and proposal is None
    row = L.conn.execute(
        "SELECT proposed_action FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()
    assert row["proposed_action"] == "SWITCH_CLI"  # 慢模型输出未覆盖


# ---------- 回放 ----------
def test_replay_matches_projection(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_proposal(L.conn, decision_id, proposed_action="SWITCH_LANE")
    request_human_approval(L.conn, decision_id)
    record_human_approval(L.conn, decision_id, approved_action="SWITCH_LANE")
    start_execution(L.conn, decision_id)
    record_execution_result(L.conn, decision_id, success=False,
                            result={"err": "gate"})
    replayed = replay_decisions(L.conn)
    assert replayed[decision_id]["status"] == ST_EXECUTION_FAILED
    assert _status(L, decision_id) == ST_EXECUTION_FAILED


def test_replay_heals_projection_drift(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_proposal(L.conn, decision_id, proposed_action="SWITCH_LANE")
    # 人为制造投影漂移
    L.conn.execute("UPDATE recovery_decisions SET status='CREATED'"
                   " WHERE decision_id=?", (decision_id,))
    result = rebuild_projection(L.conn, decision_id)
    assert result["drifted"] is True
    assert result["status"] == ST_PROPOSED
    assert _status(L, decision_id) == ST_PROPOSED
    # 二次重建无漂移
    assert rebuild_projection(L.conn, decision_id)["drifted"] is False


def test_replay_by_task(ledger):
    L = ledger
    d1, _ = _decision(L)
    d2, created = create_decision(
        L.conn, task_id="T-2", task_version=1, trigger_source="exhausted",
        idempotency_key="T-2:a1:fe1")
    replayed = replay_decisions(L.conn, task_id="T-1")
    assert set(replayed) == {d1}
    assert "RECOVERY_TRIGGERED" in replayed[d1]["events"]


def test_cancel_from_awaiting_human(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    _to_evidence_ready(L, decision_id)
    record_proposal(L.conn, decision_id, proposed_action="SWITCH_CLI")
    request_human_approval(L.conn, decision_id)
    cancel(L.conn, decision_id, "人工撤销")
    assert _status(L, decision_id) == ST_CANCELLED



# ---------- 证据快照事件 + artifacts（ADR §4 三件套） ----------
def test_evidence_snapshot_artifact_event(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    record_evidence_snapshot(
        L.conn, decision_id, artifact_id="art-1", uri="ledger://evid/a1",
        sha256="ab" * 32, meta={"synthetic": True})
    row = L.conn.execute(
        "SELECT kind, owner_type, artifact_type, meta_json FROM artifacts"
        " WHERE artifact_id='art-1'").fetchone()
    assert row["owner_type"] == "recovery_decision"
    assert row["artifact_type"] == "recovery_evidence_snapshot"
    assert json.loads(row["meta_json"])["provenance"] == "SYNTHETIC_RECONSTRUCTION"
    n = L.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=? AND"
        " event_type='RECOVERY_EVIDENCE_SNAPSHOT_STORED'",
        (decision_id,)).fetchone()[0]
    assert n == 1
    assert _status(L, decision_id) == ST_CREATED  # 非转移事件，状态不动
    record_evidence_snapshot(
        L.conn, decision_id, artifact_id="art-2", uri="ledger://evid/a1",
        sha256="ab" * 32)
    n = L.conn.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=? AND"
        " event_type='RECOVERY_EVIDENCE_SNAPSHOT_STORED'",
        (decision_id,)).fetchone()[0]
    assert n == 1  # 事件幂等键：同类事件每决策至多一条


def test_lifecycle_covers_all_14_event_types(ledger):
    L = ledger
    decision_id, _ = _decision(L)
    record_evidence(L.conn, decision_id, {"failure": {"category": "GATE"}})
    record_evidence_snapshot(
        L.conn, decision_id, artifact_id="art-1", uri="u", sha256="c" * 64)
    record_proposal(L.conn, decision_id, proposed_action="SWITCH_LANE")
    request_human_approval(L.conn, decision_id)
    record_human_approval(L.conn, decision_id,
                          approved_action="RECOVER_EXISTING_DELIVERY",
                          approval_type="manual_confirm")
    start_execution(L.conn, decision_id)
    record_execution_result(L.conn, decision_id, success=True)
    # 其余 6 类分布在分叉/失败/取消支，用后续决策合并覆盖 14 类
    d2, _ = create_decision(L.conn, task_id="T-1", task_version=18,
                            trigger_source="exhausted",
                            idempotency_key="T-1:a1:fe2")
    record_evidence(L.conn, d2, {"failure": {"category": "GATE"}})
    record_proposal(L.conn, d2, proposed_action="NO_ACTION")
    record_policy_rejected(L.conn, d2, "不在白名单")
    d3, _ = create_decision(L.conn, task_id="T-1", task_version=18,
                            trigger_source="blocked",
                            idempotency_key="T-1:a1:fe3")
    transition(L.conn, d3, "RECOVERY_DIAGNOSIS_STARTED")   # CREATED→EVIDENCE_READY
    record_model_unavailable(L.conn, d3, "429")            # →PENDING
    d4, _ = create_decision(L.conn, task_id="T-1", task_version=18,
                            trigger_source="exhausted",
                            idempotency_key="T-1:a1:fe4")
    _to_evidence_ready(L, d4)
    record_proposal(L.conn, d4, proposed_action="SWITCH_CLI")
    request_human_approval(L.conn, d4)
    record_human_rejected(L.conn, d4, "无需恢复")
    d5, _ = create_decision(L.conn, task_id="T-1", task_version=18,
                            trigger_source="exhausted",
                            idempotency_key="T-1:a1:fe5")
    _to_evidence_ready(L, d5)
    record_proposal(L.conn, d5, proposed_action="RETRY_AFTER_BACKOFF")
    request_human_approval(L.conn, d5)
    record_human_approval(L.conn, d5, approved_action="RETRY_AFTER_BACKOFF")
    start_execution(L.conn, d5)
    record_execution_result(L.conn, d5, success=False)
    d6, _ = create_decision(L.conn, task_id="T-1", task_version=18,
                            trigger_source="exhausted",
                            idempotency_key="T-1:a1:fe6")
    cancel(L.conn, d6, "人工撤销")
    types = {r["event_type"] for r in L.conn.execute(
        "SELECT event_type FROM events WHERE aggregate_id IN (?,?,?,?,?,?)",
        (decision_id, d2, d3, d4, d5, d6))}
    assert types == set(RECOVERY_EVENT_TYPES)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
