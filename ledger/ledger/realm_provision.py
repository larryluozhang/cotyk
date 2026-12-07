"""ADR-REALM-v1 §7-6：Realm 开通（provision）与 realm 级 token 绑定。

三件事（本单落地，勿与既有基础设施混淆）：
1. **provision_realm**：生成/指定 realm_id（白名单格式），在 data_root 下
   创建 data/realms/<realm>/task-ledger.db 并跑 schema 全套迁移
   （Ledger.__init__ 全量 migrate：realm 戳触发器/plan/session/push/…），
   realm_state 注册表（realms.json）多 realm 并存——既有 realm 不动。
2. **realm 级 dispatcher token**：每 realm 独立长期 token，明文只写
   data/realm-<id>.dispatcher.token（0600，不入库——gitignore 已覆盖
   *.token），grant 行只存 sha256。token→realm 绑定表
   realm_token_bindings（default realm 库内，跨 realm 认证的唯一真源）。
3. **find_realm_token**：_authenticate 的 legacy 分支按 token 查绑定
   （查不到再落 default realm 保兼容）；绑定 realm 与请求路径库不符 →
   AuthError（跨 realm 凭证一律 401，ADR-REALM-v1 §7-2 T3）。

铁律：
- 凭证绝不入 git；明文 token 只在签发瞬间返回一次；
- realm_id 走 RealmDatabaseRouter 白名单校验，绑定表查询参数化；
- 绑定表建在 default realm 库（token 解析先于选库，绑定表必须可达）。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

from ledger.realm_db import (DEFAULT_REALM, RealmContextError,
                             RealmDatabaseRouter, validate_realm_id)

TOKEN_BINDINGS_DDL = """
CREATE TABLE IF NOT EXISTS realm_token_bindings (
  token_hash   TEXT PRIMARY KEY,        -- sha256:<hex>（明文绝不落库）
  realm_id     TEXT NOT NULL,
  grant_id     TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  created_at   TEXT NOT NULL
)"""

DEFAULT_REALM_DISPLAY = "默认"
# ADR-REALM-v1 M5 收官：realm Owner 能力包 = 显式 capability_grants
# （task.dispatch/task.read/write/approval.*/pairing.create，scope=realm:<id>）。
# admin.ops 不再进 realm 管理员包——全局管理面（realm 清单/桥管理/
# config reload）对 realm token 关闭是 fence 终态语义，非补偿闸；
# family realm 的记账派单/审批/建本 realm 配对码全部由本包显式覆盖，
# 无缝续跑。default realm 存量根 dispatcher grant（owner 全量包）不动。
ADMIN_CAPABILITIES = ("task.dispatch", "task.schedule", "task.cancel",
                      "task.delegate", "plan.submit", "plan.approve",
                      "task.read", "write",
                      "approval.read", "approval.decide", "pairing.create")


class RealmProvisionError(RuntimeError):
    """realm 开通/绑定失败（重名、非法 id、库初始化失败等）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def ensure_token_bindings(conn: sqlite3.Connection) -> None:
    conn.execute(TOKEN_BINDINGS_DDL)


