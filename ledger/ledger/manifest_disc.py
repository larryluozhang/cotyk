"""REALM-DISC s1：服务端 Manifest 账本发现（deck 影子账本事故根治）。

deck 影子账本事故根因：客户端靠 prefs_inbox_url 手填 / "记忆主机名"
派单连到账本，一旦记忆漂移就连上影子账本，写入与真账本分叉且无人察觉。
根治：账本地址（ledger_url）由账本自己签署进 Realm Manifest，客户端
启动/配对时经 GET /api/v1/manifest 拉取并验签——地址与身份同证同签，
伪造账本没有账本私钥，签不出有效 manifest。

- deploy_manifests 表扩展 ledger_url 列（幂等迁移，老库 ALTER 补列）；
- build_discovery_manifest：复用 realm_identity.sign_manifest 的
  Ed25519 签名，把 ledger_url 并入签名域（篡改 URL 即验签失败）；
- validate_discovery_manifest：服务端自检基元——验签 + 过期拒绝，
  客户端侧实现同算法（realm_identity.verify_manifest 不含过期检查，
  客户端必须同时查 expires_at）。

ledger_url 来源（优先级）：
  1. realm_state.ledger_url（服务侧登记的真源，可 UPDATE 变更）；
  2. LEDGER_URL 环境变量（启动注入，无写库权限的部署位）；
两者皆空 → ManifestDiscoveryError（宁可拒绝发现也不下发错误地址，
防止客户端拿到空 URL 后回退记忆主机名重演事故）。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DISCOVERY_MANIFEST_VERSION = 2  # v1=纯 realm manifest；v2=含 ledger_url
DISCOVERY_MAX_AGE_HOURS = 24    # 与 realm_identity.MANIFEST_TTL_HOURS 对齐

_REALM_STATE_DDL = """
CREATE TABLE IF NOT EXISTS realm_state (
  realm_id TEXT PRIMARY KEY,
  realm_epoch INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL)"""

_DISCOVERY_DDL = """
CREATE TABLE IF NOT EXISTS manifest_discovery (
  discovery_id TEXT PRIMARY KEY,
  ledger_url   TEXT NOT NULL,
  manifest     TEXT NOT NULL,
  signed_at    TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  created_at   TEXT NOT NULL
)"""


class ManifestDiscoveryError(RuntimeError):
    """账本地址未配置 / 身份未初始化——拒绝下发发现 manifest。"""


def ensure_manifest_schema(conn: sqlite3.Connection) -> None:
    """幂等迁移：deploy_manifests 扩 ledger_url + 发现留痕表。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS deploy_manifests (
          manifest_id   TEXT PRIMARY KEY,
          repo          TEXT NOT NULL,
          release_id    TEXT NOT NULL,
          commit_sha    TEXT NOT NULL,
          target        TEXT NOT NULL,
          health_status TEXT NOT NULL DEFAULT 'pending',
          previous_sha  TEXT,
          created_at    TEXT NOT NULL,
          ledger_url    TEXT
        )""")
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(deploy_manifests)")}
    if "ledger_url" not in cols:
        conn.execute("ALTER TABLE deploy_manifests"
                     " ADD COLUMN ledger_url TEXT")
    # realm_state 同样幂等补列（老库 realm.migrate_up 建的基础表无此列；
    # 未补前 resolve_ledger_url 的 SELECT 走 sqlite3.Error 回退 env）
    conn.execute(_REALM_STATE_DDL)
    if "ledger_url" not in {r[1] for r in conn.execute(
            "PRAGMA table_info(realm_state)")}:
        conn.execute("ALTER TABLE realm_state ADD COLUMN ledger_url TEXT")
    conn.execute(_DISCOVERY_DDL)
    conn.commit()


def resolve_ledger_url(conn: sqlite3.Connection,
                       env: dict | None = None) -> tuple[str, str]:
    """返回 (ledger_url, source)。

    source ∈ {"realm_state", "env"}——审计/测试用。皆空抛
    ManifestDiscoveryError（不出错误地址，见模块 docstring）。
    """
    env = os.environ if env is None else env
    row = conn.execute(
        "SELECT ledger_url FROM realm_state LIMIT 1").fetchone()
    url = (row["ledger_url"] if row else None) or \
        (row[0] if row else None)
    if url:
        return str(url).strip(), "realm_state"
    url = (env.get("LEDGER_URL") or "").strip()
    if url:
        return url, "env"
    raise ManifestDiscoveryError(
        "ledger_url 未配置：UPDATE realm_state SET ledger_url=... "
        "或启动注入 LEDGER_URL——拒绝下发无地址 manifest（防客户端回退"
        "记忆主机名重演 deck 影子账本事故）")


def build_discovery_manifest(conn: sqlite3.Connection,
                             key_path: Path | None = None,
                             env: dict | None = None) -> dict:
    """签署发现 manifest：realm manifest 字段 + ledger_url，整体签名。

    ledger_url 在签名域内——攻击者改 URL 必须重签，没有账本 Ed25519
    私钥就过不了客户端验签。返回的 dict 即 GET /api/v1/manifest 响应体。
    """
    from ledger import realm_identity
    ledger_url, _ = resolve_ledger_url(conn, env)
    base = realm_identity.sign_manifest(conn, key_path)
    manifest = dict(base)
    manifest["ledger_url"] = ledger_url
    manifest["manifest_version"] = DISCOVERY_MANIFEST_VERSION
    # 开源版本化（2026-11-26）：服务端版本入签名域——客户端据
    # min_client_version 做最低版本闸，伪造版本号过不了验签
    from ledger import server_meta
    manifest["server_version"] = server_meta.server_version()
    manifest["min_client_version"] = server_meta.min_client_version()
    # 重新签名：v2 签名域 = v1 七字段 + ledger_url（版本号变了，v1 签名
    # 随之作废；私钥确保只有账本能签出含真地址的有效 manifest）
    path = key_path or realm_identity.realm_key_path()
    priv, _ = realm_identity._ensure_key(path)
    sig_domain = {k: manifest[k] for k in (
        "realm_id", "realm_epoch", "manifest_version", "signed_at",
        "expires_at", "algorithm", "public_key", "ledger_url",
        "server_version", "min_client_version")}
    payload = json.dumps(sig_domain, sort_keys=True,
                         separators=(",", ":")).encode()
    manifest["signature"] = priv.sign(payload).hex()
    return manifest


def validate_discovery_manifest(manifest: dict,
                                now: datetime | None = None) -> bool:
    """发现 manifest 服务端自检：Ed25519 验签（含 ledger_url）+ 未过期。

    v2 签名域含 ledger_url——realm_identity.verify_manifest（v1 七字段
    域）对 v2 manifest 必然 False，客户端必须实现本函数的 v2 域验签，
    并同时查 expires_at：过期返回 False（重拉新 manifest，不回退手填）。
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PublicKey)
    if manifest.get("manifest_version") != DISCOVERY_MANIFEST_VERSION:
        return False
    ledger_url = manifest.get("ledger_url")
    if not ledger_url:
        return False
    signature = manifest.get("signature")
    if not signature:
        return False
    sig_domain = {k: manifest.get(k) for k in (
        "realm_id", "realm_epoch", "manifest_version", "signed_at",
        "expires_at", "algorithm", "public_key", "ledger_url",
        "server_version", "min_client_version")}
    if not all(sig_domain.values()):
        return False
    payload = json.dumps(sig_domain, sort_keys=True,
                         separators=(",", ":")).encode()
    try:
        Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(sig_domain["public_key"])).verify(
            bytes.fromhex(signature), payload)
    except (InvalidSignature, ValueError):
        return False
    expires = manifest.get("expires_at")
    if not expires:
        return False
    try:
        exp = datetime.fromisoformat(expires)
    except ValueError:
        return False
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) < exp


def record_discovery(conn: sqlite3.Connection, manifest: dict,
                     discovery_id: str = "discovery:latest") -> None:
    """发现留痕：最近一份 manifest 落库（审计谁在何时拿到什么地址）。"""
    conn.execute(_DISCOVERY_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO manifest_discovery (discovery_id, ledger_url,"
        " manifest, signed_at, expires_at, created_at) VALUES (?,?,?,?,?,?)",
        (discovery_id, manifest.get("ledger_url", ""),
         json.dumps(manifest, ensure_ascii=False),
         manifest.get("signed_at", ""), manifest.get("expires_at", ""),
         datetime.now(timezone.utc).isoformat()))
    conn.commit()


__all__ = [
    "DISCOVERY_MANIFEST_VERSION", "DISCOVERY_MAX_AGE_HOURS",
    "ManifestDiscoveryError", "ensure_manifest_schema",
    "resolve_ledger_url", "build_discovery_manifest",
    "validate_discovery_manifest", "record_discovery", "_REALM_STATE_DDL",
]
