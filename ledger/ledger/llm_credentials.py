"""凭证控制面 B 期（2026-12-04 owner 立项）：LLM 凭证服务端存储与下发。

新模型（新 url + token）只需管理台填一次，按桥精确授权，桥短 token 拉取
解密后注入 CLI。本期只做服务端存储与下发，不动客户端。

两层分离纪律：本模块管「凭证从哪来」（url/token 本体），model_catalog/
model_grants 管「选哪些模型可选」——两层不合并。

安全铁律（合同 §纪律）：
- auth_token_enc 列存 Fernet 密文，明文 token 绝不落库、绝不进日志/
  审计/任何其他端点响应；明文只出现在桥短 token 拉取响应体（桥必须
  用于注入）；
- 授权精确到桥（llm_cred_grants.bridge_id），realm 只做管理面 fence；
- probe 端点只回 {ok,status,detail}，detail 不含 token 明文。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("ledger.llm_credentials")

# 合同 §数据模型：凭证属 kimi/codex/claude 三后端之一
BACKENDS = ("kimi", "codex", "claude")
# 授权决策（复用 grant 语义：显式 allow/deny，默认未授权）
GRANT_DECISIONS = ("allow", "deny")
# provider_key（CLI 原生配置键名）：kimi 走 [providers.X]，
# codex 走 [model_providers.X]；缺省由 name 生成 slug。
PROVIDER_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

ENV_KEY_NAME = "COTYK_CRED_KEY"
KEY_FILE_NAME = "cred.key"


class CredentialError(Exception):
    """凭证业务错误（HTTP 层映射为 4xx 状态码）。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class CredentialNotFound(CredentialError):
    def __init__(self, cred_id: str):
        super().__init__(f"凭证不存在: {cred_id}", 404)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------- 加密（Fernet；密钥 env 优先，落盘兜底） ----------

def _load_or_create_key(key_dir: str | Path) -> bytes:
    """凭证加密密钥（32 字节 raw，Fernet 需 base64 urlsafe 串）。

    env COTYK_CRED_KEY（base64 32 字节）优先；未设置时生成并写
    <key_dir>/data/cred.key（0600，单机可用）+ 告警。文件写失败不
    静默：密钥是数据不可逆前提，必须响。
    """
    env_val = os.environ.get(ENV_KEY_NAME)
    if env_val:
        try:
            raw = base64.urlsafe_b64decode(env_val)
            if len(raw) == 32:
                return raw
            raise ValueError(f"需 32 字节，实际 {len(raw)}")
        except Exception as exc:
            raise CredentialError(
                f"{ENV_KEY_NAME} 非法（需 base64 的 32 字节密钥）: {exc}",
                500) from exc
    key_dir = Path(key_dir)
    key_dir.mkdir(parents=True, exist_ok=True)
    key_file = key_dir / KEY_FILE_NAME
    if key_file.exists():
        raw = base64.urlsafe_b64decode(key_file.read_text().strip())
        if len(raw) != 32:
            raise CredentialError(
                f"{key_file} 损坏（需 base64 32 字节密钥）", 500)
        return raw
    raw = secrets.token_bytes(32)
    fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                 stat.S_IRUSR | stat.S_IWUSR)
    try:
        os.write(fd, base64.urlsafe_b64encode(raw))
    finally:
        os.close(fd)
    os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)
    log.warning("凭证加密密钥未配置：已生成 %s（0600）。生产环境请设置"
                " %s（base64 32 字节）并轮换此文件", key_file, ENV_KEY_NAME)
    return raw


def _fernet():
    from cryptography.fernet import Fernet
    key_dir = os.environ.get("LEDGER_DATA_DIR") or str(
        Path(__file__).resolve().parent.parent / "data")
    return Fernet(base64.urlsafe_b64encode(_load_or_create_key(key_dir)))


def encrypt_token(plaintext: str) -> str:
    """token 明文 → 密文串（auth_token_enc 列）。"""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_token(token_enc: str) -> str:
    """密文 → 明文（仅桥拉取路径内部调用）。"""
    return _fernet().decrypt(token_enc.encode("ascii")).decode("utf-8")