def default_realm_id(router: RealmDatabaseRouter) -> str:
    """default realm 的账本真源 realm_id（UUID 或 M0 前的 'default'）。"""
    try:
        from ledger import db as _db
        conn = _db.connect(router.realm_db_path(DEFAULT_REALM), read_only=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return DEFAULT_REALM
    try:
        row = conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        return row["realm_id"] if row and row["realm_id"] else DEFAULT_REALM
    except sqlite3.Error:
        return DEFAULT_REALM
    finally:
        conn.close()


def find_realm_token(router: RealmDatabaseRouter, token: str) -> dict | None:
    """token → realm 绑定查询（跨 realm 认证唯一入口）。

    命中 → {"realm_id", "grant_id", "principal_id", "db_path"}；
    未命中 → None（调用方落 default realm 既有逻辑，保兼容）。
    """
    ensure_realm_migrated(router)
    db_path = router.realm_db_path(DEFAULT_REALM)
    if not db_path.exists():
        return None
    from ledger import db as _db
    conn = _db.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_token_bindings(conn)
        row = conn.execute(
            "SELECT * FROM realm_token_bindings WHERE token_hash=?",
            (_sha256(token),)).fetchone()
        if not row:
            return None
        realm_id = row["realm_id"]
        if realm_id != DEFAULT_REALM and not router.is_registered(realm_id):
            # 绑定指向已注销 realm：按未绑定处理（落 default 后自然 401）
            return None
        return {"realm_id": realm_id,
                "grant_id": row["grant_id"],
                "principal_id": row["principal_id"],
                "db_path": str(router.realm_db_path(realm_id))}
    finally:
        conn.close()


def ensure_realm_migrated(router: RealmDatabaseRouter) -> None:
    """保证 default 库已迁为 realm 库（幂等；registry 未建时视为无绑定）。"""
    if not router.registry_path.exists() and \
            not (router.data_root / "task-ledger.db").exists() and \
            not router.realm_db_path(DEFAULT_REALM).exists():
        return
    router.ensure_default_migration()


def provision_realm(router: RealmDatabaseRouter, name: str, *,
                    display: str | None = None,
                    admin_token: bool = True) -> dict:
    """开通新 realm：注册 + 全量迁移 + realm_state 注册 + token 绑定。

    幂等：同名重开返回既有记录（token 文件已存在则复用，不重复签发）。
    既有 realm（含 default）绝不被触碰。
    """
    realm_id = validate_realm_id(name.strip())
    display = (display or realm_id).strip()
    if realm_id == DEFAULT_REALM:
        raise RealmProvisionError(
            "default realm 无需 provision（存量即 default）")

    router.ensure_default_migration()
    if router.is_registered(realm_id):
        # 幂等重开：补全缺失件（token 文件/绑定行），不重建库
        db_path = router.realm_db_path(realm_id)
        result = {"realm_id": realm_id, "realm_epoch": 1,
                  "db_path": str(db_path), "created": False,
                  "realm_display": display}
        if admin_token:
            result.update(ensure_realm_admin_token(router, realm_id))
        _register_realm_state(router, realm_id, display)
        _attach_scheduler_report(router, realm_id, result)
        return result

    db_path = router.realm_db_path(realm_id)
    if db_path.exists():
        raise RealmProvisionError(
            f"realm 库文件已存在但未注册: {db_path}。"
            f"修复指引——若为既有合法 realm：realms.json 补 "
            f'{{"{realm_id}":{{"realm_epoch":1}}}} 后重跑 provision 走幂等补全；'
            f"若确为残留请先归档（mv {db_path.parent} data/backups/）")

    # 1. 全量迁移初始化新 realm 库（schema + realm 戳触发器 + plan/session…）
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from ledger.core import Ledger
    ledger = Ledger(db_path)
    try:
        # 迁移栈与 default realm 对齐（rebase 到 REL 闸门后 main 上 auth/
        # manifest 均为独立迁移，provision 必须全量跑齐，否则新 realm 库
        # 缺 capability_grants 等表——17 红实证）
        from ledger import auth as _auth_m
        from ledger import change_risk as _cr_m
        from ledger import manifest_disc as _md_m
        from ledger import realm as _realm_m
        _auth_m.migrate_up(ledger.conn)
        _realm_m.migrate_up(ledger.conn)
        _md_m.ensure_manifest_schema(ledger.conn)
        # 合并管道 schema（merge_requests.title/approval_token 等列由
        # 管道迁移补，缺则新 realm 库 inbox 查询即炸——3 红实证）
        _cr_m.ensure_pipeline_schema(ledger.conn)
        # app 审批明文 token 列（api._ensure_approval_token_column 只对
        # default 库跑；新 realm 库必须自带，否则 inbox 审批卡查询即炸）
        for _col in ("approval_token", "g15_token"):
            try:
                ledger.conn.execute(f"ALTER TABLE merge_requests ADD COLUMN {_col} TEXT")
            except Exception:
                pass
        # 2. realm_state 写入真实 realm_id（realm.migrate_up 的占位符改写），
        #    realm_epoch=1；realm_identity 建立独立签名密钥对
        now = _now()
        ledger.conn.execute(
            "UPDATE realm_state SET realm_id=?, updated_at=? WHERE realm_id=?",
            (realm_id, now, DEFAULT_REALM))
        from ledger import realm_identity
        key_path = router.data_root / f"realm-{realm_id}.signing.key"
        realm_identity.ensure_realm_identity(ledger.conn, key_path)
        ledger.conn.commit()
    finally:
        ledger.close()

    # 3. 注册表登记（多 realm 并存）
    router.register_realm(realm_id, realm_epoch=1)
    _register_realm_state(router, realm_id, display)

    result = {"realm_id": realm_id, "realm_epoch": 1,
              "db_path": str(db_path), "created": True,
              "realm_display": display}
    if admin_token:
        result.update(ensure_realm_admin_token(router, realm_id))
    _attach_scheduler_report(router, realm_id, result)
    return result


def _attach_scheduler_report(router: RealmDatabaseRouter, realm_id: str,
                             result: dict) -> None:
    """provision 收尾：调度器实例保障（runner.json 骨架 + systemd 拉起/
    纳管 + 健康验证）。任何失败不阻断 provision——细节进 result["scheduler"]
    报告（ADR-REALM §7-6 自动化段；family 手工实例由纳管逻辑识别）。"""
    try:
        from ledger.realm_scheduler import ensure_realm_scheduler
        result["scheduler"] = ensure_realm_scheduler(router, realm_id)
    except Exception as exc:  # 双保险：本函数自身也不该炸 provision
        result["scheduler"] = {"realm_id": realm_id, "action": "error",
                               "error": f"{type(exc).__name__}: {exc}",
                               "warnings": []}


def _register_realm_state(router: RealmDatabaseRouter, realm_id: str,
                          display: str) -> None:
    """realm_state 注册表（realms.json）补 display/name 元数据（幂等）。"""
    registry = router._load_registry()
    entry = registry["realms"].get(realm_id) or {"realm_epoch": 1}
    entry["name"] = realm_id
    entry["realm_display"] = display
    entry.setdefault("created_at", _now())
    registry["realms"][realm_id] = entry
    router._save_registry(registry)


def realm_token_file(router: RealmDatabaseRouter, realm_id: str) -> Path:
    validate_realm_id(realm_id)
    return router.data_root / f"realm-{realm_id}.dispatcher.token"


def ensure_realm_admin_token(router: RealmDatabaseRouter,
                             realm_id: str) -> dict:
    """签发 realm 管理员长期 token（明文 0600 文件 + grant 存 hash +
    token→realm 绑定行）。幂等：文件+grant+绑定都在则直接复用。"""
    if not router.is_registered(realm_id) and realm_id != DEFAULT_REALM:
        raise RealmProvisionError(f"realm 未注册: {realm_id}")
    ensure_realm_migrated(router)
    token_file = realm_token_file(router, realm_id)
    default_db = router.realm_db_path(DEFAULT_REALM)
    realm_db = router.realm_db_path(realm_id)
    from ledger import db as _db
    conn = _db.connect(default_db)          # 中央绑定注册表所在库
    conn.row_factory = sqlite3.Row
    rconn = _db.connect(realm_db)           # grant 本体所在库（校验端）
    rconn.row_factory = sqlite3.Row
    try:
        ensure_token_bindings(conn)
        if token_file.exists():
            token = token_file.read_text(encoding="utf-8").strip()
            row = conn.execute(
                "SELECT * FROM realm_token_bindings WHERE token_hash=?",
                (_sha256(token),)).fetchone()
            if row and row["realm_id"] == realm_id:
                return {"token_file": str(token_file),
                        "grant_id": row["grant_id"], "created": False}
            # 文件在但绑定缺失/错 realm：补绑定（不重复发新 token）。
            # grant 必须落在 realm 自己的库——_authenticate 按绑定选库后
            # 用该库校验 grant（此前误写 default 库，family token 校验
            # 必挂，5 红实证）
            grant = _create_realm_grant(rconn, realm_id, token)
            _bind_token(conn, token, realm_id, grant["grant_id"],
                        grant["principal_id"])
            return {"token_file": str(token_file),
                    "grant_id": grant["grant_id"], "created": False}
        token = "rtk_" + secrets.token_hex(32)
        grant = _create_realm_grant(rconn, realm_id, token)
        _bind_token(conn, token, realm_id, grant["grant_id"],
                    grant["principal_id"])
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                     0o600)
        os.write(fd, token.encode())
        os.close(fd)
        os.chmod(token_file, stat.S_IRUSR | stat.S_IWUSR)
        return {"token_file": str(token_file), "token": token,
                "grant_id": grant["grant_id"], "created": True}
    finally:
        conn.close()
        rconn.close()


