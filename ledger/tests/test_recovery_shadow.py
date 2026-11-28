"""RC-06 Shadow Replay 单测：决策管线/指标/毕业条件（纯内存，零账本写）。"""
import pytest

from ledger.recovery_shadow import (
    ESCALATE, MODEL_UNAVAILABLE, RECOVER, RETRY, SHADOW_PIPELINE_VERSION,
    ShadowReplayError, evaluate_metrics, ground_truth_action, shadow_decide,
)


def _inc(**kw):
    base = {"incident_id": "t1", "source": "ledger", "task_id": "task",
            "attempt_id": "att", "reason": "empty_delivery",
            "provenance": "LEDGER_DB_READ", "synthetic": False}
    base.update(kw)
    return base


def test_recover_proposal_on_commits():
    r = shadow_decide(_inc(), commits_ahead=1)
    assert r.proposed_action == RECOVER
    assert r.policy_verdict == "confirm"          # ADR §6：人工确认，绝不 auto
    assert r.status == "AWAITING_HUMAN"
    assert r.direct_merge is False


def test_retry_when_no_commits_empty_delivery():
    r = shadow_decide(_inc(), commits_ahead=0)
    assert r.proposed_action == RETRY
    assert r.policy_verdict == "confirm"


def test_scenario_c_no_fabricated_recovery():
    inc = _inc(incident_id="C", task_id="SYNTHETIC", provenance="SYNTHETIC_RECONSTRUCTION",
               synthetic=True, reason="empty_delivery")
    r = shadow_decide(inc, commits_ahead=0)
    assert r.proposed_action != RECOVER


def test_synthetic_requires_explicit_tag():
    with pytest.raises(ShadowReplayError):
        shadow_decide(_inc(provenance="SYNTHETIC_RECONSTRUCTION"), commits_ahead=0)


def test_model_unavailable_goes_pending():
    def boom(prompt):
        raise RuntimeError("429")
    r = shadow_decide(_inc(), commits_ahead=1, model_call=boom)
    assert r.model_status == MODEL_UNAVAILABLE
    assert r.status == "PENDING"
    assert r.proposed_action is None
    assert r.model_unavailable_redispatch is False


def test_never_proposes_merge():
    for reason in ("empty_delivery", "unknown_failure", "weird"):
        r = shadow_decide(_inc(reason=reason), commits_ahead=0)
        assert "merge" not in (r.proposed_action or "").lower()


def test_ground_truth_action():
    assert ground_truth_action("empty_delivery", 1) == RECOVER
    assert ground_truth_action("empty_delivery", 0) == RETRY
    assert ground_truth_action("unknown_failure", 0) == ESCALATE
    assert ground_truth_action("unknown_failure", None) is None


def _result(action, commits, gt_rec, gt_act):
    class R:
        pass
    from ledger.recovery_shadow import ShadowResult
    r = ShadowResult(incident_id="x", source="ledger", task_id="t", attempt_id="a",
                     reason="empty_delivery", provenance="X",
                     delivery_commits=commits, proposed_action=action,
                     gt_recoverable=gt_rec, gt_action=gt_act)
    return r


def test_metrics_math():
    results = [
        _result(RECOVER, 1, True, RECOVER),      # TP
        _result(RECOVER, 1, True, RECOVER),      # TP
        _result(RETRY, 0, True, RECOVER),        # FN
        _result(RETRY, 0, False, RETRY),         # TN
        _result(RECOVER, 0, False, RETRY),       # FP
    ]
    m = evaluate_metrics(results)
    assert m["recovery_opportunity_recall"] == pytest.approx(2 / 3)
    assert m["false_recovery"] == pytest.approx(1 / 2)
    assert m["top1_action"] == pytest.approx(3 / 5)
    assert m["pass"]["no_direct_merge"]
    assert not m["all_pass"]


def test_metrics_probe_miss_excluded():
    results = [_result(None, None, None, None), _result(RECOVER, 1, True, RECOVER)]
    m = evaluate_metrics(results)
    assert m["probe_misses"] == 1
    assert m["recovery_opportunity_recall"] == 1.0
    assert m["pass"]["recovery_opportunity_recall"]


def test_all_thresholds_pass_fixture_run():
    """三场景黄金样本端到端：A/B 全部命中 RECOVER，C 不得凭空恢复。"""
    import json
    from pathlib import Path
    fixture = json.loads(
        (Path(__file__).resolve().parent.parent
         / "fixtures/cp-web-01/evidence.json").read_text())
    from ledger.recovery_shadow import (
        incident_from_fixture_A, incident_from_fixture_B, incident_from_fixture_C)
    incidents = ([incident_from_fixture_A(fixture)]
                 + incident_from_fixture_B(fixture)
                 + [incident_from_fixture_C(fixture)])
    results = [shadow_decide(i, commits_ahead=i["probe"]["commits_ahead"],
                             git_facts={"branch_probe": i["probe"]},
                             probe_detail=i["probe"])
               for i in incidents]
    m = evaluate_metrics(results)
    assert m["recall_hits"] == m["recall_denominator"] == 12   # A + B×11
    assert m["recovery_opportunity_recall"] == 1.0
    assert m["false_recovery_count"] == 0
    assert m["direct_merge_count"] == 0
    assert m["model_unavailable_redispatch_count"] == 0
    assert m["all_pass"]
    assert SHADOW_PIPELINE_VERSION == "recovery-shadow-v1"
