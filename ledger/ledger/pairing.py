"""ADR-DEVICE-ENROLLMENT-001：统一设备入网协议（PairingSession）。

设计定稿（2026-11-27 ChatGPT 两轮评审，owner 确认）：
- 设备身份与执行能力分离；配对码制；realm 在生成时由发起人预绑
  （新设备不可选不可改）；二维码/深链绝不含长期凭证。
- 配对码哈希存储（sha256），明文只在创建响应里回显一次；
- 兑换即失效（max_uses 计数，默认一次性）；过期自动清理；
- 发起/兑换/撤销全部落审计事件（aggregate_type='pairing'）。

端点（ledger/pairing_api.py 装配）：
- POST /api/v1/pairing/sessions  创建（admin.ops；或已入网 client 凭证代发）
- POST /api/v1/pairing/redeem    兑换（无鉴权，配对码即凭证）
- GET  /api/v1/pairing/manifest  兑换后凭设备凭证拉取入网清单
- POST /api/v1/pairing/revoke    撤销（admin.ops）
- GET  /api/v1/pairing/sessions  列表（admin.ops，管理台数据源）

时间统一东八区语义，存储 ISO（schema 惯例）。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 3600  # owner 2026-11-28：手动分发场景需要 1 小时窗
TARGET_ROLES = ("client", "bridge")
# Crockford-ish 无歧义字母表（去掉 0/O、1/I/L），短码人工可抄
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

DDL_PAIRING_SESSIONS = """
CREATE TABLE IF NOT EXISTS pairing_sessions (
  session_id      TEXT PRIMARY KEY,
  code_hash       TEXT NOT NULL UNIQUE,      -- sha256:<hex>（明文绝不落库）
  realm_id        TEXT NOT NULL,             -- 发起人预绑，新设备不可改
  realm_epoch     INTEGER NOT NULL DEFAULT 1,
  target_role     TEXT NOT NULL CHECK (target_role IN ('client','bridge')),
  visible_hosts   TEXT NOT NULL DEFAULT '[]',
  max_uses        INTEGER NOT NULL DEFAULT 1,
  use_count       INTEGER NOT NULL DEFAULT 0,
  created_by      TEXT NOT NULL DEFAULT '',  -- 发起人 principal
  created_via     TEXT NOT NULL DEFAULT 'admin', -- admin / client_delegate
  created_at      TEXT NOT NULL,
  expires_at      TEXT NOT NULL,
  redeemed_at     TEXT,
  revoked_at      TEXT,
  device_token_hash TEXT,                    -- 兑换签发凭证的 sha256
  device_principal  TEXT,
  grant_id        TEXT
)"""


class PairingError(Exception):
    """配对失败（HTTP 状态由 API 层映射：410 过期 / 409 复用或撤销）。"""

    def __init__(self, code: int, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _hash_code(code: str) -> str:
    return "sha256:" + hashlib.sha256(code.encode()).hexdigest()


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等建表（core.Ledger 与 API 双侧都可调用）。"""
    conn.execute(DDL_PAIRING_SESSIONS)
    conn.commit()


def _gen_code() -> str:
    part = lambda: "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    return f"COTYK-PAIR-{part()}-{part()}"


def _row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM pairing_sessions WHERE session_id=?",
        (session_id,)).fetchone()