def token_tail(plaintext: str) -> str:
    """token 末四位（管理面唯一允许的 token 信息）。"""
    if not plaintext:
        return ""
    return plaintext[-4:]


# ---------- 迁移（幂等建表） ----------

def migrate_up(conn: sqlite3.Connection) -> None:
    """llm_credentials + llm_cred_grants 幂等建表（新建库/存量库共用）。"""
    conn.execute("""
    CREATE TABLE IF NOT EXISTS llm_credentials (
      cred_id        TEXT PRIMARY KEY,
      name           TEXT NOT NULL,
      backend        TEXT NOT NULL CHECK (backend IN ('kimi','codex','claude')),
      base_url       TEXT NOT NULL,
      auth_token_enc TEXT NOT NULL,
      models         TEXT NOT NULL,
      provider_key   TEXT,
      extra          TEXT,
      realm_id       TEXT NOT NULL,
      enabled        INTEGER NOT NULL DEFAULT 1,
      created_at     TEXT NOT NULL,
      updated_at     TEXT NOT NULL
    )""")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS llm_cred_grants (
      cred_id     TEXT NOT NULL,
      bridge_id   TEXT NOT NULL,
      decision    TEXT NOT NULL DEFAULT 'allow'
                  CHECK (decision IN ('allow','deny')),
      granted_by  TEXT NOT NULL DEFAULT '',
      created_at  TEXT NOT NULL,
      updated_at  TEXT NOT NULL,
      PRIMARY KEY (cred_id, bridge_id)
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_cred_grants_bridge"
        " ON llm_cred_grants (bridge_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_credentials_realm"
        " ON llm_credentials (realm_id)")


# ---------- 校验与规范化 ----------

