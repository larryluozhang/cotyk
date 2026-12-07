"""Capability 授权体系（CP-AUTH-01）。

模型（设计依据：~/Documents/gpt-产品化两问-20261119.md Q1 章）：
- Principal 五类：owner / dispatcher / worker / bridge_host / service；
- capability_grants：长期授权记录（owner 签发，可撤销/过期/父子委托）；
- 长期 dispatcher token：owner 签发的随机 token，存 600 权限文件（deck），
  grant 记录只存 sha256——文件泄露可单独撤销重发；
- 短期 Capability Token：账本自己的 Ed25519 签名身份（不复用 Bridge Host
  设备私钥），5-15 分钟有效，jti 去重防重放；
- SSH 不再等于派工权：dispatch_cli / API 写操作必须持有效 token。

预算双账：grant constraints_json 含 cash_budget_usd + provider_quota
（max_requests / max_tokens / time_window）——免费额度进 Quota Budget。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

POLICY_VERSION = "v1"
PRINCIPALS = ("owner", "dispatcher", "worker", "bridge_host", "service")

# 权限动作（设计 §1.2B；本单先落 dispatch 链必需的三件）
CAPABILITIES = ("task.dispatch", "task.schedule", "task.cancel",
                "plan.submit", "plan.approve", "task.delegate",
                "admin.ops",
                # ADR-REALM-v1 M4：桥短期 capability token 专用能力
                # （仅桥进程自我上报/工件提交/worker 控制；绝不包含
                # task.dispatch / grant.manage / admin.ops——见
                # BRIDGE_CAPABILITY_WHITELIST 强制闸）
                "bridge.heartbeat", "session.report", "artifact.submit",
                "worker.control", "models.report")

# ADR-REALM-v1 M4：桥短期 capability token 能力白名单（爆炸半径根治——
# 桥被攻破/凭证泄露时，攻击者拿到的只是 15 分钟内只能心跳/上报/交工件
# 的 token，无法派工、无法改授权、无法触管理面）。
# 2026-12-01 增 models.report（桥模型能力上报端点鉴权打通）：旧 4-scope
# grant 由 _ensure_bridge_grant 按集合相等判断，桥下次 refresh 时自动
# 重签 5-scope 新 grant，无需迁移。
BRIDGE_CAPABILITY_WHITELIST = ("bridge.heartbeat", "session.report",
                               "artifact.submit", "worker.control",
                               "models.report", "cred.read")
BRIDGE_TOKEN_AUDIENCE = "cotyk-bridge"      # 桥短 token 独立 audience
BRIDGE_TOKEN_DEFAULT_TTL = 900              # 15 分钟（合同 TTL）

DEFAULT_TTL_SECONDS = 600          # 短期 token 5-15 分钟
MAX_TTL_SECONDS = 900

# ---------- ADR-REALM-v1：Realm 上下文（§7-2） ----------
# M0 冻结的 default realm 身份：realm_id 永不变，迁移/恢复时 realm_epoch 递增。
# 单 Owner 现阶段只有 default realm；存量凭证渐进迁移绑定到它（旧客户端零感知）。
DEFAULT_REALM_ID = "realm-6b1f2a5e-8c4d-4f9e-9a7b-2d3c4e5f6a7b"
DEFAULT_REALM_EPOCH = 1
TOKEN_AUDIENCE = "task-ledger"

# ADR-REALM-v1 M5：legacy_bridge 全权映射已退役——所有 principal 走显式
# capability_grants（family realm Owner 能力包 grant 由 realm_provision
# 迁移补齐）。常量保留仅供历史测试/审计参照，不再用于认证上下文。
LEGACY_BRIDGE_PRINCIPAL = "legacy_bridge"

# family realm Owner 能力包（M5 收官：家人的记账派单无缝续跑）。
# scope=realm:family——grant 落 family 库、realm_id=family，选库与 fence
# 天然收在本 realm；绝不包含 admin.ops（全局管理面对 realm token 关闭
# 是终态语义，不再是补偿闸）。
FAMILY_OWNER_CAPABILITIES = ("task.dispatch", "task.schedule",
                             "task.cancel", "task.delegate",
                             "task.read", "write",
                             "approval.read", "approval.decide",
                             "pairing.create")

# M5 新增 capability（family Owner 能力包与写路径最小权限补齐）：
# 既有 CAPABILITIES 之外追加，老 grant 不受影响。
M5_CAPABILITIES = ("task.read", "write",
                   "approval.read", "approval.decide", "pairing.create")

# 全部合法 capability = P0 既有 + M5 补齐 + 桥白名单（create_grant 校验
# 用；桥白名单并入是为 models.report 这类只进桥 token 的能力可被
# create_grant 接受，但绝不进 dispatcher/owner grant 签发路径的白名单闸）。
ALL_CAPABILITIES = tuple(dict.fromkeys(
    CAPABILITIES + M5_CAPABILITIES + BRIDGE_CAPABILITY_WHITELIST))

DDL_GRANTS = """
CREATE TABLE IF NOT EXISTS capability_grants (
  grant_id             TEXT PRIMARY KEY,
  principal_id         TEXT NOT NULL,
  principal_type       TEXT NOT NULL CHECK (principal_type IN
    ('owner','dispatcher','worker','bridge_host','service')),
  issuer_principal_id  TEXT NOT NULL,
  capability           TEXT NOT NULL,
  resource_scope_json  TEXT NOT NULL DEFAULT '{}',
  constraints_json     TEXT NOT NULL DEFAULT '{}',
  token_hash           TEXT,          -- 长期 token 的 sha256（短 token grant 为 NULL）
  parent_grant_id      TEXT REFERENCES capability_grants(grant_id),
  valid_from           TEXT NOT NULL,
  expires_at           TEXT,
  revoked_at           TEXT,
  created_at           TEXT NOT NULL,
  realm_id             TEXT NOT NULL DEFAULT '%s',
  audience             TEXT NOT NULL DEFAULT '%s',
  authz_epoch          INTEGER NOT NULL DEFAULT %d
)""" % (DEFAULT_REALM_ID, TOKEN_AUDIENCE, DEFAULT_REALM_EPOCH)

DDL_TOKENS_USED = """
CREATE TABLE IF NOT EXISTS capability_tokens_used (
  jti         TEXT PRIMARY KEY,
  expires_at  TEXT NOT NULL,
  used_at     TEXT NOT NULL
)"""


class AuthError(Exception):
    """授权失败（拒派/401 用）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等建表+补列（schema.sql 同款，老库升级通道）。
    capability_grants 补 realm_id/audience/authz_epoch（ADR-REALM-v1 §7-2）：
    ALTER TABLE 幂等迁移，存量行自动落 default realm，不重建表。"""
    conn.execute(DDL_GRANTS)
    conn.execute(DDL_TOKENS_USED)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(capability_grants)")}
    if "realm_id" not in cols:
        conn.execute("ALTER TABLE capability_grants ADD COLUMN realm_id"
                     " TEXT NOT NULL DEFAULT '%s'" % DEFAULT_REALM_ID)
    if "audience" not in cols:
        conn.execute("ALTER TABLE capability_grants ADD COLUMN audience"
                     " TEXT NOT NULL DEFAULT '%s'" % TOKEN_AUDIENCE)
    if "authz_epoch" not in cols:
        conn.execute("ALTER TABLE capability_grants ADD COLUMN authz_epoch"
                     " INTEGER NOT NULL DEFAULT %d" % DEFAULT_REALM_EPOCH)
    conn.commit()


# ---------- owner 签发长期授权（P0：dispatcher token） ----------

def create_grant(conn: sqlite3.Connection, *, principal_id: str,
                 principal_type: str, capability: str | list[str],
                 issuer_principal_id: str = "owner",
                 resource_scope: dict | None = None,
                 constraints: dict | None = None,
                 parent_grant_id: str | None = None,
                 ttl_days: float | None = None,
                 token: str | None = None,
                 realm_id: str = DEFAULT_REALM_ID,
                 audience: str = TOKEN_AUDIENCE) -> dict:
    if principal_type not in PRINCIPALS:
        raise AuthError(f"非法 principal_type: {principal_type}")
    caps = [capability] if isinstance(capability, str) else list(capability)
    for c in caps:
        if c not in ALL_CAPABILITIES:
            raise AuthError(f"非法 capability: {c}")
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=ttl_days) if ttl_days else None
    grant = {
        "grant_id": f"grant-{uuid.uuid4().hex[:12]}",
        "principal_id": principal_id,
        "principal_type": principal_type,
        "capability": caps,
        "resource_scope_json": json.dumps(resource_scope or {}, ensure_ascii=False),
        "constraints_json": json.dumps(constraints or {}, ensure_ascii=False),
        "token_hash": ("sha256:" + hashlib.sha256(token.encode()).hexdigest())
                      if token else None,
        "valid_from": now.isoformat(),
        "expires_at": expires.isoformat() if expires else None,
    }
    conn.execute(
        "INSERT INTO capability_grants (grant_id, principal_id, principal_type,"
        " issuer_principal_id, capability, resource_scope_json,"
        " constraints_json, token_hash, parent_grant_id, valid_from,"
        " expires_at, revoked_at, created_at, realm_id, audience, authz_epoch)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (grant["grant_id"], principal_id, principal_type,
         issuer_principal_id, json.dumps(caps), grant["resource_scope_json"],
         grant["constraints_json"], grant["token_hash"], parent_grant_id,
         grant["valid_from"], grant["expires_at"], None, _now(),
         realm_id, audience, DEFAULT_REALM_EPOCH))
    conn.commit()
    grant["capability"] = caps
    return grant


def revoke_grant(conn: sqlite3.Connection, grant_id: str) -> bool:
    n = conn.execute(
        "UPDATE capability_grants SET revoked_at=? WHERE grant_id=?"
        " AND revoked_at IS NULL", (_now(), grant_id)).rowcount
    conn.commit()
    return n > 0


def _grant_alive(row: sqlite3.Row, now: datetime) -> bool:
    if row["revoked_at"]:
        return False
    if row["expires_at"] and row["expires_at"] < now.isoformat():
        return False
    return True


def verify_dispatcher_token(conn: sqlite3.Connection, token: str,
                            needed_capability: str | None = None,
                            expected_realm_id: str = DEFAULT_REALM_ID) -> dict:
    """校验长期 dispatcher token（P0 闸）：
    sha256 命中 grant → 未撤销未过期 → capability 覆盖 → realm 绑定。
    grant 的 realm_id 与期望不符即拒绝（T3：跨 realm token 调账本）。
    失败一律 AuthError（dispatch_cli 拒派 / API 401）。"""
    migrate_up(conn)
    digest = "sha256:" + hashlib.sha256(token.encode()).hexdigest()
    rows = conn.execute(
        "SELECT * FROM capability_grants WHERE token_hash=?",
        (digest,)).fetchall()
    now = datetime.now(timezone.utc)
    # HOTFIX 2026-11-29（v0.7.1）：同一 token 可持多行 grant（如
    # dispatcher:app-main 的 [task.dispatch,task.schedule] 与 [admin.ops]
    # 两行）——capabilities 必须取全部存活行的并集。旧实现返回首个命中行，
    # M5 撤销 token_kind 隐含全权后，根 dispatcher 因首行无 admin.ops
    # 被 403（桌面端账本写操作全灭实证）。
    merged: dict | None = None
    all_caps: list[str] = []
    for row in rows:
        if not _grant_alive(row, now):
            continue
        if row["realm_id"] and row["realm_id"] != expected_realm_id:
            raise AuthError("grant realm 不符（跨 realm 拒绝）")
        caps = json.loads(row["capability"])
        for c in caps:
            if c not in all_caps:
                all_caps.append(c)
        if merged is None:
            merged = {"principal_id": row["principal_id"],
                      "principal_type": row["principal_type"],
                      "grant_id": row["grant_id"],
                      "constraints": json.loads(row["constraints_json"]),
                      "realm_id": row["realm_id"],
                      "realm_epoch": DEFAULT_REALM_EPOCH,
                      "audience": row["audience"] or TOKEN_AUDIENCE,
                      "authz_epoch": row["authz_epoch"] or DEFAULT_REALM_EPOCH}
    if merged is not None:
        if needed_capability and needed_capability not in all_caps:
            raise AuthError(f"token 缺少 capability: {needed_capability}")
        merged["capabilities"] = all_caps
        return merged
    raise AuthError("token 无有效授权（未签发/已撤销/已过期）")


def map_static_token_context(info: dict) -> dict:
    """ADR-REALM-v1 M5：静态 token → VerifiedRealmContext（终态）。

    legacy_bridge 全权映射已退役：principal_id 保留 grant 真实身份
    （dispatcher:app-main / dispatcher:family-admin / device:client:*），
    capabilities 取 grant 显式授权（不再有隐含全权），realm 归属取
    grant 自身 realm_id（default 库 grant 即 default realm，绑定 realm
    库 grant 即该 realm——选库由 _authenticate 按 token→realm 绑定完成，
    本函数只做身份投影，绝不改写 realm）。
    """
    mapped = dict(info)
    mapped["origin_principal"] = info.get("principal_id")
    mapped.setdefault("realm_id", DEFAULT_REALM_ID)
    mapped["realm_epoch"] = DEFAULT_REALM_EPOCH
    mapped["authz_epoch"] = info.get("authz_epoch") or DEFAULT_REALM_EPOCH
    mapped["audience"] = info.get("audience") or TOKEN_AUDIENCE
    mapped["token_kind"] = info.get("token_kind") or "dispatcher"
    return mapped


def ensure_dispatcher_token(db_dir: Path, conn: sqlite3.Connection,
                            *, principal_id: str = "dispatcher:app-main",
                            ttl_days: float = 365) -> dict:
    """owner 签发长期 dispatcher token：明文 token 写 600 权限文件，
    grant 记 hash。重复调用幂等（文件已存在直接返回）。

    ADR-REALM-v1 M5：根 dispatcher（default realm owner 控制面凭证）
    grant 显式携带 owner 全量能力包（含 admin.ops）——require_caps
    不再对 token_kind=='dispatcher' 隐含全权放行，能力必须显式在
    grant 里。存量已签发 token 的文件+grant 都在则幂等返回（不重复
    签发）；缺 admin.ops 的老 grant 由部署侧补签（见 M5 部署待办）。"""
    db_dir.mkdir(parents=True, exist_ok=True)
    token_file = db_dir / "dispatcher.token"
    if token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()
        rows = conn.execute(
            "SELECT grant_id FROM capability_grants WHERE token_hash=?",
            ("sha256:" + hashlib.sha256(token.encode()).hexdigest(),)).fetchall()
        if rows:
            return {"token_file": str(token_file),
                    "grant_id": rows[0]["grant_id"], "created": False}
    token = "dtk_" + secrets.token_hex(32)
    grant = create_grant(
        conn, principal_id=principal_id, principal_type="dispatcher",
        capability=["admin.ops", "task.dispatch", "task.schedule",
                    "task.cancel", "task.delegate", "plan.submit",
                    "plan.approve", "task.read", "write",
                    "approval.read", "approval.decide", "pairing.create"],
        ttl_days=ttl_days, token=token)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, token.encode())
    os.close(fd)
    os.chmod(token_file, stat.S_IRUSR | stat.S_IWUSR)
    return {"token_file": str(token_file), "grant_id": grant["grant_id"],
            "created": True, "token": token}


# ---------- 账本短期 Capability Token（Ed25519，P1） ----------

def _key_path() -> Path:
    env = os.environ.get("LEDGER_SIGNING_KEY")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "data" / "ledger_signing.key"


def ensure_signing_key(path: Path | None = None):
    """账本自己的 Ed25519 签名身份（seed hex 存 600 文件，首次生成）。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)
    path = path or _key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        seed = bytes.fromhex(path.read_text().strip())
        return Ed25519PrivateKey.from_private_bytes(seed), path
    seed = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, seed.hex().encode())
    os.close(fd)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    return Ed25519PrivateKey.from_private_bytes(seed), path


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_capability_token(conn: sqlite3.Connection, grant_id: str, *,
                           ttl_seconds: int = DEFAULT_TTL_SECONDS,
                           projects: list[str] | None = None,
                           key=None) -> str:
    """由 grant 签发短期 Capability Token（账本签名，Agent 不得自签）。"""
    migrate_up(conn)
    ttl_seconds = max(60, min(int(ttl_seconds), MAX_TTL_SECONDS))
    rows = conn.execute("SELECT * FROM capability_grants WHERE grant_id=?",
                        (grant_id,)).fetchall()
    if not rows:
        raise AuthError(f"grant 不存在: {grant_id}")
    row = rows[0]
    now = datetime.now(timezone.utc)
    if not _grant_alive(row, now):
        raise AuthError("grant 已撤销或过期，拒签 token")
    key = key or ensure_signing_key()[0]
    iat = int(now.timestamp())
    payload = {
        "iss": "cotyk-ledger", "aud": TOKEN_AUDIENCE,
        "sub": row["principal_id"],
        "jti": "cap-" + uuid.uuid4().hex,
        "grant_id": grant_id,
        "scopes": json.loads(row["capability"]),
        "projects": projects or [],
        "constraints": json.loads(row["constraints_json"]),
        "realm_id": row["realm_id"] or DEFAULT_REALM_ID,
        "authz_epoch": row["authz_epoch"] or DEFAULT_REALM_EPOCH,
        "iat": iat, "exp": iat + ttl_seconds,
        "policy_version": POLICY_VERSION,
    }
    header = {"alg": "EdDSA", "typ": "JWT"}
    signing_input = (_b64(json.dumps(header).encode()) + "."
                     + _b64(json.dumps(payload).encode()))
    sig = key.sign(signing_input.encode())
    return signing_input + "." + _b64(sig)