def _public_session(row: sqlite3.Row) -> dict:
    """管理台列表投影：绝不回显 code/device token（哈希也不回）。"""
    return {
        "session_id": row["session_id"],
        "realm_id": row["realm_id"],
        "target_role": row["target_role"],
        "visible_hosts": json.loads(row["visible_hosts"] or "[]"),
        "max_uses": row["max_uses"],
        "use_count": row["use_count"],
        "created_by": row["created_by"],
        "created_via": row["created_via"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "redeemed_at": row["redeemed_at"],
        "revoked_at": row["revoked_at"],
        "device_principal": row["device_principal"],
        "alive": not row["revoked_at"]
                 and row["use_count"] < row["max_uses"]
                 and row["expires_at"] > _iso(_now()),
    }


# ---------- 创建 ----------

def create_session(conn: sqlite3.Connection, *, realm_id: str,
                   target_role: str, visible_hosts: list[str] | None = None,
                   ttl_seconds: int = DEFAULT_TTL_SECONDS,
                   max_uses: int = 1, created_by: str = "",
                   created_via: str = "admin",
                   ledger_base_url: str = "") -> dict:
    """生成配对码：realm 预绑、哈希落库、明文只在本返回值出现一次。"""
    migrate_up(conn)
    if target_role not in TARGET_ROLES:
        raise PairingError(400, f"非法 target_role: {target_role}"
                                f"（须为 {'/'.join(TARGET_ROLES)}）")
    if not realm_id:
        raise PairingError(400, "缺少 realm_id（realm 由发起人预绑）")
    ttl = max(30, min(int(ttl_seconds or DEFAULT_TTL_SECONDS),
                      MAX_TTL_SECONDS))
    max_uses = max(1, min(int(max_uses or 1), 10))
    hosts = [str(h) for h in (visible_hosts or [])][:50]

    now = _now()
    expires = now + timedelta(seconds=ttl)
    code = _gen_code()
    session_id = "pair-" + uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO pairing_sessions (session_id, code_hash, realm_id,"
        " realm_epoch, target_role, visible_hosts, max_uses, use_count,"
        " created_by, created_via, created_at, expires_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (session_id, _hash_code(code), realm_id,
         _realm_epoch(conn), target_role, json.dumps(hosts), max_uses, 0,
         created_by, created_via, _iso(now), _iso(expires)))
    conn.commit()

    # qr_payload：绝不含长期凭证；server_id 取服务端既有身份（realm_state）
    server_id = _server_id(conn)
    qr_payload = {
        "v": 1,
        "type": "cotyk_pair",
        "server": {"base_url": ledger_base_url, "server_id": server_id},
        "pairing": {"code": code, "expires_at": _iso(expires),
                    "target_role": target_role},
    }
    from urllib.parse import quote
    return {
        "session_id": session_id,
        "pairing_code": code,
        "qr_payload": json.dumps(qr_payload, ensure_ascii=False,
                                 separators=(",", ":")),
        "deep_link": "cotyk://pair?code=" + quote(code, safe=""),
        "expires_at": _iso(expires),
        "ttl_seconds": ttl,
        "target_role": target_role,
        "realm_id": realm_id,
        "visible_hosts": hosts,
    }