def _create_realm_grant(conn: sqlite3.Connection, realm_id: str,
                        token: str) -> dict:
    """realm 管理员 grant：token 存 sha256，realm_id 落库（跨 realm 拒绝的
    判定源）。直接写表而非走 auth.create_grant——后者的 DEFAULT realm
    常量会把 grant 钉在 default realm。

    M5 幂等补齐：既有 grant 的 capability 缺 M5 新增能力（task.read/
    write/approval.*/pairing.create）时原位补齐——family realm 的
    Owner 能力包迁移由本函数承担（provision 幂等重开即触发），
    家人的记账派单/审批/建本 realm 配对码无缝续跑。"""
    from ledger import auth as _la
    grant_id = f"grant-{secrets.token_hex(6)}"
    principal_id = f"dispatcher:{realm_id}-admin"
    now = _now()
    existing = conn.execute(
        "SELECT grant_id, capability FROM capability_grants"
        " WHERE principal_id=? AND revoked_at IS NULL"
        " ORDER BY created_at DESC LIMIT 1", (principal_id,)).fetchone()
    if existing:
        caps = set(json.loads(existing["capability"]))
        missing = [c for c in ADMIN_CAPABILITIES if c not in caps]
        if missing:
            conn.execute(
                "UPDATE capability_grants SET capability=?"
                " WHERE grant_id=?",
                (json.dumps(sorted(caps | set(ADMIN_CAPABILITIES))),
                 existing["grant_id"]))
            conn.commit()
        return {"grant_id": existing["grant_id"],
                "principal_id": principal_id,
                "backfilled": missing or None}
    conn.execute(
        "INSERT INTO capability_grants (grant_id, principal_id,"
        " principal_type, issuer_principal_id, capability,"
        " resource_scope_json, constraints_json, token_hash,"
        " parent_grant_id, valid_from, expires_at, revoked_at, created_at,"
        " realm_id, audience, authz_epoch)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (grant_id, principal_id, "dispatcher", "owner",
         json.dumps(list(ADMIN_CAPABILITIES)), "{}", "{}", _sha256(token),
         None, now, None, None, now, realm_id, _la.TOKEN_AUDIENCE, 1))
    conn.commit()
    return {"grant_id": grant_id, "principal_id": principal_id}


