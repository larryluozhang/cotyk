"""ADR-DEVICE-ENROLLMENT-001：统一设备入网协议 HTTP API。

路由（挂在 /api/v1/pairing，与 api.router 同级、独立模块便于单测）：
- POST /sessions   创建配对会话（admin.ops；或已入网 client 凭证代发——
                   scope 限制：只能发自己 realm 的 client 码，躺沙发发码）
- POST /redeem     兑换（无鉴权，配对码即凭证；过期 410 / 复用 409）
- GET  /manifest   兑换后凭设备凭证拉取入网清单
- POST /revoke     撤销（admin.ops）
- GET  /sessions   列表（admin.ops，管理台数据源）

安全铁律：配对码 sha256 落库；兑换即失效；过期自动清理（cleanup_expired）；
发起/兑换/撤销全落审计事件（aggregate_type='pairing'）。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from ledger import pairing as _pairing
from ledger.api import (_authenticate, _bj, _connect_rw, _db_path,
                        _realm_fence_dep, _request_realm_id, require_caps)

router = APIRouter(prefix="/api/v1/pairing",
                   dependencies=[Depends(_realm_fence_dep)])


class PairingSessionBody(BaseModel):
    realm_id: str
    target_role: str = "client"           # client | bridge
    visible_hosts: list[str] = Field(default_factory=list)
    ttl_seconds: int = _pairing.DEFAULT_TTL_SECONDS
    max_uses: int = 1


class PairingRevokeBody(BaseModel):
    session_id: str


def _ledger_base_url() -> str:
    """qr_payload.server.base_url：服务端对外地址（部署注入，弱信息）。"""
    import os
    return os.environ.get("LEDGER_PUBLIC_URL") \
        or os.environ.get("LEDGER_URL") or ""


def _caller_realm_id(principal: dict) -> str:
    """调用方 realm 真源。

    已入网 client 设备凭证：grant 落 auth.DEFAULT_REALM_ID（M0 冻结常量），
    其 realm 即 default realm；代发 scope 限定该 realm。其余走 token 绑定
    选库后的 _request_realm_id()。
    """
    if _is_enrolled_client(principal):
        from ledger import auth as _la
        return _la.DEFAULT_REALM_ID
    try:
        return _request_realm_id()
    except Exception:
        return principal.get("realm_id") or "default"


def _is_enrolled_client(principal: dict) -> bool:
    """已入网 client 设备凭证（pairing 签发的 service grant）。

    静态 token 经 map_static_token_context 后 principal_id 统一改写为
    legacy_bridge，原 principal 保留在 origin_principal——两处都要查。
    """
    pid = principal.get("principal_id") or ""
    origin = principal.get("origin_principal") or ""
    return (pid.startswith("device:client:")
            or origin.startswith("device:client:")) \
        and principal.get("token_kind") == "dispatcher"


def _audit(conn, *, event_type: str, session_id: str, actor: str,
           payload: dict) -> None:
    try:
        _pairing.audit(conn, event_type=event_type, session_id=session_id,
                       actor=actor, payload=payload)
        conn.commit()
    except Exception:
        pass  # 审计失败不阻断主流程（配对已落库）


@router.post("/sessions")
def create_pairing_session(
        body: PairingSessionBody,
        principal: dict = Depends(_authenticate)) -> dict:
    """创建配对会话。admin.ops 全量；已入网 client 凭证代发（限自己 realm
    的 client 码）。"""
    is_admin = principal.get("principal_id") == "auth-disabled" \
        or principal.get("token_kind") == "dispatcher" \
        and not _is_enrolled_client(principal) \
        or "admin.ops" in (principal.get("capabilities") or [])
    enrolled_client = _is_enrolled_client(principal)

    caller_realm = _caller_realm_id(principal)
    if enrolled_client and not is_admin:
        # 代发 scope：只能发自己 realm 的 client 码
        if body.target_role != "client":
            raise HTTPException(status_code=403,
                                detail="已入网 client 只能代发 client 码")
        if body.realm_id != caller_realm:
            raise HTTPException(status_code=403,
                                detail="跨 realm 代发拒绝（只能发自己 realm）")
        created_via = "client_delegate"
    elif is_admin:
        created_via = "admin"
    else:
        raise HTTPException(status_code=403,
                            detail="需要 admin.ops 或已入网 client 凭证")

    conn = _connect_rw(_db_path())
    try:
        try:
            result = _pairing.create_session(
                conn, realm_id=body.realm_id, target_role=body.target_role,
                visible_hosts=body.visible_hosts,
                ttl_seconds=body.ttl_seconds, max_uses=body.max_uses,
                created_by=principal.get("principal_id") or "",
                created_via=created_via,
                ledger_base_url=_ledger_base_url())
        except _pairing.PairingError as exc:
            raise HTTPException(status_code=exc.code, detail=exc.detail)
        _audit(conn, event_type="pairing.session_created",
               session_id=result["session_id"],
               actor=principal.get("principal_id") or "",
               payload={"realm_id": body.realm_id,
                        "target_role": body.target_role,
                        "visible_hosts": body.visible_hosts,
                        "ttl_seconds": result["ttl_seconds"],
                        "max_uses": body.max_uses,
                        "created_via": created_via})
        result["expires_at_bjt"] = _bj(result["expires_at"])
        return result
    finally:
        conn.close()


@router.post("/redeem")
def redeem_pairing_session(body: dict) -> dict:
    """兑换（无鉴权，配对码即凭证）：签发设备凭证 + 标记已用。"""
    # short_code 为安卓端 1.1.18 实际发送的字段名（两端并行开发契约错位
    # 实证：app 发 short_code 服务端只认 pairing_code → 兑换 400）
    code = ((body or {}).get("pairing_code") or (body or {}).get("code")
            or (body or {}).get("short_code") or "")
    if not code:
        raise HTTPException(status_code=400, detail="缺少 pairing_code")
    conn = _connect_rw(_db_path())
    try:
        try:
            result = _pairing.redeem(conn, code,
                                     ledger_base_url=_ledger_base_url())
        except _pairing.PairingError as exc:
            raise HTTPException(status_code=exc.code, detail=exc.detail)
        _audit(conn, event_type="pairing.redeemed",
               session_id=result["session_id"],
               actor=result["device_principal"],
               payload={"realm_id": result["realm_id"],
                        "target_role": result["target_role"]})
        return result
    finally:
        conn.close()


@router.get("/manifest")
def pairing_manifest(code: str,
                     authorization: Optional[str] = Header(None)) -> dict:
    """兑换后凭设备凭证拉取（Bearer device_token 或 ?device_token=）。"""
    device_token = None
    if authorization and authorization.lower().startswith("bearer "):
        device_token = authorization[7:].strip()
    conn = _connect_rw(_db_path())
    try:
        try:
            return _pairing.manifest(conn, code, device_token=device_token)
        except _pairing.PairingError as exc:
            raise HTTPException(status_code=exc.code, detail=exc.detail)
    finally:
        conn.close()


@router.post("/revoke")
def revoke_pairing_session(
        body: PairingRevokeBody,
        principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    conn = _connect_rw(_db_path())
    try:
        revoked = _pairing.revoke(conn, body.session_id)
        if not revoked:
            raise HTTPException(status_code=404,
                                detail=f"会话不存在或已撤销: {body.session_id}")
        _audit(conn, event_type="pairing.revoked", session_id=body.session_id,
               actor=principal.get("principal_id") or "", payload={})
        return {"ok": True, "revoked": True}
    finally:
        conn.close()


@router.get("/available-hosts")
def list_available_hosts(
        principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    """管理台配对表单「可见主机」勾选数据源：runner.json 配置的全部 route。

    只读、纯配置（不打桥心跳，毫秒级），供多选框渲染；数据同源于
    GET /api/v1/admin/bridges，免心跳开销。
    """
    from ledger import bridge_admin as _ba
    try:
        cfg = _ba.load_config()
    except _ba.BridgeAdminError as exc:
        raise HTTPException(status_code=exc.status_code,
                            detail={"code": exc.code, "message": exc.message})
    hosts = []
    for key, entry in sorted(cfg["bridges"].items()):
        if not isinstance(entry, dict):
            continue
        route = _ba.route_for(key)
        hosts.append({"route": route,
                      "backend": route.partition(":")[2],
                      "name": entry.get("base") or route})
    return {"count": len(hosts), "items": hosts,
            "generated_at": _bj(_pairing._iso(_pairing._now()))}


@router.get("/sessions")
def list_pairing_sessions(
        realm_id: Optional[str] = None,
        principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    conn = _connect_rw(_db_path())
    try:
        items = _pairing.list_sessions(conn, realm_id=realm_id)
        return {"count": len(items), "items": items,
                "generated_at": _bj(_pairing._iso(_pairing._now()))}
    finally:
        conn.close()