def verify_capability_token(conn: sqlite3.Connection, token: str, *,
                            needed_capability: str | None = None,
                            now: datetime | None = None,
                            key=None, mark_used: bool = True,
                            expected_realm_id: str = DEFAULT_REALM_ID) -> dict:
    """校验短期 token：签名/受众/有效期/grant 存活/jti 未用。
    jti 去重：一次性操作（mark_used=True）重放即拒。"""
    from cryptography.exceptions import InvalidSignature
    migrate_up(conn)
    key = key or ensure_signing_key()[0]
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        signing_input = (head_b64 + "." + body_b64).encode()
        key.public_key().verify(_b64d(sig_b64), signing_input)
    except (ValueError, InvalidSignature):
        raise AuthError("token 签名校验失败") from None
    try:
        payload = json.loads(_b64d(body_b64))
    except json.JSONDecodeError:
        raise AuthError("token payload 非法") from None
    if payload.get("iss") != "cotyk-ledger" or payload.get("aud") != TOKEN_AUDIENCE:
        raise AuthError("token iss/aud 不符")
    if payload.get("realm_id") != expected_realm_id:
        raise AuthError("token realm 不符（跨 realm 拒绝）")
    now = now or datetime.now(timezone.utc)
    if int(payload.get("exp", 0)) <= int(now.timestamp()):
        raise AuthError("token 已过期")
    if needed_capability and needed_capability not in (payload.get("scopes") or []):
        raise AuthError(f"token 缺少 capability: {needed_capability}")
    used = conn.execute("SELECT 1 FROM capability_tokens_used WHERE jti=?",
                        (payload["jti"],)).fetchone()
    if used:
        raise AuthError("token jti 已使用（重放拒绝）")
    grant = conn.execute("SELECT * FROM capability_grants WHERE grant_id=?",
                         (payload.get("grant_id"),)).fetchone()
    if not grant or not _grant_alive(grant, now):
        raise AuthError("grant 已撤销或过期")
    if grant["realm_id"] and grant["realm_id"] != expected_realm_id:
        raise AuthError("grant realm 不符（跨 realm 拒绝）")
    if mark_used:
        conn.execute("INSERT INTO capability_tokens_used (jti, expires_at,"
                     " used_at) VALUES (?,?,?)",
                     (payload["jti"], payload["exp"], _now()))
        conn.commit()
    return payload


