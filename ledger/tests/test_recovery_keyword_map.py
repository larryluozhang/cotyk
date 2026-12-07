"""KEYWORD_MAP 额度关键词补全单测（2026-12-05 P0 故障分类根治·账本侧）。

实证来源：
- ZCode shim：`[shim error] ZCode Start Plan has no active model quota right now...`
- 146:codex 网关：`503 Service Unavailable: ... All models exhausted: 1 route checked (1 rate-limited)`
两例此前均落 unknown_failure（白烧 attempt），补关键词后应判 quota_exhausted。
"""
from ledger.recovery import classify_failure


def _cls(text):
    return classify_failure(None, text)["failure_class"]


def test_zcode_shim_no_active_model_quota():
    text = ("[shim error] ZCode Start Plan has no active model quota "
            "right now (active grant covers: GLM-5.4)")
    assert _cls(text) == "quota_exhausted"


def test_gateway_models_exhausted_rate_limited():
    text = ("503 Service Unavailable: All models exhausted: "
            "1 route checked (1 rate-limited)")
    assert _cls(text) == "quota_exhausted"


def test_insufficient_quota_text():
    assert _cls("insufficient_quota: exceeded your current quota") == \
        "quota_exhausted"


def test_existing_keyword_still_works():
    assert _cls("exit 1: 429 quota exceeded") == "quota_exhausted"


def test_unknown_text_still_unknown():
    assert _cls("completely unrelated failure") == "unknown_failure"


def test_quota_beats_generic_5xx():
    """优先级回归：额度耗尽报错常带 503，不得被 5xx 组抢判。

    2026-12-05 实证：`503 Service Unavailable: ... All models exhausted`
    若 5xx 组先命中 → provider_unavailable → infra 豁免链错位。
    """
    assert _cls("503 Service Unavailable: All models exhausted") == \
        "quota_exhausted"
    # 纯 5xx（无额度字样）仍归 provider_unavailable
    assert _cls("503 Service Unavailable: upstream error") == \
        "provider_unavailable"
