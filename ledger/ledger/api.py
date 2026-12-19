"""Task Ledger HTTP API（E2.7）：GET /api/v1/inbox + app 动作端点。

聚合四类待处理事项：
1. merge_requests status=open            → 待审批（severity=high）
2. tasks status=blocked                  → 被阻塞（severity=medium）
3. attempts status in (suspected,lost)   → 失联（severity=low）
4. attempts status=running 且 lease_until 已过期 → 超时（severity=low）

另含：
- GET /api/v1/decisions/{mr_prefix}：查询 MR 审批决策记录（decision_record JSON）；
- POST /api/v1/approve：app 就地审批 MR（merge_gate 下一次 tick 执行合并）；
- POST /api/v1/tasks/{prefix}/action：redispatch / takeover / cancel。

读路径沿用只读连接；写路径经 ledger.core.Ledger（状态机+事务性事件）。
DB 路径取环境变量 LEDGER_DB。
装配方式参照 runner.py：既可 `from ledger.api import router` 挂到现有服务，
也可 `python3 ledger/api.py` 独立运行（uvicorn，端口取 LEDGER_API_PORT，默认 8801）。

时间展示统一北京时间（UTC+8）：所有输出的 *_at 均换算为北京时间 ISO 串。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional
from pathlib import Path

from pydantic import BaseModel
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger.core import IllegalTransition, Ledger

BJT = timezone(timedelta(hours=8))
log = logging.getLogger("ledger.api")

# ADR-REALM-v1 §7-6：realm manifest 版本协商字段（客户端"导入服务器"配对
# 路径按 min_client_version 判兼容）。server_version 随发布递增。
SERVER_VERSION = "0.2.0"
MIN_CLIENT_VERSION = "0.1.0"


# ---------- CP-AUTH-01：写操作鉴权中间件 ----------
# 规则：所有写端点须持 Bearer token——长期 dispatcher token（P0 过渡）
# 或账本签发的短期 capability token（P1）；任务流端点对短期 token 额外
# 做 scope 校验。对象级审批 token（MR/plan approval_token）仍按原逻辑
# 在端点内校验。LEDGER_API_AUTH=0 可关（测试/过渡期开关）。

def _auth_enabled() -> bool:
    return os.environ.get("LEDGER_API_AUTH", "1") == "1"


def _request_realm_id() -> str:
    """当前请求路径对应库的 realm_id（default 库为 UUID 真源，新 realm
    库为注册名）。服务端真源，绝不采信客户端自报。"""
    conn = _connect_rw(_db_path())
    try:
        row = conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        return row["realm_id"] if row and row["realm_id"] else "default"
    except sqlite3.Error:
        return "default"
    finally:
        conn.close()


async def _authenticate(authorization: Optional[str] = Header(None)) -> dict:
    """统一认证入口（ADR-REALM-v1 §7-2）：服务端验证后建立
    VerifiedRealmContext（realm_id/realm_epoch/principal/authz_epoch），
    每请求重建、不可被下游覆盖。

    静态 token 认证顺序（§7-6 token→realm 绑定落地）：
    1. 查 realm_token_bindings：命中 → 按绑定 realm 选库校验 grant，
       绑定 realm 与请求路径库不符 → 401（跨 realm 凭证一律拒绝）；
    2. 未命中 → 落 default realm 既有逻辑（legacy_bridge 过渡，保兼容）。
    """
    if not _auth_enabled():
        from ledger import auth as _la
        return {"principal_id": "auth-disabled", "capabilities": [],
                "realm_id": _la.DEFAULT_REALM_ID}
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401,
                            detail="缺少 Bearer token（CP-AUTH-01 写操作鉴权；"
                                   "owner 可用 data/dispatcher.token）")
    token = authorization[7:].strip()
    from ledger import auth as ledger_auth

    # 1. token→realm 绑定优先：realm 级 token 走绑定表解析
    binding = None
    try:
        from ledger import realm_provision as _rp
        from ledger.realm_db import from_env as _router_from_env
        binding = _rp.find_realm_token(_router_from_env(), token)
    except Exception:
        binding = None  # 绑定表不可用（单库旧部署）：落 default 兼容路径
    if binding:
        # 绑定 token 的请求落到绑定 realm 库：先校验 grant 存活/realm 绑定，
        # 再把选库上下文写入 contextvar（_db_path 随后按绑定 realm 选库）。
        conn = _connect_rw(binding["db_path"])
        try:
            info = ledger_auth.verify_dispatcher_token(
                conn, token, expected_realm_id=binding["realm_id"])
            info["token_kind"] = "dispatcher"
            mapped = ledger_auth.map_static_token_context(info)
            mapped["realm_id"] = binding["realm_id"]
            mapped["origin_principal"] = info.get("principal_id")
            _request_realm_binding.set(binding)
            return mapped
        except ledger_auth.AuthError as e:
            raise HTTPException(status_code=401,
                                detail=f"token 校验失败: {e}") from e
        finally:
            conn.close()

    # 2. 未绑定 token：default realm 既有逻辑（legacy_bridge 过渡，保兼容）
    conn = _connect_rw(_db_path())
    try:
        try:
            info = ledger_auth.verify_dispatcher_token(conn, token)
            info["token_kind"] = "dispatcher"
            # 静态 token → legacy_bridge principal（default realm 绑定）
            return ledger_auth.map_static_token_context(info)
        except Exception:
            pass
        try:
            # 中间件只做无状态校验（签名/过期/grant 撤销/realm 绑定）；
            # jti 去重留给一次性操作（mark_used=True 由调用方决定）
            payload = ledger_auth.verify_capability_token(
                conn, token, mark_used=False,
                expected_realm_id=ledger_auth.DEFAULT_REALM_ID)
            return {"principal_id": payload["sub"],
                    "capabilities": payload.get("scopes") or [],
                    "token_kind": "capability",
                    "grant_id": payload.get("grant_id"),
                    "realm_id": payload.get("realm_id"),
                    "realm_epoch": ledger_auth.DEFAULT_REALM_EPOCH,
                    "authz_epoch": payload.get("authz_epoch",
                                               ledger_auth.DEFAULT_REALM_EPOCH)}
        except Exception as e:
            raise HTTPException(status_code=401,
                                detail=f"token 校验失败: {e}") from e
    finally:
        conn.close()


async def _try_authenticate(authorization: Optional[str] = Header(None)) -> None:
    """fence 前置的可选认证：Bearer 存在则走 _authenticate 建立 realm
    绑定上下文（contextvar），缺失/失败不拒绝——读端点（health/inbox
    等）存量行为是免 token，认证闸仍由各端点自己的 Depends(_authenticate)
    把守。本函数只为 fence 提供绑定 realm 判定，绝不放宽写端点鉴权。"""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    try:
        return await _authenticate(authorization)
    except HTTPException:
        return None


def _realm_fence_dep(x_realm_id: Optional[str] = Header(None, alias="X-Realm-Id"),
                     x_realm_epoch: Optional[str] = Header(
                         None, alias="X-Realm-Epoch"),
                     _principal: None = Depends(_try_authenticate)) -> None:
    """ADR-REALM-v1 §7-5 + M5 收官：Realm Fence 默认拒绝（T2/T3/T6）。

    effective_realm 一律从已验证 principal 推导（token→realm 绑定的
    服务端事实），绝不来自客户端 header：

    - 已认证请求：X-Realm-Id 与 principal 绑定 realm 不符 → 403
      （跨 realm 声明一律拒绝）；不带 header → 按绑定 realm 选库
      （contextvar 已在 _authenticate 写好），不可能跨 realm；
    - 未认证读请求（health/inbox 等存量免 token 面）：无 header 放行
      （读路径，写端点自有 _authenticate 闸）；带 X-Realm-Id 声明 →
      无法与 principal 对账，默认拒绝 403（M5 前旧行为是按 default 库
      fence 409，但「不带 header 也不可能跨 realm」的反面是「带 header
      必须有已验证身份」，匿名声明不再被信任）；
    - epoch 校验：声明 epoch 与 effective realm 库 realm_state 不符 →
      409（旧 epoch 实例拒写，T6）。
    """
    from ledger import realm as ledger_realm
    try:
        claimed_epoch = int(x_realm_epoch) if x_realm_epoch is not None else None
    except ValueError:
        raise HTTPException(status_code=400, detail="X-Realm-Epoch 必须是整数")
    binding = _request_realm_binding.get()
    if x_realm_id is None and claimed_epoch is None:
        return  # 无声明：effective realm 已由绑定选库决定，无跨 realm 面
    principal_realm = None
    skip_principal_check = False
    if _principal is not None:
        if _principal.get("principal_id") != "auth-disabled":
            principal_realm = _principal.get("realm_id")
        else:
            # auth-disabled 测试/过渡开关：不做 principal 对账，fence
            # 退化为纯库 realm_state 校验（M5 前旧行为，见下方 409 路径）。
            skip_principal_check = True
    elif not _auth_enabled():
        # 认证关闭（测试/过渡）：匿名请求不做 principal 对账，落库校验。
        skip_principal_check = True
    effective_realm = (binding.get("realm_id") if binding else None) \
        or principal_realm
    if binding is None:
        # 匿名/未绑定请求带 realm 声明：默认拒绝（声明无法与已验证
        # principal 对账）。绑定 token 路径 binding 必非 None；
        # auth-disabled 测试开关豁免（principal_realm 已放行）。
        if _principal is None and x_realm_id is not None \
                and not skip_principal_check:
            raise HTTPException(
                status_code=403,
                detail="realm fence 默认拒绝：X-Realm-Id 声明需持可验证"
                       "该 realm 的凭证（effective_realm 只来自已验证 "
                       "principal，不来自客户端 header）")
    if x_realm_id is not None and effective_realm is not None \
            and x_realm_id != effective_realm:
        raise HTTPException(
            status_code=403,
            detail="realm fence 默认拒绝：凭证绑定 realm "
                   f"{effective_realm}，X-Realm-Id 声明 {x_realm_id}")
    conn = _connect_rw(_db_path())
    try:
        ledger_realm.verify_realm(conn, x_realm_id, claimed_epoch)
    except ledger_realm.RealmFenceError as exc:
        raise HTTPException(status_code=409, detail=f"realm fence: {exc}") from exc
    finally:
        conn.close()


router = APIRouter(prefix="/api/v1", dependencies=[Depends(_realm_fence_dep)])


@router.get("/whoami")
def whoami(principal: dict = Depends(_authenticate)) -> dict:
    """REALM-DISC s2：调用方身份自描述（管理台 capability 显隐数据源）。

    只回显服务端已验证的身份字段，绝不采信客户端自报；capabilities 对
    dispatcher 过渡凭证回空列表（其权力隐含于 token_kind=dispatcher，
    require_caps 闸放行）， capability token 回账本签发的 scopes 真相。
    """
    return {"principal_id": principal.get("principal_id") or "unknown",
            "capabilities": principal.get("capabilities") or [],
            "token_kind": principal.get("token_kind") or "unknown",
            "realm_id": principal.get("realm_id")}


@router.get("/meta")
def server_meta() -> dict:
    """开源版本化（2026-11-26）：服务端版本元数据（无需鉴权，弱信息）。

    返回 {server_version, git_commit, deployed_at, min_client_version}：
    server_version 取仓库根 VERSION 文件，git_commit 取 COMMIT 文件
    （发版脚本生成，运行时不必 exec git），deployed_at 为服务进程启动
    时刻。客户端据此做最低版本闸与问题上报附版本。
    """
    from ledger import server_meta as _sm
    return _sm.meta()


def require_caps(*caps: str):
    """capability scope 闸（ADR-REALM-v1 M5 终态）。

    所有 principal 走显式 capability_grants：dispatcher token 与短期
    capability token 一视同仁——capabilities 列表（grant 显式授权，
    _authenticate 已从服务端 grant 真相投影）覆盖任一所需 capability
    即放行，不再有 token_kind=='dispatcher' 的隐含全权旁路
    （legacy_bridge 全权映射已退役）。auth-disabled 测试开关保留。
    """
    def dep(principal: dict = Depends(_authenticate)) -> dict:
        if principal.get("principal_id") == "auth-disabled":
            return principal
        if not any(c in (principal.get("capabilities") or []) for c in caps):
            raise HTTPException(status_code=403,
                                detail=f"token 缺少 capability:"
                                       f" {'/'.join(caps)}")
        return principal
    return dep


# ---------- ADR-REALM-v1 M5：global-admin 端点真 fence ----------
#
# M5 前置补偿闸（denylist）已退役，被真 fence 取代：global-admin 端点
# （realm 清单/桥管理/config reload 等跨 realm 全局资源）的授权模型
# 终态——realm 绑定 token 的显式 capability bundle 本就不含跨 realm
# 全局管理权（family Owner 包=task.dispatch/task.read/write/
# approval.*/pairing.create，scope=realm:family），effective_realm 从
# 已验证 principal 推导，绑定 realm token 天然够不到全局端点。
# 本闸保留为显式语义闸：realm 绑定 token 访问 global-admin 端点
# 一律 403 + 审计（不再是"补偿"，而是 fence 的组成部分——全局资源
# 不属于任何单一 realm，realm-scoped 凭证按定义无权访问）。

def global_admin_only(*caps: str):
    """global-admin 端点 fence：realm 绑定 token 一律 403 + 审计，其余走
    require_caps 显式 capability 语义（auth-disabled / admin.ops
    capability 放行）。绑定 realm token 只能操作本 realm 资源，
    全局管理面（realm 清单/桥管理/config reload 等）对它封闭——
    这是 fence 终态，非临时补偿。"""
    def dep(principal: dict = Depends(_authenticate),
            _request: Request = None) -> dict:
        binding = _request_realm_binding.get()
        if binding:
            endpoint = (f"{_request.method} {_request.url.path}"
                        if _request is not None else "unknown")
            _audit_global_admin_denied(principal, binding, endpoint)
            raise HTTPException(
                status_code=403,
                detail="global-admin 端点对 realm 绑定 token 关闭"
                       f"（M5 fence；绑定 realm: {binding.get('realm_id')}）")
        # 未绑定 token：显式 capability 判定（auth-disabled / admin.ops
        # capability 放行；其余 403）。
        if principal.get("principal_id") == "auth-disabled":
            return principal
        if not any(c in (principal.get("capabilities") or []) for c in caps):
            raise HTTPException(status_code=403,
                                detail=f"token 缺少 capability:"
                                       f" {'/'.join(caps)}")
        return principal
    return dep


def _audit_global_admin_denied(principal: dict, binding: dict,
                               endpoint: str) -> None:
    """authz.global_admin_denied 审计事件（落 default realm 库——管理面
    审计的唯一真源）。审计失败绝不放大为 500：拒绝本身已生效。"""
    try:
        conn = _connect_rw(_default_realm_db_path())
        try:
            from ledger.observability import write_event
            write_event(
                conn, event_type="authz.global_admin_denied",
                aggregate_type="authz",
                aggregate_id=binding.get("realm_id") or "unknown",
                actor_type="system",
                actor_id=(principal.get("origin_principal")
                          or principal.get("principal_id") or ""),
                payload={"principal_id": principal.get("principal_id"),
                         "origin_principal": principal.get("origin_principal"),
                         "realm_id": binding.get("realm_id"),
                         "endpoint": endpoint or "unknown",
                         "token_kind": principal.get("token_kind"),
                         "reason": "realm-bound token 访问 global-admin 端点"
                                   "（M5 补偿闸）"})
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # 审计失败不阻断 403


def _default_realm_db_path() -> str:
    """default realm 库路径（跨 realm 管理面审计落点；与选库 contextvar
    无关——绑定 token 的请求已被切到本 realm 库，审计必须回 default）。"""
    from ledger.realm_db import from_env as _router_from_env
    return str(_router_from_env().realm_db_path("default"))


def bound_realm_id() -> str | None:
    """当前请求 token 的绑定 realm（服务端事实；未绑定返回 None）。

    供端点内做『realm token 只见本 realm』过滤（如 available-hosts）。
    """
    binding = _request_realm_binding.get()
    return binding.get("realm_id") if binding else None


# ADR-REALM-v1 §7-6：token→realm 绑定请求级缓存。_authenticate 验证绑定
# token 后写入（contextvars 协程安全），_db_path 读取实现按 realm 选库。
import contextvars as _contextvars
_request_realm_binding: _contextvars.ContextVar = _contextvars.ContextVar(
    "ledger_request_realm_binding", default=None)


def _db_path() -> str:
    # ADR-REALM-v1 §7-3/§7-6：服务端 Realm Context 选库，客户端传参永远
    # 到不了这里。优先级：
    # 1. 请求级 token→realm 绑定（_authenticate 验证后写入 contextvar）；
    # 2. 部署侧 env LEDGER_REALM（P0 注入，过渡期保留）；
    # 3. LEDGER_DB 单库模式（存量部署零改动）。
    binding = _request_realm_binding.get()
    if binding:
        return binding["db_path"]
    realm = os.environ.get("LEDGER_REALM")
    if realm:
        from ledger.realm_db import RealmDatabaseRouter, RealmContextError
        router = RealmDatabaseRouter.from_env()
        router.ensure_default_migration()
        try:
            return str(router.resolve({"realm_id": realm}))
        except RealmContextError as exc:
            raise HTTPException(status_code=500, detail=f"Realm 选库失败: {exc}")
    path = os.environ.get("LEDGER_DB")
    if not path:
        raise HTTPException(status_code=500, detail="环境变量 LEDGER_DB 未设置")
    return path


def _connect(path: str) -> sqlite3.Connection:
    if not Path(path).exists():
        raise HTTPException(status_code=500, detail=f"数据库不存在: {path}")
    # FIX-LOCKSTORM：统一走 ledger.db.connect（只读不切换 journal_mode；
    # busy_timeout/synchronous 统一，跨线程守卫默认开）
    from ledger import db as _db
    conn = _db.connect(path, read_only=True)
    conn.row_factory = sqlite3.Row
    return conn


def _connect_rw(path: str) -> sqlite3.Connection:
    if not Path(path).exists():
        raise HTTPException(status_code=500, detail=f"数据库不存在: {path}")
    from ledger import db as _db
    conn = _db.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_approval_token_column() -> None:
    """merge_requests.approval_token / g15_token：ALTER TABLE 幂等添加
    （app 明文 token，只返回给审批方）。"""
    try:
        conn = _connect_rw(_db_path())
    except HTTPException:
        return
    try:
        try:
            # 先幂等重建/补齐 pipeline 结构（g15 列 + merge_decisions 表），
            # 再 ALTER 明文 token 列——重建会丢掉后加的列，顺序不能反
            from ledger.change_risk import ensure_pipeline_schema
            ensure_pipeline_schema(conn)
        except Exception:
            pass
        for col in ("approval_token", "g15_token"):
            try:
                conn.execute(f"ALTER TABLE merge_requests ADD COLUMN {col} TEXT")
            except Exception:
                pass  # 列已存在（重复启动）
        conn.commit()
    finally:
        conn.close()


def _token_ok(row: sqlite3.Row, token: str) -> bool:
    """校验审批 token：优先比对 approval_token 明文；否则回退 token hash。"""
    stored = row["approval_token"] if "approval_token" in row.keys() else None
    if stored:
        return secrets.compare_digest(token, stored)
    h = row["approval_token_hash"]
    if not h:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    return secrets.compare_digest(digest, h)


def _find_task(conn: sqlite3.Connection, prefix: str) -> dict:
    """前缀解析 task：精确命中优先；前缀歧义报错。"""
    if not prefix or not all(c.isalnum() or c in "-." for c in prefix):
        raise HTTPException(status_code=400, detail="非法任务前缀")
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                       (prefix,)).fetchone()
    if row:
        return dict(row)
    rows = conn.execute("SELECT * FROM tasks WHERE task_id LIKE ?"
                        " ORDER BY created_at", (prefix + "%",)).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail=f"任务不存在: {prefix}")
    if len(rows) > 1:
        raise HTTPException(status_code=409,
                            detail=f"任务前缀歧义（{len(rows)} 个匹配），请用更长前缀")
    return dict(rows[0])


def _bj(iso: str | None) -> str | None:
    """UTC ISO → 北京时间 ISO（展示层统一东八区）。"""
    if not iso:
        return None
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJT).isoformat()


def _g15_risk_summary(raw: str | None) -> dict:
    """risk_report JSON → app 展示摘要（hits 前 3 条 check/detail）。"""
    if not raw:
        return {"hits": []}
    try:
        report = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {"hits": []}
    return {"hits": [{"check": h.get("check"),
                      "severity": h.get("severity"),
                      "detail": h.get("detail", "")}
                     for h in (report.get("hits") or [])[:3]]}


# ---- 坏卡隔离（2026-11-25/26 实证）：任一卡构建失败曾静默拖垮整组卡 ----
# 任一卡构建抛异常 → 该卡降级为"卡片构建失败"占位卡（detail 含原始异常摘要），
# 其余卡不受影响；每次失败记 warning 日志 + meta.broken_cards 计数（客户端可见）。
def _row_get(row: sqlite3.Row, key: str, default=None):
    """字段缺失(None)兜底：占位卡需尽量带出 task_id 便于定位，而不是 KeyError。"""
    try:
        val = row[key]
    except (KeyError, IndexError):
        return default
    return default if val is None else val


def _row_err(row: sqlite3.Row, key: str) -> object:
    """占位卡辅助：取不出/为空返回 ''（不混入 None，占位卡 detail 可读）。"""
    v = _row_get(row, key)
    return v if v not in (None,) else ""


def _broken(kind: str, err: BaseException, row=None, section: str = "") -> dict:
    """坏卡占位：kind=broken_card，detail 带原始异常摘要，origin_kind 回标。"""
    first = (str(err).strip().splitlines() or [""])[0][:200]
    exc_summary = f"{type(err).__name__}: {first}"
    card = {
        "kind": "broken_card",
        "origin_kind": kind,
        "severity": "high",
        "detail": exc_summary,
    }
    if row is not None:
        tid = _row_err(row, "task_id")
        if tid:
            card["task_id"] = tid
        tt = _row_err(row, "task_title")
        if tt:
            card["task_title"] = tt
        mr = _row_err(row, "merge_request_id")
        if mr:
            card["merge_request_id"] = mr
    log.warning("inbox 卡片构建失败: task_id=%s kind=%s error=%s",
                card.get("task_id"), kind, exc_summary)
    return card


def _isolate(kind: str, builder, row=None, section: str = ""):
    """逐卡 try/except 隔离：单卡失败→占位卡，正常卡不受影响。"""
    try:
        return builder()
    except Exception as err:
        return _broken(kind, err, row=row, section=section)


def _isolate_list(cards, section: str = "") -> list:
    """二次兜底：外源卡已建好但单张校验失败→占位（如 None 混入）。"""
    out = []
    for card in cards or []:
        if isinstance(card, dict):
            out.append(card)
        else:
            out.append(_broken(section or "unknown", TypeError("非 dict 卡"),
                               row=None, section=section))
    return out


@router.get("/realm/manifest")
def realm_manifest(principal: dict = Depends(_authenticate)) -> dict:
    """ADR-REALM-v1 §7-1（M0/M1）+ §7-6：账本签署 Realm Manifest。

    桥（持现有 token）经 GET /api/v1/server-info 透传给客户端；
    账本是唯一签署者，桥只传递不拥有。realm_id 永不变，
    realm_epoch 仅迁移/恢复时递增（D1/D4）。

    §7-6 扩展：按调用者 realm（token 绑定选库后的 _db_path 真源）返回
    {realm_id, server_version, min_client_version, realm_display}——
    客户端"导入服务器"配对路径按 realm_display 展示、按
    min_client_version 判兼容。绑定 realm token 自动落到对应 realm 库，
    新 realm 的配对路径与 default 完全同构。
    """
    from ledger import realm_identity
    conn = _connect_rw(_db_path())
    try:
        manifest = realm_identity.sign_manifest(conn)
    except realm_identity.RealmIdentityError as exc:
        raise HTTPException(status_code=500, detail=f"realm identity: {exc}")
    finally:
        conn.close()
    # realm_display 从注册表取（default 未 provision 时回退"默认"）
    realm_display = None
    try:
        from ledger import realm_provision as _rp
        from ledger.realm_db import from_env as _router_from_env
        realm_display = _rp.realm_display_of(
            _router_from_env(), manifest["realm_id"])
    except Exception:
        realm_display = manifest["realm_id"]
    return {"manifest": manifest, "signed_by": "ledger",
            "realm_id": manifest["realm_id"],
            "realm_display": realm_display,
            "server_version": SERVER_VERSION,
            "min_client_version": MIN_CLIENT_VERSION}


@router.get("/manifest")
def discovery_manifest() -> dict:
    """REALM-DISC s1：账本发现 manifest（客户端启动/配对入口）。

    deck 影子账本事故根治：账本地址（ledger_url）由账本 Ed25519 私钥
    签署进 manifest，客户端验签后取地址，取代 prefs_inbox_url 手填与
    "记忆主机名"派单——伪造账本没有私钥签不出有效 manifest。
    验签算法与 realm_identity.verify_manifest 相同，客户端必须同时
    查 expires_at 拒绝过期（server 侧 24h TTL）。
    老客户端拿不到本端点时回退现有手填路径（见任务书 s1-3），不锁死。
    无鉴权：配对前客户端还没有 token；安全性由签名保证而非传输层保密。
    """
    from ledger import manifest_disc
    try:
        conn = _connect_rw(_db_path())
    except HTTPException:
        raise
    try:
        manifest_disc.ensure_manifest_schema(conn)
        manifest = manifest_disc.build_discovery_manifest(conn)
        manifest_disc.record_discovery(conn, manifest)
        return {"manifest": manifest, "signed_by": "ledger"}
    except manifest_disc.ManifestDiscoveryError as exc:
        raise HTTPException(status_code=503,
                            detail=f"manifest discovery: {exc}") from exc
    except Exception as exc:
        raise HTTPException(status_code=500,
                            detail=f"manifest 签署失败: {exc}") from exc
    finally:
        conn.close()


@router.get("/health")
def health() -> dict:
    """测试/健康检查端点：验证服务存活 + DB 可读（不做任何写入）。"""
    db_path = os.environ.get("LEDGER_DB")
    info: dict = {"ok": True, "db_configured": bool(db_path)}
    if db_path:
        info["db_path"] = db_path
        try:
            conn = _connect(db_path)
            try:
                tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
                mrs = conn.execute("SELECT COUNT(*) FROM merge_requests").fetchone()[0]
                info["db_ok"] = True
                info["counts"] = {"tasks": tasks, "merge_requests": mrs}
            finally:
                conn.close()
        except HTTPException as e:
            info["ok"] = False
            info["db_ok"] = False
            info["error"] = e.detail
        except Exception as e:
            info["ok"] = False
            info["db_ok"] = False
            info["error"] = str(e)
    # FIX-LOCKSTORM 观测：sqlite 锁等待直方图（重试/耗尽计数 + p50/p99 ms）
    from ledger import db as _db
    info["db_lock_stats"] = _db.db_lock_stats()
    info["generated_at"] = _bj(datetime.now(timezone.utc).isoformat())
    return info


class _EchoBody(BaseModel):
    model_config = {"extra": "allow"}
    message: Optional[str] = None


@router.get("/test")
def test_get(q: Optional[str] = None) -> dict:
    """测试端点：回显请求参数，验证服务连通性（不做任何写入）。"""
    return {
        "ok": True,
        "endpoint": "GET /api/v1/test",
        "echo": {"q": q},
        "time_bjt": _bj(datetime.now(timezone.utc).isoformat()),
    }


@router.post("/test")
def test_post(body: Optional[_EchoBody] = None) -> dict:
    """测试端点：回显请求体，验证 POST 链路（不做任何写入）。"""
    payload = body.model_dump(exclude_none=True) if body is not None else {}
    return {
        "ok": True,
        "endpoint": "POST /api/v1/test",
        "echo": payload,
        "time_bjt": _bj(datetime.now(timezone.utc).isoformat()),
    }


@router.get("/eligible-targets")
def eligible_targets(principal: dict = Depends(_authenticate)) -> dict:
    """ADR-REALM-v1 D2：app/CLI 主机-CLI 选择器数据源。

    返回 能力∩授权∩就绪 的 Eligible Targets（非裸目录）：每条 route 带
    configured/ready/authorized/eligible 与未入围 reason。用户的选择回填
    合同 host/backend 即 requested，调度器解析为 resolved 并落路由证据。"""
    from ledger import targets as route_targets
    conn = _connect_rw(_db_path())
    try:
        bridges = route_targets_bridges()
        return route_targets.eligible_targets(conn, bridges)
    finally:
        conn.close()


def route_targets_bridges() -> dict:
    """从 runner.json 装配全部桥客户端（Eligible Targets 就绪探测用）。"""
    from ledger.bridge_client import BridgeClient
    try:
        from ledger.runner import ROOT
        cfg = json.loads((ROOT / "data" / "runner.json").read_text())
    except Exception:
        return {}
    bridges: dict = {}
    for host, b in (cfg.get("bridges") or {}).items():
        try:
            token = (ROOT / b["token_file"]).read_text().strip()
        except Exception:
            continue
        bridges[host] = BridgeClient(b["base"], token, host_id=host)
    return bridges


def _redispatch_grace_seconds() -> float:
    """等待重派卡 grace：1 个 tick 周期（runner.json tick_seconds，缺省 20s）。

    读不到配置时按 20s 缺省——宁可晚出卡一个周期，不可与 monitor 判死
    →retry 重派的正常间隙抢跑（native-resume-01 的真空期是小时级，
    20s 粒度足够）。
    """
    try:
        from ledger.runner import ROOT
        cfg = json.loads((ROOT / "data" / "runner.json").read_text())
        return float(cfg.get("tick_seconds", 20))
    except Exception:
        return 20.0


@router.get("/inbox")
def inbox(_principal: None = Depends(_try_authenticate)) -> dict:
    """Owner Inbox；新增数据源保持独立 kind，旧客户端可跳过未知项。

    可选认证（REALM-INBOX-01）：带 Bearer 时按 token→realm 绑定选库
    （配对设备只看本 realm 待处理）；不带 token 维持 default 库，
    兼容存量免 token 客户端。"""
    conn = _connect_rw(_db_path())
    try:
        now = datetime.now(timezone.utc).isoformat()

        # open MR 无 token → 生成 32hex 存入（app 审批凭证）
        for r in conn.execute(
                "SELECT merge_request_id FROM merge_requests"
                " WHERE status='open' AND (approval_token IS NULL"
                " OR approval_token='')").fetchall():
            conn.execute(
                "UPDATE merge_requests SET approval_token=?, updated_at=?"
                " WHERE merge_request_id=?",
                (secrets.token_hex(16), now, r["merge_request_id"]))
        conn.commit()

        from ledger.g15_llm_review import (judge_recorded,
                                           latest_judge_evidence,
                                           llm_review_card)
        def _merge_approval_card(r):
            return {
                "kind": "merge_approval",
                "severity": "high",
                "merge_request_id": r["merge_request_id"],
                "mr_prefix": r["merge_request_id"],  # app 审批/证据页直接可用
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "host_id": r["host_id"],
                "session_id": r["session_key"] or "",  # 证据页拉 worktree 摘要用
                "head_sha": r["head_sha"],
                "target_branch": r["target_branch"],
                "expires_at": _bj(r["approval_expires_at"]),
                "approval_expires_at": _bj(r["approval_expires_at"]),
                "session_key": r["session_key"],
                "approval_token": r["approval_token"],
                # G15-LLM-A：LLM 复核预审意见（critical/high blocking=false 复核过）
                **({"llm_review": llm_review_card(latest_judge_evidence(
                    conn, r["merge_request_id"]))}
                   if judge_recorded(conn, r["merge_request_id"]) else {}),
            }
        merge_approvals = [_isolate("merge_approval",
                                    lambda r=r: _merge_approval_card(r),
                                    row=r, section="merge_approvals")
                           for r in conn.execute(
            "SELECT mr.*, a.session_key, a.host_id, t.title AS task_title"
            " FROM merge_requests mr"
            " JOIN attempts a ON a.attempt_id=mr.attempt_id"
            " JOIN tasks t ON t.task_id=mr.task_id"
            " WHERE mr.status='open' ORDER BY mr.created_at")]

        # FIX-27a：G1.5 二次批准卡（app 端批2 入口）
        # g15_blocked 且无明文 token（老数据）→ 补生成存库
        for r in conn.execute(
                "SELECT merge_request_id FROM merge_requests"
                " WHERE status='approved' AND g15_status='blocked'"
                " AND (g15_token IS NULL OR g15_token='')").fetchall():
            conn.execute(
                "UPDATE merge_requests SET g15_token=?, updated_at=?"
                " WHERE merge_request_id=?",
                (secrets.token_hex(16), now, r["merge_request_id"]))
        conn.commit()

        def _g15_card(r):
            anomaly_raw = r["anomaly_flags"]
            anomaly_flags = json.loads(anomaly_raw) if anomaly_raw else []
            if not isinstance(anomaly_flags, list):
                raise TypeError("anomaly_flags 非 JSON 数组")
            return {
                "kind": "g15_approval",
                "severity": "high",
                "merge_request_id": r["merge_request_id"],
                "mr_prefix": r["merge_request_id"],
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "host_id": r["host_id"],
                "session_id": r["session_key"] or "",
                "head_sha": r["head_sha"],
                "target_branch": r["target_branch"],
                "risk_tier": r["risk_tier"],
                "risk_report": _g15_risk_summary(r["risk_report"]),
                "g15_expires_at": _bj(r["g15_expires_at"]),
                "approval_expires_at": _bj(r["g15_expires_at"]),
                "session_key": r["session_key"],
                "g15_token": r["g15_token"],
                # G15-REJECT：app 拒绝按钮所需字段（等价批2，token 同一张卡）
                "reject_url": f"/api/v1/mr/{r['merge_request_id'][:8]}/reject",
                "reject_token": r["g15_token"],
                # APPROVAL-ANOMALY：批2 异常标志（非空时批2 须带确认参数，服务端强制）
                "anomaly_flags": anomaly_flags,
                # G15-LLM-A：LLM 预审意见（critical 必附；high 拒审时附理由）
                **({"llm_review": llm_review_card(latest_judge_evidence(
                    conn, r["merge_request_id"]))}
                   if judge_recorded(conn, r["merge_request_id"]) else {}),
            }
        g15_approvals = [_isolate("g15_approval",
                                  lambda r=r: _g15_card(r),
                                  row=r, section="g15_approvals")
                         for r in conn.execute(
            "SELECT mr.*, a.session_key, a.host_id, t.title AS task_title"
            " FROM merge_requests mr"
            " JOIN attempts a ON a.attempt_id=mr.attempt_id"
            " JOIN tasks t ON t.task_id=mr.task_id"
            " WHERE mr.status='approved' AND mr.g15_status='blocked'"
            " ORDER BY mr.created_at")]

        # G15-STALE：批2 过期且超过 24h 未处理的 g15_blocked MR 出提醒卡
        # （不自动改派，主权留人）。owner_reject 过则附拒因摘要。
        from ledger.change_risk import (G15_STALE_AFTER_S, g15_reject_reason_summary,
                                        g15_stale_hours)
        _now_dt = datetime.now(timezone.utc)
        g15_stale = []
        for r in [_isolate("g15_stale_row",
                           lambda r=r: dict(r),
                           row=r, section="g15_stale")
                  for r in conn.execute(
                "SELECT mr.merge_request_id, mr.task_id, mr.g15_expires_at,"
                " mr.risk_tier, mr.updated_at, t.title AS task_title"
                " FROM merge_requests mr JOIN tasks t ON t.task_id=mr.task_id"
                " WHERE mr.status='approved' AND mr.g15_status='blocked'"
                " ORDER BY mr.g15_expires_at")]:
            if r.get("kind") == "broken_card":
                g15_stale.append(r)
                continue
            def _stale_card(r=r):
                hours = g15_stale_hours(r["g15_expires_at"], _now_dt)
                if hours is None or hours < G15_STALE_AFTER_S / 3600.0:
                    return None
                card = {
                    "kind": "g15_stale",
                    "severity": "high",
                    "merge_request_id": r["merge_request_id"],
                    "mr_prefix": r["merge_request_id"][:8],
                    "task_id": r["task_id"],
                    "task_title": r["task_title"],
                    "risk_tier": r["risk_tier"],
                    "g15_expires_at": _bj(r["g15_expires_at"]),
                    "stale_hours": round(hours, 1),
                }
                reject_summary = g15_reject_reason_summary(
                    conn, r["merge_request_id"])
                if reject_summary:
                    card["reject_reason"] = reject_summary
                return card
            card = _isolate("g15_stale", _stale_card, row=r,
                            section="g15_stale")
            if card is None:
                continue
            g15_stale.append(card)

        def _blocked_card(r):
            return {
                "kind": "blocked_task",
                "severity": "medium",
                "task_id": r["task_id"],
                "title": r["title"],
                "task_title": r["title"],  # app InboxItem 读 task_title（2026-11-17 无标题事故）
                "blocked_reason": r["blocked_reason"],
            }
        blocked_tasks = [_isolate("blocked_task",
                                  lambda r=r: _blocked_card(r),
                                  row=r, section="blocked_tasks")
                         for r in conn.execute(
            "SELECT * FROM tasks WHERE status='blocked' ORDER BY updated_at")]

        def _lost_card(r):
            return {
                "kind": "lost_attempt",
                "severity": "low",
                "attempt_id": r["attempt_id"],
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "status": r["status"],
                "host_id": r["host_id"],
            }
        from ledger.inbox_cards import sql_task_not_terminal
        lost_attempts = [_isolate("lost_attempt",
                                  lambda r=r: _lost_card(r),
                                  row=r, section="lost_attempts")
                         for r in conn.execute(
            "SELECT a.*, t.title AS task_title FROM attempts a "
            "JOIN tasks t ON t.task_id=a.task_id "
            "WHERE a.status IN ('suspected','lost')"
            # HOTFIX 2026-11-26：终态任务不出失联卡（f7b06c6d 已 merged
            # 仍显示失联实证）；终态过滤统一走 inbox_cards helper
            f" AND {sql_task_not_terminal('t')} ORDER BY a.updated_at")]

        def _lease_card(r):
            return {
                "kind": "lease_expired_attempt",
                "severity": "low",
                "attempt_id": r["attempt_id"],
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "host_id": r["host_id"],
                "lease_until": _bj(r["lease_until"]),
            }
        lease_expired = [_isolate("lease_expired_attempt",
                                  lambda r=r: _lease_card(r),
                                  row=r, section="lease_expired")
                         for r in conn.execute(
            "SELECT a.*, t.title AS task_title FROM attempts a "
            "JOIN tasks t ON t.task_id=a.task_id "
            "WHERE a.status='running' AND a.lease_until IS NOT NULL "
            "AND a.lease_until < ? ORDER BY a.lease_until", (now,))]

        # MERGE-CONFLICT-CARD（2026-11-27 disp-8cb56fbb 实证：merge_conflict
        # 挂一天零卡——blocked_task 卡只投 status=blocked 的任务，而
        # merge_conflict 的 MR 对应任务还是 awaiting_merge）：MR 卡
        # merge_conflict 且任务非终态 → high 卡，含冲突详情+建议动作。
        try:
            from ledger.inbox_cards import merge_conflict_cards
            merge_conflicts = _isolate_list(merge_conflict_cards(conn),
                                            "merge_conflicts")
        except Exception as err:
            merge_conflicts = [_broken("merge_conflict", err,
                                       section="merge_conflicts")]

        # REDISPATCH-WAIT-CARD（2026-11-27 native-resume-01 实证：工人撞
        # 死线 lost 后任务挂 running ~5h——非 blocked、无待批、无卡）：
        # 任务 running/dispatched 且最新 attempt 为终态超 1 个 tick 周期
        # → medium"等待重派"卡；重派成功或任务转态自动消卡。
        try:
            from ledger.inbox_cards import redispatch_wait_cards
            redispatch_waits = _isolate_list(
                redispatch_wait_cards(conn,
                                      grace_seconds=_redispatch_grace_seconds()),
                "redispatch_waits")
        except Exception as err:
            redispatch_waits = [_broken("redispatch_wait", err,
                                        section="redispatch_waits")]

        # G15-LLM-A：reviewing 卡点诊断卡（缺 G0 快照/缺 head/门禁未跑等
        # 具体前置显式化；reviewing→MR 创建依赖的每个静默 return 对应一条
        # 可读的 hold_reason，不再"任务永远 pending/reviewing 无解释"）
        reviewing_stalls = []
        try:
            from ledger.core import Ledger as _Ledger
            _L = _Ledger(_db_path())
            try:
                _gr = _L.gate_runner
            except AttributeError:
                from ledger.gates import GateRunner as _GR
                _gr = _GR(_L, {}, notify=lambda t: None)
            try:
                for r in conn.execute(
                        "SELECT task_id, title FROM tasks"
                        " WHERE status='reviewing' ORDER BY updated_at"):
                    def _stall_card(r=r):
                        reasons = _gr.reviewing_hold_reasons(r["task_id"])
                        if not reasons:
                            return None
                        return {
                            "kind": "reviewing_stalled",
                            "severity": "high",
                            "task_id": r["task_id"],
                            "task_title": r["title"],
                            "hold_reasons": reasons,
                        }
                    card = _isolate("reviewing_stalled", _stall_card,
                                    row=r, section="reviewing_stalled")
                    if card is not None:
                        reviewing_stalls.append(card)
            finally:
                _L.close()
        except Exception as err:
            reviewing_stalls = [_broken("reviewing_stalled", err,
                                        section="reviewing_stalled")]

        items = (merge_conflicts + merge_approvals + g15_approvals + g15_stale
                 + blocked_tasks + redispatch_waits + lost_attempts
                 + lease_expired + reviewing_stalls)

        # FIX-18 缺口3：分配器 BLOCK 决策卡（QUARANTINE/STALE_SCHEDULER 等曾完全静默）。
        # 表不存在时静默跳过（老库未跑过新 allocator 前无该表）
        session_blocks = []
        try:
            from ledger.session_allocator import SessionAllocator as _SA
            actions = _SA.BLOCK_ACTIONS
        except Exception:
            actions = {}
        try:
            def _session_block_card(r):
                return {
                    "kind": "session_block",
                    "severity": "high",
                    "task_id": r["task_id"],
                    "task_title": r["title"],
                    "reason_code": r["reason_code"],
                    "binding_id": r["binding_id"],
                    "suggested_action": actions.get(r["reason_code"], "人工介入排查"),
                    "blocked_at": _bj(r["created_at"]),
                # HOTFIX 2026-11-25：投影表历史行不随任务终态自清（X-ALIGN
                # cancelled / evidence merged 后卡滞留异常栏实证）——join 任务
                # 当前状态，终态任务的历史 block 行不再出卡
                }
            session_blocks = [_isolate("session_block",
                                       lambda r=r: _session_block_card(r),
                                       row=r, section="session_blocks")
                              for r in conn.execute(
                "SELECT sb.*, t.title, t.status tstatus FROM session_blocks sb"
                " LEFT JOIN tasks t ON t.task_id=sb.task_id"
                " WHERE t.task_id IS NULL"
                f" OR {sql_task_not_terminal('t')}"
                " ORDER BY sb.created_at DESC LIMIT 50")]
        except Exception as err:
            session_blocks = [_broken("session_block", err,
                                      section="session_blocks")]
        items = session_blocks + items
        # REASSIGN-CONSISTENCY（2026-11-24）：reconciler 超限转 QUARANTINED 的
        # UNKNOWN 孤儿绑定出"待人工"卡（事故档 manual-reassign-unknown-binding
        # 修法2——曾无限静默退避搁浅 22 小时）。卡由 reconciler 以幂等事件落库，
        # 此处仅投影；旧客户端跳过未知 kind。
        try:
            from ledger.session_reconciler import QUARANTINE_INBOX_KIND
            def _quarantine_card(payload):
                if not isinstance(payload, dict):
                    raise TypeError("payload_json 非 JSON 对象")
                return {
                    "kind": QUARANTINE_INBOX_KIND,
                    "severity": "high",
                    "task_id": payload.get("task_id"),
                    "task_title": payload.get("task_title"),
                    "reason_code": payload.get("reason_code"),
                    "binding_id": payload.get("binding_id"),
                    "suggested_action": payload.get("suggested_action"),
                    "quarantined_at": payload.get("quarantined_at"),
                }
            quarantine_cards = [_isolate(QUARANTINE_INBOX_KIND,
                                         lambda p=p: _quarantine_card(p),
                                         section="quarantine_cards")
                                for p in (
                json.loads(r["payload_json"]) for r in conn.execute(
                    "SELECT payload_json FROM events"
                    " WHERE event_type='session.quarantine_inbox_card'"
                    " AND (payload_json NOT LIKE :tk"                    " OR json_extract(payload_json, '$.task_id') IN"
                    f" (SELECT task_id FROM tasks t WHERE {sql_task_not_terminal('t')}))"
                    " ORDER BY recorded_at DESC LIMIT 50",
                    {"tk": '%"task_id"%'}))]
        except Exception as err:
            quarantine_cards = [_broken(QUARANTINE_INBOX_KIND, err,
                                        section="quarantine_cards")]
        items = quarantine_cards + items
        # T6a：inbox 计划卡（审批主入口；plans 表不存在时静默跳过）
        try:
            from ledger.plan_flow import inbox_plan_cards
            plan_cards = _isolate_list(inbox_plan_cards(conn), "plan_cards")
            for card in plan_cards:
                card["kind"] = "plan_approval"  # FIX-20261120-1：与客户端分类单数一致（Android/桌面 ownerInboxGroup 均按单数），复数导致 17 张卡全落异常桶
        except Exception as err:
            plan_cards = [_broken("plan_approval", err, section="plan_cards")]
        items = plan_cards + items
        # T6b：inbox 批量卡（batch_token 非空且仍就绪的计划）
        try:
            from ledger.batch_merge import inbox_batch_cards
            batch_cards = _isolate_list(inbox_batch_cards(conn), "batch_cards")
        except Exception as err:
            batch_cards = [_broken("batch_merge", err, section="batch_cards")]
        items = batch_cards + items
        # RC-08：recovery 确认卡/合同 diff 卡（AWAITING_HUMAN 决策，闸门产生）
        try:
            from ledger.recovery_policy_gate import inbox_recovery_cards
            recovery_cards = _isolate_list(inbox_recovery_cards(conn),
                                           "recovery_cards")
        except Exception as err:
            recovery_cards = [_broken("recovery", err, section="recovery_cards")]
        items = recovery_cards + items
        # RC-11：recovery auto 熔断状态卡（OPEN/CANARY，状态机可观测）
        try:
            from ledger.recovery_auto_breaker import inbox_auto_breaker_cards
            breaker_cards = _isolate_list(inbox_auto_breaker_cards(conn),
                                          "breaker_cards")
        except Exception as err:
            breaker_cards = [_broken("auto_breaker", err,
                                     section="breaker_cards")]
        items = breaker_cards + items
        # FIX-13a：plan_item 卡（启动等待/被拦 409 原因，Owner Inbox 可见性）
        try:
            from ledger.plan_ops import inbox_plan_items
            plan_items = _isolate_list(inbox_plan_items(conn), "plan_items")
        except Exception as err:
            plan_items = [_broken("plan_item", err, section="plan_items")]
        items = plan_items + items
        # FIX-19：contract_suggestion 卡（L1 合同修正建议，一键采纳）
        try:
            from ledger.contract_preflight import inbox_contract_suggestions
            contract_suggestions = _isolate_list(
                inbox_contract_suggestions(conn), "contract_suggestions")
        except Exception as err:
            contract_suggestions = [_broken("contract_suggestion", err,
                                            section="contract_suggestions")]
        items = contract_suggestions + items
        def _ideas_triage():
            from ledger.ideas import stale_idea_count
            stale_ideas = stale_idea_count(conn, datetime.now(timezone.utc))
            return [{
                "kind": "ideas_triage",
                "severity": "low",
                "count": stale_ideas,
                "action": "去分诊",
                "older_than_days": 7,
            }] if stale_ideas else []
        try:
            ideas_triage = _ideas_triage()
        except Exception as err:
            ideas_triage = [_broken("ideas_triage", err, section="ideas_triage")]
        items = ideas_triage + items
        # AUTO-4：shadow 进度卡 + auto_merge 开关审计卡（表不存在时静默跳过）
        try:
            from ledger.auto_merge import inbox_auto_merge_cards
            auto_merge_cards = _isolate_list(inbox_auto_merge_cards(conn),
                                             "auto_merge_cards")
        except Exception as err:
            auto_merge_cards = [_broken("auto_merge", err,
                                        section="auto_merge_cards")]
        items = auto_merge_cards + items
        # CONFIG-DRIFT：配置对账未决卡投影（realm 幽灵/桥漂移/桥不健康；
        # 表不存在时静默跳过——老库未跑对账前无该表）
        try:
            from ledger.config_reconcile import inbox_config_drift_cards
            config_drift_cards = _isolate_list(
                inbox_config_drift_cards(conn), "config_drift_cards")
        except Exception as err:
            config_drift_cards = [_broken("config_drift", err,
                                          section="config_drift_cards")]
        items = config_drift_cards + items
        # EVIDENCE-DEGRADE：证据采集降级告警卡（merge_decisions 最近
        # evidence_degraded 事件；降级期间绝不送 LLM，自动重采，无需人工
        # 动作，仅告警可观测——2026-11-24 MR 6a334d50 实证）
        try:
            degrade_cards = []
            for r in [_isolate("evidence_degraded_row",
                               lambda r=r: dict(r), row=r,
                               section="degrade_cards")
                      for r in conn.execute(
                    "SELECT md.merge_request_id, md.evidence,"
                    " md.created_at, t.title AS task_title"
                    " FROM merge_decisions md"
                    " JOIN tasks t ON t.task_id=md.task_id"
                    " WHERE md.decision='evidence_degraded'"
                    " ORDER BY md.created_at DESC LIMIT 20")]:
                if r.get("kind") == "broken_card":
                    degrade_cards.append(r)
                    continue
                def _degrade_card(r=r):
                    try:
                        ev = json.loads(r["evidence"] or "{}")
                    except (json.JSONDecodeError, TypeError):
                        ev = {}
                    if not isinstance(ev, dict):
                        raise TypeError("evidence 非 JSON 对象")
                    meta = ev.get("full_diff_meta") or {}
                    return {
                        "kind": "evidence_degraded",
                        "severity": "medium",
                        "merge_request_id": r["merge_request_id"],
                        "mr_prefix": r["merge_request_id"],
                        "task_title": r["task_title"],
                        "reason": ev.get("reason"),
                        "detail": ev.get("detail"),
                        "empty_reason": meta.get("empty_reason"),
                        "auto_retry": bool(ev.get("auto_retry")),
                        "occurred_at": _bj(r["created_at"]),
                    }
                card = _isolate("evidence_degraded", _degrade_card,
                                row=r, section="degrade_cards")
                if card is not None:
                    degrade_cards.append(card)
            degrade_cards = degrade_cards[:3]  # 防刷屏：仅近 3 张
        except Exception as err:
            degrade_cards = [_broken("evidence_degraded", err,
                                     section="degrade_cards")]
        items = degrade_cards + items
        # FIX-EVIDENCE-CHAIN：--force 打回高亮卡（payload.forced=true 的事件）
        forced_rejections = []
        # HOTFIX 2026-11-26：终态任务不再出卡（owner 直修后任务已 cancelled，
        # 历史 forced 卡仍刷屏——与 quarantine/blocked 投影终态过滤同款语义）
        # HOTFIX-2：同一任务只投影最新一条拒因（多次二审拒=多张重复卡刷屏，
        # realm 单一任务挂 3 张实证）——GROUP BY 任务取每任务最新事件
        for r in conn.execute(
                "SELECT e.aggregate_id, e.payload_json, e.occurred_at"
                " FROM events e JOIN tasks t ON t.task_id=e.aggregate_id"
                " WHERE e.event_type='task.changes_requested'"
                f" AND {sql_task_not_terminal('t')}"
                " AND e.recorded_at = (SELECT MAX(e2.recorded_at) FROM events e2"
                "   WHERE e2.event_type='task.changes_requested'"
                "   AND e2.aggregate_id=e.aggregate_id)"
                " ORDER BY e.recorded_at DESC LIMIT 50"):
            def _forced_card(r=r):
                try:
                    payload = json.loads(r["payload_json"] or "{}")
                except (json.JSONDecodeError, TypeError) as e:
                    raise ValueError(f"payload_json 损坏: {e}") from e
                if not isinstance(payload, dict):
                    raise TypeError("payload_json 非 JSON 对象")
                if not payload.get("forced"):
                    return None
                return {
                    "kind": "forced_rejection",
                    "severity": "high",
                    "task_id": r["aggregate_id"],
                    "reason": payload.get("reason") or "",
                    "occurred_at": _bj(r["occurred_at"]),
                }
            card = _isolate("forced_rejection", _forced_card, row=r,
                            section="forced_rejections")
            if card is not None:
                forced_rejections.append(card)
        items = forced_rejections + items
        return {
            "generated_at": _bj(now),
            "meta": {"broken_cards": sum(1 for i in items
                                          if i.get("kind") == "broken_card")},
            "counts": {
                "auto_merge": len(auto_merge_cards),
                "plan_items": len(plan_items),
                "plan_approvals": len(plan_cards),
                "ideas_triage": len(ideas_triage),
                "batch_merges": len(batch_cards),
                "contract_suggestions": len(contract_suggestions),
                "merge_approvals": len(merge_approvals),
                "g15_approvals": len(g15_approvals),
                "evidence_degraded": len(degrade_cards),
                "g15_stale": len(g15_stale),
                "blocked_tasks": len(blocked_tasks),
                "session_blocks": len(session_blocks),
                "lost_attempts": len(lost_attempts),
                "lease_expired_attempts": len(lease_expired),
                "reviewing_stalled": len(reviewing_stalls),
                "merge_conflicts": len(merge_conflicts),
                "redispatch_waits": len(redispatch_waits),
                "config_drift": len(config_drift_cards),
            },
            "items": items,
        }
    finally:
        conn.close()


class IdeaBody(BaseModel):
    content: str
    source: str


class DevicePushBody(BaseModel):
    device_id: str
    push_provider: str
    push_token: str
    app_installation_id: Optional[str] = None


# ---------- Push 设备注册 / Outbox 审计（AND-RT-05A 接口位） ----------

@router.post("/push/devices")
def register_push_device(body: DevicePushBody,
                         principal: dict = Depends(_authenticate)) -> dict:
    """设备注册/刷新（app 端真接 FCM 后调用此接口上报 token）。"""
    conn = _connect_rw(_db_path())
    try:
        from ledger.push import register_device
        try:
            device = register_device(
                conn, device_id=body.device_id, push_provider=body.push_provider,
                push_token=body.push_token,
                app_installation_id=body.app_installation_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"ok": True, "device": device}
    finally:
        conn.close()


@router.delete("/push/devices/{device_id}")
def unregister_push_device(device_id: str,
                           principal: dict = Depends(_authenticate)) -> dict:
    conn = _connect_rw(_db_path())
    try:
        from ledger.push import unregister_device
        if not unregister_device(conn, device_id):
            raise HTTPException(status_code=404, detail=f"设备不存在: {device_id}")
        return {"ok": True}
    finally:
        conn.close()


@router.get("/push/devices")
def list_push_devices() -> dict:
    conn = _connect(_db_path())
    try:
        from ledger.push import list_devices
        devices = list_devices(conn)
        return {"count": len(devices), "items": devices}
    finally:
        conn.close()


@router.get("/push/outbox")
def push_outbox_audit(limit: int = 20) -> dict:
    conn = _connect(_db_path())
    try:
        from ledger.push import outbox_sample
        items = outbox_sample(conn, limit=max(1, min(limit, 200)))
        return {"count": len(items), "items": items}
    finally:
        conn.close()


@router.post("/push/dispatch")
def push_dispatch_now(principal: dict = Depends(_authenticate)) -> dict:
    """手动触发一轮 dispatcher：扫事件 → 生成 outbox → flush（测试/运维用）。"""
    conn = _connect_rw(_db_path())
    try:
        from ledger.push import PushDispatcher
        dispatcher = PushDispatcher(conn)
        generated = dispatcher.scan_events()
        result = dispatcher.flush_outbox()
        return {"ok": True, "generated": len(generated), **result}
    finally:
        conn.close()



class IdeaTriageBody(BaseModel):
    ids: list[str]
    action: str
    task_title: Optional[str] = None


class IdeaDiscussionBody(BaseModel):
    """开讨论：可显式指定项目语境（用户显式指定优先于锚）。"""
    project_id: Optional[str] = None
    steering_wait_seconds: int = 120


class IdeaFinalizeBody(BaseModel):
    """七节 Dossier 定稿。"""
    dossier: dict


class IdeaPlanBody(BaseModel):
    """Owner 确认转 Plan：进入 FIX-26 草稿流程，不直接建 Task。"""
    owner_confirmed: bool = False


def _idea_bridge():
    """复用 runner.json 的 bridges 配置（不新建路由 profile）；不可用返回 None。"""
    import json as _json
    from pathlib import Path as _Path
    try:
        from ledger.runner import ROOT
        cfg = _json.loads((ROOT / "data" / "runner.json").read_text())
        host, b = next(iter(cfg["bridges"].items()))
        token = (ROOT / b["token_file"]).read_text().strip()
        from ledger.bridge_client import BridgeClient
        return BridgeClient(b["base"], token, host_id=host)
    except Exception:
        return None


# 讨论会话的桥工厂：测试可注入桩（FakeBridge）；生产走 runner.json。
_discussion_bridge_factory = _idea_bridge


@router.post("/ideas")
def create_idea(body: IdeaBody,
                principal: dict = Depends(_authenticate)) -> dict:
    """原文留档，不改写、不自动分析；source 必填以便追溯。"""
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="content 不能为空")
    if not body.source.strip():
        raise HTTPException(status_code=400, detail="source 不能为空")
    conn = _connect_rw(_db_path())
    try:
        from ledger.ideas import create_idea, idea_dict
        idea = idea_dict(create_idea(conn, body.content, body.source), bjt=_bj)
        return {"ok": True, "idea": idea}
    finally:
        conn.close()


@router.get("/ideas")
def get_ideas(status: Optional[str] = None,
              _principal: None = Depends(_try_authenticate)) -> dict:
    """创意箱列表。可选认证（REALM-INBOX-01）：带 Bearer 按绑定 realm
    选库，不带维持 default 库兼容旧客户端。"""
    if status is not None and status not in ("inbox", "triaged", "discussing",
                                             "planned", "rejected"):
        raise HTTPException(status_code=400, detail="非法 ideas status")
    conn = _connect(_db_path())
    try:
        from ledger.ideas import list_ideas
        items = list_ideas(conn, status, bjt=_bj)
        return {"count": len(items), "items": items}
    finally:
        conn.close()


@router.get("/ideas/{idea_id}")
def get_idea(idea_id: str,
             _principal: None = Depends(_try_authenticate)) -> dict:
    """透出锚/讨论/dossier/就绪/linked_plan（IDEA-CORE-01 最小集）。
    可选认证选库同 get_ideas（REALM-INBOX-01）。"""
    conn = _connect(_db_path())
    try:
        from ledger.idea_context import IdeaContextError, get_idea_view
        try:
            idea = get_idea_view(conn, idea_id)
        except IdeaContextError as e:
            raise HTTPException(status_code=e.code, detail=e.detail) from e
        idea["created_at"] = _bj(idea["created_at"])
        return {"ok": True, "idea": idea}
    finally:
        conn.close()


@router.post("/ideas/{idea_id}/discussion")
def start_idea_discussion(idea_id: str,
                          body: Optional[IdeaDiscussionBody] = None) -> dict:
    """按冻结路由表开讨论；幂等（重复点击不多开会话）。"""
    body = body or IdeaDiscussionBody()
    conn = _connect_rw(_db_path())
    try:
        from ledger.idea_context import IdeaContextError, start_discussion
        idea_row = conn.execute("SELECT * FROM ideas WHERE id=?",
                                (idea_id,)).fetchone()
        if idea_row is None:
            raise HTTPException(status_code=404, detail="创意不存在: " + idea_id)
        try:
            result = start_discussion(
                conn, idea_row, bridge=_discussion_bridge_factory(),
                request_project_id=body.project_id,
                steering_wait_seconds=max(0, int(body.steering_wait_seconds)))
        except IdeaContextError as e:
            raise HTTPException(status_code=e.code, detail=e.detail) from e
        return {"ok": True, **result}
    finally:
        conn.close()


@router.post("/ideas/{idea_id}/discussion/finalize")
def finalize_idea_dossier(idea_id: str, body: IdeaFinalizeBody) -> dict:
    """七节 Dossier 定稿：版本化不可覆盖；同内容幂等不重发。"""
    conn = _connect_rw(_db_path())
    try:
        from ledger.idea_context import IdeaContextError, finalize_dossier
        idea_row = conn.execute("SELECT * FROM ideas WHERE id=?",
                                (idea_id,)).fetchone()
        if idea_row is None:
            raise HTTPException(status_code=404, detail="创意不存在: " + idea_id)
        try:
            result = finalize_dossier(conn, idea_row, body.dossier)
        except IdeaContextError as e:
            raise HTTPException(status_code=e.code, detail=e.detail) from e
        return {"ok": True, **result}
    finally:
        conn.close()


@router.post("/ideas/{idea_id}/plan")
def idea_to_plan(idea_id: str, body: IdeaPlanBody) -> dict:
    """Owner 确认 → FIX-26 计划草稿流程；未确认绝不产生 Task。"""
    conn = _connect_rw(_db_path())
    try:
        from ledger.idea_context import IdeaContextError, request_plan
        idea_row = conn.execute("SELECT * FROM ideas WHERE id=?",
                                (idea_id,)).fetchone()
        if idea_row is None:
            raise HTTPException(status_code=404, detail="创意不存在: " + idea_id)
        try:
            result = request_plan(conn, idea_row,
                                  owner_confirmed=body.owner_confirmed,
                                  db=_db_path())
        except IdeaContextError as e:
            raise HTTPException(status_code=e.code, detail=e.detail) from e
        return {"ok": True, **result}
    finally:
        conn.close()


@router.post("/ideas/triage")
def triage_ideas(body: IdeaTriageBody,
                 principal: dict = Depends(_authenticate)) -> dict:
    if not body.ids or len(set(body.ids)) != len(body.ids) \
            or any(not idea_id for idea_id in body.ids):
        raise HTTPException(status_code=400, detail="ids 须为非空、不重复的 id 列表")
    if body.action not in ("keep", "merge", "plan", "reject"):
        raise HTTPException(status_code=400,
                            detail="action 须为 keep / merge / plan / reject")
    conn = _connect_rw(_db_path())
    try:
        from ledger.ideas import triage
        try:
            items, task_id = triage(conn, body.ids, body.action, body.task_title,
                                    db_path=_db_path())
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        return {"ok": True, "items": items, "task_id": task_id}
    finally:
        conn.close()


@router.get("/search")
def search(q: str, kind: Optional[str] = None, limit: int = 20) -> dict:
    """全局搜索（SEARCH-1）：tasks / ideas / events 三源 LIKE 检索。

    相关性排序：标题命中(2) > 内容命中(1)，同分按时间新在前；最多 20 条。
    每条返回 {kind, id, title, snippet, target, updated_at}，target 供 app 跳转。
    kind 可选过滤：task / idea / event。
    """
    query = (q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="q 不能为空")
    if kind is not None and kind not in ("task", "idea", "event"):
        raise HTTPException(status_code=400, detail="kind 须为 task / idea / event")
    limit = max(1, min(limit, 20))
    pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%") \
        .replace("_", "\\_") + "%"
    conn = _connect(_db_path())
    try:
        hits: list[dict] = []
        if kind in (None, "task"):
            rows = conn.execute(
                "SELECT task_id, title, status, contract, updated_at FROM tasks"
                " WHERE title LIKE ? ESCAPE '\\'"
                " OR contract LIKE ? ESCAPE '\\'"
                " ORDER BY updated_at DESC LIMIT 200", (pattern, pattern)
            ).fetchall()
            for row in rows:
                title_hit = query.lower() in row["title"].lower()
                hits.append({
                    "kind": "task", "id": row["task_id"],
                    "title": row["title"],
                    "snippet": row["title"] if title_hit
                    else f"[{row['status']}] 合同正文命中",
                    "target": f"task:{row['task_id']}",
                    "score": 2 if title_hit else 1,
                    "updated_at": _bj(row["updated_at"]),
                })
        if kind in (None, "idea"):
            rows = conn.execute(
                "SELECT id, content, status, created_at FROM ideas"
                " WHERE content LIKE ? ESCAPE '\\'"
                " ORDER BY created_at DESC LIMIT 200", (pattern,)
            ).fetchall()
            for row in rows:
                hits.append({
                    "kind": "idea", "id": row["id"], "title": "创意箱",
                    "snippet": _snippet(row["content"], query),
                    "target": f"idea:{row['id']}",
                    "score": 1,
                    "updated_at": _bj(row["created_at"]),
                })
        if kind in (None, "event"):
            rows = conn.execute(
                "SELECT event_id, aggregate_type, aggregate_id, event_type,"
                " payload_json, occurred_at FROM events"
                " WHERE payload_json LIKE ? ESCAPE '\\'"
                " ORDER BY occurred_at DESC LIMIT 200", (pattern,)
            ).fetchall()
            for row in rows:
                hits.append({
                    "kind": "event", "id": row["event_id"],
                    "title": f"{row['event_type']} ({row['aggregate_type']})",
                    "snippet": _snippet(row["payload_json"], query),
                    "target": f"{row['aggregate_type']}:{row['aggregate_id']}",
                    "score": 1,
                    "updated_at": _bj(row["occurred_at"]),
                })
        hits.sort(key=lambda h: h["updated_at"] or "", reverse=True)
        hits.sort(key=lambda h: -h["score"])  # 稳定排序：分数降序，同分时间新在前
        return {"count": min(len(hits), limit), "items": hits[:limit]}
    finally:
        conn.close()


def _snippet(text: str, query: str, width: int = 80) -> str:
    """命中位置附近的上下文摘要（单行，截断到 width 字符）。"""
    if not text:
        return ""
    flat = " ".join(str(text).split())
    pos = flat.lower().find(query.lower())
    if pos < 0:
        return flat[:width]
    start = max(0, pos - width // 2)
    snippet = flat[start:start + width]
    return ("…" if start > 0 else "") + snippet + \
        ("…" if start + width < len(flat) else "")


@router.get("/session-turns/pending")
def pending_session_turns(stale_minutes: int = 10, limit: int = 50) -> dict:
    """FIX-18 缺口1：未完结 turn 的 watchdog 重挂数据源（kind=watchdog_rearm）。

    桥进程重启后内存 watchdog 蒸发、静默丢的 turn 永不再发。桥启动时调本端点，
    对返回 session_id 命中本地 session_meta 的条目重新 send prompt → 自然补挂
    FIX-10 看门狗。陈旧度/上限可调。"""
    conn = _connect_rw(_db_path())
    try:
        from ledger.watchdog import pending_watchdog_turns
        items = pending_watchdog_turns(conn, stale_minutes=stale_minutes,
                                       limit=limit)
        return {"generated_at": _bj(datetime.now(timezone.utc).isoformat()),
                "count": len(items), "items": items}
    finally:
        conn.close()


@router.get("/decisions/{mr_prefix}")
def decision(mr_prefix: str) -> dict:
    """按 MR 短码前缀查决策记录（merge_gate 审批通过时写入的 JSON）。"""
    if not mr_prefix or not all(c.isalnum() or c == "-" for c in mr_prefix):
        raise HTTPException(status_code=400, detail="非法 MR 前缀")
    conn = _connect(_db_path())
    try:
        row = conn.execute(
            "SELECT decision_record FROM merge_requests"
            " WHERE merge_request_id LIKE ?"
            " ORDER BY created_at DESC LIMIT 1", (mr_prefix + "%",)).fetchone()
        if row is None or not row["decision_record"]:
            raise HTTPException(status_code=404, detail="decision not found")
        return json.loads(row["decision_record"])
    finally:
        conn.close()


class ApproveBody(BaseModel):
    mr_prefix: str
    token: str
    kind: Optional[str] = "merge_approval"  # FIX-27a：缺省兼容旧客户端
    # APPROVAL-ANOMALY：anomaly_flags 非空的批2 必须带确认参数，
    # 否则服务端 409（批2 按钮层强制慢下来，防橡皮图章）
    confirm_anomaly: Optional[bool] = None
    confirm_note: Optional[str] = None
    # APPROVAL-DELEGATION：批2 委托声明（agent:main 代 owner 点批2）。
    # delegated_by=owner → actor 声明合法，落 g15_delegated_approve 决策
    # （审计强制含 diff 亲验摘要）；升级路径分流由服务端判定，agent 不豁免。
    delegated_by: Optional[str] = None
    actor: Optional[str] = None
    diff_text: Optional[str] = None
    files: Optional[list[list[str]]] = None        # [[status, path], ...]
    added_lines: Optional[int] = None
    llm_redline: Optional[str] = None              # LLM REJECT + 亲验红线证据


class ActionBody(BaseModel):
    action: str
    # FIX-NOTE-REPLAY：人工重派常带一句「请 rebase 到当前 main」这类指令。
    # 原实现直接丢弃，工人只看到原合同，于是盲目重放同一错误（bf501895
    # 2026-12-08 实证：连续 redispatch 三次都没人告诉它要先 rebase）。
    note: Optional[str] = None
    # BUDGET-AMENDMENT: blocked (budget exhausted) redispatch/takeover must
    # declare an explicit amendment; never implicitly zero the total budget.
    budget_amendment: Optional[bool] = False
    amend_reason: Optional[str] = None


class RecoveryApprovalBody(BaseModel):
    """RC-09：inbox 确认卡批/驳。approved_action 缺省=模型 proposed_action。"""
    approved_action: Optional[str] = None
    reason: Optional[str] = None


class RejectBody(BaseModel):
    """FIX-EVIDENCE-CHAIN：人工打回（进 changes_requested 唯一 API 入口）。"""
    reason: str
    repo_path: Optional[str] = None
    sensitive_paths: Optional[list[str]] = None
    force: bool = False


def _g15_token_ok(row: sqlite3.Row, token: str) -> bool:
    """校验 G1.5 二次批准 token：优先比对明文 g15_token；否则回退
    g15_token_hash（批2 凭证哈希，与 merge gate 写入侧同一哈希口径）。"""
    stored = row["g15_token"] if "g15_token" in row.keys() else None
    if stored:
        return secrets.compare_digest(token, stored)
    h = row["g15_token_hash"]
    if not h:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    return secrets.compare_digest(digest, h)


def _approve_g15(conn: sqlite3.Connection, mr: sqlite3.Row, token: str,
                 body: "ApproveBody",
                 principal: dict) -> dict:
    """FIX-27a：app 端 G1.5 二次批准（FEISHU-RETIRE 后为批2 唯一入口）。"""
    from ledger.change_risk import POLICY_VERSION
    now = datetime.now(timezone.utc).isoformat()
    if mr["g15_status"] == "approved":
        if _g15_token_ok(mr, token):
            return {"ok": True, "g15": True, "already_approved": True}
        raise HTTPException(status_code=403, detail="token 不匹配")
    if mr["status"] != "approved" or mr["g15_status"] != "blocked":
        raise HTTPException(
            status_code=409,
            detail=f"MR 状态不符（status={mr['status']}，"
                   f"g15_status={mr['g15_status']}），"
                   "G1.5 二次批准仅适用于 approved+g15_blocked")
    if mr["g15_expires_at"] and mr["g15_expires_at"] < now:
        raise HTTPException(status_code=410,
                            detail="G1.5 二次批准已过期（g15_expires_at 已过）")
    if not _g15_token_ok(mr, token):
        raise HTTPException(status_code=403, detail="token 不匹配")
    # APPROVAL-ANOMALY：异常单批2 强制确认闸门（2026-11-24 7d593a30 实证：
    # .venv-spike 969 文件/24.8 万行绕过三防线，人工二审退化为顺手点）。
    # anomaly_flags 非空必须带 confirm_anomaly=true + confirm_note（≥10 字），
    # 否则 409；每次确认写审计事件（actor/理由/flags 快照）。
    note = (body.confirm_note or "").strip()
    anomaly_flags = []
    if mr["anomaly_flags"]:
        try:
            anomaly_flags = json.loads(mr["anomaly_flags"])
        except (json.JSONDecodeError, TypeError):
            anomaly_flags = []
    if anomaly_flags:
        if body.confirm_anomaly is not True:
            raise HTTPException(
                status_code=409,
                detail="该 MR 命中交付异常启发式 "
                       f"{[f.get('flag') for f in anomaly_flags]}，"
                       "批2 须显式确认：confirm_anomaly=true")
        if len(note) < 10:
            raise HTTPException(
                status_code=409,
                detail="confirm_note 至少 10 字（说明确认异常交付的理由）")
    # APPROVAL-DELEGATION：批2 委托声明（agent:main 代 owner 审批）。
    # 合法路径 = delegated_by=owner + 升级路径全空 + diff 亲验摘要齐备；
    # 任一升级理由命中 → 409 转 owner 人工（agent 不得自批）。
    if body.delegated_by is not None:
        return _approve_g15_delegated(conn, mr, body, principal,
                                      anomaly_flags, note)
    conn.execute(
        "UPDATE merge_requests SET g15_status='approved', updated_at=?"
        " WHERE merge_request_id=? AND status='approved'"
        " AND g15_status='blocked'", (now, mr["merge_request_id"]))
    # 决策留痕：镜像 merge_gate._record_decision（g15_manual_override）
    ev = {"approved_by": "app", "channel": "app",
          "head_sha_raw": mr["head_sha"], "base_sha_raw": mr["target_base_sha"]}
    if anomaly_flags:
        ev["anomaly_confirmed"] = {
            "actor": principal.get("actor_id") or principal.get("sub")
                     or "unknown",
            "note": note,
            "flags": anomaly_flags}
    conn.execute(
        "INSERT INTO merge_decisions (decision_id, merge_request_id,"
        " task_id, decision, tier, policy_version, head_sha, base_sha,"
        " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"md-{mr['merge_request_id'][:8]}-g15_manual_override-"
         f"{secrets.token_hex(4)}",
         mr["merge_request_id"], mr["task_id"], "g15_manual_override",
         mr["risk_tier"], POLICY_VERSION,
         mr["head_sha"].split("|")[0], mr["target_base_sha"].split("|")[0],
         json.dumps(ev, ensure_ascii=False), now))
    conn.commit()
    return {"ok": True, "g15": True}


def _approve_g15_delegated(conn: sqlite3.Connection, mr: sqlite3.Row,
                           body: "ApproveBody", principal: dict,
                           anomaly_flags: list[dict],
                           note: str) -> dict:
    """APPROVAL-DELEGATION：主控 agent 代 owner 批2（政策见
    docs/approval-delegation.md）。

    合法路径三要件：①delegated_by='owner'（actor 声明合法）；②升级路径
    全空（anomaly 理由不充分 / LLM REJECT+亲验红线 / owner 单任务红线 /
    委托已撤回，任一命中即 409 转人工）；③diff 亲验摘要齐备（无亲验不
    委托）。落 merge_decisions.decision='g15_delegated_approve' +
    actor=agent:main。"""
    from ledger import approval_delegation as ad
    if body.delegated_by != "owner":
        raise HTTPException(
            status_code=403,
            detail="delegated_by 仅接受 'owner'（批2 委托只能来自 owner 明示）")
    actor = (body.actor or "").strip() or ad.DELEGATED_ACTOR_DEFAULT
    task_row = conn.execute(
        "SELECT contract FROM tasks WHERE task_id=?",
        (mr["task_id"],)).fetchone()
    task = {}
    if task_row:
        try:
            task = json.loads(task_row["contract"] or "{}")
        except (json.JSONDecodeError, TypeError):
            task = {}
    reasons = ad.escalation_reasons(conn, mr, task=task,
                                    anomaly_flags=anomaly_flags,
                                    confirm_note=note or None)
    # 升级路径 2：LLM 判 REJECT 且 diff 亲验发现实质红线（agent 声明）
    if (body.llm_redline or "").strip():
        reasons.append({
            "kind": "llm_reject_redline",
            "detail": (f"LLM 判 REJECT 且亲验发现实质红线："
                       f"{body.llm_redline.strip()}，按政策转 owner 人工")})
    if reasons:
        raise HTTPException(
            status_code=409,
            detail={"msg": "委托批2 命中升级路径，须转 owner 人工审批",
                    "escalations": reasons})
    # diff 亲验摘要（无亲验不委托）：调用方必须提供 diff 或文件清单
    files = [tuple(f) for f in (body.files or []) if len(f) >= 2]
    diff_text = body.diff_text or ""
    if not diff_text and not files:
        raise HTTPException(
            status_code=409,
            detail="委托批2 必须附 diff 亲验材料（diff_text 或 files）——"
                   "没有亲验的委托不成立")
    from ledger.approval_anomaly import count_added_lines
    added = body.added_lines
    if added is None:
        added = count_added_lines(diff_text)
    diff_summary = ad.build_diff_summary(diff_text, files, added)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE merge_requests SET g15_status='approved', updated_at=?"
        " WHERE merge_request_id=? AND status='approved'"
        " AND g15_status='blocked'", (now, mr["merge_request_id"]))
    from ledger.change_risk import POLICY_VERSION
    decision_id = ad.record_delegated_approve(
        conn, mr, actor=actor, diff_summary=diff_summary,
        confirm_note=note or None, anomaly_flags=anomaly_flags,
        policy_version=POLICY_VERSION)
    conn.commit()
    return {"ok": True, "g15": True, "delegated": True,
            "decision": "g15_delegated_approve",
            "decision_id": decision_id, "actor": actor}


class MrRejectBody(BaseModel):
    """G15-REJECT（2026-11-24）：人工二审拒绝 g15_blocked 态 MR。

    三问查实背景：LLM 一审拒后 MR 只有「批2 通过」一条路，残渣永卡。
    outcome=changes_requested：任务回 changes_requested 等重派（拒因随
    rework_prompt_extra 回注工人）；outcome=cancelled：直接取消。"""
    reason: str
    token: str
    outcome: str = "changes_requested"  # changes_requested | cancelled
    # HOTFIX 2026-11-26：人工紧急通道（原端点声称支持实际缺失，两次 500 实证）
    force: bool = False


def _mr_reject_restore(merge_request_id: str, decision_id: str) -> None:
    """HOTFIX 2026-11-26（已被 2026-12-07 先验后写重写取代，保留兼容）：
    旧实现"先 revoked 后联动"失败时还原 MR 到 approved+blocked 并撤掉
    owner_reject 决策行。现行 mr_reject 为单事务先验后写（校验/证据链/
    状态机预检全部前置，任何失败零写入），正常情况下不再需要还原；
    本函数仅供回滚兜底与旧调用方兼容。"""
    conn = _connect_rw(_db_path())
    try:
        from ledger.change_risk import ensure_pipeline_schema as _eps
        _eps(conn)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE merge_requests SET status='approved', updated_at=?"
            " WHERE merge_request_id=?", (now, merge_request_id))
        conn.execute(
            "DELETE FROM merge_decisions WHERE decision_id=?", (decision_id,))
        conn.commit()
    finally:
        conn.close()

@router.post("/mr/{prefix}/reject")
def mr_reject(prefix: str, body: MrRejectBody,
              principal: dict = Depends(_authenticate)) -> dict:
    """G15-REJECT 人工二审拒绝（真事务版，2026-12-07 重写）。

    缺陷根治（backlog/mr-reject-txn-and-rework-race 缺陷 1，两次 500 实证）：
    旧实现先 UPDATE merge_requests SET status=revoked 落库，再验证据链
    （request_changes → validate_evidence）——证据三源缺失抛 EvidenceChainError
    500 时 revoked 已提交不回滚，留下"MR 已死、任务停在 awaiting_merge"的
    中间态（HOTFIX _mr_reject_restore 只能事后补救）。
    现改为**先验后写**：token/状态/任务状态/证据链/状态机合法性全部前置
    校验（纯读），通过后 MR revoked + owner_reject 决策 + 任务联动在同一
    事务（BEGIN IMMEDIATE … COMMIT）提交；任何异常整体 ROLLBACK，
    MR 状态与任务状态零变化。"""
    if not prefix or not all(c.isalnum() or c == "-" for c in prefix):
        raise HTTPException(status_code=400, detail="非法 MR 前缀")
    if not body.reason.strip():
        raise HTTPException(status_code=400, detail="reason 必填")
    if body.outcome not in ("changes_requested", "cancelled"):
        raise HTTPException(status_code=400,
                            detail="outcome 须为 changes_requested / cancelled")
    ledger = Ledger(_db_path())
    conn = ledger.conn
    decision_id = None
    try:
        from ledger.change_risk import POLICY_VERSION, ensure_pipeline_schema
        from ledger.evidence_chain import EvidenceChainError, validate_evidence
        ensure_pipeline_schema(conn)
        rows = conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id LIKE ?"
            " ORDER BY created_at", (prefix + "%",)).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail=f"MR 不存在: {prefix}")
        if len(rows) > 1:
            raise HTTPException(status_code=409,
                                detail=f"MR 前缀歧义（{len(rows)} 个匹配），请用更长前缀")
        mr = rows[0]
        if mr["status"] != "approved" or mr["g15_status"] != "blocked":
            raise HTTPException(
                status_code=409,
                detail=f"MR 状态不符（status={mr['status']}，"
                       f"g15_status={mr['g15_status']}），二审拒绝仅适用于"
                       " approved+g15_blocked")
        if not _g15_token_ok(mr, body.token):
            raise HTTPException(status_code=403, detail="token 不匹配")
        task_id = mr["task_id"]
        now = datetime.now(timezone.utc).isoformat()
        # ---------- 前置校验段（纯读，零写入；失败时 MR 分毫未动） ----------
        task_status = ledger.get_task(task_id).get("status")
        if body.outcome == "cancelled":
            if task_status not in ("pending", "blocked", "failed",
                                   "reviewing", "awaiting_merge",
                                   "cancel_requested", "changes_requested"):
                raise HTTPException(
                    status_code=409,
                    detail=f"任务状态为 {task_status}，不可取消（非 pending/"
                           "blocked/failed，或已终态）")
        else:
            if task_status not in ("blocked", "awaiting_merge"):
                raise HTTPException(
                    status_code=409,
                    detail=f"任务状态为 {task_status}，不可回 changes_requested"
                    "（仅 blocked/awaiting_merge）")
            # 证据链前置校验（原 500 事故点）：三源缺失/非法在写任何东西
            # 之前就拒——force=true 透传紧急通道语义不变
            evidence = {"source": "owner_reject",
                        "mr_prefix": mr["merge_request_id"][:8],
                        "head_sha_raw": mr["head_sha"],
                        "collected_at": now,
                        "forced": body.force}
            try:
                validate_evidence(evidence, forced=body.force)
            except EvidenceChainError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
        # ---------- 提交段（单事务：MR 终结 + 决策审计 + 任务联动） ----------
        def _commit_all():
            nonlocal decision_id
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1) MR 终结：'rejected' 不在 status CHECK 枚举内，用既有
                #    终态 revoked（批准后失效语义）；merge_gate 不再处理
                conn.execute(
                    "UPDATE merge_requests SET status='revoked', updated_at=?"
                    " WHERE merge_request_id=? AND status='approved'",
                    (now, mr["merge_request_id"]))
                # 2) 决策审计（merge_decisions decision=owner_reject）
                decision_id = (f"md-{mr['merge_request_id'][:8]}-owner_reject-"
                               f"{secrets.token_hex(4)}")
                ev = {"rejected_by": principal.get("principal_id") or "owner",
                      "channel": "app", "reason": body.reason.strip(),
                      "outcome": body.outcome, "forced": body.force}
                conn.execute(
                    "INSERT INTO merge_decisions (decision_id,"
                    " merge_request_id, task_id, decision, tier,"
                    " policy_version, head_sha, base_sha, evidence,"
                    " created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (decision_id,
                     mr["merge_request_id"], task_id, "owner_reject",
                     mr["risk_tier"], POLICY_VERSION,
                     mr["head_sha"].split("|")[0],
                     mr["target_base_sha"].split("|")[0],
                     json.dumps(ev, ensure_ascii=False), now))
                # 3) 任务联动（同事务内联实现：状态机校验 + tasks UPDATE +
                #    events 落账一次 commit。不走 ledger.request_changes/
                #    transition_task——基线版本无 in_transaction 参数，自带
                #    BEGIN IMMEDIATE，外层再包事务会 "cannot start a
                #    transaction within a transaction"；本端点是合同
                #    allowed_paths 唯一允许文件，联动逻辑必须自包含。
                #    语义与基线路径逐条对齐：TASK_TRANSITIONS 法定边 +
                #    CAS version + events task.{to} + 证据快照 payload。
                from ledger.core import TASK_TRANSITIONS
                cur = conn.execute(
                    "SELECT status, version FROM tasks WHERE task_id=?",
                    (task_id,)).fetchone()
                if cur is None:
                    raise HTTPException(status_code=404,
                                        detail=f"task 不存在: {task_id}")
                frm = cur["status"]
                to = ("cancelled" if body.outcome == "cancelled"
                      else "changes_requested")
                if to not in TASK_TRANSITIONS.get(frm, set()):
                    raise HTTPException(
                        status_code=409,
                        detail=f"任务状态已变化（{frm}），不可转 {to}，"
                               "整体回滚（MR 未终结）")
                extra_set, extra_args = "", ()
                if to == "cancelled":
                    extra_set = ", cancel_reason=?"
                    extra_args = ("owner_reject",)
                upd = conn.execute(
                    f"UPDATE tasks SET status=?, version=version+1,"
                    f" updated_at=?{extra_set}"
                    " WHERE task_id=? AND status=? AND version=?",
                    (to, now) + extra_args + (task_id, frm, cur["version"]))
                if upd.rowcount != 1:
                    raise HTTPException(
                        status_code=409,
                        detail=f"任务 {task_id} 并发修改（CAS 失败），整体回滚")
                from ledger.event_writer import insert_event as _ins_event
                payload = {"reason": body.reason.strip()}
                if to == "cancelled":
                    payload.update({"cancel_reason": "owner_reject",
                                    "mr_prefix": mr["merge_request_id"][:8]})
                else:
                    payload.update({"evidence": evidence,
                                    "forced": bool(body.force),
                                    "evidence_collected_at":
                                        evidence.get("collected_at")})
                _ins_event(conn, "task", task_id, f"task.{to}",
                           actor_type="human", actor_id="app",
                           occurred_at=now, recorded_at=now, payload=payload)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        ledger._tx(_commit_all)
        final_status = ledger.get_task(task_id).get("status")
    finally:
        ledger.close()
    return {"ok": True, "mr_status": "revoked", "task_status": final_status}

@router.post("/approve")
def approve(body: ApproveBody,
            principal: dict = Depends(_authenticate)) -> dict:
    """app 就地审批 MR：校验通过置 approved，合并与合并前 SHA 复核由
    merge_gate 下一次 tick 执行（此处不重复实现合并）。

    kind="g15_approval"（FIX-27a）：G1.5 二次批准（app 批2）。
    批准后若 head SHA 漂移，merge_gate._revoke_stale_approvals 会照旧
    将 MR 撤销为 revoked（app 端下次操作将收到状态不符 detail）。"""
    mr_prefix = body.mr_prefix
    if not mr_prefix or not all(c.isalnum() or c == "-" for c in mr_prefix):
        raise HTTPException(status_code=400, detail="非法 MR 前缀")
    if not body.token:
        raise HTTPException(status_code=400, detail="缺少 token")
    if body.kind not in ("merge_approval", "g15_approval"):
        raise HTTPException(status_code=400,
                            detail="kind 须为 merge_approval / g15_approval")
    conn = _connect_rw(_db_path())
    try:
        rows = conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id LIKE ?"
            " ORDER BY created_at", (mr_prefix + "%",)).fetchall()
        if not rows:
            raise HTTPException(status_code=404,
                                detail=f"MR 不存在: {mr_prefix}")
        if len(rows) > 1:
            raise HTTPException(status_code=409,
                                detail=f"MR 前缀歧义（{len(rows)} 个匹配），请用更长前缀")
        mr = rows[0]
        if body.kind == "g15_approval":
            return _approve_g15(conn, mr, body.token, body, principal)
        now = datetime.now(timezone.utc).isoformat()
        if mr["status"] != "open":
            raise HTTPException(status_code=409,
                                detail=f"MR 状态为 {mr['status']}，非 open，无法审批")
        if not _token_ok(mr, body.token):
            raise HTTPException(status_code=403, detail="token 不匹配")
        if mr["approval_expires_at"] and mr["approval_expires_at"] < now:
            conn.execute(
                "UPDATE merge_requests SET status='expired', updated_at=?"
                " WHERE merge_request_id=?", (now, mr["merge_request_id"]))
            conn.commit()
            raise HTTPException(status_code=410, detail="审批已过期（approval_expires_at 已过）")
        conn.execute(
            "UPDATE merge_requests SET status='approved', approved_by='app',"
            " approved_at=?, updated_at=? WHERE merge_request_id=? AND"
            " status='open'", (now, now, mr["merge_request_id"]))
        # 决策记录（原飞书轮询批准路径在 merge_gate._poll_approvals 写入；
        # FEISHU-RETIRE 后 app 批准为唯一入口，此处同口径补写，供
        # GET /decisions/{mr_prefix} 查询）。
        try:
            from ledger.merge_gate import MergeGate, _hash as _mg_hash
            _g = MergeGate.__new__(MergeGate)
            _g.L = type("L", (), {"conn": conn})()
            rec = _g._decision_record(mr, body.token[:8], "app", now)
            conn.execute(
                "UPDATE merge_requests SET decision_record=?"
                " WHERE merge_request_id=?",
                (json.dumps(rec, ensure_ascii=False, sort_keys=True),
                 mr["merge_request_id"]))
        except Exception:
            pass  # 决策记录写入失败不阻断批准主流程
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


class DelegationRevokeBody(BaseModel):
    """APPROVAL-DELEGATION：owner 收回/恢复某类审批委托（realm 事件）。"""
    scope: str = "g15_batch2"           # g15_batch2 / '*' / redline:<id>
    reason: str
    restore: bool = False               # True=恢复委托（同机制反向事件）


@router.post("/delegation/revoke")
def delegation_revoke(body: DelegationRevokeBody,
                      principal: dict = Depends(_authenticate)) -> dict:
    """owner 随时声明收回某类审批委托：记 realm 事件，立即生效。

    收回 'g15_batch2'（或 '*'）后 agent 批2 一律 409 转人工；恢复用
    restore=true（同事件流回放，最新事件为准）。"""
    from ledger import approval_delegation as ad
    scope = (body.scope or "").strip()
    if not scope:
        raise HTTPException(status_code=400, detail="缺少 scope")
    if len((body.reason or "").strip()) < 4:
        raise HTTPException(status_code=400,
                            detail="reason 至少 4 字（撤回须留痕可审计）")
    actor = (principal.get("origin_principal")
             or principal.get("principal_id") or "owner")
    conn = _connect_rw(_db_path())
    try:
        # redline:<id> 撤回走红线表（同事件流另记 realm 事件）
        if scope.startswith("redline:"):
            rid = scope.split(":", 1)[1]
            if not ad.revoke_redline(conn, rid, actor):
                raise HTTPException(status_code=404,
                                    detail=f"红线不存在或已撤回: {rid}")
        event_id = ad.record_delegation_revoke(
            conn, scope=scope, actor=actor,
            reason=body.reason.strip(), restore=body.restore)
        return {"ok": True, "event_id": event_id, "scope": scope,
                "restored": body.restore,
                "revoked": ad.is_delegation_revoked(conn)}
    finally:
        conn.close()


@router.get("/delegation/audit")
def delegation_audit(days: int = 30,
                     principal: dict = Depends(_authenticate)) -> dict:
    """APPROVAL-DELEGATION 审计报表：近 N 天委托批2 清单（MR/审查者/
    亲验摘要/确认耗时），供 owner 抽查——留痕是委托的合法性基础。"""
    from ledger import approval_delegation as ad
    if days <= 0 or days > 365:
        raise HTTPException(status_code=400, detail="days 须在 1..365")
    conn = _connect_rw(_db_path())
    try:
        ad.ensure_delegation_schema(conn)
        items = ad.delegated_approvals_report(conn, days=days)
        return {"ok": True, "days": days, "count": len(items),
                "delegation_revoked": ad.is_delegation_revoked(conn),
                "items": items}
    finally:
        conn.close()


def _budget_amendment_count(conn, task_id: str, contract_hash: str) -> int:
    """BUDGET-AMENDMENT: count valid task.budget_amended events for a task.

    An amendment is valid only if its payload contract_hash equals the task
    current contract_hash (empty payload hash is ignored, not counted).
    Mirrors the effective_max computation in ledger/retry.py.
    """
    rows = conn.execute(
        "SELECT payload_json FROM events WHERE aggregate_type='task'"
        " AND aggregate_id=? AND event_type='task.budget_amended'",
        (task_id,)).fetchall()
    n = 0
    for r in rows:
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except json.JSONDecodeError:
            continue
        pch = payload.get("contract_hash") or ""
        if pch and pch == contract_hash:
            n += 1
    return n

@router.post("/tasks/{prefix}/action")
def task_action(prefix: str, body: ActionBody,
                principal: dict = Depends(require_caps('task.cancel', 'task.dispatch'))) -> dict:
    """app 就地任务动作：redispatch / takeover（回 pending 重派）或 cancel（终态）。"""
    action = body.action
    if action not in ("redispatch", "takeover", "cancel"):
        raise HTTPException(status_code=400,
                            detail="action 须为 redispatch / takeover / cancel")
    conn = _connect(_db_path())  # 解析阶段只读
    try:
        task = _find_task(conn, prefix)
    finally:
        conn.close()
    task_id = task["task_id"]
    ledger = Ledger(_db_path())
    try:
        if action in ("redispatch", "takeover"):
            allowed_from = ("blocked", "failed", "cancelled", "changes_requested")
            if task["status"] not in allowed_from:
                raise HTTPException(
                    status_code=409,
                    detail=f"任务状态为 {task['status']}，不可 {action}"
                           f"（支持：{ '/'.join(allowed_from) }；"
                           f"merged/运行中请走正常流程或先取消）")
            # BUDGET-AMENDMENT: blocked(budget exhausted) requires an explicit
            # amendment; never implicitly zero the total budget.
            if task["status"] == "blocked" and (
                    task.get("blocked_reason") in
                    ("dispatch_budget_exhausted", "attempts_exhausted",
                     "reworks_exhausted")):
                reason = (body.amend_reason or "").strip()
                if not body.budget_amendment:
                    raise HTTPException(
                        status_code=409,
                        detail="该 blocked 是预算耗尽，需显式 budget_amendment=true"
                               " 并附 amend_reason，不提供隐式清零")
                if len(reason) < 10:
                    raise HTTPException(
                        status_code=400,
                        detail="budget_amendment 需说明追加理由（≥10 字）")
                contract = json.loads(task.get("contract") or "{}")
                base = int(contract.get("max_dispatches", 8))
                max_amend = int(contract.get("max_budget_amendments", 2))
                step = int(contract.get("budget_amendment_step", 4))
                chash = task.get("contract_hash") or ""
                n_amend = _budget_amendment_count(ledger.conn, task_id, chash)
                if n_amend >= max_amend:
                    raise HTTPException(
                        status_code=409,
                        detail=f"已达 budget amendment 追加上限（{max_amend} 次），"
                               f"不再追加总预算")
                amendment_no = n_amend + 1
                from ledger.observability import write_event as _write_event
                _write_event(
                    ledger.conn, event_type="task.budget_amended",
                    aggregate_type="task", aggregate_id=task_id,
                    actor_type="human", actor_id="app",
                    idempotency_key=f"{task_id}:{chash}:{amendment_no}",
                    payload={"action": action, "reason": reason,
                             "contract_hash": chash,
                             "from_max_dispatches": base,
                             "to_max_dispatches": base + amendment_no * step,
                             "amendment_no": amendment_no})
            note = (body.note or "").strip()
            ledger.transition_task(
                task_id, "pending", actor_type="human", actor_id="app",
                event_type="task.redispatched" if action == "redispatch"
                else "task.takeover",
                payload={"action": action, **({"note": note} if note else {})})
            # 连带把该任务 lost/suspected 的 attempt 标 stale（不再等待确认）
            for a in ledger.conn.execute(
                    "SELECT attempt_id FROM attempts WHERE task_id=? AND"
                    " status IN ('lost','suspected')", (task_id,)).fetchall():
                ledger.transition_attempt(a["attempt_id"], "stale",
                                          actor_type="human", actor_id="app",
                                          payload={"action": action})
            status = "pending"
        else:  # cancel
            if task["status"] in ("dispatched", "running"):
                raise HTTPException(
                    status_code=409,
                    detail=f"任务运行中（{task['status']}），请先停止执行再取消")
            try:
                ledger.transition_task(
                    task_id, "cancelled", actor_type="human", actor_id="app",
                    payload={"cancel_reason": "cancelled_via_app"})
            except IllegalTransition:
                raise HTTPException(
                    status_code=409,
                    detail=f"任务状态为 {task['status']}，不可取消（非 pending/"
                           f"blocked/failed，或已终态）")
            # 取消级联清理（backlog/cancel-cascade-cleanup）：revoke open/
            # approved MR + 清 rework_feedback + 审计事件；桥侧停会话由
            # 调度器侧 cancel_task 负责（app 进程无 bridge 实例，自动跳过）。
            from ledger.retry import RetryManager
            RetryManager(ledger, {}).cancel_cascade(
                task_id, reason="cancelled_via_app", actor="app")
            status = "cancelled"
        return {"ok": True, "status": status}
    finally:
        ledger.close()


@router.get("/attempts/{attempt_id}/progress")
def attempt_progress(attempt_id: str,
                     principal: dict = Depends(require_caps('task.read'))) -> dict:
    """P3 Attempt 结构化进度（Devin 式）。

    返回 status/current_task/completed_tasks/next_task/waiting_for +
    lifecycle_state——外部可查，不靠最终自然语言回复判断进展。读只读连接。
    """
    conn = _connect(_db_path())  # 解析阶段只读
    try:
        ledger = Ledger(_db_path())
        try:
            progress = ledger.get_attempt_progress(attempt_id)
        finally:
            ledger.close()
    finally:
        conn.close()
    if not progress:
        raise HTTPException(status_code=404,
                            detail="attempt 不存在")
    return progress


class UpstreamResolvedBody(BaseModel):
    """cancel-cascade-cleanup：owner 直修直合 main 后标记任务「上游已解决」，
    停止自动返工循环（reject→自动派 attempt→过时 MR→再拒 无限循环）。"""
    reason: str = ""


@router.post("/tasks/{prefix}/upstream-resolved")
def task_upstream_resolved(prefix: str, body: UpstreamResolvedBody,
                           principal: dict = Depends(require_caps('task.cancel'))) -> dict:
    """标记任务上游已解决：自动返工循环立即短路，幂等（重复标记只生效一次）。"""
    conn = _connect(_db_path())
    try:
        task = _find_task(conn, prefix)
    finally:
        conn.close()
    task_id = task["task_id"]
    from ledger.retry import RetryManager
    ledger = Ledger(_db_path())
    try:
        rm = RetryManager(ledger, {})
        newly = rm.mark_upstream_resolved(
            task_id, reason=body.reason.strip(),
            actor=principal.get("principal_id") or "app")
        resolved = rm.upstream_resolved(task_id)
    finally:
        ledger.close()
    return {"ok": True, "task_id": task_id, "upstream_resolved": resolved,
            "was_already_marked": not newly}


class AutoMergeCanaryBody(BaseModel):
    enabled: bool
    force: bool = False
    # STD-CANARY：可选同请求改 canary_tiers（如 "low,standard" / 回滚 "low"）；
    # 与 force 同级闸——须显式 admin.ops，dispatcher 过渡凭证不放行
    canary_tiers: str | None = None


def _require_force_admin(principal: dict) -> None:
    """force 不继承 dispatcher token 的无条件 P0 放行，仍须显式 admin.ops。"""
    if "admin.ops" not in (principal.get("capabilities") or []):
        raise HTTPException(
            status_code=403, detail="force 仅允许带 admin.ops capability 的 actor")


def _auto_merge_status(conn) -> dict:
    from ledger.auto_merge import get_canary_tiers, get_config, shadow_gate_status
    return {**shadow_gate_status(conn),
            "canary_enabled": get_config(conn, "canary_enabled") == "1",
            "canary_tiers": get_canary_tiers(conn)}


@router.get("/auto-merge/status")
def auto_merge_status(
        principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    """双端放量卡数据源：完整影子门禁状态与当前 canary 开关。"""
    conn = _connect_rw(_db_path())
    try:
        return _auto_merge_status(conn)
    finally:
        conn.close()


@router.post("/auto-merge/canary")
def auto_merge_canary(
        body: AutoMergeCanaryBody,
        principal: dict = Depends(require_caps("admin.ops"))) -> dict:
    """开启/关闭 canary；force 只绕过影子放量门禁，不放宽 tier 红线。

    body.canary_tiers 可同请求改放量 tier 集合（STD-CANARY），与 force
    同级闸：须显式 admin.ops；写入校验与审计在 set_canary_tiers 内完成。
    """
    if body.force:
        _require_force_admin(principal)
    if body.canary_tiers is not None:
        _require_force_admin(principal)
    actor = (principal.get("origin_principal")
             or principal.get("principal_id") or "unknown")
    conn = _connect_rw(_db_path())
    try:
        from ledger.auto_merge import set_canary, set_canary_tiers
        tiers_message = None
        if body.canary_tiers is not None:
            ok, tiers_message = set_canary_tiers(conn, body.canary_tiers,
                                                 actor)
            if not ok:
                conn.commit()
                raise HTTPException(status_code=409, detail={
                    "message": tiers_message, "canary_tiers": None})
        ok, message = set_canary(conn, body.enabled, actor,
                                 force=body.force and body.enabled)
        status = _auto_merge_status(conn)
        conn.commit()
        if not ok:
            raise HTTPException(status_code=409, detail={
                "message": message, "forced": False,
                "shadow_gate_status": status, **status})
        return {"ok": True, "enabled": body.enabled,
                "forced": bool(body.enabled and body.force),
                "canary_enabled": status["canary_enabled"],
                "canary_tiers": status["canary_tiers"],
                "message": (message if tiers_message is None
                            else f"{tiers_message}；{message}"),
                "shadow_gate_status": status,
                **status}
    finally:
        conn.close()


@router.post("/recovery/decisions/{decision_id}/approve")
def recovery_decision_approve(
        decision_id: str, body: RecoveryApprovalBody,
        principal: dict = Depends(require_caps('task.cancel', 'admin.ops'))) -> dict:
    """RC-09：人工批准 AWAITING_HUMAN 确认卡（RECOVER/RETRY/SWITCH/REVISE），
    批准后立即执行（merge 类由编排层执行层双闸拦截）。"""
    ledger = Ledger(_db_path())
    try:
        from ledger.recovery_orchestrator import (
            OrchestratorError, RecoveryOrchestrator)
        orchestrator = RecoveryOrchestrator(ledger)
        try:
            return orchestrator.approve(
                decision_id, approved_action=body.approved_action,
                actor_id=principal.get("principal_id") or "app")
        except OrchestratorError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    finally:
        ledger.close()


@router.post("/recovery/decisions/{decision_id}/reject")
def recovery_decision_reject(
        decision_id: str, body: RecoveryApprovalBody,
        principal: dict = Depends(require_caps('task.cancel', 'admin.ops'))) -> dict:
    """RC-09：人工驳回 AWAITING_HUMAN 确认卡（终态，不执行）。"""
    ledger = Ledger(_db_path())
    try:
        from ledger.recovery_orchestrator import (
            OrchestratorError, RecoveryOrchestrator)
        orchestrator = RecoveryOrchestrator(ledger)
        try:
            status = orchestrator.reject(
                decision_id, reason=body.reason or "human_rejected",
                actor_id=principal.get("principal_id") or "app")
            return {"ok": True, "status": status}
        except OrchestratorError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    finally:
        ledger.close()


@router.post("/tasks/{prefix}/reject")
def task_reject(prefix: str, body: RejectBody) -> dict:
    """人工打回 reviewing → changes_requested，强制三源证据链。

    旧客户端兼容（FIX-EVIDENCE-CHAIN 条款4）：不带 evidence 的旧打回路径
    已废弃——服务端自动采集三源，缺源时返回 422 明确错误而非静默拒绝；
    紧急情况 force=true 覆盖（payload 标 forced，进 Owner inbox 高亮）。"""
    conn = _connect(_db_path())
    try:
        task = _find_task(conn, prefix)
    finally:
        conn.close()
    task_id = task["task_id"]
    ledger = Ledger(_db_path())
    try:
        from ledger.evidence_chain import EvidenceChainError, collect_evidence
        evidence = collect_evidence(
            ledger, task_id, repo_path=body.repo_path or os.path.abspath("."),
            sensitive_paths=body.sensitive_paths or [])
        try:
            ledger.request_changes(task_id, body.reason, evidence,
                                   actor_type="human", actor_id="app",
                                   forced=body.force)
        except EvidenceChainError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except IllegalTransition as exc:
            raise HTTPException(status_code=409,
                                detail=f"任务状态 {task['status']}，"
                                       f"不可打回：{exc}")
        return {"ok": True, "status": "changes_requested", "forced": body.force}
    finally:
        ledger.close()


@router.get("/plans")
def plans_list(status: Optional[str] = None, limit: int = 50,
               _principal: None = Depends(_try_authenticate)) -> dict:
    """计划区列表（FIX-30）：双端 PlansScreen 数据源。

    每 plan 取最新 revision；status 过滤可选（缺省全量），created_at
    倒序，limit 默认 50；空表/无匹配返回 {"items":[]}（200）。
    可选认证选库同 inbox（REALM-INBOX-01）。"""
    from ledger import plan_read
    try:
        items = plan_read.list_plans(status=status, limit=limit,
                                     db=_db_path())
    except plan_read.PlanReadError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)
    return {"items": items}


@router.get("/plans/{prefix}")
def plan_detail(prefix: str) -> dict:
    """计划详情（FIX-30）：单 plan 同列表结构，前缀解析到最新活跃 revision。"""
    from ledger import plan_read
    try:
        return plan_read.plan_detail(prefix, db=_db_path())
    except plan_read.PlanReadError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)


class PlanActionBody(BaseModel):
    action: str  # approve | reject | revise
    token: str
    reason: Optional[str] = None


@router.post("/plans/{prefix}/action")
def plan_action(prefix: str, body: PlanActionBody,
                principal: dict = Depends(_authenticate)) -> dict:
    """app 就地计划审批（唯一入口）：approve / reject / revise。

    审批走 ledger.plan_flow 与 approval_token；不改 /approve（MR 级）
    语义。"""
    from ledger import plan_flow
    from ledger.model_pool import ModelNotAllowed
    from ledger.plan_compiler import PlanCompileError
    if body.action not in ("approve", "reject", "revise"):
        raise HTTPException(status_code=400,
                            detail="action 须为 approve / reject / revise")
    if not body.token:
        raise HTTPException(status_code=400, detail="缺少 token")
    try:
        if body.action == "approve":
            return plan_flow.approve_plan(prefix, body.token, actor="app",
                                          db=_db_path(),
                                          notify=lambda *_: None)
        if body.action == "reject":
            return plan_flow.reject_plan(prefix, body.token,
                                         body.reason or "", actor="app",
                                         db=_db_path(),
                                         notify=lambda *_: None)
        return plan_flow.revise_plan(prefix, body.token, body.reason or "",
                                     actor="app", db=_db_path(),
                                     notify=lambda *_: None)
    except plan_flow.PlanFlowError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)
    except PlanCompileError as e:
        # 物化期合同缺陷（如 stage 缺 repo）是计划内容问题，4xx 告知而非 500
        raise HTTPException(status_code=409, detail=f"计划合同不可物化: {e}")
    except ModelNotAllowed as e:
        # 模型池白名单/桥能力拒绝是策略问题（如 allowlist 未收录默认模型），
        # 4xx 告知真实原因而非 500（2026-12-07 disp-cd2d6892 批准 500 根治）
        raise HTTPException(status_code=409, detail=f"模型不被允许: {e}")


class PlanBatchBody(BaseModel):
    action: str  # approve
    token: str


@router.post("/plans/{prefix}/merge-batch")
def plan_merge_batch(prefix: str, body: PlanBatchBody,
                     principal: dict = Depends(_authenticate)) -> dict:
    """app 批组批准（T6b 唯一入口）：整批置 approved，合并仍走 merge gate
    tick 的既有 _execute_approved。"""
    from ledger import batch_merge
    if body.action != "approve":
        raise HTTPException(status_code=400, detail="action 须为 approve")
    if not body.token:
        raise HTTPException(status_code=400, detail="缺少 token")
    try:
        return batch_merge.approve_batch(prefix, body.token, actor="app",
                                         db=_db_path(),
                                         notify=lambda *_: None)
    except batch_merge.BatchMergeError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)


@router.post("/plans/{prefix}/start")
def plan_start(prefix: str,
               principal: dict = Depends(require_caps('task.dispatch'))) -> dict:
    """启动计划（FIX-13a）：事务内门禁全过才放行，缺项 409。"""
    from ledger import plan_ops
    try:
        return plan_ops.start_plan(prefix, actor="app", db=_db_path(),
                                   notify=lambda *_: None)
    except plan_ops.PlanOpsError as e:
        raise HTTPException(
            status_code=e.code,
            detail={"message": e.detail, "missing": e.missing})


class PlanRunBody(BaseModel):
    run_mode: Optional[str] = None       # auto | manual | scheduled
    run_at: Optional[str] = None         # ISO 或 "free_window"
    assigned_route: Optional[str] = None  # host:backend

    def __init__(self, **kw):
        # 桌面/安卓旧客户端发 scheduled_at，服务端字段是 run_at——别名归一
        if kw.get("run_at") is None and kw.get("scheduled_at") is not None:
            kw["run_at"] = kw.pop("scheduled_at")
        super().__init__(**kw)


@router.post("/plans/{prefix}/schedule")
def plan_schedule(prefix: str, body: PlanRunBody,
                  principal: dict = Depends(require_caps('task.schedule'))) -> dict:
    """发布/停放配置（FIX-13a）：run_mode / run_at / assigned_route。"""
    from ledger import plan_ops
    if body.run_mode is None and body.run_at is None \
            and body.assigned_route is None:
        raise HTTPException(status_code=400,
                            detail="至少提供 run_mode / run_at / assigned_route 之一")
    try:
        return plan_ops.configure_run(
            prefix, run_mode=body.run_mode, run_at=body.run_at,
            assigned_route=body.assigned_route, actor="app",
            db=_db_path())
    except plan_ops.PlanOpsError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)


class PlanReassignBody(BaseModel):
    assigned_route: Optional[str] = None
    host: Optional[str] = None          # FIX-35：旧客户端发 host+agent，归一为 assigned_route
    agent: Optional[str] = None
    repo: Optional[str] = None          # 目标主机上的仓库绝对路径；缺省按仓库身份自动匹配
    allow_repo_change: Optional[bool] = False  # 显式跨项目换仓需 true，否则默认 409

    def __init__(self, **kw):
        # FIX-ROUTE-ALIAS：安卓客户端发 host+backend（字段名 backend 非 agent），兼容双别名
        agent = kw.get("agent") or kw.get("backend")
        if kw.get("assigned_route") is None and kw.get("host") and agent:
            kw["assigned_route"] = str(kw["host"]) + ":" + str(agent)
        super().__init__(**kw)



@router.post("/plans/{prefix}/nodes/{node_prefix}/reassign")
def plan_node_reassign(prefix: str, node_prefix: str,
                       body: PlanReassignBody,
                       principal: dict = Depends(require_caps('task.dispatch'))) -> dict:
    """节点改派（FIX-13a）：未启动节点 assigned_route 可改（枚举校验）。

    REASSIGN-CONSISTENCY（2026-11-24）：已启动计划不再笼统 409——按节点任务
    状态分流：draft/pending 走静态整组一致写；running/pending 派单中走
    runtime 流程（合同联动+释放旧绑定+旧 attempt 标 stale+事件留痕）。
    """
    from ledger import plan_ops
    try:
        conn = _connect_rw(_db_path())
        try:
            # 与 plan_ops 的节点解析同形状（node_id/title 双 LIKE），避免
            # 探测与 handler 各用各的匹配规则产生分流漂移
            row = conn.execute(
                "SELECT started_at FROM plans WHERE plan_id=?", (prefix,)
            ).fetchone()
            nodes = conn.execute(
                "SELECT pn.task_id, t.status FROM plan_nodes pn"
                " LEFT JOIN tasks t ON t.task_id=pn.task_id"
                " WHERE pn.node_id LIKE ? OR pn.title LIKE ?"
                " ORDER BY pn.seq LIMIT 2",
                (node_prefix + "%", node_prefix + "%")).fetchall()
        finally:
            conn.close()
        node = nodes[0] if len(nodes) == 1 else None
        runtime = bool(row and row["started_at"] and node
                       and node["task_id"]
                       and node["status"] in ("pending", "running"))
        handler = (plan_ops.reassign_node_runtime if runtime
                   else plan_ops.reassign_node)
        return handler(prefix, node_prefix, body.assigned_route, actor="app",
                       db=_db_path(), repo=body.repo,
                       allow_repo_change=bool(body.allow_repo_change))
    except plan_ops.PlanOpsError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)


@router.post("/plans/{prefix}/nodes/{node_prefix}/reassign-runtime")
def plan_node_reassign_runtime(prefix: str, node_prefix: str,
                               body: PlanReassignBody,
                               principal: dict = Depends(require_caps('task.dispatch'))) -> dict:
    """REASSIGN-CONSISTENCY：运行期改派显式入口（事故档 manual-reassign-
    unknown-binding 修法3）——替代 owner 手改 DB 的野路子。

    已启动计划内 pending/running 节点的正规改派：合同 host/backend/repo 整组
    一致写 + 旧 attempt 标 stale + 旧 session 绑定 RELEASED（释放唯一索引坑位，
    终止码 OWNER_ROUTE_REASSIGN 已登记创建白名单）+ plan_node_reassigned 事件
    落新路由——调度器下一 tick 按新合同重新建会话并派发。
    """
    from ledger import plan_ops
    try:
        return plan_ops.reassign_node_runtime(prefix, node_prefix,
                                              body.assigned_route, actor="app",
                                              db=_db_path(), repo=body.repo,
                                              allow_repo_change=bool(
                                                  body.allow_repo_change))
    except plan_ops.PlanOpsError as e:
        raise HTTPException(status_code=e.code, detail=e.detail)


@router.get("/session-annotations")
def session_annotations(ids: str, host: Optional[str] = None) -> dict:
    """SESSION-ANNOT：批量会话注解——session_id / bridge 视图 id → 任务/计划语义。"""
    from ledger.session_annotations import get_annotations
    id_list = [x for x in (ids or "").split(",") if x.strip()]
    if not id_list:
        raise HTTPException(status_code=400, detail="缺少 ids 参数")
    if len(id_list) > 200:
        raise HTTPException(status_code=400, detail="ids 过多（上限 200）")
    conn = _connect(_db_path())
    try:
        return {"annotations": get_annotations(conn, id_list)}
    finally:
        conn.close()


class ContractAdoptBody(BaseModel):
    artifact_id: str


@router.post("/contracts/adopt")
def contract_adopt(body: ContractAdoptBody,
                   principal: dict = Depends(require_caps('task.dispatch'))) -> dict:
    """FIX-19 一键采纳合同修正建议：应用 L1 建议 → 新 Revision 合同
    （dispatch_contracts sealed）→ 重跑 preflight → 任务回 pending 重派重跑门禁。"""
    from ledger.contract_preflight import adopt_artifact
    if not body.artifact_id:
        raise HTTPException(status_code=400, detail="缺少 artifact_id")
    conn = Ledger(_db_path())
    try:
        result = adopt_artifact(conn.conn, body.artifact_id)
        if not result.get("ok"):
            if result.get("reason") == "preflight_rejected":
                raise HTTPException(status_code=409, detail={
                    "message": "采纳后的合同未过 preflight，未生效",
                    "issues": result.get("issues", [])})
            raise HTTPException(status_code=409, detail=result)
        result["task_status"] = conn.get_task(result["task_id"]).get("status")
        return result
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


def create_app() -> FastAPI:
    _ensure_approval_token_column()
    from ledger import server_meta as _sm
    app = FastAPI(title="task-ledger api", version=_sm.server_version())
    app.include_router(router)
    from ledger.admin_api import router as admin_router, ops_router as bridge_ops_router
    app.include_router(admin_router)
    app.include_router(bridge_ops_router)
    from ledger.pairing_api import router as pairing_router
    app.include_router(pairing_router)
    # 模型池安全口（2026-11-30 设计定稿）：model-pool/管理面/能力上报
    from ledger.model_pool_api import router as model_pool_router
    app.include_router(model_pool_router)
    # ADR-REALM-v1 M4：桥短期 capability token 签发 + 控制面桥代理
    from ledger.bridge_tokens_api import router as bridge_tokens_router
    app.include_router(bridge_tokens_router)
    # 凭证控制面 B 期（2026-12-04）：LLM 凭证管理面 + 桥短 token 拉取
    from ledger.llm_credentials_api import router as llm_creds_router
    from ledger.llm_credentials_api import bridge_router as llm_creds_bridge_router
    app.include_router(llm_creds_router)
    app.include_router(llm_creds_bridge_router)
    # BRIDGE-REG-P1：调度器内部控制面端点（/internal/config/reload|status）
    from ledger.admin_api import internal_router as config_internal_router
    app.include_router(config_internal_router)

    # CP-WEB-01：控制面 Web 管理台（单页无构建链）。先注册 /admin 页面
    # 路由，再挂 /admin/* 静态资源；不占用 /api/v1 命名空间。
    from fastapi.responses import FileResponse
    from starlette.staticfiles import StaticFiles
    static_dir = Path(__file__).resolve().parent / "admin_static"
    index_file = static_dir / "index.html"

    @app.get("/admin")
    def admin_page() -> FileResponse:
        return FileResponse(index_file, media_type="text/html")

    if static_dir.exists():
        app.mount("/admin", StaticFiles(directory=str(static_dir)),
                  name="admin-static")

    # 桥安装脚本托管：/static/install-bridge.{sh,ps1} 供目标机 iwr/curl
    # 拉取（文件名白名单，不整目录暴露）。副本与 cotyk-bridge 仓 scripts/
    # 同源同步（见文件头注释），改动须回源。
    _install_script_media = {
        "install-bridge.sh": "text/x-shellscript",
        "install-bridge.ps1": "application/octet-stream",
    }

    @app.get("/static/{filename}")
    def install_script_download(filename: str) -> FileResponse:
        if filename not in _install_script_media:
            raise HTTPException(status_code=404, detail="未知静态资源")
        path = static_dir / filename
        if not path.exists():
            raise HTTPException(status_code=404,
                                detail="安装脚本未随部署分发")
        return FileResponse(path,
                            media_type=_install_script_media[filename])
    return app


def main() -> int:
    import uvicorn
    uvicorn.run(create_app(), host=os.environ.get("LEDGER_API_HOST", "127.0.0.1"),
                port=int(os.environ.get("LEDGER_API_PORT", "8801")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