def cleanup_used_jti(conn: sqlite3.Connection) -> None:
    """清掉已过期的 jti 去重记录（可由调度器定期调）。"""
    cutoff = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM capability_tokens_used WHERE expires_at < ?",
                 (cutoff,))
    conn.commit()


# ---------- ADR-REALM-v1 M4：桥短期 capability token ----------
#
# 设计（合同 §1）：桥用当前凭证（legacy 静态 token 或上一枚短 token）
# 换取短期 Ed25519 capability token——复用 CP-AUTH-01 签名身份
# （issue_capability_token 同密钥/同 jti 去重表），差异：
# - audience 独立（cotyk-bridge，与账本 TOKEN_AUDIENCE 隔离——桥 token
#   不能反过来调账本 API，账本 token 也不是桥凭证）；
# - scopes 强制 ⊆ BRIDGE_CAPABILITY_WHITELIST（签发端硬闸，白名单外
#   能力一律 AuthError，即使 grant 里有也不签发）；
# - TTL 封顶 900s（15min），到期即失效，桥须周期 refresh。

def issue_bridge_capability_token(conn: sqlite3.Connection, grant_id: str, *,
                                  ttl_seconds: int = BRIDGE_TOKEN_DEFAULT_TTL,
                                  key=None) -> str:
    """为桥 grant 签发短期桥 capability token（M4 核心）。

    白名单硬闸：grant capabilities 必须非空且全部 ⊆
    BRIDGE_CAPABILITY_WHITELIST——含 task.dispatch/admin.ops 等越权
    能力的 grant 一律拒签（即使 owner 误配也不放大）。
    """
    migrate_up(conn)
    ttl_seconds = max(60, min(int(ttl_seconds), MAX_TTL_SECONDS))
    row = conn.execute("SELECT * FROM capability_grants WHERE grant_id=?",
                       (grant_id,)).fetchone()
    if row is None:
        raise AuthError(f"grant 不存在: {grant_id}")
    now = datetime.now(timezone.utc)
    if not _grant_alive(row, now):
        raise AuthError("grant 已撤销或过期，拒签桥 token")
    scopes = json.loads(row["capability"])
    if not scopes:
        raise AuthError("grant 无 capability，拒签桥 token")
    outside = [c for c in scopes if c not in BRIDGE_CAPABILITY_WHITELIST]
    if outside:
        raise AuthError(
            "桥 token 能力白名单闸：grant 含白名单外能力 "
            f"{outside}（仅允许 {'/'.join(BRIDGE_CAPABILITY_WHITELIST)}）——"
            "拒签（task.dispatch/grant.manage/admin.ops 永不进桥 token）")
    key = key or ensure_signing_key()[0]
    iat = int(now.timestamp())
    payload = {
        "iss": "cotyk-ledger", "aud": BRIDGE_TOKEN_AUDIENCE,
        "sub": row["principal_id"],
        "jti": "bcap-" + uuid.uuid4().hex,
        "grant_id": grant_id,
        "scopes": scopes,
        "realm_id": row["realm_id"] or DEFAULT_REALM_ID,
        "authz_epoch": row["authz_epoch"] or DEFAULT_REALM_EPOCH,
        "iat": iat, "exp": iat + ttl_seconds,
        "policy_version": POLICY_VERSION,
        "token_kind": "bridge_capability",
    }
    header = {"alg": "EdDSA", "typ": "JWT"}
    signing_input = (_b64(json.dumps(header).encode()) + "."
                     + _b64(json.dumps(payload).encode()))
    sig = key.sign(signing_input.encode())
    return signing_input + "." + _b64(sig)