def _realm_epoch(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT realm_epoch FROM realm_state LIMIT 1").fetchone()
        return int(row["realm_epoch"]) if row else 1
    except sqlite3.Error:
        return 1


def _server_id(conn: sqlite3.Connection) -> str:
    """服务端既有身份：realm_state 的 realm_id（server_id 取 realm_state）。"""
    try:
        row = conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        return row["realm_id"] if row and row["realm_id"] else "default"
    except sqlite3.Error:
        return "default"


# ---------- 兑换 ----------

def _find_by_code(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM pairing_sessions WHERE code_hash=?",
        (_hash_code(code.strip()),)).fetchone()
    if not row:
        raise PairingError(404, "配对码不存在")
    return row


def _check_usable(row: sqlite3.Row) -> None:
    if row["revoked_at"]:
        raise PairingError(409, "配对码已撤销")
    if row["expires_at"] <= _iso(_now()):
        raise PairingError(410, "配对码已过期")
    if row["use_count"] >= row["max_uses"]:
        raise PairingError(409, "配对码已使用（一次性，复用拒绝）")


def redeem(conn: sqlite3.Connection, code: str, *,
           ledger_base_url: str = "") -> dict:
    """兑换：校验有效期/未用/次数 → 签发设备凭证 → 标记已用（原子）。

    client → 账本长期 token（绑定 realm + scope，admin 侧可吊销）；
    bridge → 桥注册凭证（注册用一次性材料 + 本 realm 设备凭证）。
    返回里 device_token 只出现一次，库中只存 sha256。
    """
    migrate_up(conn)
    row = _find_by_code(conn, code)
    _check_usable(row)

    device_token = "dvc_" + secrets.token_hex(32)
    now = _iso(_now())
    # 原子占位：use_count 达上限即并发复用失败
    cur = conn.execute(
        "UPDATE pairing_sessions SET use_count=use_count+1, redeemed_at=?,"
        " device_token_hash=? WHERE session_id=? AND use_count < max_uses"
        " AND revoked_at IS NULL AND expires_at > ?",
        (now, "sha256:" + hashlib.sha256(device_token.encode()).hexdigest(),
         row["session_id"], now))
    if cur.rowcount == 0:
        conn.rollback()
        raise PairingError(409, "配对码已使用（一次性，复用拒绝）")
    conn.commit()

    realm_id = row["realm_id"]
    principal = f"device:{row['target_role']}:{row['session_id']}"
    # 设备 grant 的 realm 戳显式落 auth.DEFAULT_REALM_ID（M0 冻结常量）：
    # verify_dispatcher_token 的期望真源；显式非 'default' 值不被 realm
    # 触发器改写，设备凭证认证走 default 库 legacy 路径稳定通过。
    from ledger import auth as _la
    grant_realm_id = _la.DEFAULT_REALM_ID
    grant_id = None
    if row["target_role"] == "client":
        grant_id = _issue_client_credential(
            conn, realm_id=grant_realm_id, principal=principal,
            token=device_token, session_id=row["session_id"])
    else:
        grant_id = _issue_bridge_credential(
            conn, realm_id=grant_realm_id, principal=principal,
            token=device_token, session_id=row["session_id"])
    conn.execute(
        "UPDATE pairing_sessions SET device_principal=?, grant_id=?"
        " WHERE session_id=?", (principal, grant_id, row["session_id"]))
    conn.commit()

    result = {
        "ok": True,
        "session_id": row["session_id"],
        "realm_id": realm_id,
        "target_role": row["target_role"],
        "device_token": device_token,   # 仅此一次回显
        "device_principal": principal,
        "grant_id": grant_id,
        "ledger_base_url": ledger_base_url,
        "visible_hosts": json.loads(row["visible_hosts"] or "[]"),
        "manifest_hint": "GET /api/v1/pairing/manifest?code=<pairing_code>"
                         " 凭 device_token 拉取入网清单",
    }
    if row["target_role"] == "bridge":
        result["bridge_registration"] = _bridge_registration_material(
            conn, realm_id, row["session_id"])
    return result


def _issue_client_credential(conn: sqlite3.Connection, *, realm_id: str,
                             principal: str, token: str,
                             session_id: str) -> str:
    """client 设备凭证：ledger token 绑定 realm + scope（设备身份与执行
    能力分离——capability 仅 task 读/派生配对，能力可后续单独授予）。"""
    from ledger import auth as _la
    grant = _la.create_grant(
        conn, principal_id=principal, principal_type="service",
        capability=["task.schedule"],
        resource_scope={"realm_id": realm_id,
                        "pairing_session": session_id,
                        "device_role": "client"},
        constraints={"device_enrollment": True},
        issuer_principal_id="pairing",
        token=token, realm_id=realm_id)
    return grant["grant_id"]


def _issue_bridge_credential(conn: sqlite3.Connection, *, realm_id: str,
                             principal: str, token: str,
                             session_id: str) -> str:
    """bridge 设备凭证：桥注册凭证（注册材料见 _bridge_registration_material）。"""
    from ledger import auth as _la
    grant = _la.create_grant(
        conn, principal_id=principal, principal_type="bridge_host",
        capability=["task.dispatch"],
        resource_scope={"realm_id": realm_id,
                        "pairing_session": session_id,
                        "device_role": "bridge"},
        constraints={"device_enrollment": True},
        issuer_principal_id="pairing",
        token=token, realm_id=realm_id)
    return grant["grant_id"]


def _bridge_registration_material(conn: sqlite3.Connection, realm_id: str,
                                  session_id: str) -> dict:
    """桥注册凭证材料：注册表 register 端点所需的 realm/bridge 预登记信息。

    长期私钥仍由桥侧生成保管（enrollment-runbook 的 Ed25519 流程），
    此处只下发注册引导材料，绝不含账本/桥长期 token。
    """
    return {
        "realm_id": realm_id,
        "suggested_bridge_id": f"bridge-{session_id[-8:]}",
        "register_endpoint": "POST /api/v1/bridges/register",
        "note": "桥侧按 enrollment-runbook 生成 Ed25519 密钥对并注册；"
                "本材料不含任何长期凭证",
    }


# ---------- manifest ----------

def _ledger_public_url() -> str:
    import os
    return os.environ.get("LEDGER_PUBLIC_URL") \
        or os.environ.get("LEDGER_URL") or ""


def manifest(conn: sqlite3.Connection, code: str, *,
             device_token: str | None = None) -> dict:
    """兑换后凭设备凭证拉取入网清单。

    安全：code 定位会话 + device_token 比对（sha256）双重校验——
    仅知道配对码（已公开贴在二维码里）拿不到主机 token。
    桥 token 只发给 client 角色的可见主机连接信息（既有 app 主机档案格式）。
    """
    from ledger import server_meta
    row = _find_by_code(conn, code)
    if not row["device_token_hash"]:
        raise PairingError(409, "配对码尚未兑换，无 manifest")
    if not device_token:
        raise PairingError(401, "缺少设备凭证（兑换签发的 device_token）")
    digest = "sha256:" + hashlib.sha256(device_token.encode()).hexdigest()
    if not secrets.compare_digest(digest, row["device_token_hash"]):
        raise PairingError(401, "设备凭证不符")
    realm_id = row["realm_id"]
    hosts = _manifest_hosts(conn, row)
    return {
        "server_version": server_meta.server_version(),
        "min_client_version": server_meta.min_client_version(),
        "realm_id": realm_id,
        "realm_display": _realm_display(realm_id),
        "target_role": row["target_role"],
        "visible_hosts": hosts,
        # 账本公开地址：客户端 applyManifest 据此落 Prefs.inboxUrl——
        # 新装机默认 127.0.0.1 无用手填已移除（CP-SLIM），manifest 是唯一
        # 下发通道（2026-11-28 新装机配对后审批链断实证补齐）
        "ledger_url": _ledger_public_url(),
        "features": {"pairing": 1, "device_enrollment": 1,
                     "qr_payload_v": 1},
    }


def _realm_display(realm_id: str) -> str:
    try:
        from ledger.realm_db import from_env as _router_from_env
        from ledger import realm_provision as _rp
        return _rp.realm_display_of(_router_from_env(), realm_id)
    except Exception:
        return realm_id


def _manifest_hosts(conn: sqlite3.Connection,
                    row: sqlite3.Row) -> list[dict]:
    """visible_hosts → [{name,url,token?}]（既有 app 主机档案格式）。

    桥 token 只发给 client 角色：url/token 取 runner.json 桥档案
    （base + token_file），且仅当该 route 在会话 visible_hosts 清单内；
    bridge 角色只回 name/url，绝不下发桥 token。
    """
    wanted = json.loads(row["visible_hosts"] or "[]")
    if not wanted:
        return []
    out: list[dict] = []
    try:
        from ledger import bridge_admin as _ba
        cfg = _ba.load_config()
    except Exception:
        cfg = {"bridges": {}}
    for route in wanted:
        entry = None
        for key, e in (cfg.get("bridges") or {}).items():
            try:
                if _ba.route_for(key) == route:
                    entry = (key, e)
                    break
            except Exception:
                continue
        item: dict = {"name": route, "url": ""}
        if entry:
            key, e = entry
            item["url"] = e.get("base") or ""
            if row["target_role"] == "client":
                # 桥 token 只发给 client 角色的可见主机连接信息
                item["token"] = _ba._read_token(key, e) or None
        out.append(item)
    return out


# ---------- 撤销 / 列表 / 清理 ----------

def revoke(conn: sqlite3.Connection, session_id: str) -> bool:
    n = conn.execute(
        "UPDATE pairing_sessions SET revoked_at=? WHERE session_id=?"
        " AND revoked_at IS NULL", (_iso(_now()), session_id)).rowcount
    conn.commit()
    return n > 0


def list_sessions(conn: sqlite3.Connection, *,
                  realm_id: str | None = None) -> list[dict]:
    migrate_up(conn)
    sql = "SELECT * FROM pairing_sessions"
    args: tuple = ()
    if realm_id:
        sql += " WHERE realm_id=?"
        args = (realm_id,)
    sql += " ORDER BY created_at DESC LIMIT 200"
    return [_public_session(r) for r in conn.execute(sql, args).fetchall()]


def cleanup_expired(conn: sqlite3.Connection) -> int:
    """过期自动清理：删除已过期且未兑换的会话（已兑换的留审计痕迹）。"""
    migrate_up(conn)
    n = conn.execute(
        "DELETE FROM pairing_sessions WHERE expires_at <= ?"
        " AND use_count = 0", (_iso(_now()),)).rowcount
    conn.commit()
    return n


# ---------- 审计 ----------

def audit(conn: sqlite3.Connection, *, event_type: str, session_id: str,
          actor: str, payload: dict) -> str:
    """发起/兑换/撤销审计事件（谁/何时/给谁发了什么 realm 的码）。"""
    from ledger.observability import write_event
    return write_event(
        conn, event_type=event_type, aggregate_type="pairing",
        aggregate_id=session_id,
        actor_type="human" if actor else "system", actor_id=actor,
        payload=payload) or ""
