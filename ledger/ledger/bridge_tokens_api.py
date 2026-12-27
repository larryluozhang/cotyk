"""ADR-REALM-v1 M4：桥短期 capability token 签发 + 控制面桥代理。

两件事（合同 §1/§3）：

1. POST /api/v1/bridges/{route}/token:refresh
   桥用当前凭证（legacy 静态 token 或上一枚短 token）换取短期 Ed25519
   capability token（复用 CP-AUTH-01 issue_capability_token 签名身份：
   TTL 15min、jti 去重、账本签名；能力白名单仅 bridge.heartbeat /
   session.report / artifact.submit / worker.control——明确不含
   task.dispatch / grant.manage / admin.ops）。
   轮换协议：旧静态 token 与新短期 token 并存窗口（签发新→桥切换→
   审计旧 token 调用归零→吊销旧），bridge_registry.token_mode /
   token_rotation_state 记轮换状态，支持逐桥灰度。

2. POST /api/v1/bridge-proxy/{route}/{path:path}
   控制面代理端点（ChatGPT 方案A）：client token 鉴权 + realm/桥可见性
   校验 → 服务端持桥凭证转发——app 经此访问桥，桥凭证不出服务端，
   manifest 因此不再下发任何桥长期 token。

安全铁律：
- token:refresh 只认桥自身凭证（静态 token 匹配该桥 token_file 内容，
  或有效桥短 token），绝不接受 client/owner token 代刷——桥凭证轮换
  是桥自己的动作；
- bridge-proxy 路径白名单（session 读/heartbeat/工件提交等桥只读+上报
  面），绝不转发管理面路径；目标桥必须在请求方 realm 可见集内；
- 转发持桥凭证在服务端完成，响应剥离任何 token 字段。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ledger.api import (_authenticate, _bj, _connect_rw, _db_path,
                        _default_realm_db_path, _realm_fence_dep,
                        bound_realm_id, require_caps)

log = logging.getLogger("ledger.bridge_tokens_api")

router = APIRouter(prefix="/api/v1",
                   dependencies=[Depends(_realm_fence_dep)])

# 桥短 token 可自助刷新（持有效桥凭证即可，无需 admin.ops）
_BRIDGE_SELF_SERVICE = "bridge"


# ---------- 桥感知认证依赖（供桥自上报端点复用） ----------

async def bridge_capability_auth(request: Request,
                                 needed_capability: str = "") -> dict:
    """桥感知认证：先走通用 _authenticate（dispatcher/owner/账本
    capability token 路径行为不变）；401 时回落桥短期 capability token
    校验（verify_bridge_capability_token，aud=cotyk-bridge 独立
    audience，账本 audience token 无法冒充）。

    返回 principal dict：
    - 通用路径原样返回（token_kind=dispatcher/capability 等）；
    - 桥回落路径返回 token_kind='bridge_capability' + bridge_id
      （自上报硬闸由调用方按路径参数比对）。

    needed_capability 仅作用于桥回落路径（通用路径的 scope 语义由各
    端点自己的 require_caps 把守，本依赖不越权加闸）。
    """
    from ledger import auth as _la
    from ledger.api import _authenticate
    authorization = request.headers.get("authorization")
    try:
        return await _authenticate(authorization)
    except HTTPException as exc:
        if exc.status_code != 401 or not authorization \
                or not authorization.lower().startswith("bearer "):
            raise
        token = authorization[7:].strip()
    # 桥回落：桥 grant 落 default realm 库（与 _ensure_bridge_grant 的
    # _registry_conn 同一事实源），与 _db_path 请求级选库解耦。
    conn = _connect_rw(_default_realm_db_path())
    try:
        try:
            payload = _la.verify_bridge_capability_token(conn, token)
        except _la.AuthError as bridge_exc:
            # 旧桥（4-scope token）等场景：明确 401 文案含 missing
            # scope，不静默（合同兼容条款）。
            raise HTTPException(
                status_code=401,
                detail=f"token 校验失败: {bridge_exc}（桥上报需持 "
                       f"token:refresh 签发的桥短期 token"
                       + (f"，missing scope: {needed_capability}"
                          if needed_capability else "") + "）") from bridge_exc
        if needed_capability \
                and needed_capability not in (payload.get("scopes") or []):
            raise HTTPException(
                status_code=401,
                detail=f"桥 token 缺少 capability: {needed_capability}"
                       f"（missing scope: {needed_capability}；旧版桥请先"
                       " token:refresh 重签含 models.report 的新 token）")
        bridge_id = str(payload.get("sub") or "")
        if bridge_id.startswith("bridge:"):
            bridge_id = bridge_id[len("bridge:"):]
        return {"principal_id": payload.get("sub"),
                "capabilities": payload.get("scopes") or [],
                "token_kind": "bridge_capability",
                "grant_id": payload.get("grant_id"),
                "realm_id": payload.get("realm_id"),
                "authz_epoch": payload.get("authz_epoch"),
                "bridge_id": bridge_id}
    finally:
        conn.close()


def _registry_conn() -> sqlite3.Connection:
    """桥注册表连接：bridge_registry 是跨 realm 的全局资源目录，统一读
    default realm 库（与 realm_token_bindings 同库）——realm 绑定 token
    的请求虽被 _db_path 选到本 realm 库，但桥目录/归属事实只在 default
    库；realm 边界由 _realm_visible_or_403 / _proxy_visible_routes 在
    应用层把守，不靠选库隔离。"""
    from ledger import bridge_registry as _br
    conn = _connect_rw(_default_realm_db_path())
    _br.ensure_schema(conn)
    return conn


def _bridge_or_404(conn, route: str) -> dict:
    from ledger import bridge_registry as _br
    bridge = _br.get_bridge(conn, route)
    if bridge is None:
        raise HTTPException(status_code=404,
                            detail=f"桥未注册: {route}")
    return bridge


def _realm_visible_or_403(bridge: dict) -> None:
    """realm/桥可见性校验：realm 绑定 token 只能触达本 realm 桥。"""
    caller_realm = bound_realm_id()
    if caller_realm is not None \
            and (bridge.get("realm_id") or "default") != caller_realm:
        raise HTTPException(
            status_code=403,
            detail=f"跨 realm 桥访问拒绝：桥归属 {bridge.get('realm_id')}，"
                   f"调用方 realm {caller_realm}")


# ---------- 1. 桥短期 capability token 签发 ----------

class TokenRefreshBody(BaseModel):
    ttl_seconds: int = 900          # 15min（上限 MAX_TTL_SECONDS=900）


def _presented_token(authorization: Optional[str]) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401,
                            detail="缺少 Bearer token（桥当前凭证）")
    return authorization[7:].strip()


def _read_bridge_static_token(bridge: dict) -> str:
    """桥当前静态 token（runner.json token_file 内容；服务端事实）。"""
    from ledger.runner import ROOT
    raw = bridge.get("token_file") or ""
    if not raw:
        return ""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _verify_bridge_credential(conn, bridge: dict, token: str) -> dict:
    """校验桥当前凭证：静态 token（并存窗口）或有效桥短 token。

    返回 {kind: legacy_static|capability, payload?}。失败一律 401——
    不区分"token 不存在"与"签名错"（防探测）。
    """
    from ledger import auth as _la
    # 1. 桥短 token（JWT 三段式，已切换 capability 模式的桥）：
    #    verify_bridge_capability_token 无状态校验（jti 消耗由刷新成功
    #    后的 mark_bridge_jti_used 显式完成，校验失败不烧 token）。
    if token.count(".") == 2:
        try:
            payload = _la.verify_bridge_capability_token(conn, token)
            return {"kind": "capability", "payload": payload}
        except _la.AuthError:
            pass  # 落静态 token 比对（并存窗口）
    # 2. legacy 静态 token：与该桥 token_file 内容常量时间比对
    static = _read_bridge_static_token(bridge)
    if static:
        import secrets as _sec
        if _sec.compare_digest(token, static):
            return {"kind": "legacy_static"}
    raise HTTPException(status_code=401,
                        detail="桥凭证校验失败（非本桥当前凭证）")


def _ensure_bridge_grant(conn, bridge: dict) -> str:
    """桥短 token 的 grant 载体（每桥一枚，白名单四能力）。

    幂等：按 principal_id=bridge:<route> 查存活 grant，无则建。
    grant 只作 jti/撤销载体，capabilities 钉死白名单（签发端再闸一次）。
    """
    from ledger import auth as _la
    principal = f"bridge:{bridge['bridge_id']}"
    _la.migrate_up(conn)
    rows = conn.execute(
        "SELECT grant_id, capability, revoked_at, expires_at"
        " FROM capability_grants WHERE principal_id=?"
        " AND principal_type='bridge_host' ORDER BY created_at DESC",
        (principal,)).fetchall()
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        if row["revoked_at"]:
            continue
        if row["expires_at"] and row["expires_at"] < now:
            continue
        caps = json.loads(row["capability"])
        if set(caps) == set(_la.BRIDGE_CAPABILITY_WHITELIST):
            return row["grant_id"]
    grant = _la.create_grant(
        conn, principal_id=principal, principal_type="bridge_host",
        capability=list(_la.BRIDGE_CAPABILITY_WHITELIST),
        issuer_principal_id="owner",
        resource_scope={"bridge_id": bridge["bridge_id"],
                        "realm_id": bridge.get("realm_id") or "default"},
        constraints={"m4_bridge_capability": True},
        ttl_days=365,
        realm_id=bridge.get("realm_id") or _la.DEFAULT_REALM_ID)
    return grant["grant_id"]


@router.post("/bridges/{route}/token:refresh")
def bridge_token_refresh(route: str, body: TokenRefreshBody,
                         request: Request) -> dict:
    """桥用当前凭证换短期 capability token（M4 核心端点）。

    能力白名单仅 bridge.heartbeat/session.report/artifact.submit/
    worker.control（task.dispatch/grant.manage/admin.ops 永不进桥
    token）；TTL ≤900s；jti 去重（旧短 token 刷新成功后即消耗）。
    轮换状态机：签发成功 → bridge_registry.token_mode='capability'、
    token_rotation_state='issued'（审计旧 token 调用归零后由管理台
    置 'revoked' 完成轮换）；静态 token 在并存窗口内仍可刷新（灰度）。
    """
    from ledger import auth as _la
    from ledger import bridge_registry as _br
    token = _presented_token(request.headers.get("authorization"))
    conn = _registry_conn()
    try:
        bridge = _bridge_or_404(conn, route)
        _realm_visible_or_403(bridge)
        cred = _verify_bridge_credential(conn, bridge, token)
        grant_id = _ensure_bridge_grant(conn, bridge)
        try:
            new_token = _la.issue_bridge_capability_token(
                conn, grant_id, ttl_seconds=body.ttl_seconds)
        except _la.AuthError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        # 旧短 token 刷新成功即消耗其 jti（一次性轮换语义；静态 token
        # 无 jti，靠并存窗口+审计归零后吊销收口）
        if cred["kind"] == "capability" and cred.get("payload"):
            try:
                _la.mark_bridge_jti_used(conn, cred["payload"])
            except Exception:
                pass
        # 轮换状态落注册表（逐桥灰度的服务端事实）
        now = _br._now()
        conn.execute(
            "UPDATE bridge_registry SET token_mode='capability',"
            " token_rotation_state='issued', updated_at=?"
            " WHERE bridge_id=?", (now, route))
        _br._write_lifecycle_event(
            conn, route, "bridge_admin.token_capability_issued",
            {"ttl_seconds": min(max(60, body.ttl_seconds),
                                _la.MAX_TTL_SECONDS),
             "previous_mode": bridge.get("token_mode") or "legacy_static",
             "credential_kind": cred["kind"]},
            actor=f"bridge:{route}")
        conn.commit()
        # 解析新 token payload 回显（不消耗 jti：新 token 尚未使用）
        import base64 as _b64mod
        _body = new_token.split(".")[1]
        payload = json.loads(_b64mod.urlsafe_b64decode(
            _body + "=" * (-len(_body) % 4)))
        return {"token": new_token,
                "token_type": "capability",
                "audience": _la.BRIDGE_TOKEN_AUDIENCE,
                "scopes": payload["scopes"],
                "expires_in": payload["exp"] - payload["iat"],
                "expires_at": payload["exp"],
                "realm_id": payload["realm_id"],
                "notice": "桥短期 capability token（15min）；旧静态 token 在"
                          "并存窗口内仍有效，审计旧 token 调用归零后由管理"
                          "台吊销完成轮换。"}
    finally:
        conn.close()


# ---------- 2. 控制面桥代理（桥凭证不出服务端） ----------

# 路径白名单：app 经代理触达的桥面（session 读/消息/heartbeat/工件上报）。
# 绝不放行桥管理面（/api/v1/admin/*）与任意路径——代理不是透明隧道。
_PROXY_ALLOWED_PREFIXES = (
    "/api/v1/sessions",
    "/api/v1/heartbeat",
    "/api/v1/healthz",
    "/api/v1/devices",
    "/api/v1/artifacts",
    # 代理档案主机加载/模型选择/服务信息必需（2026-11-30 X1 family 实证：
    # 白名单缺这三项，proxy 档案主机加载 403 被 app 误显为 token 无效）
    "/api/v1/workspaces",
    "/api/v1/models",
    "/api/v1/meta",
)
_PROXY_ALLOWED_METHODS = ("GET", "POST", "PATCH")

# 桥代理 30s TTL 内存缓存（key=route）：消掉每个代理请求重新查询注册表 + 重新
# 读桥静态 token 文件。token 轮换后最多 30s 生效（可接受；token:refresh 路径不
# 走此缓存，轮换动作仍实时读盘比对）。
_PROXY_CACHE_TTL = 30.0
_bridge_cache: dict[str, tuple[float, dict]] = {}
_static_token_cache: dict[str, tuple[float, str]] = {}

# 模块级懒加载 httpx.AsyncClient 单例：keep-alive 连接池（不每请求新建），
# 30s 超时；桥代理从同步 urllib 阻塞转发改异步转发，不再堵死账本 API 事件循环。
_http_client = None


def _get_http_client():
    """懒加载 httpx.AsyncClient 单例（keep-alive 连接池，30s 超时）。"""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        import httpx
        _http_client = httpx.AsyncClient(timeout=30.0)
    return _http_client


def _get_bridge_cached(conn, route: str) -> dict:
    """取桥记录（30s TTL，key=route）；缓存按 route 复用，消每请求注册表查询。"""
    now = time.monotonic()
    hit = _bridge_cache.get(route)
    if hit and hit[0] > now:
        return hit[1]
    bridge = _bridge_or_404(conn, route)
    _bridge_cache[route] = (now + _PROXY_CACHE_TTL, bridge)
    return bridge


def _read_bridge_static_token_cached(route: str, bridge: dict) -> str:
    """取桥静态 token（30s TTL，key=route）；消每请求磁盘读 token 文件。"""
    now = time.monotonic()
    hit = _static_token_cache.get(route)
    if hit and hit[0] > now:
        return hit[1]
    token = _read_bridge_static_token(bridge)
    _static_token_cache[route] = (now + _PROXY_CACHE_TTL, token)
    return token


def _proxy_path_allowed(path: str) -> bool:
    path = "/" + str(path or "").lstrip("/")
    if ".." in path or path.startswith("//"):
        return False
    return any(path == p or path.startswith(p + "/") or path.startswith(p + "?")
               for p in _PROXY_ALLOWED_PREFIXES)


def _proxy_visible_routes(conn, caller_realm: str | None) -> set[str] | None:
    """请求方可见桥集合：realm 绑定 token → 本 realm 桥；未绑定 → None
    （全量，根 dispatcher/owner）。"""
    if caller_realm is None:
        return None
    from ledger import bridge_registry as _br
    return {b["bridge_id"] for b in _br.bridges_for_realm(conn, caller_realm)}


@router.api_route("/bridge-proxy/{route}/{path:path}",
                  methods=["GET", "POST", "PATCH"])
async def bridge_proxy(route: str, path: str, request: Request,
                       principal: dict = Depends(require_caps(
                           "task.schedule", "task.dispatch", "admin.ops"))
                       ) -> dict:
    """控制面桥代理：client token 鉴权 + realm/桥可见性校验 → 服务端持
    桥凭证转发（桥凭证不出服务端，manifest 不再下发桥 token 的配套）。

    - 路径白名单（session/heartbeat/devices/artifacts），拒绝管理面；
      PATCH 仅允许会话 title（`PATCH /api/v1/sessions/{id}/title`），
      用于经代理档案重命名会话，其余路径仍拒绝 PATCH；
    - 桥必须在请求方 realm 可见集内（realm token 只见本 realm 桥）；
    - 转发用 bridge_registry 里该桥的 base_url + token_file 凭证，
      响应剥离 token/authorization 字段。
    """
    from ledger import bridge_registry as _br
    method = request.method.upper()
    if method not in _PROXY_ALLOWED_METHODS:
        raise HTTPException(status_code=405,
                            detail=f"代理不允许 {method}（仅 GET/POST/PATCH）")
    full_path = "/" + path.lstrip("/")
    if method == "PATCH" and not _is_title_patch_path(full_path):
        raise HTTPException(
            status_code=405,
            detail="PATCH 仅允许 /api/v1/sessions/{id}/title")
    if not _proxy_path_allowed(full_path):
        raise HTTPException(status_code=403,
                            detail=f"代理路径不在白名单: {full_path}")
    conn = _registry_conn()
    try:
        bridge = _get_bridge_cached(conn, route)
        caller_realm = bound_realm_id()
        visible = _proxy_visible_routes(conn, caller_realm)
        if visible is not None and route not in visible:
            raise HTTPException(
                status_code=403,
                detail=f"桥 {route} 不在调用方 realm 可见集内"
                       f"（realm: {caller_realm}）")
        base_url = (bridge.get("base_url") or "").rstrip("/")
        if not base_url:
            raise HTTPException(status_code=503,
                                detail=f"桥 {route} 无 base_url（未就绪）")
        token = _read_bridge_static_token_cached(route, bridge)
        body = None
        if method in ("POST", "PATCH"):
            try:
                body = await request.json()
            except Exception:
                body = None
        # 模型策略服务端真边界（MODEL-NOT-ALLOWED，REALM-INBOX-01 同批）：
        # prompts 发送路径按调用方 realm 库策略校验——open=仅显式 deny，
        # allowlist=白名单；model 空（跟随 CLI）以桥注册 default_model
        # 解析，解析不出在 allowlist 下拒（UNKNOWN 不默认放行）。
        if method == "POST" and body is not None and _is_prompts_path(full_path):
            _validate_prompt_model(bridge, body)
        # query string 必须透传（FIX-PROXY-QUERY 2026-12-07）：FastAPI 的
        # {path:path} 不含 query，此前转发丢 query——/prompts?status=queued
        # 变裸 /prompts，桥按 status!=queued 返回空 active，手机端对话页
        # 轮询永远看不到外部 turn（「列表运行中、对话内无工作中/无实时
        # 注入」实证）；/messages 分页参数同样受害。
        url = base_url + full_path
        if request.url.query:
            url += "?" + request.url.query
        # Host 显式设 localhost：本代理是控制面内部转发（已做桥 token 认证 +
        # realm 可见性 + 路径白名单），不是外部客户端——各桥 host_origin 校验
        # 对 POST 的 Host 白名单（_DEFAULT_HOSTS 必含 localhost）恒过，避免桥
        # extra_hosts 未配自身 tailscale/LAN IP 时 POST 被 403（2026-12-06
        # x1:kimi extra_hosts 缺 100.107.27.96 致 bridge-proxy POST 403 实证）。
        # FIX-PROXY-502-OBS：上游错误与连接异常必须打日志（含 route/method/status），
        # 且连接级瞬时错误（keep-alive 死连接/对端提前关闭）重试一次——手机端
        # 新建会话/轮询曾遇间歇 502，旧代码不打任何 detail 无法定位。
        # ReadTimeout 对非幂等 POST 不重试（防双建会话），只记日志。
        for attempt in (1, 2):
            try:
                resp = await _get_http_client().request(
                    method, url,
                    content=json.dumps(body).encode() if body is not None else None,
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json",
                             "Host": "localhost"})
                status = resp.status_code
                if status >= 400:
                    log.warning(
                        "bridge-proxy upstream %s %s %s -> %s (attempt %d): %s",
                        method, route, full_path, status, attempt,
                        resp.text[:400])
                    # FIX-PROXY-4XX-PASSTHROUGH（2026-12-27）：上游 4xx 与 5xx 分流。
                    # 4xx 是客户端/上游策略错误（如模型池 MODEL_NOT_ALLOWED，桥返回
                    # 400 + {"code":40001,"msg":...,"data":{...}} 信封），旧语义统一
                    # 压成 502 且 detail 是拼串——手机端把 502 判成"网关故障"，读不到
                    # code 无法区分具体拒绝原因（146 journal 2026-12-27 23:46 实证：
                    # 桥 400 code=40001 被代理改写成 502 Bad Gateway）。现按原状态码
                    # 透传，body 保持桥错误信封原样（客户端按 status>=400 读原始
                    # body、不拆 {ok,data} 信封，所以不能再包 {"detail":...} 或
                    # {"ok":...}——用 JSONResponse 直出，仅仍剥离凭证字段防泄漏）。
                    # 5xx 是桥自身故障，维持 502 语义（网关上游出错）。
                    if status < 500:
                        try:
                            err_payload = _strip_credentials(resp.json())
                        except Exception:
                            # 非 JSON 错误体：至少把原文带给客户端
                            err_payload = {"code": status,
                                           "msg": resp.text[:2000]}
                        return JSONResponse(status_code=status,
                                            content=err_payload)
                    raise HTTPException(
                        status_code=502,
                        detail=f"桥 {route} 返回 {status}: {resp.text[:500]}")
                payload = resp.json()
                break
            except HTTPException:
                raise
            except Exception as exc:
                import httpx as _hx
                transient = isinstance(exc, (
                    _hx.ConnectError, _hx.ReadError,
                    _hx.RemoteProtocolError, _hx.ConnectTimeout))
                log.warning(
                    "bridge-proxy upstream %s %s %s error (attempt %d, retry=%s): %s: %s",
                    method, route, full_path, attempt, transient,
                    type(exc).__name__, exc)
                if transient and attempt == 1:
                    continue
                raise HTTPException(status_code=502,
                                    detail=f"桥 {route} 不可达: "
                                           f"{type(exc).__name__}: {exc}")
        return {"ok": True, "bridge": route, "status": status,
                "data": _strip_credentials(payload)}
    finally:
        conn.close()


def _is_title_patch_path(path: str) -> bool:
    """PATCH 最小面：仅 /api/v1/sessions/{id}/title（重命名）。"""
    parts = path.split("?", 1)[0].strip("/").split("/")
    return (len(parts) == 5 and parts[0] == "api" and parts[1] == "v1"
            and parts[2] == "sessions" and bool(parts[3])
            and parts[4] == "title")


def _is_prompts_path(path: str) -> bool:
    """/api/v1/sessions/{id}/prompts 精确匹配（:steer 等动作不换模型，
    不在校验面内）。"""
    parts = path.strip("/").split("/")
    return (len(parts) == 5 and parts[0] == "api" and parts[1] == "v1"
            and parts[2] == "sessions" and parts[4] == "prompts")


def _validate_prompt_model(bridge: dict, body: dict) -> None:
    """prompts 转发前模型策略校验；策略表在 realm 库（非注册表库），
    按调用方 token 绑定 realm 选库（_db_path 读 contextvar）。"""
    from ledger.model_pool import ModelNotAllowed, validate_model_request
    requested = str(body.get("model") or "").strip()
    cli_default = (bridge.get("default_model") or "").strip()
    conn = _connect_rw(_db_path())
    try:
        validate_model_request(
            conn,
            task_contract={"backend": (bridge.get("backend") or "").strip()},
            requested_model=requested,
            execution_target=(bridge.get("bridge_id") or "").strip(),
            cli_default_model=cli_default)
    except ModelNotAllowed as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    finally:
        conn.close()


def _strip_credentials(payload):
    """递归剥离响应里的 token/authorization 字段（桥凭证不出服务端）。"""
    if isinstance(payload, dict):
        return {k: ("•••" if k.lower() in ("token", "authorization",
                                           "device_token", "access_token")
                    else _strip_credentials(v))
                for k, v in payload.items()}
    if isinstance(payload, list):
        return [_strip_credentials(v) for v in payload]
    return payload
