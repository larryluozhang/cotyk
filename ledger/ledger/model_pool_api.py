"""模型池三层分离 HTTP 端点（2026-11-30 产品化设计定稿）。

- GET /api/v1/model-pool：client token 按绑定 realm 强制过滤；双格式
  信封保留（models 旧字段 + model_keys/grants/policy_mode 新字段）；
  revision+policy_version 供 app 缓存比对。
- POST /api/v1/runners/{runner_id}/model-capabilities：桥能力上报——
  写能力表+catalog（source='declared'），**永不写 grants**（能力发现
  ≠ 权限授予）。生命周期（评审 P1-2）：每次上报刷 last_seen_at 并回
  active；超 TTL（默认 24h，LEDGER_CAPABILITY_TTL_SECONDS）或桥健康
  检查失败 → stale（桥下线不显示可用，选择器/执行目标筛选不展示），
  恢复上报自动回 active；verified 源字段保留给未来实测探针（本版只
  留字段不实现探针）。GET .../model-capabilities 查询前先 reconcile。
- GET /api/v1/model-pool 读路径内联惰性 reconcile（纯 DB 快操作）。
- POST /api/v1/model-grants/{model_key}/toggle：realm admin 只能 toggle
  本 realm 已有行的 enabled，不能新增行/改 decision（委托不扩权）。
- POST /api/v1/admin/model-policy：root admin 切换 realm 策略
  open/allowlist（version 自增）。
- 管理面（global_admin_only）：catalog CRUD、grants 授予/拒绝/撤销、
  网关路由发现比对（新路由标记 discovered 不自动入池）。
  MODEL_GRANTED/MODEL_REVOKED/MODEL_ENABLED/MODEL_DISABLED/
  MODEL_POLICY_MODE/MODEL_CATALOG_UPSERT 全进 events 审计。
- 管理台四视图读端点（global_admin_only，realm_id 可选——指定时按
  注册表选库，默认服务当前库）：
  - GET /admin/model-policy：Policy 视图（mode+policy_version）；
  - GET /admin/model-grants/matrix：Grants 决策矩阵（catalog 全量 ×
    三态 allow/deny/未设置）；
  - GET /admin/model-capabilities：Capabilities 视图（全部桥上报行，
    读前惰性 reconcile）；
  - DELETE /admin/model-grant-decision/{realm}/{key}：三态 toggle 的
    「未设置」档（幂等清除决策行；路径独立是因 revoke 端点的
    {model_key:path} 通配会吞掉 /decision 后缀）。
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Request

from ledger.api import (_authenticate, _connect_rw, _db_path,
                        global_admin_only, _request_realm_binding)
from ledger.bridge_tokens_api import bridge_capability_auth
from ledger.model_pool import (
    POLICY_MODES,
    ROUTABLE_SCOPES,
    available_models,
    clear_grant,
    get_policy,
    grant_rows,
    list_all_capabilities,
    load_discovered_routes,
    pool_revision,
    realm_id_of,
    reconcile_capability_statuses,
    record_runner_capabilities,
    resolve_default_model,
    runner_capabilities,
    set_grant,
    set_policy_mode,
    sync_discovered_routes,
    toggle_grant_enabled,
    upsert_catalog,
)

router = APIRouter(prefix="/api/v1")


# 桥能力上报的桥感知认证依赖（复用 bridge_tokens_api 既有验证路径，
# 含 realm 正确选库）：要求桥 token scopes 含 models.report。
# 注意：禁用 functools.partial 包 Depends——FastAPI 无法从 partial
# 解析 request: Request 注解，会把 request 当 query 必填参数 → 422
# （owner 实测 7/8 失败根因）。必须显式依赖函数。
async def _bridge_report_auth(request: Request) -> dict:
    return await bridge_capability_auth(request,
                                        needed_capability="models.report")


# 桥拉模型池认证（2026-12-12 实证修复）：桥每次发 turn 前要用本 realm
# 白名单做 check_model_allowed，而 /model-pool 此前只认 _authenticate
# （账本 audience）——桥短 token（aud=cotyk-bridge）一律 401。后果：桥
# 缓存永远为空 → 每次「无缓存且账本不可达，过渡期放行」，授予/Deny 在
# 发送路径上形同虚设。
async def _pool_read_auth(request: Request) -> dict:
    return await bridge_capability_auth(request)


class ModelCatalogBody(BaseModel):
    model_key: str
    display_name: str = ""
    cost_tier: str = "unknown"
    source: str = "manual"
    routable_scope: Optional[str] = None  # None=按 model_id 推断
    realm_id: str = "default"  # 管理台所选 realm（catalog 是 per-realm 库）


class ModelCatalogUpdateBody(BaseModel):
    display_name: Optional[str] = None
    cost_tier: Optional[str] = None
    source: Optional[str] = None
    routable_scope: Optional[str] = None


class ModelGrantBody(BaseModel):
    realm_id: str
    model_key: str
    decision: str = "allow"
    enabled: bool = True


class GrantToggleBody(BaseModel):
    enabled: bool


class PolicyBody(BaseModel):
    realm_id: str
    mode: str


class RunnerCapabilitiesBody(BaseModel):
    models: list[dict] = []


def _open_realm_db(realm_id: str):
    """根管理面按 realm_id 选库：default realm（UUID 或注册名 default）→
    服务当前库 _db_path()；其余按注册表名解析（未注册拒绝）。"""
    from ledger import auth as _auth
    from ledger.realm_db import (RealmContextError, from_env as router_from_env)
    if realm_id in ("default", _auth.DEFAULT_REALM_ID):
        return _db_path()
    router = router_from_env()
    if not router.is_registered(realm_id):
        raise HTTPException(status_code=404,
                            detail=f"realm 未注册: {realm_id}")
    try:
        return str(router.resolve({"realm_id": realm_id}))
    except RealmContextError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _grant_row_dict(row) -> dict:
    return {"realm_id": row["realm_id"], "model_key": row["model_key"],
            "decision": row["decision"], "enabled": bool(row["enabled"]),
            "granted_by": row["granted_by"],
            "created_at": row.get("created_at"),
            "updated_at": row["updated_at"]}


# ---------- client 面（模型选择权在 task-ledger） ----------

@router.get("/model-pool")
def get_model_pool(realm_id: Optional[str] = None,
                   backend: Optional[str] = None,
                   runner_id: Optional[str] = None,
                   principal: dict = Depends(_pool_read_auth)) -> dict:
    """可用模型池：双格式信封——models（旧字段 model_id/display_name/
    cost_tier）+ model_keys/grants/policy_mode/policy_version（新字段）。
    """
    bound = _request_realm_binding.get()
    bound_realm = (bound or {}).get("realm_id") or principal.get("realm_id")
    if realm_id and bound_realm and realm_id != bound_realm:
        raise HTTPException(status_code=403,
                            detail="model-pool 按绑定 realm 强制过滤:"
                                   f" 绑定 {bound_realm}，请求 {realm_id}")
    conn = _connect_rw(_db_path())
    try:
        models = available_models(conn, runner_id=runner_id)
        capability_known = False
        if runner_id:
            capability_known = conn.execute(
                "SELECT 1 FROM runner_model_capabilities"
                " WHERE runner_id=? LIMIT 1", (runner_id,)
            ).fetchone() is not None
        policy = get_policy(conn)
        payload = {"revision": pool_revision(conn),
                "realm_id": realm_id_of(conn),
                "default_model": resolve_default_model(conn) or "",
                "backend": backend,
                "runner_id": runner_id,
                "runner_capability_known": capability_known,
                # 旧格式（保留）：客户端旧版只读这段。backend 为增量字段
                # （2026-12-02 模型选择器按后端过滤实证修复）——取
                # model_key 第一个 ":" 前段，与 model_keys[] 的 backend
                # 同源；无 model_key 的旧行落 "unknown" 不崩；旧客户端
                # 忽略多余字段，向后兼容。
                # routable_scope（2026-12-07 auto:kimi 事故闭环）：
                # gateway=仅网关/SDK 路径可路由的池别名（原生 CLI 不认
                # 真名）；native=仅 CLI 原生真名；both=皆可（默认）。
                # 旧行缺列兜底 'both'（向后兼容）。
                "models": [{"model_id": m["model_id"],
                            "display_name": m["display_name"],
                            "cost_tier": m["cost_tier"],
                            "backend": (m.get("backend") or "").strip()
                                       or "unknown",
                            "routable_scope": m.get("routable_scope")
                                              or "both",
                            "template_available": bool(
                                m.get("template_available"))}
                           for m in models],
                # 新格式：model_key 服务端身份 + 策略视图
                "model_keys": [{"model_key": m["model_key"],
                                "model_id": m["model_id"],
                                "backend": m["backend"],
                                "display_name": m["display_name"],
                                "cost_tier": m["cost_tier"],
                                "source": m["source"],
                                "routable_scope": m.get("routable_scope")
                                                  or "both",
                                "has_active_capability":
                                    m.get("has_active_capability"),
                                "template_available": bool(
                                    m.get("template_available"))}
                               for m in models],
                "policy_mode": policy["mode"],
                "policy_version": policy["version"],
                "grants": [_grant_row_dict(g) for g in grant_rows(conn)]}
        # 双格式信封（10a7b1a 热修保留）：安卓 1.1.23 解析器严格读 data
        # 字段；顶层字段原样保留，桥/桌面读法不受影响。
        return {"code": 0, "msg": "", "data": payload, **payload}
    finally:
        conn.close()


@router.post("/model-grants/{model_key:path}/toggle")
def toggle_model_grant(model_key: str, body: GrantToggleBody,
                       principal: dict = Depends(_authenticate)) -> dict:
    """realm admin toggle 本 realm 已有行（行不存在=404，不能新增行）。"""
    conn = _connect_rw(_db_path())
    try:
        ok = toggle_grant_enabled(conn, model_key, enabled=body.enabled,
                                  actor_id=principal.get("principal_id") or "")
        if not ok:
            raise HTTPException(status_code=404,
                                detail="本 realm 无该模型授予行（realm admin"
                                       " 不能新增行，扩权拒绝）")
        conn.commit()
        return {"ok": True, "model_key": model_key, "enabled": body.enabled}
    finally:
        conn.close()


@router.post("/runners/{runner_id}/model-capabilities")
def report_runner_capabilities(runner_id: str, body: RunnerCapabilitiesBody,
                               principal: dict = Depends(_bridge_report_auth)
                               ) -> dict:
    """桥能力上报：写能力表+catalog（declared），永不写 grants。
    上报即刷 last_seen_at 并回 active；同请求内惰性 reconcile 其它
    超 TTL 行（纯 DB 快操作）。

    鉴权（2026-12-01 桥鉴权打通）：桥感知依赖——dispatcher/owner 手动
    上报路径保留（可代报任意 runner）；桥短期 capability token 回落
    需 scopes 含 models.report，且自上报硬闸：路径 runner_id 必须等于
    token 绑定的 bridge_id（防 mac:kimi 冒充 146:codex 上报）。"""
    kind = principal.get("token_kind")
    if kind == "bridge_capability" \
            and principal.get("bridge_id") != runner_id:
        raise HTTPException(
            status_code=403,
            detail=f"桥自上报硬闸：token 绑定桥 "
                   f"{principal.get('bridge_id')}，路径 runner_id "
                   f"{runner_id} 不符（桥只能上报本桥能力）")
    from ledger.api import _auth_enabled
    if kind not in ("bridge_capability", "dispatcher") and _auth_enabled():
        # 账本 audience capability token（token_kind='capability'）不再
        # 享受 _authenticate 旧 200 放行：桥上报端点只认桥 token
        # （aud 隔离终态）或 dispatcher token（管理员代报）。
        # LEDGER_API_AUTH=0 测试/过渡开关豁免（与 _authenticate 的
        # auth-disabled 全放行语义一致，不单独加闸）。
        raise HTTPException(
            status_code=401,
            detail="桥能力上报需持桥短期 token（token:refresh 签发，"
                   "missing scope: models.report）或 dispatcher token")
    conn = _connect_rw(_db_path())
    try:
        try:
            count = record_runner_capabilities(conn, runner_id, body.models)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        reconcile_capability_statuses(conn)
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "runner_id": runner_id, "recorded": count}


@router.get("/runners/{runner_id}/model-capabilities")
def get_runner_capabilities(runner_id: str,
                            principal: dict = Depends(_authenticate)) -> dict:
    """桥能力查询（含生命周期状态）：读前惰性 reconcile——超 TTL 未
    上报的行先落 stale 再返回，保证选择器/执行目标筛选看到的即是
    '桥下线不显示可用'的当前真值。"""
    conn = _connect_rw(_db_path())
    try:
        reconcile_capability_statuses(conn)
        conn.commit()
        return {"runner_id": runner_id,
                "capabilities": runner_capabilities(conn, runner_id)}
    finally:
        conn.close()


@router.get("/admin/model-capabilities")
def list_all_capabilities_ep(
        realm_id: Optional[str] = None,
        principal: dict = Depends(global_admin_only("admin.ops"))) -> dict:
    """Capabilities 视图（只读）：全部桥上报行 bridge × model，附
    backend 推导段与生命周期状态；读前惰性 reconcile（超 TTL → stale
    真值先落库再返回）。realm_id 指定时读该 realm 库（管理台切换 realm 用）。"""
    conn = _connect_rw(_open_realm_db(realm_id) if realm_id
                       else _db_path())
    try:
        reconcile_capability_statuses(conn)
        conn.commit()
        return {"capabilities": list_all_capabilities(conn),
                "realm_id": realm_id_of(conn)}
    finally:
        conn.close()


# ---------- 管理面（global_admin_only） ----------

@router.get("/admin/model-policy")
def get_policy_ep(realm_id: Optional[str] = None,
                  principal: dict = Depends(
                      global_admin_only("admin.ops"))) -> dict:
    """Policy 视图读端点：mode + policy_version + 行级时间戳（管理台
    策略切换/版本展示数据源；版本从 1 起，未初始化=0 哨兵）。"""
    conn = _connect_rw(_open_realm_db(realm_id) if realm_id
                       else _db_path())
    try:
        return {"policy": get_policy(conn)}
    finally:
        conn.close()


@router.post("/admin/model-policy")
def set_policy_ep(body: PolicyBody,
                  principal: dict = Depends(
                      global_admin_only("admin.ops"))) -> dict:
    """root admin 切换 realm 策略 open/allowlist（version 自增）。"""
    if body.mode not in POLICY_MODES:
        raise HTTPException(status_code=400,
                            detail=f"非法策略模式（open/allowlist）: {body.mode}")
    conn = _connect_rw(_open_realm_db(body.realm_id))
    try:
        policy = set_policy_mode(conn, body.mode,
                                 actor_id=principal.get("principal_id") or "")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "policy": policy}


@router.get("/admin/model-catalog",
            dependencies=[Depends(global_admin_only("admin.ops"))])
def list_catalog_ep(realm_id: Optional[str] = None) -> dict:
    """Catalog 视图：realm_id 指定时读该 realm 库的目录（默认当前库）。"""
    conn = _connect_rw(_open_realm_db(realm_id) if realm_id
                       else _db_path())
    try:
        rows = conn.execute(
            "SELECT * FROM model_catalog ORDER BY model_key").fetchall()
        return {"models": [dict(row) for row in rows],
                "realm_id": realm_id_of(conn)}
    finally:
        conn.close()


@router.post("/admin/model-catalog")
def upsert_catalog_ep(body: ModelCatalogBody,
                      principal: dict = Depends(global_admin_only("admin.ops"))) -> dict:
    if body.routable_scope is not None \
            and body.routable_scope not in ROUTABLE_SCOPES:
        raise HTTPException(
            status_code=400,
            detail=f"非法 routable_scope（gateway/native/both）:"
                   f" {body.routable_scope}")
    conn = _connect_rw(_open_realm_db(body.realm_id) if body.realm_id
                       else _db_path())
    try:
        try:
            upsert_catalog(conn, body.model_key,
                           display_name=body.display_name,
                           cost_tier=body.cost_tier, source=body.source,
                           routable_scope=body.routable_scope,
                           actor_id=principal.get("principal_id") or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_key": body.model_key,
            "routable_scope": body.routable_scope}


@router.patch("/admin/model-catalog/{model_key:path}")
def update_catalog_ep(model_key: str, body: ModelCatalogUpdateBody,
                      principal: dict = Depends(global_admin_only("admin.ops")),
                      realm_id: Optional[str] = None) -> dict:
    conn = _connect_rw(_open_realm_db(realm_id) if realm_id else _db_path())
    try:
        row = conn.execute("SELECT 1 FROM model_catalog WHERE model_key=?",
                           (model_key,)).fetchone()
        if not row:
            raise HTTPException(status_code=404,
                                detail=f"catalog 无此模型: {model_key}")
        if body.routable_scope is not None \
                and body.routable_scope not in ROUTABLE_SCOPES:
            raise HTTPException(
                status_code=400,
                detail=f"非法 routable_scope（gateway/native/both）:"
                       f" {body.routable_scope}")
        try:
            upsert_catalog(conn, model_key,
                           display_name=body.display_name or "",
                           cost_tier=body.cost_tier or "",
                           source=body.source or "manual",
                           routable_scope=body.routable_scope,
                           actor_id=principal.get("principal_id") or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_key": model_key,
            "routable_scope": body.routable_scope}


@router.delete("/admin/model-catalog/{model_key:path}")
def delete_catalog_ep(model_key: str,
                      principal: dict = Depends(global_admin_only("admin.ops")),
                      realm_id: Optional[str] = None) -> dict:
    conn = _connect_rw(_open_realm_db(realm_id) if realm_id else _db_path())
    try:
        conn.execute("DELETE FROM realm_model_grants WHERE model_key=?",
                     (model_key,))
        cur = conn.execute("DELETE FROM model_catalog WHERE model_key=?",
                           (model_key,))
        if cur.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=404,
                                detail=f"catalog 无此模型: {model_key}")
        _audit(conn, "MODEL_CATALOG_REMOVED", model_key, principal)
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_key": model_key}


@router.get("/admin/model-grants/matrix")
def grants_matrix_ep(realm_id: Optional[str] = None,
                     principal: dict = Depends(
                         global_admin_only("admin.ops"))) -> dict:
    """Grants 决策矩阵（管理台 Grants 视图）：catalog 全量 × 本 realm
    grant 决策三态（allow/deny/null=未设置），附 policy 供 ALLOWLIST
    空授权告警。只读；决策写走 POST/DELETE /admin/model-grants。"""
    conn = _connect_rw(_open_realm_db(realm_id) if realm_id
                       else _db_path())
    try:
        policy = get_policy(conn)
        grants = {g["model_key"]: g for g in grant_rows(conn)}
        rows = []
        for row in conn.execute(
                "SELECT model_key, backend, model_id, display_name,"
                " source FROM model_catalog ORDER BY model_key"):
            g = grants.get(row["model_key"])
            rows.append({
                "model_key": row["model_key"], "backend": row["backend"],
                "model_id": row["model_id"],
                "display_name": row["display_name"],
                "source": row["source"],
                "decision": g["decision"] if g else None,
                "enabled": bool(g["enabled"]) if g else None,
                "granted_by": g["granted_by"] if g else "",
                "updated_at": g["updated_at"] if g else None})
        return {"realm_id": realm_id_of(conn), "policy": policy,
                "rows": rows}
    finally:
        conn.close()


@router.get("/admin/model-grants")
def list_grants_ep(realm_id: Optional[str] = None,
                   principal: dict = Depends(
                       global_admin_only("admin.ops"))) -> dict:
    path = _open_realm_db(realm_id) if realm_id else _db_path()
    conn = _connect_rw(path)
    try:
        return {"grants": [_grant_row_dict(g) for g in grant_rows(conn)]}
    finally:
        conn.close()


@router.post("/admin/model-grants")
def grant_model_ep(body: ModelGrantBody,
                   principal: dict = Depends(global_admin_only("admin.ops"))) -> dict:
    if body.decision not in ("allow", "deny"):
        raise HTTPException(status_code=400,
                            detail=f"非法 decision（allow/deny）: {body.decision}")
    conn = _connect_rw(_open_realm_db(body.realm_id))
    try:
        # 行的 realm_id 用目标库 realm_state 真源，不采信请求体自报
        effective = realm_id_of(conn)
        row = conn.execute("SELECT 1 FROM model_catalog WHERE model_key=?",
                           (body.model_key,)).fetchone()
        if not row:
            # catalog 全局目录在主库；目标 realm 库缺行则从主库镜像
            main_conn = _connect_rw(_db_path())
            try:
                src = main_conn.execute(
                    "SELECT display_name, cost_tier, source,"
                    " routable_scope FROM model_catalog"
                    " WHERE model_key=?", (body.model_key,)).fetchone()
            finally:
                main_conn.close()
            if not src:
                raise HTTPException(status_code=404,
                                    detail=f"catalog 无此模型:"
                                           f" {body.model_key}")
            upsert_catalog(conn, body.model_key,
                           display_name=src["display_name"],
                           cost_tier=src["cost_tier"],
                           source=src["source"],
                           routable_scope=src["routable_scope"],
                           actor_id="catalog-mirror")
        set_grant(conn, body.model_key, decision=body.decision,
                  enabled=body.enabled,
                  granted_by=principal.get("principal_id") or "")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "realm_id": effective,
            "model_key": body.model_key,
            "decision": body.decision, "enabled": body.enabled}


@router.delete("/admin/model-grants/{realm_id}/{model_key:path}")
def revoke_model_ep(realm_id: str, model_key: str,
                    principal: dict = Depends(global_admin_only("admin.ops"))) -> dict:
    conn = _connect_rw(_open_realm_db(realm_id))
    try:
        effective = realm_id_of(conn)
        cur = conn.execute(
            "DELETE FROM realm_model_grants"
            " WHERE realm_id=? AND model_key=?",
            (effective, model_key))
        if cur.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=404,
                                detail=f"该 realm 无此授予行:"
                                       f" {realm_id}/{model_key}")
        _audit(conn, "MODEL_REVOKED", f"{effective}:{model_key}", principal,
               payload={"realm_id": effective, "model_key": model_key})
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "realm_id": effective, "model_key": model_key}


@router.delete("/admin/model-grant-decision/{realm_id}/{model_key:path}")
def clear_decision_ep(realm_id: str, model_key: str,
                      principal: dict = Depends(
                          global_admin_only("admin.ops"))) -> dict:
    """Grants 三态 toggle 的「未设置」档：删除决策行（区别于 revoke 的
    404 语义——清除不存在决策是幂等成功，矩阵刷新后自然归位 null）。"""
    conn = _connect_rw(_open_realm_db(realm_id))
    try:
        effective = realm_id_of(conn)
        cleared = clear_grant(conn, model_key,
                              actor_id=principal.get("principal_id") or "")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "realm_id": effective, "model_key": model_key,
            "decision": None, "cleared": cleared}


@router.get("/admin/model-routes/discovered")
def discovered_routes_ep(
        principal: dict = Depends(global_admin_only("admin.ops"))) -> dict:
    conn = _connect_rw(_db_path())
    try:
        data = load_discovered_routes(conn)
        catalog_ids = [row["model_key"] for row in conn.execute(
            "SELECT model_key FROM model_catalog ORDER BY model_key")]
        return {**data, "catalog": catalog_ids}
    finally:
        conn.close()


@router.post("/admin/model-routes/sync")
def sync_routes_ep(
        principal: dict = Depends(global_admin_only("admin.ops"))) -> dict:
    """【仅网关部署适用】从 unwalled 网关拉路由列表比对 catalog：新路由
    标记 discovered 不自动入池（能力发现 ≠ 权限授予，人工入池防安全口
    搬家）。非网关部署（直连 CLI）无路由表可拉，本端点会 502——发现项
    同样只进 catalog 标 discovered，永不写 grants。"""
    from ledger.verifier_config import fetch_model_catalog
    result = fetch_model_catalog(force=True)
    route_ids = [item["id"] for item in result.get("items") or []]
    if not route_ids:
        raise HTTPException(status_code=502,
                            detail="网关路由列表拉取失败（不盲同步空集）")
    conn = _connect_rw(_db_path())
    try:
        report = sync_discovered_routes(conn, route_ids)
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "stale": result.get("stale", False), **report}


def _audit(conn, event_type: str, aggregate_id: str, principal: dict,
           payload: dict | None = None) -> None:
    """管理面审计（MODEL_* 全进 events）；审计失败不放大为 500。"""
    from ledger.event_writer import insert_event
    from ledger.model_pool import _now_iso
    now = _now_iso()
    try:
        insert_event(conn, "model_pool", aggregate_id, event_type,
                     actor_type="global_admin",
                     actor_id=principal.get("principal_id") or "",
                     occurred_at=now, recorded_at=now,
                     payload=payload or {})
    except Exception:
        pass
