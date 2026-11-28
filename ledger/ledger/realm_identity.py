"""ADR-REALM-v1 §7-1：Realm Identity + Signed Manifest（M0/M1）。

- Realm 身份：realm_id 固定 UUID（首启从占位符一次性迁移，之后永不变）、
  realm_epoch=1、Realm 独立 Ed25519 密钥对（与账本日常签名密钥分离，
  私钥存 data/ 0600 受保护目录）。
- Manifest：账本签署 {realm_id, realm_epoch, manifest_version, expires_at,
  signature, public_key}；桥只传递不签署（D1：账本地址服务端化）。

时间统一东八区语义，存储 ISO（schema 惯例）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

MANIFEST_VERSION = 1
MANIFEST_TTL_HOURS = 24

DDL_IDENTITY = """
CREATE TABLE IF NOT EXISTS realm_identity (
  realm_id       TEXT PRIMARY KEY,
  public_key     TEXT NOT NULL,       -- Realm 签名公钥 hex
  key_path       TEXT NOT NULL,
  created_at     TEXT NOT NULL
)"""


class RealmIdentityError(RuntimeError):
    """Realm 身份未初始化或签名失败。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def realm_key_path(data_dir: str | None = None) -> Path:
    env = os.environ.get("LEDGER_REALM_KEY")
    if env:
        return Path(env)
    base = data_dir or os.environ.get("LEDGER_DATA_DIR") or \
        Path(__file__).resolve().parent.parent / "data"
    return Path(base) / "realm_signing.key"


def _ensure_key(path: Path):
    """Realm 独立 Ed25519 密钥对（0600，首次生成；不复用账本日常密钥）。"""
    from ledger.auth import ensure_signing_key
    return ensure_signing_key(path)


def ensure_realm_identity(conn: sqlite3.Connection,
                          key_path: Path | None = None) -> tuple[str, int]:
    """M0：建立/校验 default realm 身份，返回 (realm_id, realm_epoch)。

    realm_id 规矩（D4/ADR-REALM-001）：
    - 首启占位符 "default"（realm.migrate_up 兼容路径）→ 一次性迁移为
      UUID（LEDGER_REALM_ID 可显式指定），迁移后记录进 realm_identity，
      之后永不变；
    - 已是 UUID → 原样返回，绝不再改。
    """
    conn.execute(DDL_IDENTITY)
    row = conn.execute(
        "SELECT realm_id, realm_epoch FROM realm_state LIMIT 1").fetchone()
    if not row:
        raise RealmIdentityError("realm_state 为空——先跑 realm.migrate_up")
    realm_id, epoch = row["realm_id"], row["realm_epoch"]
    path = key_path or realm_key_path()
    identity = conn.execute(
        "SELECT realm_id FROM realm_identity LIMIT 1").fetchone()
    if identity is None:
        if realm_id == "default":
            realm_id = os.environ.get("LEDGER_REALM_ID") or str(uuid.uuid4())
            conn.execute(
                "UPDATE realm_state SET realm_id = ?, updated_at = ?"
                " WHERE realm_id = 'default'",
                (realm_id, _now().isoformat()))
        priv, _ = _ensure_key(path)
        pub_hex = priv.public_key().public_bytes_raw().hex()
        conn.execute(
            "INSERT OR REPLACE INTO realm_identity"
            "(realm_id, public_key, key_path, created_at) VALUES (?,?,?,?)",
            (realm_id, pub_hex, str(path), _now().isoformat()))
        conn.commit()
    else:
        # realm_id 已登记：身份冻结，外界（含误传 env）不得改写
        realm_id = identity["realm_id"]
    return realm_id, epoch


def sign_manifest(conn: sqlite3.Connection,
                  key_path: Path | None = None,
                  now: datetime | None = None) -> dict:
    """账本签署 Realm Manifest（D1：客户端验签+缓存+last-known-good）。"""
    realm_id, epoch = ensure_realm_identity(conn, key_path)
    signed_at = (now or _now())
    expires_at = signed_at + timedelta(hours=MANIFEST_TTL_HOURS)
    path = key_path or realm_key_path()
    priv, _ = _ensure_key(path)
    identity = conn.execute(
        "SELECT public_key FROM realm_identity LIMIT 1").fetchone()
    pub_hex = identity["public_key"]
    manifest = {
        "realm_id": realm_id,
        "realm_epoch": epoch,
        "manifest_version": MANIFEST_VERSION,
        "signed_at": signed_at.isoformat(),
        "expires_at": expires_at.isoformat(),
        "algorithm": "ed25519",
        "public_key": pub_hex,
    }
    payload = json.dumps(manifest, sort_keys=True,
                         separators=(",", ":")).encode()
    signature = priv.sign(payload).hex()
    manifest["signature"] = signature
    return manifest


def verify_manifest(manifest: dict) -> bool:
    """客户端侧验签（T1 的验证基元：错 realm/坏签名一律 False）。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PublicKey)
    from cryptography.exceptions import InvalidSignature
    fields = {k: manifest.get(k) for k in (
        "realm_id", "realm_epoch", "manifest_version", "signed_at",
        "expires_at", "algorithm", "public_key")}
    signature = manifest.get("signature")
    if not all(fields.values()) or not signature:
        return False
    payload = json.dumps(fields, sort_keys=True,
                         separators=(",", ":")).encode()
    try:
        Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(fields["public_key"])).verify(
            bytes.fromhex(signature), payload)
    except (InvalidSignature, ValueError):
        return False
    return True