def _bind_token(conn: sqlite3.Connection, token: str, realm_id: str,
                grant_id: str, principal_id: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO realm_token_bindings"
        " (token_hash, realm_id, grant_id, principal_id, created_at)"
        " VALUES (?,?,?,?,?)",
        (_sha256(token), realm_id, grant_id, principal_id, _now()))
    conn.commit()


def list_realms(router: RealmDatabaseRouter) -> list[dict]:
    """realm 列表（管理台数据源）：name/realm_id/epoch/display/创建时间/
    任务数/成员数（capability_grants 去重 principal）。"""
    ensure_realm_migrated(router)
    registry = router._load_registry().get("realms", {})
    out = []
    for realm_id, entry in sorted(registry.items()):
        info = {"realm_id": realm_id,
                "realm_epoch": entry.get("realm_epoch", 1),
                "name": entry.get("name") or realm_id,
                "realm_display": entry.get("realm_display") or "",
                "created_at": entry.get("created_at"),
                "task_count": None, "member_count": None,
                "has_token": realm_token_file(router, realm_id).exists()}
        db_path = router.realm_db_path(realm_id)
        if db_path.exists():
            from ledger import db as _db
            conn = _db.connect(db_path, read_only=True)
            conn.row_factory = sqlite3.Row
            try:
                info["task_count"] = conn.execute(
                    "SELECT COUNT(*) FROM tasks").fetchone()[0]
                grants = conn.execute(
                    "SELECT DISTINCT principal_id FROM capability_grants"
                    " WHERE revoked_at IS NULL").fetchall()
                info["member_count"] = len(grants)
                if not info["created_at"]:
                    row = conn.execute(
                        "SELECT created_at FROM realm_state LIMIT 1"
                    ).fetchone()
                    info["created_at"] = row["created_at"] if row else None
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        out.append(info)
    return out


def realm_display_of(router: RealmDatabaseRouter, realm_id: str) -> str:
    entry = router._load_registry().get("realms", {}).get(realm_id) or {}
    return entry.get("realm_display") or (
        DEFAULT_REALM_DISPLAY if realm_id == DEFAULT_REALM else realm_id)
