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
                        _default_realm_db_path, _realm_fence_dep,
                        _request_realm_id, bound_realm_id, require_caps)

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

    realm 绑定 token：绑定 realm 即真源（服务端事实，2026-11-29 V1 事故
    修复——此前 realm dispatcher 被当全量 admin，_request_realm_id() 读
    的是选库后库内 realm_state，绑定 token 场景与绑定 realm 一致，但
    is_admin 判定放错了权）。已入网 client 设备凭证：grant 落
    auth.DEFAULT_REALM_ID（M0 冻结常量），其 realm 即 default realm；
    代发 scope 限定该 realm。其余走 token 绑定选库后的
    _request_realm_id()。
    """
    bound = bound_realm_id()
    if bound is not None:
        return bound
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
    的 client 码）。

    2026-11-29 V1 事故修复：realm 绑定 token（realm_token_bindings 在册，
    含 realm dispatcher）不再是全量 admin——视同 realm-scoped，只能创建
    本 realm 的配对码（body.realm_id != 绑定 realm → 403）。仅未绑定的
    根 dispatcher / auth-disabled / admin.ops capability token 才算全量
    admin。判定依据=服务端绑定事实，不看 token 前缀、不看客户端 header。
    """
    bound = bound_realm_id()
    enrolled_client = _is_enrolled_client(principal)
    if bound is not None and not enrolled_client:
        # realm 绑定 token（含 realm dispatcher）：realm-scoped admin，
        # 仅可为本 realm 发码（bridge/client 均可，scope 收在 realm 边界）
        is_admin = False
        realm_scoped = True
    else:
        is_admin = principal.get("principal_id") == "auth-disabled" \
            or principal.get("token_kind") == "dispatcher" \
            and not enrolled_client \
            or "admin.ops" in (principal.get("capabilities") or [])
        realm_scoped = False

    caller_realm = _caller_realm_id(principal)
    if realm_scoped:
        if body.realm_id != caller_realm:
            raise HTTPException(
                status_code=403,
                detail="跨 realm 建码拒绝：realm 绑定 token 只能创建本 "
                       f"realm（{caller_realm}）的配对码")
        created_via = "admin"
    elif enrolled_client and not is_admin:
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


def _request_base(request: Request) -> str:
    """客户端实际到达地址（scheme://Host）——LAN 客户端拿到 LAN 账本地址、
    tailscale 客户端拿到 tailscale 地址（X5 纯 LAN 测试机实证：env 全局
    LEDGER_PUBLIC_URL 下发 tailscale 地址，无 tailscale 设备配对即死）。

    loopback Host 一律拒绝（返回 "" 回落 env）：客户端经本地转发/隧道
    （adb forward、ssh -L、tailscale 转发等）连入时 Host 为 127.0.0.1/
    localhost，若派生给客户端，bridge-proxy 会打向客户端本机即死
    （2026-12-06 mi-9 配对 family realm 实证：Host=127.0.0.1 →
    ledger_url=127.0.0.1 → bridge-proxy Failed to connect /127.0.0.1:9300）。
    Host 缺失或为 loopback 才回落 env。"""
    if request is None:  # 直调/测试路径无请求对象
        return ""
    host = request.headers.get("host") or ""
    if host:
        h = host.strip().lower()
        # loopback/未指定地址一律拒绝：127/8、localhost、::1（含 [::1]）、0.0.0.0
        if not (h.startswith("127.") or h.startswith("localhost")
                or h.startswith("::1") or h.startswith("[::1]")
                or h.startswith("0.0.0.0")):
            return f"{request.url.scheme}://{host}"
    return ""


def _connect_code_realm_db(code: str):
    """按配对码定位其所在 realm 库（2026-11-30 跨 realm 兑换 404 根治）。

    背景：配对路由的 fence 依赖会用调用方 token 绑定选库——已入网设备
    （持 family 等非 default realm token）再配对时，redeem/manifest 被查
    到绑定 realm 库，而配对码按创建方绑定库落库（owner admin 在 default），
    于是 404「配对码不存在」（X1 实测：app 自动带 family token，curl 不带
    则 200）。配对码即凭证的端点必须按码找库，与调用方绑定无关。

    顺序：default 库优先（当前全部配对会话的实际落点），再遍历
    realms/*/task-ledger.db。命中即返回该库连接（调用方负责 close）；
    全部未命中返回 default 库连接（由 _find_by_code 抛 404，语义不变）。
    """
    import glob as _glob
    import os as _os
    # default 库以 LEDGER_DB 为准（与 _db_path() 无绑定时同源，测试可注
    # 临时库）；realms 目录取其同级（生产 data/realms/*，测试 tmp/realms/*）。
    default_db = _os.environ.get("LEDGER_DB") or _default_realm_db_path()
    candidates = [default_db]
    candidates += sorted(_glob.glob(_os.path.join(
        _os.path.dirname(default_db), "realms", "*", "task-ledger.db")))
    for path in candidates:
        try:
            conn = _connect_rw(path)
        except Exception:
            continue
        try:
            row = conn.execute(
                "SELECT 1 FROM pairing_sessions WHERE code_hash=?",
                (_pairing._hash_code(code.strip()),)).fetchone()
        except Exception:
            row = None
        if row is not None:
            return conn
        conn.close()
    return _connect_rw(_default_realm_db_path())



