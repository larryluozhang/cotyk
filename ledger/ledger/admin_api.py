"""CP-WEB-01/02：控制面 admin API（Web 管理台后端）。

- GET  /api/v1/admin/overview：总览（tasks 状态统计 / inbox 计数 /
  调度器健康 / realm 信息卡）。realm manifest 字段为 P0-1 预留展示位，
  当前回 realm_state 静态配置。
- GET/POST/DELETE /api/v1/admin/grants：capability_grants 管理；
  写端点 require_caps('admin.ops')，POST 幂等（同 principal+capability
  的存活 grant 直接返回既有记录）。
- 三角色快捷签发：Owner/Operator/Viewer 按 ADR-REALM-v1 D3 的
  Capability Bundle 模板展开。
- CP-AUTHZ-SRV 设备授权：GET /devices（跨桥聚合 fleet 设备表）、
  PUT /devices/{device_id}（写回桥改 role/allowed_hosts，审计落
  events）、GET /devices/{device_id}/visible-hosts（角色默认矩阵
  或设备 allowed_hosts）。

时间展示统一北京时间（UTC+8）。
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from ledger.api import (_bj, _connect_rw, _db_path, _realm_fence_dep,
                        require_caps)
from ledger import bridge_admin as _ba
from ledger import devices_auth as _dev

router = APIRouter(prefix="/api/v1/admin",
                   dependencies=[Depends(_realm_fence_dep)])


# CP-WEB-02 同时注册无 /api/v1 前缀的运维别名。业务仍统一走现有
# admin_router；调用方需要自行 Bearer admin.ops，绝不复制鉴权逻辑。
ops_router = APIRouter(prefix="/admin",
                       dependencies=[Depends(_realm_fence_dep)])


def _bridge_call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except _ba.BridgeAdminError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"code": exc.code, "message": exc.message,
                                    **exc.details}) from exc


class BridgeConfigBody(BaseModel):
    default_model: str


class BridgeInstallTokenBody(BaseModel):
    bridge_id: str
    cli: str = "claude"

    @field_validator("bridge_id")
    @classmethod
    def _bridge_id_safe(cls, v: str) -> str:
        return _validate_bridge_id(v)

    @field_validator("cli")
    @classmethod
    def _cli_allowlist(cls, v: str) -> str:
        if v not in ("claude", "codex", "kimi"):
            raise ValueError("cli 只允许 claude/codex/kimi")
        return v


def _validate_bridge_id(bridge_id: str) -> str:
    """bridge_id 仅允许 [A-Za-z0-9:_-]，防注入进 shell 命令/URL 路径。"""
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                  "0123456789:_-")
    if (not bridge_id or len(bridge_id) > 64
            or any(ch not in allowed for ch in bridge_id)):
        raise HTTPException(status_code=400,
                            detail="bridge_id 只允许 [A-Za-z0-9:_-] 且 ≤64 字符")
    return bridge_id


class BridgeRestartBody(BaseModel):
    confirm_route: str
    confirm: bool = False


def _bridges_ep() -> dict:
    return _bridge_call(_ba.list_bridges)


def _federation_ep() -> dict:
    conn = _connect_rw(_db_path())
    try:
        return _bridge_call(_ba.federation, conn)
    finally:
        conn.close()


def _patch_bridge_ep(route: str, body: BridgeConfigBody,
                     principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    result = _bridge_call(_ba.update_default_model, route, body.default_model)
    if result["changed"]:
        conn = _connect_rw(_db_path())
        try:
            result["audit_event_id"] = _ba._audit(
                conn, route, principal.get("principal_id") or "",
                "bridge_admin.config_updated", result)
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, **result}


def _restart_bridge_ep(route: str, body: BridgeRestartBody,
                       principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    db_path = _db_path()
    conn = _connect_rw(db_path)
    try:
        return _bridge_call(
            _ba.restart_bridge, route, confirm_route=body.confirm_route,
            confirmed=body.confirm, conn=conn,
            actor=principal.get("principal_id") or "", db_path=db_path)
    finally:
        conn.close()


def _bridge_events_ep() -> dict:
    conn = _connect_rw(_db_path())
    try:
        rows = conn.execute(
            "SELECT event_id,aggregate_id,event_type,actor_id,occurred_at,"
            "payload_json FROM events WHERE aggregate_type='bridge_admin'"
            " ORDER BY rowid DESC LIMIT 200").fetchall()
        return {"items": [{"event_id": r["event_id"], "route": r["aggregate_id"],
                           "event_type": r["event_type"], "actor_id": r["actor_id"],
                           "occurred_at": r["occurred_at"],
                           "payload": json.loads(r["payload_json"] or "{}")}
                          for r in rows]}
    finally:
        conn.close()


def _register_bridge_endpoints(r: APIRouter) -> None:
    # Register explicit /config paths before /{route}, so "config" is never
    # interpreted as a route segment by an overly broad dynamic endpoint.
    r.get("/bridges", dependencies=[Depends(require_caps("admin.ops"))])(_bridges_ep)
    r.get("/federation", dependencies=[Depends(require_caps("admin.ops"))])(_federation_ep)
    r.get("/bridge-events", dependencies=[Depends(require_caps("admin.ops"))])(_bridge_events_ep)
    r.put("/bridges/{route}/config",
          dependencies=[Depends(require_caps("admin.ops"))])(_patch_bridge_ep)
    r.post("/bridges/{route}/restart",
           dependencies=[Depends(require_caps("admin.ops"))])(_restart_bridge_ep)


_register_bridge_endpoints(router)
_register_bridge_endpoints(ops_router)


# ---------- CP-AUTHZ-SRV：设备授权管理 ----------


class DeviceUpdateBody(BaseModel):
    role: Optional[str] = None
    allowed_hosts: Optional[list[str]] = None


def _devices_ep() -> dict:
    return _bridge_call(_dev.list_devices)


def _device_update_ep(device_id: str, body: DeviceUpdateBody,
                      principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    conn = _connect_rw(_db_path())
    try:
        return _bridge_call(_dev.update_device, device_id, role=body.role,
                            allowed_hosts=body.allowed_hosts,
                            actor=principal.get("principal_id") or "",
                            conn=conn)
    finally:
        conn.close()


def _visible_hosts_ep(device_id: str) -> dict:
    return _bridge_call(_dev.visible_hosts, device_id)


def _register_device_endpoints(r: APIRouter) -> None:
    r.get("/devices", dependencies=[Depends(require_caps("admin.ops"))])(
        _devices_ep)
    r.put("/devices/{device_id}",
          dependencies=[Depends(require_caps("admin.ops"))])(
        _device_update_ep)
    r.get("/devices/{device_id}/visible-hosts",
          dependencies=[Depends(require_caps("admin.ops"))])(
        _visible_hosts_ep)


_register_device_endpoints(router)
_register_device_endpoints(ops_router)

# ADR-REALM-v1 D3：三角色 Capability Bundle 模板（非最终授权真相）
ROLE_BUNDLES = {
    "owner": ["admin.ops", "task.dispatch", "task.schedule", "task.cancel",
              "task.delegate", "plan.submit", "plan.approve"],
    "operator": ["task.dispatch", "task.schedule", "task.cancel",
                 "task.delegate"],
    "viewer": [],
}


def _alive_grants(conn: sqlite3.Connection) -> list[dict]:
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT * FROM capability_grants"
        " ORDER BY created_at DESC").fetchall()
    items = []
    for r in rows:
        items.append({
            "grant_id": r["grant_id"],
            "principal_id": r["principal_id"],
            "principal_type": r["principal_type"],
            "capability": json.loads(r["capability"]),
            "issuer_principal_id": r["issuer_principal_id"],
            "valid_from": _bj(r["valid_from"]),
            "expires_at": _bj(r["expires_at"]),
            "revoked_at": _bj(r["revoked_at"]),
            "alive": not r["revoked_at"] and (
                not r["expires_at"] or r["expires_at"] >= now),
        })
    return items


# ---------- ADR-REALM-v1 §7-6：realm 开通与列表（admin.ops 闸） ----------

class RealmProvisionBody(BaseModel):
    name: str
    display: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name_safe(cls, v: str) -> str:
        from ledger.realm_db import validate_realm_id, RealmContextError
        try:
            return validate_realm_id(v.strip())
        except RealmContextError as exc:
            raise ValueError(str(exc))


@router.get("/realms")
def list_realms_ep(principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    """realm 列表（管理台总览数据源）：name/display/epoch/任务数/成员数/
    创建时间/token 是否已签发。只读，不泄露任何 token 明文。"""
    from ledger.realm_db import from_env as _router_from_env
    from ledger import realm_provision as _rp
    router = _router_from_env()
    return {"realms": _rp.list_realms(router),
            "generated_at": _bj(datetime.now(timezone.utc).isoformat())}


@router.post("/realms")
def provision_realm_ep(body: RealmProvisionBody,
                       principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    """开通新 realm（admin.ops）：全量迁移建库 + realm_state 注册 +
    管理员 token 签发。token 明文仅此一次返回（同时写 0600 文件），
    管理员复制后分发给该 realm 的使用者；库中只存 sha256。"""
    from ledger.realm_db import from_env as _router_from_env
    from ledger import realm_provision as _rp
    router = _router_from_env()
    try:
        result = _rp.provision_realm(router, body.name,
                                     display=body.display)
    except _rp.RealmProvisionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # 审计：realm 开通落 default 库 events（管理台"桥运维审计"同源可查）
    try:
        conn = _connect_rw(_db_path())
        try:
            _ba._audit(conn, "realm:" + result["realm_id"],
                       principal.get("principal_id") or "",
                       "realm.provisioned",
                       {"realm_id": result["realm_id"],
                        "display": result["realm_display"],
                        "created": result["created"]})
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # 审计失败不阻断开通（库已建，注册表已写）
    return {"ok": True, **result}


@router.get("/overview")
def overview(principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """总览页数据源：tasks 状态统计 + inbox 计数 + 健康 + realm 信息卡。"""
    conn = _connect_rw(_db_path())
    try:
        status_counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")}
        realm_row = conn.execute(
            "SELECT realm_id, realm_epoch FROM realm_state"
            " ORDER BY updated_at DESC LIMIT 1").fetchone() \
            if _table_exists(conn, "realm_state") else None
    finally:
        conn.close()
    from ledger import server_meta
    from ledger.api import inbox, health
    try:
        inbox_data = inbox()
        inbox_counts = inbox_data["counts"]
    except Exception as exc:
        inbox_counts = {"error": str(exc)}
    try:
        health_data = health()
    except Exception as exc:
        health_data = {"ok": False, "error": str(exc)}
    return {
        "generated_at": _bj(datetime.now(timezone.utc).isoformat()),
        "version": server_meta.meta(),
        "task_status_counts": status_counts,
        "inbox_counts": inbox_counts,
        "scheduler_health": health_data,
        "realm": {
            "realm_id": realm_row["realm_id"] if realm_row else "default",
            "realm_epoch": realm_row["realm_epoch"] if realm_row else 1,
            "manifest": None,  # ADR-REALM-v1 P0-1：signed manifest 预留展示位
        },
        "config": {
            "registry_url": os.environ.get(
                "LEDGER_REGISTRY_URL", "http://localhost:9400"),
            "ledger_api_port": os.environ.get("LEDGER_API_PORT", "8801"),
            "ledger_realm": os.environ.get("LEDGER_REALM", ""),
            "db_configured": bool(os.environ.get("LEDGER_DB")),
        },
    }

@router.get("/registry/bridges")
def registry_bridges(principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """主机目录代理：服务端代取注册表桥清单——绕开浏览器 CORS 与 realm 键不一致
    （FIX-REGISTRY-PROXY：页面直连 :9400 从 mac 浏览器不可达+无 CORS 头+realms/default 404 三连）"""
    import urllib.request
    registry = os.environ.get("LEDGER_REGISTRY_URL", "http://localhost:9400")
    realm = "realm-6b1f2a5e-8c4d-4f9e-9a7b-2d3c4e5f6a7b"
    try:
        from ledger.core import Ledger
        row = Ledger(_db_path()).conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        if row and row["realm_id"]:
            realm = row["realm_id"]
    except Exception:
        pass
    url = registry.rstrip("/") + "/api/v1/realms/" + realm + "/bridges"
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"注册表不可达: {e}")


@router.post("/bridge-install-token")
def bridge_install_token(
        body: BridgeInstallTokenBody,
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """DEPLOY-UX B 段：签发一次性桥安装 token（256-bit，只在响应回显一次）。

    不落库、不写审计正文、不进日志（铁律：token 类凭证不持久化）；仅作为
    install-bridge.sh 注册时 X-Install-Token 头的高熵随机配对记号。
    """
    _validate_bridge_id(body.bridge_id)
    if body.cli not in ("claude", "codex", "kimi"):
        raise HTTPException(status_code=400, detail="cli 只允许 claude/codex/kimi")
    install_token = secrets.token_urlsafe(32)
    return {
        "bridge_id": body.bridge_id,
        "cli": body.cli,
        "install_token": install_token,
        "token_hint": install_token[:6] + "…",
        "install_script_url": "/static/install-bridge.sh",
        "notice": "install_token 仅此一次回显，请立即复制进安装命令；服务端不保存。",
    }


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


@router.get("/grants")
def list_grants(principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """capability_grants 列表（token_hash 只显示掩码，不回显明文/哈希）。"""
    conn = _connect_rw(_db_path())
    try:
        items = _alive_grants(conn)
    finally:
        conn.close()
    for item in items:
        item.pop("token_hash", None)
    return {"count": len(items), "items": items}


class GrantBody(BaseModel):
    principal_id: str
    principal_type: str
    role: Optional[str] = None          # owner / operator / viewer 快捷签发
    capability: Optional[list[str]] = None
    ttl_days: Optional[float] = None
    token: Optional[str] = None         # 长期 token 明文（仅签发时返回掩码提示，不回显）


@router.post("/grants")
def create_grant_ep(body: GrantBody,
                    principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """签发 grant（幂等）：同 principal+capability 的存活 grant 直接返回既有。
    三角色快捷签发：body.role 优先于显式 capability 列表。"""
    from ledger import auth as ledger_auth
    caps = body.capability or []
    if body.role:
        if body.role not in ROLE_BUNDLES:
            raise HTTPException(status_code=400,
                                detail=f"非法 role: {body.role}"
                                       f"（须为 {'/'.join(ROLE_BUNDLES)}）")
        caps = ROLE_BUNDLES[body.role]
    if not caps:
        raise HTTPException(status_code=400,
                            detail="capability 为空（viewer 角色为只读模板，"
                                   "签发请至少给一个 capability 或指定非 viewer role）")
    conn = _connect_rw(_db_path())
    try:
        ledger_auth.migrate_up(conn)
        existing = _alive_grants(conn)
        for g in existing:
            if g["principal_id"] == body.principal_id \
                    and sorted(g["capability"]) == sorted(caps) and g["alive"]:
                return {"ok": True, "created": False, "grant": g}
        try:
            grant = ledger_auth.create_grant(
                conn, principal_id=body.principal_id,
                principal_type=body.principal_type, capability=caps,
                ttl_days=body.ttl_days, token=body.token)
        except ledger_auth.AuthError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"ok": True, "created": True,
                "grant": {"grant_id": grant["grant_id"],
                          "principal_id": grant["principal_id"],
                          "principal_type": grant["principal_type"],
                          "capability": grant["capability"],
                          "expires_at": _bj(grant["expires_at"]),
                          "token_masked": ("…" + body.token[-4:]
                                           if body.token else None)}}
    finally:
        conn.close()


@router.delete("/grants/{grant_id}")
def revoke_grant_ep(grant_id: str,
                    principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """吊销 grant（幂等：已吊销返回 ok）。"""
    from ledger import auth as ledger_auth
    conn = _connect_rw(_db_path())
    try:
        ledger_auth.migrate_up(conn)
        revoked = ledger_auth.revoke_grant(conn, grant_id)
        if not revoked:
            row = conn.execute("SELECT 1 FROM capability_grants"
                               " WHERE grant_id=?", (grant_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404,
                                    detail=f"grant 不存在: {grant_id}")
            return {"ok": True, "revoked": False, "already_revoked": True}
        return {"ok": True, "revoked": True}
    finally:
        conn.close()


# ---------- RC-07a：验收器 LLM 显式配置面 ----------

from ledger import verifier_config as _vc  # noqa: E402
from ledger.api import _connect  # noqa: E402  (只读端点复用 ro 连接)


class VerifierConfigBody(BaseModel):
    model_id: str
    gateway_url: Optional[str] = None
    concurrency_limit: Optional[int] = None
    timeout_s: Optional[int] = None
    per_call_budget_usd: Optional[float] = None
    daily_budget_usd: Optional[float] = None


def _layer_id(realm_id: str, scope: str, gate: str | None,
              risk_tier: str | None) -> str:
    parts = [realm_id, scope]
    if scope in ("gate", "tier"):
        parts.append(gate or "")
    if scope == "tier":
        parts.append(risk_tier or "")
    return ":".join(parts)


def _realm_cash_budget(conn: sqlite3.Connection) -> float | None:
    """打通 cash_budget 体系：取存活 grant constraints 里最小的现金预算。"""
    budgets = []
    for r in conn.execute("SELECT constraints_json FROM capability_grants"
                          " WHERE revoked_at IS NULL"):
        try:
            c = json.loads(r["constraints_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        v = c.get("cash_budget_usd")
        if isinstance(v, (int, float)) and v > 0:
            budgets.append(float(v))
    return min(budgets) if budgets else None


def _validate_budget(conn, body: VerifierConfigBody) -> None:
    """成本护栏：日累计预算超 realm cash_budget 档位 → 标红拒绝保存。"""
    if body.daily_budget_usd is None:
        return
    cash = _realm_cash_budget(conn)
    if cash is not None and body.daily_budget_usd > cash:
        raise HTTPException(
            status_code=400,
            detail=f"日累计预算 ${body.daily_budget_usd} 超出 realm"
                   f" cash_budget 档位 ${cash}（超预算档位拒绝保存）")


def _check_gate_tier(scope: str, gate: str | None, risk_tier: str | None):
    if scope not in _vc.SCOPES:
        raise HTTPException(status_code=400, detail=f"非法 scope: {scope}")
    if scope in ("gate", "tier"):
        if gate not in _vc.VERIFIER_GATES:
            raise HTTPException(status_code=400,
                                detail=f"非法 gate: {gate}"
                                       f"（须为 {'/'.join(_vc.VERIFIER_GATES)}）")
    if scope == "tier" and risk_tier not in _vc.RISK_TIERS:
        raise HTTPException(status_code=400,
                            detail=f"非法 risk_tier: {risk_tier}")


@router.get("/verifier/config")
def get_verifier_config(
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """当前生效配置三级展开（全局/gate/tier 各层 + 每层解析结果）。"""
    conn = _connect(_db_path())
    try:
        realm = _vc._realm_id()
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='verifier_llm_config'").fetchone() is not None
        layers = {"global": None, "gate": {}, "tier": {}}
        resolved = {}
        for gate in _vc.VERIFIER_GATES:
            resolved[gate] = {"global": _vc.resolve(conn, gate),
                              "tier": {t: _vc.resolve(conn, gate, t)
                                       for t in _vc.RISK_TIERS}}
        if has_table:
            rows = conn.execute(
                "SELECT * FROM verifier_llm_config WHERE realm_id=?"
                " ORDER BY scope, gate, risk_tier, version",
                (realm,)).fetchall()
        else:
            rows = []
        seen = set()
        for r in rows:
            key = (r["scope"], r["gate"], r["risk_tier"])
            if key in seen:
                continue
            seen.add(key)
            d = _vc._row_to_dict(r)
            if r["scope"] == "global":
                layers["global"] = d
            elif r["scope"] == "gate":
                layers["gate"].setdefault(r["gate"], d)
            else:
                layers["tier"].setdefault(
                    r["gate"], {})[r["risk_tier"]] = d
        return {"realm_id": realm, "layers": layers, "resolved": resolved}
    finally:
        conn.close()


@router.put("/verifier/config/global")
def put_verifier_global(body: VerifierConfigBody,
                        principal: dict = Depends(require_caps('admin.ops'))
                        ) -> dict:
    return _put_verifier_layer("global", None, None, body, principal)


@router.put("/verifier/config/gate/{gate}")
def put_verifier_gate(gate: str, body: VerifierConfigBody,
                      principal: dict = Depends(require_caps('admin.ops'))
                      ) -> dict:
    return _put_verifier_layer("gate", gate, None, body, principal)


@router.put("/verifier/config/tier/{gate}/{risk_tier}")
def put_verifier_tier(gate: str, risk_tier: str, body: VerifierConfigBody,
                      principal: dict = Depends(require_caps('admin.ops'))
                      ) -> dict:
    return _put_verifier_layer("tier", gate, risk_tier, body, principal)


def _put_verifier_layer(scope: str, gate: str | None, risk_tier: str | None,
                        body: VerifierConfigBody, principal: dict) -> dict:
    _check_gate_tier(scope, gate, risk_tier)
    conn = _connect_rw(_db_path())
    try:
        _vc.migrate_up(conn)
        _validate_budget(conn, body)
        try:
            diff = _vc.put_override(
                conn, scope, model_id=body.model_id,
                gateway_url=body.gateway_url,
                concurrency_limit=body.concurrency_limit,
                timeout_s=body.timeout_s,
                per_call_budget_usd=body.per_call_budget_usd,
                daily_budget_usd=body.daily_budget_usd,
                gate=gate, risk_tier=risk_tier,
                updated_by=principal.get("principal_id"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        layer_id = _layer_id(_vc._realm_id(), scope, gate, risk_tier)
        _vc.write_audit_event(conn, layer_id=layer_id,
                              event_type="verifier_config.updated",
                              old=diff["old"], new=diff["new"],
                              actor_id=principal.get("principal_id"))
        conn.commit()
        _vc.invalidate_resolve_cache()
        # Recovery Router 的本地降级缓存也必须同步失效（正式 resolver 通常
        # 已直接复用 _vc，但跨部署/旧进程不能遗留旧模型）。
        from ledger.recovery_llm_router import invalidate_config_cache
        invalidate_config_cache()
        return {"ok": True, "layer_id": layer_id,
                "old": diff["old"], "new": diff["new"]}
    finally:
        conn.close()


@router.delete("/verifier/config/global")
def delete_verifier_global(
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    return _delete_verifier_layer("global", None, None, principal)


@router.delete("/verifier/config/gate/{gate}")
def delete_verifier_gate(gate: str,
                         principal: dict = Depends(require_caps('admin.ops'))
                         ) -> dict:
    return _delete_verifier_layer("gate", gate, None, principal)


@router.delete("/verifier/config/tier/{gate}/{risk_tier}")
def delete_verifier_tier(gate: str, risk_tier: str,
                         principal: dict = Depends(require_caps('admin.ops'))
                         ) -> dict:
    return _delete_verifier_layer("tier", gate, risk_tier, principal)


def _delete_verifier_layer(scope: str, gate: str | None,
                           risk_tier: str | None, principal: dict) -> dict:
    _check_gate_tier(scope, gate, risk_tier)
    conn = _connect_rw(_db_path())
    try:
        _vc.migrate_up(conn)
        old = _vc.clear_override(conn, scope, gate, risk_tier)
        if old is None:
            return {"ok": True, "cleared": False}
        layer_id = _layer_id(_vc._realm_id(), scope, gate, risk_tier)
        _vc.write_audit_event(conn, layer_id=layer_id,
                              event_type="verifier_config.cleared",
                              old=old, new=None,
                              actor_id=principal.get("principal_id"))
        conn.commit()
        _vc.invalidate_resolve_cache()
        return {"ok": True, "cleared": True, "removed": old}
    finally:
        conn.close()


@router.get("/verifier/config/history")
def get_verifier_history(
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """变更历史（events aggregate_type='verifier_config'，含 diff）。"""
    conn = _connect(_db_path())
    try:
        rows = conn.execute(
            "SELECT event_id, aggregate_id, event_type, actor_id, occurred_at,"
            " payload_json FROM events WHERE aggregate_type='verifier_config'"
            " ORDER BY aggregate_version DESC LIMIT 200").fetchall()
        items = [{
            "event_id": r["event_id"], "layer_id": r["aggregate_id"],
            "event_type": r["event_type"], "actor_id": r["actor_id"],
            "occurred_at": r["occurred_at"],  # 已是北京时间（东八区）
            "payload": json.loads(r["payload_json"] or "{}"),
        } for r in rows]
        return {"count": len(items), "items": items}
    finally:
        conn.close()


# ---------- RC-13 B：CP-WEB 单一验收器配置契约（旧 /verifier/config 保留） ----------


class VerifierLlmBody(VerifierConfigBody):
    scope: str = "global"
    gate: str | None = None
    risk_tier: str | None = None


def _verifier_llm_read() -> dict:
    conn = _connect(_db_path())
    try:
        _vc.migrate_up(conn)
        realm = _vc._realm_id()
        rows = conn.execute(
            "SELECT * FROM verifier_llm_config WHERE realm_id=?"
            " ORDER BY version DESC", (realm,)).fetchall()
        layers = {"global": None, "gate": {}, "tier": {}}
        seen = set()
        for row in rows:
            key = (row["scope"], row["gate"], row["risk_tier"])
            if key in seen:
                continue
            seen.add(key)
            item = _vc._row_to_dict(row)
            if row["scope"] == "global":
                layers["global"] = item
            elif row["scope"] == "gate":
                layers["gate"][row["gate"]] = item
            else:
                layers["tier"].setdefault(row["gate"], {})[
                    row["risk_tier"]] = item
        resolved = {}
        for gate in _vc.VERIFIER_GATES:
            resolved[gate] = {"global": _vc.resolve(conn, gate),
                              "tiers": {t: _vc.resolve(conn, gate, t)
                                        for t in _vc.RISK_TIERS}}
        return {"realm_id": realm, "layers": layers, "resolved": resolved,
                "chain": [
                    {"scope": "builtin", "config": dict(_vc.BUILTIN_DEFAULT)},
                    {"scope": "global", "config": layers["global"]},
                    {"scope": "gate", "config": layers["gate"]},
                    {"scope": "tier", "config": layers["tier"]},
                ]}
    finally:
        conn.close()


def _verifier_llm_write(body: VerifierLlmBody, principal: dict) -> dict:
    _check_gate_tier(body.scope, body.gate, body.risk_tier)
    conn = _connect_rw(_db_path())
    try:
        _vc.migrate_up(conn)
        _validate_budget(conn, body)
        try:
            diff = _vc.put_override(
                conn, body.scope, model_id=body.model_id,
                gateway_url=body.gateway_url,
                concurrency_limit=body.concurrency_limit,
                timeout_s=body.timeout_s,
                per_call_budget_usd=body.per_call_budget_usd,
                daily_budget_usd=body.daily_budget_usd,
                gate=body.gate, risk_tier=body.risk_tier,
                updated_by=principal.get("principal_id"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        layer_id = _layer_id(_vc._realm_id(), body.scope, body.gate,
                             body.risk_tier)
        event_id = _vc.write_audit_event(
            conn, layer_id=layer_id, event_type="verifier_config.updated",
            old=diff["old"], new=diff["new"],
            actor_id=principal.get("principal_id"))
        conn.commit()
        _vc.invalidate_resolve_cache()
        from ledger.recovery_llm_router import invalidate_config_cache
        invalidate_config_cache()
        return {"ok": True, "layer_id": layer_id,
                "version": diff["new"]["version"], "audit_event_id": event_id,
                "config": diff["new"]}
    finally:
        conn.close()


def _get_verifier_llm_ep() -> dict:
    return _verifier_llm_read()


def _post_verifier_llm_ep(
        body: VerifierLlmBody,
        principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    return _verifier_llm_write(body, principal)


def _models_ep() -> dict:
    """验收器可选模型：实时从已配网关拉取模型目录（unwalled/zcode shim 免费窗轮换
    kimi-for-coding/glm-5.3-flash 等）——管理台下拉框数据源，避免手填错模型名"""
    import urllib.request
    gateway = os.environ.get("FREELLM_GATEWAY", "http://100.73.220.23:8390/v1").rstrip("/")
    try:
        from ledger import verifier_config as _vc
        r = _vc.resolve_cached(_db_path(), "g15_recovery_judge", None)
        g = getattr(r, "gateway_url", None)
        if g:
            gateway = g.rstrip("/")
    except Exception:
        pass
    key = os.environ.get("FREELLMAPI_API_KEY", "")
    req = urllib.request.Request(gateway + "/models",
                                 headers={"Authorization": "Bearer " + key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            d = json.loads(resp.read().decode())
        return {"models": [m.get("id") for m in d.get("data", []) if m.get("id")],
                "gateway": gateway}
    except Exception as e:
        return {"models": [], "gateway": gateway, "error": str(e)}


def _register_verifier_llm_endpoints(r: APIRouter) -> None:
    r.get("/verifier-llm/models", dependencies=[Depends(require_caps("admin.ops"))])(_models_ep)

    r.get("/verifier-llm", dependencies=[Depends(require_caps("admin.ops"))])(
        _get_verifier_llm_ep)
    r.post("/verifier-llm")(_post_verifier_llm_ep)


_register_verifier_llm_endpoints(router)
_register_verifier_llm_endpoints(ops_router)


@router.get("/models")
def get_model_catalog(
        gateway_url: Optional[str] = None,
        force: bool = False,
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """模型目录：从网关拉可用模型（300s 缓存；失败降级上次缓存标 stale）。"""
    return _vc.fetch_model_catalog(gateway_url=gateway_url, force=force)


# ---------- DEPLOY-UX C 段：服务端代跑桥安装（SSH 可达时的一键远程安装） ----------
#
# job 状态存进程级内存 dict（见 bridge_admin 注释）：重启即丢，前端按 404
# 回落到「复制命令手动执行」。install_token 只在签发响应与目标机命令里出现。


class BridgeInstallRemoteBody(BaseModel):
    bridge_id: str
    ssh_host: str
    os: str = "linux"
    cli: str = "claude"
    port: int = 9100
    endpoint: Optional[str] = None
    dry_run: bool = False

    @field_validator("bridge_id")
    @classmethod
    def _bridge_id_safe(cls, v: str) -> str:
        return _validate_bridge_id(v)

    @field_validator("cli")
    @classmethod
    def _cli_allowlist(cls, v: str) -> str:
        if v not in ("claude", "codex", "kimi"):
            raise ValueError("cli 只允许 claude/codex/kimi")
        return v

    @field_validator("os")
    @classmethod
    def _os_allowlist(cls, v: str) -> str:
        if v not in ("linux", "mac", "windows"):
            raise ValueError("os 只允许 linux/mac/windows")
        return v

    @field_validator("port")
    @classmethod
    def _port_range(cls, v: int) -> int:
        if not (1 <= v <= 65535):
            raise ValueError("port 须在 1-65535")
        return v


def _install_defaults(body: BridgeInstallRemoteBody) -> tuple[str, str, str]:
    """registry/realm/endpoint 的服务端默认（与向导 JS 同源逻辑）。"""
    registry = os.environ.get("LEDGER_REGISTRY_URL", "http://localhost:9400")
    realm = "realm-6b1f2a5e-8c4d-4f9e-9a7b-2d3c4e5f6a7b"
    try:
        from ledger.core import Ledger
        row = Ledger(_db_path()).conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        if row and row["realm_id"]:
            realm = row["realm_id"]
    except Exception:
        pass
    endpoint = body.endpoint or f"http://{body.ssh_host}:{body.port}"
    return registry, realm, endpoint


@router.post("/bridge-install-remote")
def bridge_install_remote(
        body: BridgeInstallRemoteBody,
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """服务端代跑桥安装：dry_run=true 只探测 SSH 可达性（白名单+握手）。

    非 dry_run 时：签发一次性 install_token（不落库/不落审计正文），经
    `ssh -o BatchMode=yes <ssh_host> <cmd>` 异步代跑安装，返回 job_id。
    ssh_host 双重白名单（字符集 + ~/.ssh/config Host 列表），注入一律 400。
    """
    if body.dry_run:
        return _bridge_call(_ba.remote_install_probe, body.ssh_host)
    registry, realm, endpoint = _install_defaults(body)
    install_token = secrets.token_urlsafe(32)
    result = _bridge_call(
        _ba.start_remote_install, body,
        actor=principal.get("principal_id") or "", db_path=_db_path(),
        install_token=install_token, registry=registry, realm=realm,
        script_url="/static/install-bridge.sh", endpoint=endpoint)
    # token 仅此一次随响应回显（供需要时人工核对）；服务端不保存明文。
    result["install_token"] = install_token
    result["token_hint"] = install_token[:6] + "…"
    return result


@router.get("/bridge-install-remote/{job_id}")
def bridge_install_remote_status(
        job_id: str,
        principal: dict = Depends(require_caps('admin.ops'))) -> dict:
    """回报代装 job：{status, tail(≤2KB), bridge_online}；token 永不出现。"""
    return _bridge_call(_ba.get_remote_install, job_id)
