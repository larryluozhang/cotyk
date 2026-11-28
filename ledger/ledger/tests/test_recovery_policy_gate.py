"""RC-08 Policy Gate 单测：七动作权限矩阵全组合、fail-closed、风险升级。

- 权限矩阵：7 个合法动作 × 各自裁决 + merge 变体 deny + 未知/空动作 deny；
- fail-closed：策略 JSON 缺失/解析失败/非法值 → 一律 confirm，绝不 auto；
- 风险叠加：threshold=high 时 risk>=high 的 auto 动作升级 confirm；
- 裁决落账：evaluate() 写回 recovery_decisions 投影（RC-04 schema 对齐），
  并从 events 回放验证（事件为事实源）。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger.core import Ledger  # noqa
from ledger.recovery_decisions import (  # noqa
    ST_AWAITING_HUMAN, ST_APPROVED, ST_POLICY_REJECTED, ST_PROPOSED,
    create_decision, migrate_up, record_proposal, replay_decisions)
from ledger.recovery_policy_gate import (  # noqa
    APPROVE_DIFF, AUTO, CONFIRM, DENY, ACTION_POLICY, POLICY_ENV,
    RISK_THRESHOLD_ENV, Verdict, decide, evaluate, inbox_recovery_cards,
    load_policy, risk_at_least)


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.delenv(POLICY_ENV, raising=False)
    monkeypatch.delenv(RISK_THRESHOLD_ENV, raising=False)
    return Ledger(tmp_path / "ledger.db")


def _proposed(L, action="RECOVER_EXISTING_DELIVERY", risk=None):
    decision_id, _ = create_decision(
        L.conn, task_id="T-1", task_version=1, trigger_source="blocked",
        idempotency_key=f"T-1:{action}:{risk or 'none'}")
    record_evidence_ready = decision_id
    from ledger.recovery_decisions import record_evidence
    record_evidence(L.conn, decision_id, {"failure": {"category": "X"}})
    record_proposal(L.conn, decision_id, proposed_action=action, risk=risk)
    return decision_id


# ---------- 权限矩阵（§6 定稿原文） ----------
@pytest.mark.parametrize("action,expected", [
    ("RECOVER_EXISTING_DELIVERY", CONFIRM),
    ("RETRY_AFTER_BACKOFF", CONFIRM),
    ("SWITCH_LANE", CONFIRM),
    ("SWITCH_CLI", CONFIRM),
    ("REVISE_CONTRACT", APPROVE_DIFF),
    ("ESCALATE_HUMAN", AUTO),
    ("NO_ACTION", AUTO),
])
def test_matrix_default_policy(action, expected):
    verdict, reason = decide(action, risk="low")
    assert verdict == expected


@pytest.mark.parametrize("bad", [
    "merge", "MERGE", "direct_merge", "merge_to_main", "MERGE_NOW",
])
def test_merge_never_authorized(bad):
    verdict, reason = decide(bad, risk="low")
    assert verdict == DENY and reason == "merge_never_authorized"


def test_unknown_and_empty_denied():
    assert decide("SOMETHING_ELSE")[0] == DENY
    assert decide("")[0] == DENY
    assert decide("  ")[0] == DENY


def test_action_table_covers_all_seven():
    assert set(ACTION_POLICY) == {
        "RECOVER_EXISTING_DELIVERY", "RETRY_AFTER_BACKOFF", "SWITCH_LANE",
        "SWITCH_CLI", "REVISE_CONTRACT", "ESCALATE_HUMAN", "NO_ACTION"}


# ---------- fail-closed ----------
def test_policy_missing_fail_closed():
    # policy=None（配置缺失）→ 非 deny 动作一律人工确认，绝不 auto
    assert decide("ESCALATE_HUMAN", policy=None) == \
        (CONFIRM, "policy_unavailable_fail_closed")
    assert decide("NO_ACTION", risk="low", policy=None)[0] == CONFIRM
    assert decide("RECOVER_EXISTING_DELIVERY", policy=None)[0] == CONFIRM


def test_policy_broken_json_fail_closed(monkeypatch):
    monkeypatch.setenv(POLICY_ENV, "{not json")
    assert load_policy() is None
    assert decide("ESCALATE_HUMAN", risk="low", policy=load_policy())[0] == CONFIRM


def test_policy_invalid_values_fail_closed(monkeypatch):
    monkeypatch.setenv(POLICY_ENV, '{"actions": {"ESCALATE_HUMAN": "whenever"}}')
    assert load_policy() is None
    monkeypatch.setenv(POLICY_ENV, '{"actions": ["ESCALATE_HUMAN"]}')
    assert load_policy() is None
    monkeypatch.setenv(POLICY_ENV, '{"actions": {}, "risk_threshold": "超危"}')
    assert load_policy() is None
    # merge 与未知动作的 deny 不受 fail-closed 影响
    assert decide("merge", policy=None)[0] == DENY


def test_policy_valid_override(monkeypatch):
    monkeypatch.setenv(
        POLICY_ENV,
        '{"actions": {"ESCALATE_HUMAN": "confirm"}, "risk_threshold": "medium"}')
    policy = load_policy()
    assert decide("ESCALATE_HUMAN", risk="low", policy=policy)[0] == CONFIRM
    assert decide("RECOVER_EXISTING_DELIVERY", risk="low", policy=policy)[0] == CONFIRM


# ---------- 风险叠加 ----------
def test_risk_escalation_default_high():
    # 默认阈值 high：high/critical 的 auto 动作升级人工确认
    assert decide("ESCALATE_HUMAN", risk="high")[0] == CONFIRM
    assert decide("ESCALATE_HUMAN", risk="critical")[0] == CONFIRM
    assert decide("ESCALATE_HUMAN", risk="medium")[0] == AUTO
    assert decide("NO_ACTION", risk="high")[0] == CONFIRM
    # confirm/approve_diff 类不受风险叠加影响（本来就要人工）
    assert decide("RECOVER_EXISTING_DELIVERY", risk="critical")[0] == CONFIRM
    assert decide("REVISE_CONTRACT", risk="critical")[0] == APPROVE_DIFF


def test_risk_escalation_threshold_configurable(monkeypatch):
    monkeypatch.setenv(RISK_THRESHOLD_ENV, "medium")
    assert decide("ESCALATE_HUMAN", risk="medium")[0] == CONFIRM
    assert decide("ESCALATE_HUMAN", risk="low")[0] == AUTO


def test_risk_missing_or_invalid_fail_closed():
    # risk 缺失/非法按已达阈值处理（fail-closed，不放过 auto）
    assert risk_at_least(None, "high") is True
    assert risk_at_least("banana", "high") is True
    assert decide("ESCALATE_HUMAN", risk=None)[0] == CONFIRM


# ---------- evaluate：裁决写回投影（RC-04 schema 对齐） ----------
def test_evaluate_confirm_creates_awaiting_human(ledger):
    decision_id = _proposed(ledger, "RECOVER_EXISTING_DELIVERY", risk="medium")
    v = evaluate(ledger.conn, decision_id,
                 proposed_action="RECOVER_EXISTING_DELIVERY", risk="medium")
    assert isinstance(v, Verdict) and v.verdict == CONFIRM
    assert v.approval_type == "human_confirm"
    assert v.status == ST_AWAITING_HUMAN
    row = ledger.conn.execute(
        "SELECT status, policy_version FROM recovery_decisions"
        " WHERE decision_id=?", (decision_id,)).fetchone()
    assert row["status"] == ST_AWAITING_HUMAN
    assert row["policy_version"] == "recovery-policy-gate-v1"
    cards = inbox_recovery_cards(ledger.conn)
    assert [c["kind"] for c in cards] == ["recovery_confirmation"]


def test_evaluate_approve_diff_creates_contract_card(ledger):
    decision_id = _proposed(ledger, "REVISE_CONTRACT")
    v = evaluate(ledger.conn, decision_id, proposed_action="REVISE_CONTRACT")
    assert v.verdict == APPROVE_DIFF and v.approval_type == "human_approve_diff"
    cards = inbox_recovery_cards(ledger.conn)
    assert [c["kind"] for c in cards] == ["recovery_contract_diff"]
    assert cards[0]["proposed_action"] == "REVISE_CONTRACT"


def test_evaluate_auto_approves_directly(ledger):
    decision_id = _proposed(ledger, "ESCALATE_HUMAN", risk="low")
    notified = []
    v = evaluate(ledger.conn, decision_id, proposed_action="ESCALATE_HUMAN",
                 risk="low", notify=notified.append)
    assert v.verdict == AUTO and v.approval_type == "auto"
    assert v.status == ST_APPROVED
    row = ledger.conn.execute(
        "SELECT approved_action, approval_type FROM recovery_decisions"
        " WHERE decision_id=?", (decision_id,)).fetchone()
    assert row["approved_action"] == "ESCALATE_HUMAN"
    assert row["approval_type"] == "auto"
    assert notified and "auto" in notified[0]
    assert inbox_recovery_cards(ledger.conn) == []


def test_evaluate_auto_escalates_on_high_risk(ledger):
    decision_id = _proposed(ledger, "ESCALATE_HUMAN", risk="high")
    v = evaluate(ledger.conn, decision_id, proposed_action="ESCALATE_HUMAN",
                 risk="high")
    assert v.verdict == CONFIRM and v.status == ST_AWAITING_HUMAN
    # 投影里 approval_type 未写（等待人工批时才写 approved/approval_type）
    row = ledger.conn.execute(
        "SELECT approved_action, approval_type FROM recovery_decisions"
        " WHERE decision_id=?", (decision_id,)).fetchone()
    assert row["approved_action"] is None and row["approval_type"] is None


def test_evaluate_deny_merge_records_rejection_and_alerts(ledger):
    decision_id = _proposed(ledger, "RECOVER_EXISTING_DELIVERY")
    alerts = []
    v = evaluate(ledger.conn, decision_id,
                 proposed_action="direct_merge_to_main", alert=alerts.append)
    assert v.verdict == DENY and v.approval_type == "none"
    assert v.status == ST_POLICY_REJECTED
    assert alerts and "deny" in alerts[0]
    row = ledger.conn.execute(
        "SELECT status FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()
    assert row["status"] == ST_POLICY_REJECTED


def test_evaluate_events_replay_matches_projection(ledger):
    """裁决走 RC-04 events（事实源），回放与投影一致。"""
    for action, risk in [("RECOVER_EXISTING_DELIVERY", None),
                         ("REVISE_CONTRACT", None),
                         ("ESCALATE_HUMAN", "low")]:
        decision_id = _proposed(ledger, action, risk=risk)
        evaluate(ledger.conn, decision_id, proposed_action=action, risk=risk)
    replayed = replay_decisions(ledger.conn)
    rows = ledger.conn.execute(
        "SELECT decision_id, status FROM recovery_decisions").fetchall()
    by_id = {r["decision_id"]: r["status"] for r in rows}
    for decision_id, status in by_id.items():
        assert replayed[decision_id]["status"] == status


def test_evaluate_fail_closed_end_to_end(ledger, monkeypatch):
    monkeypatch.setenv(POLICY_ENV, "broken")
    decision_id = _proposed(ledger, "ESCALATE_HUMAN", risk="low")
    v = evaluate(ledger.conn, decision_id, proposed_action="ESCALATE_HUMAN",
                 risk="low", policy=load_policy())
    # 配置解析失败 → 即使是 auto 动作也只到 AWAITING_HUMAN，绝不 APPROVED
    assert v.verdict == CONFIRM and v.status == ST_AWAITING_HUMAN
