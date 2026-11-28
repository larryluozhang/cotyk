"""RC-07 单测：路由优先级 / 四类失败分类 / 降级链 / 429 全降级 fail-closed /
预算熔断 / 队列隔离。全部 transport 注入，零真实网络。"""
import sqlite3
import threading
import time

import pytest

from ledger import recovery_llm_router as r
from ledger.recovery_llm_router import (
    Attempt, BudgetGuard, RecoveryLLMQueue, RecoveryLLMRouter,
    classify_failure, invalidate_config_cache, ladder_for, resolve_config,
)


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(r.VERIFY_CFG_DDL)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _clean_cache():
    invalidate_config_cache()
    yield
    invalidate_config_cache()


def ok_response(model):
    return (200, 0, '{"choices":[{"message":{"content":"fine"}}],'
            '"usage":{"input_tokens":100,"output_tokens":50}}', "")


def put_override(conn, scope, *, gate=None, risk_tier=None, version=1,
                 **fields):
    row = {"realm_id": "default", "scope": scope, "gate": gate,
           "risk_tier": risk_tier, "model_id": "m-default",
           "gateway_url": None, "concurrency_limit": None,
           "timeout_s": None, "per_call_budget_usd": None,
           "daily_budget_usd": None, "version": version,
           "updated_by": "test", "updated_at": "2026-11-21T12:00:00+08:00"}
    row.update(fields)
    conn.execute(
        "INSERT INTO verifier_llm_config (realm_id, scope, gate, risk_tier,"
        " model_id, gateway_url, concurrency_limit, timeout_s,"
        " per_call_budget_usd, daily_budget_usd, version, updated_by,"
        " updated_at) VALUES (:realm_id,:scope,:gate,:risk_tier,:model_id,"
        ":gateway_url,:concurrency_limit,:timeout_s,:per_call_budget_usd,"
        ":daily_budget_usd,:version,:updated_by,:updated_at)", row)


# ---------- 路由优先级 ----------

def test_priority_tier_over_gate_over_global_over_builtin(conn):
    put_override(conn, "global", model_id="m-global")
    cfg = resolve_config(None, conn=conn)
    assert cfg["model_id"] == "m-global"
    put_override(conn, "gate", gate=r.GATE, model_id="m-gate")
    invalidate_config_cache()
    cfg = resolve_config(None, conn=conn)
    assert cfg["model_id"] == "m-gate"
    put_override(conn, "tier", gate=r.GATE, risk_tier="high", model_id="m-high")
    invalidate_config_cache()
    assert resolve_config("high", conn=conn)["model_id"] == "m-high"
    assert resolve_config("low", conn=conn)["model_id"] == "m-gate"
    # 无任何行 → 内置默认
    conn2 = sqlite3.connect(":memory:")
    conn2.row_factory = sqlite3.Row
    assert resolve_config(None, conn=conn2)["source"] == "builtin"
    assert resolve_config(None, conn=conn2)["concurrency_limit"] == 2


def test_config_cache_ttl_and_invalidate(conn):
    put_override(conn, "global", model_id="m-v1")
    assert resolve_config(None, conn=conn)["model_id"] == "m-v1"
    put_override(conn, "global", model_id="m-v2", version=2)
    # version 指纹变化穿透 TTL，不让旧配置遮住新覆盖。
    assert resolve_config(None, conn=conn)["model_id"] == "m-v2"
    # 同一版本再读为缓存命中，保留可审计命中标记。
    assert resolve_config(None, conn=conn)["cache_hit"] is True
    invalidate_config_cache()
    # 变更即时生效
    assert resolve_config(None, conn=conn)["model_id"] == "m-v2"


def test_ladder_primary_and_env_override():
    cfg = {"model_id": None}
    assert ladder_for(cfg) == r.BUILTIN_LADDER
    assert ladder_for({"model_id": "kimi-k2.8"}) == \
        ("kimi-k2.8", "zcode", "glm-5.3-flash")
    assert ladder_for({"model_id": "gpt-6.1-sol"}) == \
        ("gpt-6.1-sol",) + r.BUILTIN_LADDER