@router.post("/redeem")
def redeem_pairing_session(body: dict, request: Request = None) -> dict:
    """兑换（无鉴权，配对码即凭证）：签发设备凭证 + 标记已用。"""
    # short_code 为安卓端 1.1.18 实际发送的字段名（两端并行开发契约错位
    # 实证：app 发 short_code 服务端只认 pairing_code → 兑换 400）
    code = ((body or {}).get("pairing_code") or (body or {}).get("code")
            or (body or {}).get("short_code") or "")
    if not code:
        raise HTTPException(status_code=400, detail="缺少 pairing_code")
    # 按码选库（不用 _db_path()——调用方 token 绑定会把 family 码错查到
    # family 库致 404，见 _connect_code_realm_db 注释）
    conn = _connect_code_realm_db(code)
    try:
        try:
            result = _pairing.redeem(
                conn, code,
                ledger_base_url=(_request_base(request)
                                 or _ledger_base_url()))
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
                     authorization: Optional[str] = Header(None),
                     request: Request = None) -> dict:
    """兑换后凭设备凭证拉取（Bearer device_token 或 ?device_token=）。
    ledger_url 按请求到达地址派生（LAN 客户端得 LAN、tailscale 得 tailscale）。"""
    device_token = None
    if authorization and authorization.lower().startswith("bearer "):
        device_token = authorization[7:].strip()
    # 按码选库（同 redeem：manifest 也可能带旧 realm token）
    conn = _connect_code_realm_db(code)
    try:
        try:
            return _pairing.manifest(conn, code, device_token=device_token,
                                     ledger_base_url=(_request_base(request)
                                                      or _ledger_base_url()))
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
        principal: dict = Depends(_authenticate)) -> dict:
    """管理台配对表单「可见主机」勾选数据源：runner.json 配置的全部 route。

    只读、纯配置（不打桥心跳，毫秒级），供多选框渲染；数据同源于
    GET /api/v1/admin/bridges，免心跳开销。

    M4 realm 归属：realm 可见桥集合 = bridge_registry.realm_id 等于本
    realm 的桥（服务端事实，迁移脚本按 host 前缀规则+人工确认清单回填）；
    realm 绑定 token 只见本 realm 桥（family token 只见 x1:*），未绑定
    token（根 dispatcher/auth-disabled/admin.ops capability）全量。
    注册表无 realm_id 记录/查询失败时 fail closed 回退 M5 补偿闸口径
    （历史配对 visible_hosts 并集，空集兜底）——绝不把全量目录泄给
    realm token。

    ADR-REALM-v1 M5：realm 绑定 token 持本 realm 能力（pairing.create
    等）即可读本 realm 可见桥（配对建码的数据源），无需 admin.ops——
    全量目录只对未绑定 token（根 dispatcher/admin.ops capability）
    开放。
    """
    if principal.get("principal_id") != "auth-disabled" \
            and bound_realm_id() is None \
            and "admin.ops" not in (principal.get("capabilities") or []):
        raise HTTPException(status_code=403,
                            detail="token 缺少 capability: admin.ops")
    from ledger import bridge_admin as _ba
    caller_realm = bound_realm_id()
    registry_routes: set[str] | None = None
    if caller_realm is not None:
        registry_routes = _realm_registry_routes(caller_realm)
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
        if registry_routes is not None and route not in registry_routes:
            continue
        hosts.append({"route": route,
                      "backend": route.partition(":")[2],
                      "name": entry.get("base") or route})
    return {"count": len(hosts), "items": hosts,
            "generated_at": _bj(_pairing._iso(_pairing._now()))}


def _realm_registry_routes(realm_id: str) -> set[str]:
    """M4：bridge_registry.realm_id 过滤（available-hosts 数据源）。

    注册表可用且有归属记录 → 精确集合（family → x1:* 两桥）；注册表
    不可用/无任何归属记录（未跑 M4 迁移的老部署）→ 回退 M5 补偿闸的
    历史配对并集口径；两者都失败 → 空集（fail closed）。
    """
    try:
        from ledger import bridge_registry as _br
        conn = _connect_rw(_default_realm_db_path())
        try:
            _br.ensure_schema(conn)
            rows = _br.bridges_for_realm(conn, realm_id)
            if rows or _br.list_bridges(conn):
                return {b["bridge_id"] for b in rows}
        finally:
            conn.close()
    except Exception:
        pass
    return _realm_visible_routes(realm_id)


def _realm_visible_routes(realm_id: str) -> set[str]:
    """realm 可见桥 route 集合：default realm 库 pairing_sessions 中本
    realm 全部会话 visible_hosts 的并集（owner 勾选事实的服务端记录；
    已撤销会话同样计入——桥对该 realm 的可见性不因单个配对码撤销而
    消失）。查询失败 → 空集（fail closed）。"""
    import json as _json
    try:
        conn = _connect_rw(_default_realm_db_path())
        try:
            _pairing.migrate_up(conn)
            rows = conn.execute(
                "SELECT visible_hosts FROM pairing_sessions"
                " WHERE realm_id=?", (realm_id,)).fetchall()
        finally:
            conn.close()
    except Exception:
        return set()
    routes = set()
    for row in rows:
        try:
            routes.update(str(h) for h in
                          _json.loads(row["visible_hosts"] or "[]"))
        except Exception:
            continue
    return routes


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