def _parse_models(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise CredentialError("models 不是合法 JSON 数组") from exc
    if not isinstance(value, list):
        raise CredentialError("models 必须是 JSON 数组（CLI 原生模型 id）")
    models = [str(m) for m in value if str(m or "").strip()]
    if not models:
        raise CredentialError("models 不能为空（该凭证可用模型 id 至少 1 个）")
    return models


def _parse_extra(value) -> dict:
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise CredentialError("extra 不是合法 JSON 对象") from exc
    if not isinstance(value, dict):
        raise CredentialError("extra 必须是 JSON 对象")
    return {str(k): v for k, v in value.items()}


def _normalize_provider_key(name: str, backend: str, explicit: str | None):
    """显式 provider_key 校验；空则按 name 生成 CLI 配置键 slug。

    kimi → [providers.<slug>]、codex → [model_providers.<slug>] 的键名；
    slug 仅 [a-z0-9_-]，与现有配置键命名惯例一致。
    """
    explicit = (explicit or "").strip()
    if explicit:
        if not PROVIDER_KEY_RE.match(explicit):
            raise CredentialError(
                "provider_key 仅允许 [a-z0-9_-] 且 ≤63 字符")
        return explicit
    slug = re.sub(r"[^a-z0-9_-]+", "-", (name or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug) or f"cred-{backend}-{uuid.uuid4().hex[:6]}"
    return slug[:63]


def _row_public(row: sqlite3.Row, *, token_plaintext: str | None = None) -> dict:
    """管理面投影：token 只回 configured + 末四位，永不回明文。

    token_plaintext 仅创建/更新内存对象持有（请求刚提交的明文），用于
    算末四位；列表/详情路径不传——只回已存密文末四位的派生值。
    """
    d = dict(row)
    models = d.get("models")
    extra = d.get("extra")
    token_tail_val = d.pop("_token_tail", "")
    if not token_tail_val and d.get("auth_token_enc"):
        token_tail_val = _tail_of(d["auth_token_enc"])
    result = {
        "cred_id": d["cred_id"],
        "name": d["name"],
        "backend": d["backend"],
        "base_url": d["base_url"],
        "models": _parse_json(models),
        "provider_key": d.get("provider_key") or "",
        "extra": _parse_json(extra),
        "realm_id": d["realm_id"],
        "enabled": bool(d["enabled"]),
        "created_at": d["created_at"],
        "updated_at": d["updated_at"],
        "auth_token_configured": bool(token_plaintext or token_tail_val),
        "auth_token_tail": token_tail_val or "",
    }
    return result


def _parse_json(value):
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None


def _fetch_row(conn: sqlite3.Connection, cred_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM llm_credentials WHERE cred_id=?", (cred_id,)
    ).fetchone()


# ---------- CRUD ----------

def create_credential(conn: sqlite3.Connection, *, name: str, backend: str,
                      base_url: str, auth_token: str, models,
                      provider_key: str | None = None, extra=None,
                      realm_id: str, actor: str = "") -> dict:
    name = (name or "").strip()
    if not name:
        raise CredentialError("name 不能为空（人读名）")
    backend = (backend or "").strip().lower()
    if backend not in BACKENDS:
        raise CredentialError(f"backend 必须其一 {BACKENDS}")
    base_url = (base_url or "").strip().rstrip("/")
    if not re.match(r"^https?://[^/\s]+", base_url):
        raise CredentialError("base_url 必须是 http(s):// 开头的完整地址")
    auth_token = (auth_token or "").strip()
    if len(auth_token) < 8:
        raise CredentialError("auth_token 至少 8 字符")
    model_ids = _parse_models(models)
    extra_obj = _parse_extra(extra)
    pkey = _normalize_provider_key(name, backend, provider_key)
    now = _now()
    cred_id = f"cred-{uuid.uuid4().hex[:12]}"
    token_enc = encrypt_token(auth_token)
    conn.execute(
        "INSERT INTO llm_credentials"
        " (cred_id, name, backend, base_url, auth_token_enc, models,"
        "  provider_key, extra, realm_id, enabled, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,1,?,?)",
        (cred_id, name, backend, base_url, token_enc,
         json.dumps(model_ids, ensure_ascii=False), pkey,
         json.dumps(extra_obj, ensure_ascii=False) if extra_obj else None,
         realm_id, now, now))
    row = _fetch_row(conn, cred_id)
    result = _row_public(row, token_plaintext=auth_token)
    result["_audit"] = {"cred_id": cred_id, "name": name, "backend": backend,
                        "base_url": base_url,
                        "models": model_ids,
                        "token_tail": token_tail(auth_token),
                        "actor": actor}
    return result


def update_credential(conn: sqlite3.Connection, cred_id: str, *,
                      name: str | None = None, base_url: str | None = None,
                      auth_token: str | None = None, models=None,
                      provider_key: str | None = None,
                      extra=None, actor: str = "") -> dict:
    """更新凭证；auth_token 留空/未传=不改原值（合同 §API）。"""
    row = _fetch_row(conn, cred_id)
    if row is None:
        raise CredentialNotFound(cred_id)
    updates: dict = {}
    if name is not None:
        name = name.strip()
        if not name:
            raise CredentialError("name 不能为空（人读名）")
        updates["name"] = name
        if provider_key is None:
            updates["provider_key"] = _normalize_provider_key(
                name, row["backend"], None)
    if base_url is not None:
        base_url = base_url.strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+", base_url):
            raise CredentialError("base_url 必须是 http(s):// 开头的完整地址")
        updates["base_url"] = base_url
    if auth_token is not None and auth_token.strip():
        auth_token = auth_token.strip()
        if len(auth_token) < 8:
            raise CredentialError("auth_token 至少 8 字符")
        updates["auth_token_enc"] = encrypt_token(auth_token)
        updates["_token_tail"] = token_tail(auth_token)
    if models is not None:
        model_ids = _parse_models(models)
        updates["models"] = json.dumps(model_ids, ensure_ascii=False)
    if provider_key is not None:
        pkey = _normalize_provider_key(
            name or row["name"], row["backend"], provider_key)
        updates["provider_key"] = pkey
    if extra is not None:
        extra_obj = _parse_extra(extra)
        updates["extra"] = json.dumps(extra_obj, ensure_ascii=False) \
            if extra_obj else None
    if not updates:
        return _row_public(row)
    updates["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in updates
                     if k in {"name", "base_url", "auth_token_enc", "models",
                              "provider_key", "extra", "updated_at"})
    vals = [updates[k] for k in updates
            if k in {"name", "base_url", "auth_token_enc", "models",
                     "provider_key", "extra", "updated_at"}]
    conn.execute(
        f"UPDATE llm_credentials SET {cols} WHERE cred_id=?",
        (*vals, cred_id))
    row = _fetch_row(conn, cred_id)
    tail = updates.get("_token_tail") or _tail_of(row["auth_token_enc"])
    result = _row_public(row)
    result["auth_token_tail"] = tail
    result["auth_token_configured"] = True
    result["_audit"] = {"cred_id": cred_id, "name": row["name"],
                        "backend": row["backend"],
                        "base_url": row["base_url"],
                        "changed": sorted(k for k in updates
                                          if k != "_token_tail"),
                        "token_changed": "auth_token_enc" in updates,
                        "token_tail": tail, "actor": actor}
    return result


def _tail_of(token_enc: str) -> str:
    """由密文反推末四位：解密后取末 4 位（管理面展示用，不出明文全量）。"""
    try:
        return token_tail(decrypt_token(token_enc))
    except Exception:
        return ""


def get_credential_public(conn: sqlite3.Connection, cred_id: str) -> dict:
    row = _fetch_row(conn, cred_id)
    if row is None:
        raise CredentialNotFound(cred_id)
    result = _row_public(row)
    result["auth_token_tail"] = _tail_of(row["auth_token_enc"])
    return result


def list_credentials(conn: sqlite3.Connection, *, realm_id: str | None = None,
                     enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM llm_credentials"
    clauses = []
    params: list = []
    if realm_id:
        clauses.append("realm_id=?")
        params.append(realm_id)
    if enabled_only:
        clauses.append("enabled=1")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, cred_id"
    return [get_credential_public(conn, row["cred_id"])
            for row in conn.execute(sql, params)]


def disable_credential(conn: sqlite3.Connection, cred_id: str,
                       *, actor: str = "") -> dict:
    """软删（enabled=0）：凭证行保留，桥拉取/管理面列表按 enabled 过滤。"""
    row = _fetch_row(conn, cred_id)
    if row is None:
        raise CredentialNotFound(cred_id)
    if not row["enabled"]:
        raise CredentialError(f"凭证已停用: {cred_id}", 409)
    conn.execute(
        "UPDATE llm_credentials SET enabled=0, updated_at=? WHERE cred_id=?",
        (_now(), cred_id))
    return {"_audit": {"cred_id": cred_id, "name": row["name"],
                       "backend": row["backend"],
                       "base_url": row["base_url"],
                       "token_tail": _tail_of(row["auth_token_enc"]),
                       "actor": actor}}


# ---------- 授权（精确到桥） ----------

def set_grant(conn: sqlite3.Connection, cred_id: str, bridge_id: str,
              decision: str, *, actor: str = "") -> dict:
    """bridge_id 精确授权 allow/deny（凭证高敏，不用 realm 粗粒度）。"""
    row = _fetch_row(conn, cred_id)
    if row is None:
        raise CredentialNotFound(cred_id)
    bridge_id = (bridge_id or "").strip()
    if not bridge_id:
        raise CredentialError("bridge_id 不能为空")
    decision = (decision or "").strip().lower()
    if decision not in GRANT_DECISIONS:
        raise CredentialError(f"decision 必须其一 {GRANT_DECISIONS}")
    now = _now()
    conn.execute(
        "INSERT INTO llm_cred_grants"
        " (cred_id, bridge_id, decision, granted_by, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(cred_id, bridge_id) DO UPDATE SET"
        " decision=excluded.decision, granted_by=excluded.granted_by,"
        " updated_at=excluded.updated_at",
        (cred_id, bridge_id, decision, actor, now, now))
    return {"_audit": {"cred_id": cred_id, "bridge_id": bridge_id,
                       "decision": decision, "actor": actor}}


def list_grants(conn: sqlite3.Connection, cred_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT bridge_id, decision, granted_by, updated_at"
        " FROM llm_cred_grants WHERE cred_id=? ORDER BY bridge_id",
        (cred_id,)).fetchall()
    return [dict(r) for r in rows]


def clear_grant(conn: sqlite3.Connection, cred_id: str,
                bridge_id: str) -> bool:
    cur = conn.execute(
        "DELETE FROM llm_cred_grants WHERE cred_id=? AND bridge_id=?",
        (cred_id, bridge_id))
    return cur.rowcount > 0


# ---------- 桥拉取（唯一明文出口） ----------

def credentials_for_bridge(conn: sqlite3.Connection, bridge_id: str) -> list[dict]:
    """桥按授权拉取凭证：仅 enabled + 显式 allow 该桥的凭证。

    返回含明文 auth_token（桥必须用于注入 CLI）；调用方保证此响应体
    不外泄、日志绝不打印。deny 与未授权均排除（fail closed）。
    """
    rows = conn.execute(
        "SELECT c.cred_id, c.name, c.backend, c.base_url, c.auth_token_enc,"
        "       c.models, c.provider_key, c.extra, c.realm_id,"
        "       g.decision AS grant_decision"
        " FROM llm_credentials c"
        " JOIN llm_cred_grants g"
        "   ON g.cred_id = c.cred_id AND g.bridge_id = ?"
        " WHERE c.enabled = 1 AND g.decision = 'allow'",
        (bridge_id,)).fetchall()
    result = []
    for row in rows:
        models = _parse_json(row["models"]) or []
        extra = _parse_json(row["extra"]) or {}
        try:
            plaintext = decrypt_token(row["auth_token_enc"])
        except Exception:
            # 密文无法解密（密钥轮换事故）：宁可漏发不可错发
            log.warning("凭证 %s 解密失败（bridge %s），跳过下发",
                        row["cred_id"], bridge_id)
            continue
        result.append({
            "cred_id": row["cred_id"],
            "name": row["name"],
            "backend": row["backend"],
            "base_url": row["base_url"],
            "auth_token": plaintext,
            "models": models,
            "provider_key": row["provider_key"] or "",
            "extra": extra,
        })
    return result


# ---------- 连通性探测（管理台测试连接按钮） ----------

def probe_credential(conn: sqlite3.Connection, cred_id: str, *,
                     timeout: float = 10.0) -> dict:
    """用该凭证 url+token 做最小模型清单探测，回 {ok,status,detail}。

    kimi/codex/claude 三后端 OpenAI 兼容路径最小探测：GET
    <base_url>/models 带 Authorization: Bearer <token>。失败原因要可读
    （超时/HTTP 状态/异常类名）。探测绝不断言写库、绝不回 token。
    """
    row = _fetch_row(conn, cred_id)
    if row is None:
        raise CredentialNotFound(cred_id)
    base_url = row["base_url"].rstrip("/")
    try:
        plaintext = decrypt_token(row["auth_token_enc"])
    except Exception as exc:
        return {"ok": False, "status": 0,
                "detail": f"凭证密文解密失败（密钥不匹配？）: {exc}"}
    url = f"{base_url}/models"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {plaintext}")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4096)
            return {"ok": True, "status": resp.status,
                    "detail": f"模型清单可达（响应头 {len(body)}B）"}
    except urllib.error.HTTPError as exc:
        snippet = ""
        try:
            snippet = exc.read(200).decode("utf-8", "replace").strip()
        except Exception:
            pass
        return {"ok": False, "status": exc.code,
                "detail": f"HTTP {exc.code}"
                          + (f": {snippet[:120]}" if snippet else "")}
    except urllib.error.URLError as exc:
        return {"ok": False, "status": 0,
                "detail": f"连接失败: {exc.reason}"}
    except Exception as exc:
        return {"ok": False, "status": 0, "detail": f"探测异常: {exc}"}


# ---------- 审计辅助 ----------

def audit_log_event(conn: sqlite3.Connection, event_type: str,
                    aggregate_id: str, payload: dict, *, actor: str = "") -> str:
    """凭证控制面审计：summary/payload 绝不含 token（调用方纪律）。"""
    from ledger.event_writer import insert_event
    from ledger.model_pool import _now_iso
    now = _now_iso()
    try:
        event_id, _ = insert_event(
            conn, "llm_credentials", aggregate_id, event_type,
            actor_type="global_admin" if actor else "system",
            actor_id=actor or None, occurred_at=now, recorded_at=now,
            payload=dict(payload))
        return event_id
    except Exception:
        # 审计失败不放大为 500（拒绝/写入已生效；与 model_pool 审计同纪律）
        log.warning("凭证审计事件写入失败: %s（%s）", event_type, aggregate_id)
        return ""