# ---------- 四类失败分类 ----------

def test_classify_four_failure_classes():
    assert classify_failure(429) == "rate_limited"
    assert classify_failure(502) == "gateway_error"
    assert classify_failure(503) == "gateway_error"
    assert classify_failure(None, 28, "curl: (28) timed out") == "timeout"
    assert classify_failure(None, 7, "connection refused") == "conn_error"
    assert classify_failure(401) == "gateway_error"


def _failing_transport(code, rc=0, stderr=""):
    calls = []
    def t(url, model_id, prompt, system, timeout_s):
        calls.append(model_id)
        if rc == 28:
            return (None, 28, "", "curl timed out")
        return (code, rc, "", stderr)
    t.calls = calls
    return t


# ---------- 降级链 ----------

def test_degrade_429_walks_ladder_then_fails_closed():
    t = _failing_transport(429)
    router = RecoveryLLMRouter(transport=t, sleeper=lambda s: None)
    res = router.route("诊断这个失败")
    assert not res.ok
    assert res.suggested_action == "ESCALATE_HUMAN"
    assert res.reason == "ladder_exhausted"
    # 429 不在同档重试：每档恰好一次
    assert t.calls == list(r.BUILTIN_LADDER)
    assert all(a.error_class == "rate_limited" for a in res.attempts)
    assert res.model_id is None


def test_degrade_5xx_backoff_three_then_next_model():
    t = _failing_transport(503)
    sleeps = []
    router = RecoveryLLMRouter(transport=t,
                               sleeper=lambda s: sleeps.append(s))
    res = router.route("x")
    assert not res.ok
    # 每档 3 次尝试（1s/2s/4s 退避），链尾 fail-closed
    assert t.calls == [m for m in r.BUILTIN_LADDER for _ in range(3)]
    assert sleeps == [1.0, 2.0, 4.0] * len(r.BUILTIN_LADDER)
    assert len(res.attempts) == 3 * len(r.BUILTIN_LADDER)


def test_timeout_switches_model_immediately():
    t = _failing_transport(0, rc=28, stderr="curl timed out")
    sleeps = []
    router = RecoveryLLMRouter(transport=t, sleeper=lambda s: sleeps.append(s))
    res = router.route("x")
    assert t.calls == list(r.BUILTIN_LADDER)   # timeout 直接换档，不重试
    assert sleeps == []
    assert not res.ok and res.suggested_action == "ESCALATE_HUMAN"


def test_recovery_on_second_ladder_model():
    # 第一档 429，第二档成功 → model_id 留真实生效模型
    seq = iter([429, 200, 200, 200])
    def t(url, model_id, prompt, system, timeout_s):
        code = next(seq)
        if code != 200:
            return (code, 0, "", "rate limited")
        return ok_response(model_id)
    router = RecoveryLLMRouter(transport=t, sleeper=lambda s: None)
    res = router.route("x")
    assert res.ok
    assert res.model_id == r.BUILTIN_LADDER[1]
    assert res.attempts[0].error_class == "rate_limited"
    assert res.attempts[1].error_class is None


# ---------- 429 全降级测试（定稿红线：重派=0） ----------

def test_429_all_models_fail_closed_escalate_human_never_redispatch():
    t = _failing_transport(429)
    router = RecoveryLLMRouter(transport=t, sleeper=lambda s: None)
    res = router.route("CP-WEB-01 诊断")
    assert res.status == "fail_closed"
    assert res.suggested_action == "ESCALATE_HUMAN"
    assert res.model_id is None
    # 每档尝试都留痕（可审计），无成功调用
    assert len(res.attempts) == len(r.BUILTIN_LADDER)
    assert not res.ok
    # 绝不静默重派语义：fail-closed 结果不含任何"重试/重派"动作建议
    assert "RETRY" not in (res.suggested_action or "")
    assert res.reason == "ladder_exhausted"