def verify_bridge_capability_token(conn: sqlite3.Connection, token: str, *,
                                   needed_capability: str | None = None,
                                   now: datetime | None = None,
                                   key=None) -> dict:
    """校验桥短期 token：签名/桥 audience/有效期/jti 未用/grant 存活。

    与 verify_capability_token 的差异：audience 必须是
    BRIDGE_TOKEN_AUDIENCE（账本 audience token 不能冒充桥凭证）；
    scopes 必须 ⊆ 白名单（防签发端被绕过后验端再放行）；
    每次校验 mark_used=True 消耗 jti（桥 token 是一次性刷新凭证语义，
    重放即拒——桥侧每次调用应持最新 token）。
    """
    from cryptography.exceptions import InvalidSignature
    migrate_up(conn)
    key = key or ensure_signing_key()[0]
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        signing_input = (head_b64 + "." + body_b64).encode()
        key.public_key().verify(_b64d(sig_b64), signing_input)
    except (ValueError, InvalidSignature):
        raise AuthError("桥 token 签名校验失败") from None
    try:
        payload = json.loads(_b64d(body_b64))
    except json.JSONDecodeError:
        raise AuthError("桥 token payload 非法") from None
    if payload.get("iss") != "cotyk-ledger" \
            or payload.get("aud") != BRIDGE_TOKEN_AUDIENCE:
        raise AuthError("桥 token iss/aud 不符（非桥 capability token）")
    now = now or datetime.now(timezone.utc)
    if int(payload.get("exp", 0)) <= int(now.timestamp()):
        raise AuthError("桥 token 已过期")
    scopes = payload.get("scopes") or []
    outside = [c for c in scopes if c not in BRIDGE_CAPABILITY_WHITELIST]
    if outside:
        raise AuthError(f"桥 token 含白名单外能力 {outside}（验端硬闸）")
    if needed_capability and needed_capability not in scopes:
        raise AuthError(f"桥 token 缺少 capability: {needed_capability}")
    used = conn.execute("SELECT 1 FROM capability_tokens_used WHERE jti=?",
                        (payload["jti"],)).fetchone()
    if used:
        raise AuthError("桥 token jti 已使用（重放拒绝）")
    grant = conn.execute("SELECT * FROM capability_grants WHERE grant_id=?",
                         (payload.get("grant_id"),)).fetchone()
    if not grant or not _grant_alive(grant, now):
        raise AuthError("grant 已撤销或过期")
    return payload


def mark_bridge_jti_used(conn: sqlite3.Connection, payload: dict) -> None:
    """桥 token jti 落去重表（一次性消耗语义；调用方决定时机——
    refresh 端点在签发新 token 成功后消耗旧 jti，失败不烧旧 token）。"""
    conn.execute("INSERT INTO capability_tokens_used (jti, expires_at,"
                 " used_at) VALUES (?,?,?)",
                 (payload["jti"], str(payload["exp"]), _now()))
    conn.commit()
