"""ADR-REALM-v1 D2 收敛轮：Eligible Targets 与 requested→resolved 路由。

三轴求交（非裸目录）：
- 能力（capability）：backend 有桥实例承载（runner.json bridges 配置）；
- 授权（authorization）：capability_grants 存活 grant 的 resource_scope
  （routes/hosts/backends 显式清单；空 scope = 全量放行，dispatcher token 现状）；
- 就绪（readiness）：桥进程轻量探测存活（ping，30s 缓存）。

用户/app 选择 = requested（合同 host:backend 原样保留）；
调度器解析 = resolved 并落路由证据（fallback_reason 事件 task.route_resolved）。
铁律：受限任务（contract.restricted=true 或 allowed_targets 清单）解析不出
eligible 目标即 BLOCK，绝不静默回退到未授权/未就绪后端。
"""
from __future__ import annotations

import json
import time

from .auth import _grant_alive
from .observability import write_event

ROUTE_CAPABILITY = "task.dispatch"
READINESS_TTL_SECONDS = 30.0

# 就绪探测缓存：{bridge.base: (monotonic_ts, ready)}
_readiness_cache: dict[str, tuple[float, bool]] = {}


def _scope_routes(resource_scope: dict) -> tuple[set[str], set[str], set[str]]:
    scope = resource_scope or {}
    routes = {str(r) for r in (scope.get("routes") or [])}
    hosts = {str(h) for h in (scope.get("hosts") or [])}
    backends = {str(b) for b in (scope.get("backends") or [])}
    return routes, hosts, backends


