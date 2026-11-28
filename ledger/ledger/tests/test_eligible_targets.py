"""ADR-REALM-v1 D2 收敛轮：Eligible Targets + requested→resolved 路由证据。

覆盖：
- 能力∩授权∩就绪三轴求交（eligible_targets）；
- requested eligible → resolved=requested，无 fallback_reason；
- requested 不可用 → 非受限任务回退并落 fallback_reason 证据事件；
- 反向（铁律）：受限任务（restricted/allowed_targets）解析不出 eligible
  目标即 resolved=None，绝不回退未授权/未就绪后端；
- 授权 scope（hosts/routes）约束 authorized 判定。

运行：python3 -m pytest ledger/tests/test_eligible_targets.py -q
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger import auth as ledger_auth  # noqa: E402
from ledger import targets  # noqa: E402


class FakeBridge:
    def __init__(self, base: str, host_id: str, ready: bool = True):
        self.base = base
        self.host_id = host_id
        self._ready = ready

    def ping(self, timeout: float = 5.0) -> bool:
        return self._ready


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_SIGNING_KEY", str(tmp_path / "sign.key"))
    db = tmp_path / "t.db"
    from ledger.core import Ledger
    ledger = Ledger(db)
    conn = ledger.conn
    conn.row_factory = sqlite3.Row
    ledger_auth.migrate_up(conn)
    targets.reset_readiness_cache()
    yield {"conn": conn}
    conn.close()
    targets.reset_readiness_cache()


def _bridges(**kw):
    ready = kw.pop("ready", {})
    bridges = {
        "mac": FakeBridge("http://mac:9100", "mac", ready.get("mac", True)),
        "mac:codex": FakeBridge("http://mac:9101", "mac:codex",
                                ready.get("mac:codex", True)),
        "146": FakeBridge("http://146:9100", "146", ready.get("146", True)),
    }
    return bridges


def _events(conn, task_id):
    rows = conn.execute(
        "SELECT payload_json FROM events WHERE event_type='task.route_resolved'"
        " AND aggregate_id=?", (task_id,)).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


# ---------- eligible_targets：三轴求交 ----------

def test_eligible_requires_capability_authorization_readiness(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    bridges = _bridges(ready={"146": False})
    result = targets.eligible_targets(conn, bridges)
    by_route = {it["route"]: it for it in result["items"]}
    assert by_route["mac:claude"]["eligible"] is True
    assert by_route["mac:codex"]["eligible"] is True
    # 能力轴：桥未就绪 → 不入围（非裸目录）
    assert by_route["146:claude"]["eligible"] is False
    assert by_route["146:claude"]["reason"] == "not_ready"
    assert set(result["eligible"]) == {"mac:claude", "mac:codex"}


def test_authorization_scope_limits_eligible(env):
    conn = env["conn"]
    ledger_auth.create_grant(
        conn, principal_id="d", principal_type="dispatcher",
        capability="task.dispatch", resource_scope={"hosts": ["mac"]})
    result = targets.eligible_targets(conn, _bridges())
    by_route = {it["route"]: it for it in result["items"]}
    assert by_route["mac:claude"]["authorized"] is True
    assert by_route["146:claude"]["authorized"] is False
    assert by_route["146:claude"]["reason"] == "unauthorized"
    assert "146:claude" not in result["eligible"]


def test_no_grant_legacy_unrestricted_compat(env):
    """M5 兼容：库内无任何 grant 时全量放行（存量部署零感知），
    受限任务仍由 allowed_targets/restricted 闸住。"""
    result = targets.eligible_targets(env["conn"], _bridges())
    assert set(result["eligible"]) == {"mac:claude", "mac:codex", "146:claude"}
    assert result["authorization"]["grant_count"] == 0


# ---------- resolve_route：requested→resolved + 证据 ----------

def test_requested_eligible_resolves_directly(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    evidence = targets.resolve_route(conn, _bridges(),
                                     {"host": "mac", "backend": "codex"},
                                     task_id="t1")
    assert evidence["requested"] == "mac:codex"
    assert evidence["resolved"] == "mac:codex"
    assert evidence["fallback_reason"] == ""
    assert _events(conn, "t1")[0]["resolved"] == "mac:codex"


def test_requested_not_configured_falls_back_with_evidence(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    bridges = _bridges()
    del bridges["mac:codex"]   # codex 能力缺席（名义 codex 实际无桥）
    evidence = targets.resolve_route(conn, bridges,
                                     {"host": "mac", "backend": "codex"},
                                     task_id="t2")
    assert evidence["resolved"] == "mac:claude"   # 同 host 优先回退
    assert evidence["fallback_reason"] == "requested_not_configured"
    assert _events(conn, "t2")[0]["fallback_reason"] == "requested_not_configured"


def test_requested_not_ready_falls_back(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    evidence = targets.resolve_route(conn, _bridges(ready={"mac": False}),
                                     {"host": "mac", "backend": "claude"},
                                     task_id="t3")
    assert evidence["resolved"] == "mac:codex"   # 同 host 换 backend 优先
    assert evidence["fallback_reason"] == "requested_not_ready"


def test_no_eligible_target_resolves_none(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    evidence = targets.resolve_route(conn, {},
                                     {"host": "deck", "backend": "claude"},
                                     task_id="t4")
    assert evidence["resolved"] == ""
    assert evidence["fallback_reason"].startswith("no_eligible_target")


# ---------- 反向铁律：受限任务绝不回退未授权/未就绪后端 ----------

def test_restricted_task_never_falls_back(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    bridges = _bridges(ready={"mac:codex": False})
    contract = {"host": "mac", "backend": "codex", "restricted": True}
    evidence = targets.resolve_route(conn, bridges, contract, task_id="t5")
    assert evidence["resolved"] == ""
    assert evidence["fallback_reason"] == "restricted_no_fallback:not_ready"
    # mac:claude 就绪且授权，也不许回退
    assert evidence["requested_report"]["eligible"] is False


def test_restricted_task_unauthorized_backend_rejected(env):
    conn = env["conn"]
    ledger_auth.create_grant(
        conn, principal_id="d", principal_type="dispatcher",
        capability="task.dispatch", resource_scope={"routes": ["mac:claude"]})
    contract = {"host": "146", "backend": "claude", "restricted": True}
    evidence = targets.resolve_route(conn, _bridges(), contract, task_id="t6")
    assert evidence["resolved"] == ""
    assert evidence["fallback_reason"] == "restricted_no_fallback:unauthorized"


def test_restricted_task_eligible_resolves_requested(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    contract = {"host": "mac", "backend": "codex", "restricted": True}
    evidence = targets.resolve_route(conn, _bridges(), contract, task_id="t7")
    assert evidence["resolved"] == "mac:codex"
    assert evidence["fallback_reason"] == ""


def test_allowed_targets_contract_restricted_by_default(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    contract = {"host": "deck", "backend": "claude",
                "allowed_targets": ["mac:claude"]}
    evidence = targets.resolve_route(conn, _bridges(), contract, task_id="t8")
    # deck 未配置：受限（allowed_targets 视为受限）不回退，即使 mac 可用
    assert evidence["resolved"] == ""
    assert evidence["restricted"] is True


def test_existing_binding_passthrough(env):
    conn = env["conn"]
    ledger_auth.create_grant(conn, principal_id="d", principal_type="dispatcher",
                             capability="task.dispatch")
    evidence = targets.resolve_route(conn, _bridges(),
                                     {"host": "146", "backend": "claude"},
                                     task_id="t9", resolved_route="146:claude")
    assert evidence["resolved"] == "146:claude"
    assert evidence["fallback_reason"] == "existing_binding"


# ---------- 就绪探测缓存 ----------

def test_readiness_cache_ttl(env):
    bridge = FakeBridge("http://x:1", "x", True)
    assert targets.check_readiness(bridge) is True
    bridge._ready = False
    assert targets.check_readiness(bridge) is True   # 缓存窗口内不重探
    targets.reset_readiness_cache()
    assert targets.check_readiness(bridge) is False


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-q"])