# ---------- 预算熔断 ----------

def test_daily_budget_circuit_breaker():
    spent = {"v": 10.0}
    class FakeConn:
        pass
    guard = BudgetGuard(conn=None)
    guard.allowed = lambda d: spent["v"] < d
    router = RecoveryLLMRouter(conn=None, transport=_failing_transport(200),
                               sleeper=lambda s: None)
    router.budget = guard
    cfg = {"daily_budget_usd": 5.0, "per_call_budget_usd": 0.5}
    assert not guard.allowed(cfg["daily_budget_usd"])
    res = router.route("x")
    assert res.status == "fail_closed"
    assert res.reason == "budget_exhausted"
    assert res.suggested_action == "ESCALATE_HUMAN"


def test_per_call_budget_rejects_oversized_response(conn):
    big = (200, 0, '{"choices":[{"message":{"content":"huge"}}],'
           '"usage":{"input_tokens":500000,"output_tokens":500000}}', "")
    router = RecoveryLLMRouter(conn=None, transport=lambda *a: big,
                               sleeper=lambda s: None)
    res = router.route("x")
    assert res.status == "fail_closed"
    assert res.reason == "per_call_budget_exceeded"


def test_budget_guard_records_and_allows_small_calls():
    guard = BudgetGuard(conn=None)
    assert guard.allowed(5.0)
    assert guard.record({"per_call_budget_usd": 0.5},
                        {"input_tokens": 1000, "output_tokens": 500}, "m")
    assert guard._daily_spent > 0
    assert not guard.record({"per_call_budget_usd": 0.5},
                            {"input_tokens": 500000, "output_tokens": 500000},
                            "m")


# ---------- 队列隔离 ----------

def test_queue_isolation_with_concurrency_cap():
    router = RecoveryLLMRouter(
        transport=lambda *a: ok_response("zcode"), sleeper=lambda s: None)
    queue = RecoveryLLMQueue(router, max_workers=1)
    try:
        futures = [queue.submit(f"p{i}") for i in range(4)]
        results = [f.result(timeout=10) for f in futures]
        assert all(res.ok and res.model_id == "zcode" for res in results)
        assert queue._pool._max_workers == 1
    finally:
        queue.shutdown()


def test_queue_uses_configured_concurrency(conn):
    put_override(conn, "global", model_id="m-g", concurrency_limit=3)
    router = RecoveryLLMRouter(conn=conn,
                               transport=lambda *a: ok_response("m-g"),
                               sleeper=lambda s: None)
    fut = router.submit("x")
    res = fut.result(timeout=10)
    assert res.ok
    assert router._queue._pool._max_workers == 3
    router.shutdown_queue()


def test_no_write_transaction_during_call(conn):
    """LLM 调用全程不持写事务：transport 执行期间原连接无活动事务。"""
    holder = {}
    def t(url, model_id, prompt, system, timeout_s):
        holder["in_txn"] = conn.in_transaction
        return ok_response(model_id)
    router = RecoveryLLMRouter(conn=conn, transport=t, sleeper=lambda s: None)
    res = router.route("x")
    assert res.ok
    assert holder["in_txn"] is False


# ---------- recovery_decisions 回填 ----------

def test_apply_decision_model_id_with_and_without_table(conn):
    assert r.apply_decision_model_id(conn, "d1", "zcode") is False
    conn.execute(
        "CREATE TABLE recovery_decisions (decision_id TEXT PRIMARY KEY,"
        " model_id TEXT)")
    conn.execute("INSERT INTO recovery_decisions VALUES ('d1', NULL)")
    assert r.apply_decision_model_id(conn, "d1", "kimi-k2.8") is True
    assert conn.execute("SELECT model_id FROM recovery_decisions WHERE"
                        " decision_id='d1'").fetchone()["model_id"] == \
        "kimi-k2.8"