def authorization_state(conn, *, capability: str = ROUTE_CAPABILITY) -> dict:
    """存活 grant 的路由授权聚合：unrestricted（存在空 scope grant）或显式清单并集。"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    unrestricted = False
    routes: set[str] = set()
    hosts: set[str] = set()
    backends: set[str] = set()
    grant_ids: list[str] = []
    for row in conn.execute("SELECT * FROM capability_grants").fetchall():
        caps = json.loads(row["capability"])
        if capability not in caps or not _grant_alive(row, now):
            continue
        grant_ids.append(row["grant_id"])
        scope = json.loads(row["resource_scope_json"] or "{}")
        r, h, b = _scope_routes(scope)
        if not (r or h or b):
            unrestricted = True
            continue
        routes |= r
        hosts |= h
        backends |= b
    if not grant_ids:
        # M5 兼容：库内尚无任何 task.dispatch grant（存量部署/旧库），
        # 全量放行避免存量调度被栅栏卡死；签发首个 scope 限定 grant 后即收紧
        unrestricted = True
    return {"unrestricted": unrestricted, "routes": routes,
            "hosts": hosts, "backends": backends, "grant_ids": grant_ids}


def route_authorized(route: str, authz: dict) -> bool:
    host, _, backend = route.partition(":")
    if authz["unrestricted"]:
        return True
    if route in authz["routes"]:
        return True
    if host in authz["hosts"]:
        return True
    return backend in authz["backends"]

def route_host_backend(route: str, bridges: dict | None = None,
                       contract: dict | None = None) -> tuple[str, str]:
    """route 统一规范化为 (host, backend)，兼容双形态。

    bridge 键是裸 host（"146"），route 键是 host:backend（"146:claude"）。
    无冒号 route：host 原值保留；backend 优先 contract 已有值，其次
    bridge.backend，兜底 claude——绝不因 split 段数不足抛 ValueError 崩 tick。
    """
    route = str(route or "").strip()
    if not route:
        return "", ""
    host, sep, backend = route.partition(":")
    if sep and backend:
        return host, backend
    backend = (contract or {}).get("backend") or ""
    if not backend:
        bridge = (bridges or {}).get(route)
        backend = getattr(bridge, "backend", "") or ""
    return host, backend or "claude"



def bridge_for(bridges: dict, route: str):
    """路由键→桥实例："mac:codex" 直取；"mac:claude" 可回落 host 默认键。"""
    bridge = bridges.get(route)
    if bridge is None and route.endswith(":claude"):
        bridge = bridges.get(route.split(":", 1)[0])
    return bridge


def check_readiness(bridge, *, ttl: float = READINESS_TTL_SECONDS) -> bool:
    if bridge is None:
        return False
    key = getattr(bridge, "base", "") or str(id(bridge))
    cached = _readiness_cache.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < ttl:
        return cached[1]
    ping = getattr(bridge, "ping", None)
    if ping is None:
        return True   # 桥实现未提供 ping：不设假障碍，按既有主链路可达性兜底
    ready = bool(ping())
    _readiness_cache[key] = (now, ready)
    return ready


def reset_readiness_cache() -> None:
    _readiness_cache.clear()


def route_in_contract_allowlist(route: str, contract: dict) -> bool:
    allowed = contract.get("allowed_targets")
    if not allowed:
        return True
    return route in {str(a) for a in allowed}


def _route_report(route: str, bridges: dict, authz: dict, contract: dict,
                  *, readiness: bool | None = None) -> dict:
    host, _, backend = route.partition(":")
    bridge = bridge_for(bridges, route)
    configured = bridge is not None
    if readiness is None:
        readiness = check_readiness(bridge) if configured else False
    authorized = route_authorized(route, authz)
    allowlisted = route_in_contract_allowlist(route, contract)
    eligible = configured and readiness and authorized and allowlisted
    if not configured:
        reason = "not_configured"
    elif not readiness:
        reason = "not_ready"
    elif not authorized:
        reason = "unauthorized"
    elif not allowlisted:
        reason = "not_in_allowed_targets"
    else:
        reason = ""
    return {"route": route, "host": host, "backend": backend,
            "configured": configured, "ready": readiness,
            "authorized": authorized, "in_allowed_targets": allowlisted,
            "eligible": eligible, "reason": reason}


def known_routes(conn, bridges: dict) -> list[str]:
    """配置桥键 + 授权清单显式路由的并集（授权了但未配置的也要可见，便于排障）。"""
    authz = authorization_state(conn)
    routes = {key if ":" in key else key + ":claude"
              for key in bridges.keys()}   # 裸 host 键 = host 默认 claude
    routes |= authz["routes"]
    for host in authz["hosts"]:
        routes |= {f"{host}:claude", f"{host}:codex", f"{host}:kimi"}
    for backend in authz["backends"]:
        routes |= {f"mac:{backend}", f"146:{backend}", f"deck:{backend}"}
    return sorted(routes)


def eligible_targets(conn, bridges: dict, *,
                     capability: str = ROUTE_CAPABILITY) -> dict:
    """app/CLI 主机-CLI 选择器数据源：能力∩授权∩就绪的 Eligible Targets。"""
    authz = authorization_state(conn, capability=capability)
    items = [_route_report(route, bridges, authz, {})
             for route in known_routes(conn, bridges)]
    return {"items": items,
            "eligible": [it["route"] for it in items if it["eligible"]],
            "authorization": {"unrestricted": authz["unrestricted"],
                              "grant_count": len(authz["grant_ids"])},
            }


def resolve_route(conn, bridges: dict, contract: dict, *,
                  task_id: str = "", actor_type: str = "dispatcher",
                  resolved_route: str | None = None) -> dict:
    """requested（用户选择）→ resolved（调度器解析）+ fallback_reason 证据。

    - requested eligible → resolved=requested，fallback_reason=""；
    - 受限任务（restricted=true 或 allowed_targets）绝不回退：requested
      不 eligible 即 resolved=None（调用方 BLOCK），fallback_reason 带
      restricted_no_fallback 前缀与首个失败原因；
    - 非受限任务按 就绪+授权 求交回退，优先同 host 换 backend，再全局序。
    路由证据写事件 task.route_resolved（幂等键 task_id），事件不可改——
    纠偏走下一次解析的新事件。
    """
    requested = (f"{contract.get('host', 'mac')}:"
                 f"{contract.get('backend', 'claude')}")
    restricted = bool(contract.get("restricted")) \
        or bool(contract.get("allowed_targets"))
    authz = authorization_state(conn)
    requested_report = _route_report(requested, bridges, authz, contract)
    resolved = ""
    fallback_reason = ""
    if resolved_route:
        resolved = resolved_route
        fallback_reason = "existing_binding"
    elif requested_report["eligible"]:
        resolved = requested
    elif restricted:
        fallback_reason = (f"restricted_no_fallback:{requested_report['reason']}")
    else:
        candidates = [route for route in known_routes(conn, bridges)
                      if route != requested
                      and route.partition(':')[0] == requested_report["host"]]
        reports = [_route_report(route, bridges, authz, contract)
                   for route in candidates]
        chosen = [r for r in reports if r["eligible"]]
        if chosen:
            resolved = chosen[0]["route"]
            fallback_reason = f"requested_{requested_report['reason']}"
        else:
            fallback_reason = f"no_eligible_target:requested_{requested_report['reason']}"
    evidence = {
        "requested": requested, "resolved": resolved,
        "fallback_reason": fallback_reason, "restricted": restricted,
        "requested_report": requested_report,
    }
    try:
        write_event(
            conn, event_type="task.route_resolved",
            aggregate_type="task", aggregate_id=task_id,
            actor_type=actor_type, actor_id="scheduler",
            host=requested_report["host"], provider=requested.split(":", 1)[1]
            if ":" in requested else "",
            payload=evidence,
            idempotency_key=f"route_resolved:{task_id}:{resolved or 'none'}")
        conn.commit()
    except Exception:
        pass  # 证据旁路：绝不影响路由主链路
    return evidence
