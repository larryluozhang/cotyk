"""凭证控制面 B 期 HTTP 端点（2026-12-04 owner 立项）。

- 管理面（global_admin_only("admin.ops")，写操作记 audit）：
  GET    /api/v1/admin/llm-credentials
  POST   /api/v1/admin/llm-credentials
  PUT    /api/v1/admin/llm-credentials/{cred_id}
  DELETE /api/v1/admin/llm-credentials/{cred_id}
  POST   /api/v1/admin/llm-credentials/{cred_id}/grants
  GET    /api/v1/admin/llm-credentials/{cred_id}/grants
  POST   /api/v1/admin/llm-credentials/{cred_id}/probe
- 桥拉取（桥短 token 认证，复用 bridge_capability_auth 白名单）：
  GET /api/v1/bridges/{route}/llm-credentials
  仅返回授权给该 route 且 enabled 的凭证，解密后返回明文（桥必须
  用于注入 CLI；日志绝不打印 body）。

安全铁律：凭证明文只出现在桥拉取响应体；其他端点/日志/审计一律不得
出现（token 只回 configured:true + 末四位）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ledger import llm_credentials as lc
from ledger.api import (_connect_rw, _db_path, _request_realm_binding,
                       global_admin_only)
from ledger.bridge_tokens_api import bridge_capability_auth

log = logging.getLogger("ledger.llm_credentials_api")

router = APIRouter(prefix="/api/v1",
                   dependencies=[Depends(global_admin_only("admin.ops"))])

# 桥拉取端点用独立 router（桥 token 认证路径不挂 admin fence）；
# 认证依赖在端点内显式，scope 校验 cred.read。
bridge_router = APIRouter(prefix="/api/v1")


# ---------- 桥感知认证：桥短 token 需 cred.read scope ----------

async def _bridge_cred_read_auth(request: Request) -> dict:
    """桥凭证拉取认证：复用 bridge_capability_auth（桥短 token 验证 +
    jti 一次性），scope 校验在端点内做（scope 缺失=401 显式文案）。"""
    return await bridge_capability_auth(request,
                                        needed_capability="cred.read")


# ---------- 管理面请求体 ----------

class CredentialCreateBody(BaseModel):
    name: str
    backend: str
    base_url: str
    auth_token: str
    models: list[str]
    provider_key: str | None = None
    extra: dict | None = None


class CredentialUpdateBody(BaseModel):
    name: str | None = None
    base_url: str | None = None
    auth_token: str | None = None
    models: list[str] | None = None
    provider_key: str | None = None
    extra: dict | None = None


class CredentialGrantBody(BaseModel):
    bridge_id: str
    decision: str = "allow"


class ProbeResponse(BaseModel):
    ok: bool
    status: int
    detail: str


# ---------- 辅助 ----------

def _audit(conn, event_type: str, cred_id: str, payload: dict,
           actor: str) -> None:
    """审计：payload 绝不含 token（调用方纪律）；失败不放大为 500。"""
    lc.audit_log_event(conn, event_type, cred_id, payload, actor=actor)


def _open_realm_db(realm_id: str) -> str:
    """按 realm_id 选库：default realm → 服务当前库 _db_path()；其余
    按注册表名解析（未注册拒绝）。"""
    from ledger.realm_db import RealmContextError, from_env as router_from_env
    if realm_id in ("default",):
        return _db_path()
    router = router_from_env()
    if not router.is_registered(realm_id):
        raise HTTPException(status_code=404,
                            detail=f"realm 未注册: {realm_id}")
    try:
        return str(router.resolve({"realm_id": realm_id}))
    except RealmContextError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _effective_realm_id() -> str:
    """凭证归属 realm：请求绑定 realm（realm 隔离 fence）；未绑定
    （auth-disabled/owner 全局管理面）落 default realm 行。"""
    binding = _request_realm_binding.get()
    return binding.get("realm_id") if binding else "default"


def _cred_id_from_path(cred_id: str) -> str:
    if not cred_id or len(cred_id) > 64:
        raise HTTPException(status_code=400, detail="非法 cred_id")
    return cred_id


# ---------- 管理面端点 ----------

@router.get("/admin/llm-credentials")
def list_credentials(principal: dict = Depends(global_admin_only("admin.ops")),
                     realm_id: str | None = None) -> dict:
    """凭证列表（token 只回 configured + 末四位，永不回明文）。

    realm_id 可选——管理台跨 realm 总览；指定 realm 时按注册表选库，
    只列该 realm 行。未指定时服务当前库（default 或请求绑定 realm）。
    """
    db_path = _db_path()
    if realm_id:
        db_path = _open_realm_db(realm_id)
    conn = _connect_rw(db_path)
    try:
        items = lc.list_credentials(conn, realm_id=realm_id)
        return {"items": items, "count": len(items)}
    finally:
        conn.close()


@router.post("/admin/llm-credentials")
def create_credential(body: CredentialCreateBody,
                      principal: dict = Depends(global_admin_only("admin.ops"))
                      ) -> dict:
    """新建凭证（token 真加密落库；审计不含 token 明文）。"""
    conn = _connect_rw(_db_path())
    actor = principal.get("principal_id") or ""
    try:
        result = lc.create_credential(
            conn, name=body.name, backend=body.backend,
            base_url=body.base_url, auth_token=body.auth_token,
            models=body.models, provider_key=body.provider_key,
            extra=body.extra,
            realm_id=_effective_realm_id(),
            actor=actor)
        audit = result.pop("_audit")
        _audit(conn, "LLM_CREDENTIAL_CREATED", audit.pop("cred_id"), audit,
               actor)
        conn.commit()
        return result
    except lc.CredentialError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail=exc.message) from exc
    finally:
        conn.close()


@router.put("/admin/llm-credentials/{cred_id}")
def update_credential(cred_id: str, body: CredentialUpdateBody,
                      principal: dict = Depends(global_admin_only("admin.ops"))
                      ) -> dict:
    """更新凭证（token 留空=不改原值）。"""
    conn = _connect_rw(_db_path())
    actor = principal.get("principal_id") or ""
    try:
        cred_id = _cred_id_from_path(cred_id)
        result = lc.update_credential(
            conn, cred_id, name=body.name, base_url=body.base_url,
            auth_token=body.auth_token, models=body.models,
            provider_key=body.provider_key, extra=body.extra, actor=actor)
        audit = result.pop("_audit")
        cred_id = audit.pop("cred_id")
        _audit(conn, "LLM_CREDENTIAL_UPDATED", cred_id, audit, actor)
        conn.commit()
        return result
    except lc.CredentialError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail=exc.message) from exc
    finally:
        conn.close()


@router.delete("/admin/llm-credentials/{cred_id}")
def disable_credential(cred_id: str,
                       principal: dict = Depends(global_admin_only("admin.ops"))
                       ) -> dict:
    """软删（enabled=0）：凭证行保留，桥拉取/列表按 enabled 过滤。"""
    conn = _connect_rw(_db_path())
    actor = principal.get("principal_id") or ""
    try:
        cred_id = _cred_id_from_path(cred_id)
        result = lc.disable_credential(conn, cred_id, actor=actor)
        audit = result.pop("_audit")
        cred_id = audit.pop("cred_id")
        _audit(conn, "LLM_CREDENTIAL_DELETED", cred_id, audit, actor)
        conn.commit()
        return {"ok": True, "cred_id": cred_id}
    except lc.CredentialError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail=exc.message) from exc
    finally:
        conn.close()


@router.post("/admin/llm-credentials/{cred_id}/grants")
def set_credential_grant(cred_id: str, body: CredentialGrantBody,
                         principal: dict = Depends(
                             global_admin_only("admin.ops"))) -> dict:
    """精确授权到桥（decision allow/deny）。"""
    conn = _connect_rw(_db_path())
    actor = principal.get("principal_id") or ""
    try:
        cred_id = _cred_id_from_path(cred_id)
        result = lc.set_grant(conn, cred_id, body.bridge_id,
                              body.decision, actor=actor)
        audit = result.pop("_audit")
        cred_id = audit.pop("cred_id")
        _audit(conn, "LLM_CREDENTIAL_GRANT_SET", cred_id, audit, actor)
        conn.commit()
        return {"ok": True, "cred_id": cred_id,
                "bridge_id": body.bridge_id, "decision": body.decision}
    except lc.CredentialError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail=exc.message) from exc
    finally:
        conn.close()


@router.get("/admin/llm-credentials/{cred_id}/grants")
def list_credential_grants(cred_id: str,
                           principal: dict = Depends(
                               global_admin_only("admin.ops"))) -> dict:
    """凭证的桥授权列表。"""
    conn = _connect_rw(_db_path())
    try:
        cred_id = _cred_id_from_path(cred_id)
        grants = lc.list_grants(conn, cred_id)
        return {"cred_id": cred_id, "grants": grants,
                "count": len(grants)}
    finally:
        conn.close()


@router.post("/admin/llm-credentials/{cred_id}/probe")
def probe_credential(cred_id: str,
                     principal: dict = Depends(
                         global_admin_only("admin.ops"))) -> dict:
    """连通性探测：用该 url+token 做最小模型清单探测（测试连接按钮）。"""
    conn = _connect_rw(_db_path())
    actor = principal.get("principal_id") or ""
    try:
        cred_id = _cred_id_from_path(cred_id)
        result = lc.probe_credential(conn, cred_id)
        _audit(conn, "LLM_CREDENTIAL_PROBED", cred_id,
               {"status": result.get("status"),
                "ok": bool(result.get("ok")), "actor": actor}, actor)
        conn.commit()
        return result
    except lc.CredentialError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail=exc.message) from exc
    finally:
        conn.close()


# ---------- 桥拉取端点（唯一明文出口） ----------

@bridge_router.get("/bridges/{route}/llm-credentials")
def bridge_credentials(route: str,
                       principal: dict = Depends(_bridge_cred_read_auth)
                       ) -> dict:
    """桥按授权拉取凭证：仅 enabled + 显式 allow 该桥的凭证，解密后
    返回明文（桥必须用于注入 CLI；日志绝不打印 body）。

    鉴权：桥短 token（复用 bridge_capability_auth），scope 需含
    cred.read；自上报硬闸：token 绑定桥 == 路径 route（桥只能拉取本桥
    授权）。deny 与未授权均排除（fail closed）。
    """
    kind = principal.get("token_kind")
    if kind != "bridge_capability":
        # 桥拉取只认桥凭证（桥短 token）；dispatcher/账本 capability
        # token 走通用认证放行但非桥身份，route 无从对账——401。
        raise HTTPException(
            status_code=401,
            detail="桥凭证拉取需持桥短期 token（token:refresh 签发，"
                   "missing scope: cred.read）")
    if principal.get("bridge_id") != route:
        raise HTTPException(
            status_code=403,
            detail=f"桥凭证拉取硬闸：token 绑定桥 "
                   f"{principal.get('bridge_id')}，路径 route {route} 不符"
                   f"（桥只能拉取本桥授权）")
    conn = _connect_rw(_db_path())
    try:
        creds = lc.credentials_for_bridge(conn, route)
        # 审计只记桥+条数（绝不记 token/body）；拉取是高频读，审计
        # 按桥聚合计数，payload 不含任何凭证内容。
        _audit(conn, "LLM_CREDENTIAL_PULLED", route,
               {"bridge_id": route, "count": len(creds),
                "actor": principal.get("principal_id") or route},
               actor=principal.get("principal_id") or route)
        conn.commit()
        return {"items": creds, "count": len(creds)}
    finally:
        conn.close()
