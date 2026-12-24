"""模型池三层分离（2026-11-30 产品化设计定稿，owner+ChatGPT 评审）。

核心架构原则：能力发现 ≠ 权限授予；默认可用 ≠ 永久授权；模型目录 ≠
执行能力。三层分离：

- Catalog（model_catalog）：系统认识哪些模型。model_key =
  backend + ":" + model_id（如 claude:sonnet/codex:gpt-x/kimi:kimi-k2），
  是内部稳定身份，不暴露给客户端；model_id 是 CLI 原生字符串。
- Capability（runner_model_capabilities）：哪台桥哪个后端能跑哪些模型，
  桥自报（declared/probed/verified）——只写能力表+catalog
  （source='declared'），**永不写 grants**。可信度生命周期
  （评审 P1-2）：每次上报刷 last_seen_at；超过 TTL（默认 24h，
  LEDGER_CAPABILITY_TTL_SECONDS 可调）或桥健康检查失败 →
  status='stale'（桥下线不显示可用：选择器/执行目标筛选不展示，
  宽松期能力校验仍放行）；恢复上报自动回 active；verified 源字段
  （verified_at）保留给未来实测探针（本版只留字段不实现探针）。
- Policy（realm_model_policies + realm_model_grants）：realm 允许哪些。
  mode=open（新装默认：不做白名单限制，Backend/桥能力/任务合同/显式
  Deny 检查照常）/ allowlist（仅 enabled=1 且 decision='allow' 的
  model_key 可执行；零 enabled=拒绝一切显式模型请求）。
  优先级：Explicit Deny > Explicit Allow > Realm Default Policy。
  自动发现/上报永不覆盖 Explicit Deny；管理员再授权可覆盖 Deny。
  granted_by 仅审计，不承担状态机。

model=null（CLI Default）：任何模式下都允许，但 resolved_model 须记录
（requested_model/resolved_model 双列防 CLI 默认漂移致追溯失真）；
ALLOWLIST 下若 CLI 默认模型可解析且解析结果不在白名单 → 拒绝
（评审 P1-3：解析不出视为 UNKNOWN 不默认放行）。

服务端真边界：validate_model_request 是所有入口共用的统一校验
（Realm Policy → 合同 backend → 目标桥能力 → 显式 Deny）。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from .core import LedgerError
from .event_writer import insert_event

# 新装实例零种子（2026-11-30 定稿：CATALOG_SEED/FAMILY_SEED_MODELS 清空——
# 旧种子硬编码私有网关路由名，客户的 CLI 不认识，开箱即坏）。存量库由
# _migrate_legacy 显式映射平移，不靠种子。
CATALOG_SEED: list[dict] = []
FAMILY_SEED_MODELS: tuple = ()

# 旧 catalog 行 → 新 model_key 的显式映射（评审定稿，不盲目字符串转换）。
# 值：(backend, model_id)。仅这 4 条 unwalled 路由可安全平移；其余旧行
# 语义不明，标 source='legacy' 不自动转授权。
LEGACY_ROUTE_MAP = {
    "auto:codex": ("codex", "auto:codex"),      # 本环境 codex CLI 经网关认识它
    "auto:claude": ("claude", "auto:claude"),
    "glm-5.3-flash": ("codex", "glm-5.3-flash"),  # 现由 codex 车道使用
    "kimi-for-coding": ("kimi", "kimi-for-coding"),
}

MODEL_KEY_BACKENDS = ("claude", "codex", "kimi")

POLICY_MODES = ("open", "allowlist")
GRANT_DECISIONS = ("allow", "deny")
CAP_SOURCES = ("declared", "probed", "verified")

# 适用范围（2026-12-07 auto:kimi 事故闭环第一环）：客户端能区分
# "网关路由别名"与"原生可用真名"——
# - gateway：仅网关/SDK 路径可路由（auto:kimi/auto:claude/auto:codex
#   等池别名；原生 CLI config.toml 不认真名，转发原生服务会被拒）；
# - native：仅 CLI 原生可用真名；
# - both：两者皆可（默认，向后兼容）。
ROUTABLE_SCOPES = ("gateway", "native", "both")

# 能力可信度生命周期（评审 P1-2）：桥每次上报刷 last_seen_at；超过
# TTL 未见上报即 stale（建议 3×上报间隔或 24h 取简单者——取 24h，
# 环境变量 LEDGER_CAPABILITY_TTL_SECONDS 可调，3×间隔由部署侧按
# 实际上报间隔设置）。stale = 桥下线不显示可用（选择器/执行目标
# 筛选不展示）；恢复上报自动回 active。
CAPABILITY_STATUSES = ("active", "stale")
DEFAULT_CAPABILITY_TTL_SECONDS = 24 * 3600

DISPATCHER_META_DISCOVERED_KEY = "model_pool.discovered_routes"


class ModelNotAllowed(LedgerError):
    """model 违反 realm 模型策略（MODEL_NOT_ALLOWED）。"""

    code = "MODEL_NOT_ALLOWED"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: str | None) -> datetime | None:
    """ISO 时间戳解析（容忍 Z 后缀与裸串）；解析不出返回 None。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def capability_ttl_seconds() -> int:
    """能力新鲜度 TTL：默认 24h（合同建议 3×上报间隔或 24h 取简单者；
    3×间隔随部署上报频率而变，24h 是不依赖部署参数的保守上限）。"""
    raw = os.environ.get("LEDGER_CAPABILITY_TTL_SECONDS", "")
    try:
        ttl = int(raw)
        return ttl if ttl > 0 else DEFAULT_CAPABILITY_TTL_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_CAPABILITY_TTL_SECONDS


def make_model_key(backend: str, model_id: str) -> str:
    """model_key 组合只发生在服务端（backend 来自任务合同/桥后端，
    不信客户端传入的拼接串）。"""
    return f"{backend}:{model_id}"


def split_model_key(model_key: str) -> tuple[str, str]:
    backend, sep, model_id = (model_key or "").partition(":")
    return (backend, model_id) if sep else ("", model_key or "")


# ---------- 迁移（新建库与存量库共用，幂等可重跑） ----------

def migrate_up(conn: sqlite3.Connection) -> None:
    """三层分离 schema + 存量平移。重复跑不重置管理操作、不重复平移。"""
    _create_tables(conn)
    _migrate_legacy(conn)
    # 新装零种子：CATALOG_SEED/FAMILY_SEED_MODELS 已清空，循环为空操作，
    # 保留结构防后续误回填时不幂等。
    _seed_catalog(conn)


def _create_tables(conn: sqlite3.Connection) -> None:
    # model_catalog v2：model_key 主键（PK 变更无法 ALTER，检测旧表重建）
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='model_catalog'"
        " AND type='table'").fetchone()
    if row and "model_key" not in (row["sql"] or ""):
        conn.execute("ALTER TABLE model_catalog RENAME TO model_catalog_legacy_v1")
        row = None
    if not row:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS model_catalog (
          model_key           TEXT PRIMARY KEY,
          backend             TEXT NOT NULL,
          model_id            TEXT NOT NULL,
          display_name        TEXT NOT NULL DEFAULT '',
          cost_tier           TEXT NOT NULL DEFAULT 'unknown',
          source              TEXT NOT NULL DEFAULT 'declared'
                              CHECK (source IN
                                ('declared','discovered','manual',
                                 'legacy-migrated','legacy')),
          routable_scope      TEXT NOT NULL DEFAULT 'both'
                              CHECK (routable_scope IN
                                ('gateway','native','both')),
          created_at          TEXT NOT NULL,
          UNIQUE (backend, model_id)
        )""")
    _migrate_routable_scope(conn)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS realm_model_policies (
      realm_id   TEXT PRIMARY KEY,
      mode       TEXT NOT NULL DEFAULT 'open'
                 CHECK (mode IN ('open','allowlist')),
      version    INTEGER NOT NULL DEFAULT 1,
      updated_at TEXT NOT NULL,
      updated_by TEXT NOT NULL DEFAULT ''
    )""")
    # realm_model_grants v2：决策型（PK realm_id+model_key；旧表 PK 是
    # realm_id+model_id 且语义为"授予"，检测旧表重建）
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='realm_model_grants'"
        " AND type='table'").fetchone()
    if row and "model_key" not in (row["sql"] or ""):
        conn.execute("ALTER TABLE realm_model_grants RENAME TO realm_model_grants_legacy_v1")
        row = None
    if not row:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS realm_model_grants (
          realm_id   TEXT NOT NULL,
          model_key  TEXT NOT NULL,
          decision   TEXT NOT NULL DEFAULT 'allow'
                     CHECK (decision IN ('allow','deny')),
          enabled    INTEGER NOT NULL DEFAULT 1,
          granted_by TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (realm_id, model_key)
        )""")
    conn.execute("""
    CREATE TABLE IF NOT EXISTS runner_model_capabilities (
      runner_id    TEXT NOT NULL,
      model_id     TEXT NOT NULL,
      available    INTEGER NOT NULL DEFAULT 1,
      source       TEXT NOT NULL DEFAULT 'declared'
                   CHECK (source IN ('declared','probed','verified')),
      status       TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active','stale')),
      reported_at  TEXT,
      last_seen_at TEXT,
      verified_at  TEXT,
      updated_at   TEXT NOT NULL,
      PRIMARY KEY (runner_id, model_id)
    )""")
    _migrate_capability_lifecycle(conn)


def _scope_for_model_id(model_id: str) -> str:
    """model_id → routable_scope 推断：auto: 前缀 = 网关路由别名 →
    'gateway'（原生 CLI config.toml 只认真名，原生路径不可用）；
    其余无法静态断定 → 'both'（默认，向后兼容，可经管理端点改）。"""
    return "gateway" if str(model_id or "").startswith("auto:") else "both"


def _migrate_routable_scope(conn: sqlite3.Connection) -> None:
    """存量 model_catalog 幂等补 routable_scope 列（2026-12-07）：
    - 列缺失 → ADD COLUMN（DEFAULT 'both' 向后兼容）；
    - 既有行 model_id 以 "auto:" 开头 → 置 'gateway'（池别名只有网关
      路径可路由）；其余保持 'both'。
    - 幂等：仅在列刚补齐时平移一次；列已存在的库不再改动（不重置
      管理端点人工设置的 native/both 标记）。
    """
    cols = {row["name"] for row in conn.execute(
        "PRAGMA table_info(model_catalog)").fetchall()}
    if "routable_scope" not in cols:
        conn.execute(
            "ALTER TABLE model_catalog"
            " ADD COLUMN routable_scope TEXT NOT NULL DEFAULT 'both'"
            " CHECK (routable_scope IN ('gateway','native','both'))")
        conn.execute(
            "UPDATE model_catalog SET routable_scope='gateway'"
            " WHERE model_id GLOB 'auto:*'")


def _migrate_capability_lifecycle(conn: sqlite3.Connection) -> None:
    """存量能力表幂等补生命周期列（评审 P1-2）：
    - status（active/stale）：旧行默认 active——24h 内未见上报由
      reconcile_capability_statuses 惰性迁移为 stale，不做启动阻断；
    - reported_at/last_seen_at：旧行以 updated_at 回填（最后一次
      上报时刻的最近似真源）；
    - verified_at 字段 v2 已存在（verified 源保留给未来实测探针，
      本版只留字段不实现探针）。
    """
    cols = {row["name"] for row in conn.execute(
        "PRAGMA table_info(runner_model_capabilities)").fetchall()}
    if "status" not in cols:
        conn.execute(
            "ALTER TABLE runner_model_capabilities"
            " ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
            " CHECK (status IN ('active','stale'))")
    if "reported_at" not in cols:
        conn.execute(
            "ALTER TABLE runner_model_capabilities ADD COLUMN reported_at TEXT")
        conn.execute(
            "UPDATE runner_model_capabilities SET reported_at=updated_at"
            " WHERE reported_at IS NULL")
    if "last_seen_at" not in cols:
        conn.execute(
            "ALTER TABLE runner_model_capabilities"
            " ADD COLUMN last_seen_at TEXT")
        conn.execute(
            "UPDATE runner_model_capabilities SET last_seen_at=updated_at"
            " WHERE last_seen_at IS NULL")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name=? AND type='table'",
        (name,)).fetchone() is not None


def _catalog_insert(conn: sqlite3.Connection, model_key: str, *,
                    display_name: str = "", cost_tier: str = "unknown",
                    source: str = "declared",
                    routable_scope: str | None = None) -> None:
    backend, model_id = split_model_key(model_key)
    if routable_scope is None:
        routable_scope = _scope_for_model_id(model_id)
    conn.execute(
        "INSERT OR IGNORE INTO model_catalog"
        " (model_key, backend, model_id, display_name, cost_tier, source,"
        "  routable_scope, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (model_key, backend, model_id, display_name, cost_tier, source,
         routable_scope, _now_iso()))


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """存量库平移（幂等可重跑）：

    - 4 条 unwalled 路由 catalog 行显式映射为 model_key（LEGACY_ROUTE_MAP），
      source='legacy-migrated'；grants 平移到新 model_key（decision='allow'，
      旧 enabled 保留；family 两条低成本款同步）。
    - 无法确定语义的旧 catalog 行标 source='legacy' 入新表（不自动转授权）。
    - 历史任务/attempts 不重写。
    """
    if not _table_exists(conn, "model_catalog_legacy_v1"):
        return
    now = _now_iso()
    realm_id = realm_id_of(conn)
    for old in conn.execute("SELECT * FROM model_catalog_legacy_v1").fetchall():
        old_id = old["model_id"]
        mapped = LEGACY_ROUTE_MAP.get(old_id)
        if mapped:
            backend, model_id = mapped
            model_key = make_model_key(backend, model_id)
            _catalog_insert(conn, model_key,
                            display_name=old["display_name"] or "",
                            cost_tier=old["cost_tier"] or "unknown",
                            source="legacy-migrated")
        else:
            # 语义不明：标 legacy 入目录可见，不自动转授权
            _catalog_insert(conn, make_model_key("legacy", old_id),
                            display_name=old["display_name"] or "",
                            cost_tier=old["cost_tier"] or "unknown",
                            source="legacy")
    if _table_exists(conn, "realm_model_grants_legacy_v1"):
        for g in conn.execute(
                "SELECT * FROM realm_model_grants_legacy_v1"
                " WHERE realm_id=?", (realm_id,)).fetchall():
            mapped = LEGACY_ROUTE_MAP.get(g["model_id"])
            if not mapped:
                continue  # 无法确定语义的旧 grant 平移无的放矢，不转授权
            model_key = make_model_key(*mapped)
            conn.execute(
                "INSERT INTO realm_model_grants"
                " (realm_id, model_key, decision, enabled, granted_by,"
                "  created_at, updated_at)"
                " VALUES (?,?,?,1,?,?,?)"
                " ON CONFLICT(realm_id, model_key) DO NOTHING",
                (realm_id, model_key, "allow", g["granted_by"] or "legacy",
                 g["updated_at"] or now, now))


def _seed_catalog(conn: sqlite3.Connection) -> None:
    for item in CATALOG_SEED:  # 新装零种子（清空），循环恒为空
        _catalog_insert(conn, item["model_key"],
                        display_name=item.get("display_name", ""),
                        cost_tier=item.get("cost_tier", "unknown"),
                        source=item.get("source", "declared"))


def realm_id_of(conn: sqlite3.Connection) -> str:
    """本库 realm_id（realm_state 服务端真源；无表/无行回退 default）。

    兼容 Row factory 与裸 tuple 连接（plan 物化只读校验连接非 Row）。
    """
    try:
        row = conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        if row:
            value = row["realm_id"] if isinstance(row, sqlite3.Row) else row[0]
            if value:
                return value
    except (sqlite3.Error, TypeError, IndexError):
        pass
    return "default"


# ---------- Policy（realm_model_policies + grants 决策） ----------

def get_policy(conn: sqlite3.Connection) -> dict:
    """本 realm 策略；无行 = open（新装默认，零手工开箱）。version 从
    1 起（realm_model_policies DEFAULT 1；未初始化行返回 0 作哨兵）。"""
    realm_id = realm_id_of(conn)
    row = conn.execute(
        "SELECT mode, version, updated_at, updated_by"
        " FROM realm_model_policies WHERE realm_id=?",
        (realm_id,)).fetchone()
    if not row:
        return {"realm_id": realm_id, "mode": "open", "version": 0,
                "updated_at": None, "updated_by": ""}
    return {"realm_id": realm_id, "mode": row["mode"],
            "version": row["version"], "updated_at": row["updated_at"],
            "updated_by": row["updated_by"]}


def set_policy_mode(conn: sqlite3.Connection, mode: str, *,
                    actor_id: str = "") -> dict:
    """root admin 切换策略模式；version 自增供缓存一致性。"""
    if mode not in POLICY_MODES:
        raise ValueError(f"非法策略模式（open/allowlist）: {mode!r}")
    realm_id = realm_id_of(conn)
    now = _now_iso()
    conn.execute(
        "INSERT INTO realm_model_policies"
        " (realm_id, mode, version, updated_at, updated_by)"
        " VALUES (?,?,1,?,?)"
        " ON CONFLICT(realm_id) DO UPDATE SET"
        " mode=excluded.mode, version=realm_model_policies.version+1,"
        " updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (realm_id, mode, now, actor_id))
    insert_event(
        conn, "model_pool", f"{realm_id}:policy", "MODEL_POLICY_MODE",
        actor_type="global_admin", actor_id=actor_id,
        occurred_at=now, recorded_at=now,
        payload={"realm_id": realm_id, "mode": mode})
    return get_policy(conn)


def grant_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT realm_id, model_key, decision, enabled, granted_by,"
        " created_at, updated_at FROM realm_model_grants"
        " WHERE realm_id=? ORDER BY model_key",
        (realm_id_of(conn),)).fetchall()
    return [dict(row) for row in rows]


def clear_grant(conn: sqlite3.Connection, model_key: str, *,
                actor_id: str = "") -> bool:
    """root admin 撤销决策（grant 行 → 未设置）：ALLOWLIST 下回落为
    不可用，OPEN 下回落为默认可用（除非另有 deny）。行不存在返回
    False（幂等语义由调用方决定 404/200）。"""
    realm_id = realm_id_of(conn)
    cur = conn.execute(
        "DELETE FROM realm_model_grants WHERE realm_id=? AND model_key=?",
        (realm_id, model_key))
    if cur.rowcount == 0:
        return False
    now = _now_iso()
    insert_event(
        conn, "model_pool", f"{realm_id}:{model_key}", "MODEL_REVOKED",
        actor_type="global_admin", actor_id=actor_id,
        occurred_at=now, recorded_at=now,
        payload={"realm_id": realm_id, "model_key": model_key,
                 "decision": None, "cleared": True})
    return True


def allowed_model_keys(conn: sqlite3.Connection) -> set[str]:
    """ALLOWLIST 可用集：enabled=1 且 decision='allow'。"""
    rows = conn.execute(
        "SELECT model_key FROM realm_model_grants"
        " WHERE realm_id=? AND decision='allow' AND enabled=1",
        (realm_id_of(conn),)).fetchall()
    return {row["model_key"] for row in rows}


def _explicit_deny(conn: sqlite3.Connection, model_key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM realm_model_grants"
        " WHERE realm_id=? AND model_key=? AND decision='deny'",
        (realm_id_of(conn), model_key)).fetchone()
    return row is not None


def _explicit_allow(conn: sqlite3.Connection, model_key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM realm_model_grants"
        " WHERE realm_id=? AND model_key=? AND decision='allow'"
        " AND enabled=1", (realm_id_of(conn), model_key)).fetchone()
    return row is not None


def set_grant(conn: sqlite3.Connection, model_key: str, *,
              decision: str, enabled: bool, granted_by: str) -> None:
    """root admin 授权/拒绝（新增行仅根；管理员再授权可覆盖 Deny）。"""
    if decision not in GRANT_DECISIONS:
        raise ValueError(f"非法 grant decision（allow/deny）: {decision!r}")
    realm_id = realm_id_of(conn)
    now = _now_iso()
    conn.execute(
        "INSERT INTO realm_model_grants"
        " (realm_id, model_key, decision, enabled, granted_by,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT(realm_id, model_key) DO UPDATE SET"
        " decision=excluded.decision, enabled=excluded.enabled,"
        " granted_by=excluded.granted_by, updated_at=excluded.updated_at",
        (realm_id, model_key, decision, 1 if enabled else 0, granted_by,
         now, now))
    insert_event(
        conn, "model_pool", f"{realm_id}:{model_key}",
        "MODEL_GRANTED" if decision == "allow" and enabled else "MODEL_REVOKED",
        actor_type="global_admin", actor_id=granted_by,
        occurred_at=now, recorded_at=now,
        payload={"realm_id": realm_id, "model_key": model_key,
                 "decision": decision, "enabled": bool(enabled)})


def toggle_grant_enabled(conn: sqlite3.Connection, model_key: str,
                         *, enabled: bool, actor_id: str) -> bool:
    """realm admin：只能 toggle 本 realm 已有行的 enabled（不能新增行/
    不能改 decision——委托不扩权）。行不存在返回 False 拒绝。"""
    realm_id = realm_id_of(conn)
    row = conn.execute(
        "SELECT 1 FROM realm_model_grants WHERE realm_id=? AND model_key=?",
        (realm_id, model_key)).fetchone()
    if not row:
        return False
    now = _now_iso()
    conn.execute(
        "UPDATE realm_model_grants SET enabled=?, updated_at=?"
        " WHERE realm_id=? AND model_key=?",
        (1 if enabled else 0, now, realm_id, model_key))
    insert_event(
        conn, "model_pool", f"{realm_id}:{model_key}",
        "MODEL_ENABLED" if enabled else "MODEL_DISABLED",
        actor_type="realm_admin", actor_id=actor_id,
        occurred_at=now, recorded_at=now,
        payload={"realm_id": realm_id, "model_key": model_key,
                 "enabled": bool(enabled)})
    return True


def upsert_catalog(conn: sqlite3.Connection, model_key: str, *,
                   display_name: str = "", cost_tier: str = "unknown",
                   source: str = "manual", routable_scope: str | None = None,
                   actor_id: str = "") -> None:
    """root admin catalog 入池/更新（目录 ≠ 授权：入池不写 grants）。

    routable_scope：None=保持原值（新行按 model_id 推断 auto: →
    gateway，其余 both）；显式传值必须是 ROUTABLE_SCOPES 之一，否则
    ValueError（API 层转 400）。
    """
    if source not in ("declared", "discovered", "manual",
                      "legacy-migrated", "legacy"):
        raise ValueError(f"非法 catalog source: {source!r}")
    if routable_scope is not None and routable_scope not in ROUTABLE_SCOPES:
        raise ValueError(
            f"非法 routable_scope（gateway/native/both）: {routable_scope!r}")
    backend, _model_id = split_model_key(model_key)
    if not backend:
        raise ValueError(f"非法 model_key（缺 backend 前缀）: {model_key!r}")
    now = _now_iso()
    row = conn.execute(
        "SELECT display_name, cost_tier, source, routable_scope"
        " FROM model_catalog WHERE model_key=?", (model_key,)).fetchone()
    new_display = display_name or (row["display_name"] if row else "")
    new_cost = cost_tier or (row["cost_tier"] if row else "unknown")
    # source 只升不降：declared/discovered 行被人工维护后标 manual
    new_source = source if source == "manual" else \
        (row["source"] if row else source)
    if routable_scope is not None:
        new_scope = routable_scope
    elif row:
        new_scope = row["routable_scope"]
    else:
        new_scope = _scope_for_model_id(split_model_key(model_key)[1])
    conn.execute(
        "INSERT INTO model_catalog"
        " (model_key, backend, model_id, display_name, cost_tier, source,"
        "  routable_scope, created_at) VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT(model_key) DO UPDATE SET"
        " display_name=excluded.display_name, cost_tier=excluded.cost_tier,"
        " source=excluded.source, routable_scope=excluded.routable_scope",
        (model_key, backend, split_model_key(model_key)[1], new_display,
         new_cost, new_source, new_scope, now))
    insert_event(
        conn, "model_pool", model_key, "MODEL_CATALOG_UPSERT",
        actor_type="global_admin", actor_id=actor_id,
        occurred_at=now, recorded_at=now,
        payload={"model_key": model_key, "source": new_source,
                 "cost_tier": new_cost, "routable_scope": new_scope})


def pool_revision(conn: sqlite3.Connection) -> int:
    """revision = 三表最大 updated_at 纪元秒（app 缓存比对；策略版本另
    经 policy_version 暴露）。"""
    row = conn.execute(
        "SELECT MAX(CASE WHEN updated_at GLOB '*[0-9]*'"
        "                THEN CAST(strftime('%s', substr(updated_at,1,19)) AS INTEGER)"
        "                ELSE 0 END) AS rev"
        " FROM (SELECT created_at AS updated_at FROM model_catalog"
        "       UNION ALL SELECT updated_at FROM realm_model_grants"
        "       UNION ALL SELECT updated_at FROM realm_model_policies)"
        ).fetchone()
    return int(row["rev"] or 0)


# ---------- 能力（runner_model_capabilities；发现 ≠ 授权） ----------

def _infer_backend_for_capability(conn: sqlite3.Connection,
                                  runner_id: str, model_id: str) -> str:
    """桥能力上报的 model_id → backend 推断（只发生在服务端）：

    1. runner_id 形如 host:backend 时取 backend 段；
    2. runner.json 该桥 default_model 与上报值一致时取其 backend；
    3. 旧网关路由（LEGACY_ROUTE_MAP 已知）取映射 backend；
    4. 兜底 'unknown'（能力行仍记录，不阻断上报）。
    """
    if ":" in runner_id:
        backend = runner_id.split(":", 1)[1]
        if backend in MODEL_KEY_BACKENDS:
            return backend
    mapped = LEGACY_ROUTE_MAP.get(model_id)
    if mapped:
        return mapped[0]
    try:
        from . import runner as _runner
        cfg = json.loads(_runner.resolve_cfg_path(None).read_text())
        entry = (cfg.get("bridges") or {}).get(runner_id) \
            or (cfg.get("bridges") or {}).get(runner_id.split(":", 1)[0])
        if entry and (entry.get("default_model") or "") == model_id:
            backend = (entry.get("backend") or "")
            if backend in MODEL_KEY_BACKENDS:
                return backend
    except Exception:
        pass
    return "unknown"


def record_runner_capabilities(conn: sqlite3.Connection, runner_id: str,
                               capabilities: list[dict]) -> int:
    """桥能力上报：写能力表 + catalog（source='declared'），**永不写
    grants**（能力发现 ≠ 权限授予；自动上报永不覆盖 Explicit Deny，
    也永不创造授权）。

    生命周期（评审 P1-2）：每次上报刷 last_seen_at 并置 status='active'
    （stale 桥恢复上报自动回 active）；reported_at 保留首次上报时刻。
    并发幂等：PRIMARY KEY (runner_id, model_id) 即 UNIQUE(backend 由
    runner 前缀承载, model_id) 语义，UPSERT 幂等——多桥同时上报同模型
    不炸不重。
    """
    now = _now_iso()
    count = 0
    for cap in capabilities:
        model_id = (cap or {}).get("model_id") or ""
        if not model_id:
            continue
        source = (cap or {}).get("source") or "declared"
        if source not in CAP_SOURCES:
            raise ValueError(f"非法能力 source: {source!r}")
        verified_at = (cap or {}).get("verified_at") \
            if source == "verified" else None
        conn.execute(
            "INSERT INTO runner_model_capabilities"
            " (runner_id, model_id, available, source, status,"
            "  reported_at, last_seen_at, verified_at, updated_at)"
            " VALUES (?,? ,? ,?, 'active', ?,?,?,?)"
            " ON CONFLICT(runner_id, model_id) DO UPDATE SET"
            " available=excluded.available, source=excluded.source,"
            " status='active', last_seen_at=excluded.last_seen_at,"
            " verified_at=COALESCE(excluded.verified_at,"
            "                      runner_model_capabilities.verified_at),"
            " updated_at=excluded.updated_at",
            (runner_id, model_id,
             1 if (cap or {}).get("available", True) else 0,
             source, now, now, verified_at, now))
        # 能力回流 catalog（目录可见 ≠ 授权可执行）
        backend = (cap or {}).get("backend") \
            or _infer_backend_for_capability(conn, runner_id, model_id)
        model_key = make_model_key(backend, model_id)
        conn.execute(
            "INSERT OR IGNORE INTO model_catalog"
            " (model_key, backend, model_id, display_name, cost_tier,"
            "  source, routable_scope, created_at)"
            " VALUES (?,?,?,?,?, 'declared', ?, ?)",
            (model_key, backend, model_id,
             (cap or {}).get("display_name") or "",
             (cap or {}).get("cost_tier") or "unknown",
             _scope_for_model_id(model_id), now))
        count += 1
    return count


def reconcile_capability_statuses(conn: sqlite3.Connection, *,
                                  ttl_seconds: int | None = None,
                                  offline_runners: set[str] | frozenset = (),
                                  now: datetime | None = None) -> dict:
    """能力生命周期惰性迁移（评审 P1-2）：

    - 超过 TTL 未见上报（last_seen_at 早于 cutoff，空值回退 updated_at）
      → status='stale'；
    - offline_runners（桥健康检查失败集合，由调用方在健康检查后传入）
      名下全部 active 行 → status='stale'；
    - stale 行恢复上报由 record_runner_capabilities 置回 active（本函数
      不做 active 复活——避免无上报证据复活）。

    纯 DB 快操作（无网络/慢 IO），可在读路径内联调用；幂等可重跑。
    """
    ttl = ttl_seconds if ttl_seconds and ttl_seconds > 0 \
        else capability_ttl_seconds()
    moment = now or datetime.now(timezone.utc)
    cutoff = (moment - timedelta(seconds=ttl)).isoformat()
    now_iso = moment.isoformat()
    cur = conn.execute(
        "UPDATE runner_model_capabilities SET status='stale', updated_at=?"
        " WHERE status='active'"
        " AND COALESCE(last_seen_at, updated_at) < ?", (now_iso, cutoff))
    stale_ttl = cur.rowcount
    stale_offline = 0
    for runner_id in sorted(offline_runners or ()):
        cur = conn.execute(
            "UPDATE runner_model_capabilities SET status='stale',"
            " updated_at=? WHERE status='active' AND runner_id=?",
            (now_iso, runner_id))
        stale_offline += cur.rowcount
    return {"stale_ttl": stale_ttl, "stale_offline": stale_offline,
            "cutoff": cutoff}


def mark_runner_offline(conn: sqlite3.Connection, runner_id: str) -> int:
    """桥健康检查失败入口：该桥全部 active 能力行 → stale（桥下线不
    显示可用）。恢复上报经 record_runner_capabilities 自动回 active。"""
    cur = conn.execute(
        "UPDATE runner_model_capabilities SET status='stale', updated_at=?"
        " WHERE status='active' AND runner_id=?",
        (_now_iso(), runner_id))
    return cur.rowcount


def runner_capabilities(conn: sqlite3.Connection,
                        runner_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT runner_id, model_id, available, source, status,"
        " reported_at, last_seen_at, verified_at, updated_at"
        " FROM runner_model_capabilities WHERE runner_id=? ORDER BY model_id",
        (runner_id,)).fetchall()
    return [dict(row) for row in rows]


def list_all_capabilities(conn: sqlite3.Connection) -> list[dict]:
    """全量能力视图（管理台 Capabilities 页）：bridge × model 一行，
    附从 runner_id 推导的 backend 段（host:backend 形态）；只读展示，
    生命周期真值以 status 为准（调用方负责读前 reconcile）。"""
    rows = conn.execute(
        "SELECT runner_id, model_id, available, source, status,"
        " reported_at, last_seen_at, verified_at, updated_at"
        " FROM runner_model_capabilities"
        " ORDER BY runner_id, model_id").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        _host, sep, backend = (row["runner_id"] or "").rpartition(":")
        item["backend"] = backend if sep and backend in MODEL_KEY_BACKENDS \
            else ""
        out.append(item)
    return out


def bridge_capability_allows(conn: sqlite3.Connection, *,
                             runner_id: str, backend: str,
                             model_id: str) -> bool:
    """目标桥能力检查（宽松期保留：未知=放行）。能力表有该桥该模型行且
    available=0 → 拒；无行（未知）→ 放行。

    status='stale'（桥下线/超 TTL）不在此加严：stale 语义是"选择器/
    执行目标筛选不显示为可用"（available_models 已过滤），能力校验
    保持宽松期语义防误伤在途任务；真边界由 Policy/Deny 承担。"""
    if not runner_id or not model_id:
        return True
    row = conn.execute(
        "SELECT available FROM runner_model_capabilities"
        " WHERE runner_id=? AND model_id=?",
        (runner_id, model_id)).fetchone()
    if row is None and backend:
        # 桥键别名（host vs host:backend）再查一次
        row = conn.execute(
            "SELECT available FROM runner_model_capabilities"
            " WHERE runner_id=? AND model_id=?",
            (f"{runner_id}:{backend}", model_id)).fetchone()
    if row is None:
        return True   # 能力未知 = 放行（宽松期）
    return bool(row["available"])


# ---------- 统一校验（服务端真边界，评审 P1-1） ----------

def validate_model_request(conn: sqlite3.Connection, *,
                              realm_id: str | None = None,
                              task_contract: dict | None = None,
                              requested_model: str = "",
                              execution_target: str = "",
                              cli_default_model: str = "") -> str:
    """全入口统一模型校验。返回 resolved_model（记录用，不改动请求）。

    入参：
    - task_contract：任务合同（backend 只信合同不信客户端传入）；
    - requested_model：用户请求原样（'' = CLI Default）；
    - execution_target：目标桥 route（host:backend 或 host，能力检查用）；
    - cli_default_model：CLI/桥默认模型（model=null 时 ALLOWLIST 判定用；
      解析不出视为 UNKNOWN 不默认放行——评审 P1-3）。

    校验顺序：①Realm Policy（mode+deny）②backend 符合任务合同
    ③目标桥能力（未知=放行宽松期保留）④显式 Deny。
    """
    contract = task_contract or {}
    backend = (contract.get("backend") or "").strip()
    realm = realm_id or realm_id_of(conn)
    policy = get_policy(conn)

    # ④ 显式 Deny 优先于一切（OPEN 模式同样生效；自动上报不可复活）
    if requested_model:
        key = make_model_key(backend or _backend_of_target(execution_target),
                             requested_model)
        if _explicit_deny(conn, key):
            raise ModelNotAllowed(
                f"model 被显式拒绝（Explicit Deny，MODEL_NOT_ALLOWED）:"
                f" {requested_model!r}")

    # ② backend 符合任务合同：请求模型按合同 backend 组合 model_key；
    # 合同缺 backend 且请求显式模型 → 无法定 key，OPEN 放行/ALLOWLIST 拒
    if requested_model and not backend and policy["mode"] == "allowlist":
        raise ModelNotAllowed(
            "任务合同缺 backend，ALLOWLIST 下无法定位 model_key"
            "（MODEL_NOT_ALLOWED）")

    # ① Realm Policy（mode）
    if policy["mode"] == "allowlist":
        if requested_model:
            key = make_model_key(backend, requested_model)
            if not _explicit_allow(conn, key):
                raise ModelNotAllowed(
                    f"model 不在该 realm 白名单（ALLOWLIST，"
                    f"MODEL_NOT_ALLOWED）: {requested_model!r}")
        else:
            # model=null：CLI Default 任何模式都允许，但 ALLOWLIST 下
            # 默认模型可解析且不在白名单 → 拒绝；解析不出=UNKNOWN 不放行
            resolved_default = (cli_default_model or "").strip()
            if not resolved_default:
                raise ModelNotAllowed(
                    "ALLOWLIST 下 CLI 默认模型解析不出（UNKNOWN 不默认"
                    "放行，MODEL_NOT_ALLOWED）")
            default_key = make_model_key(backend, resolved_default)
            if not _explicit_allow(conn, default_key):
                raise ModelNotAllowed(
                    f"CLI 默认模型不在该 realm 白名单（ALLOWLIST，"
                    f"MODEL_NOT_ALLOWED）: {resolved_default!r}")

    # ③ 目标桥能力（宽松期：未知=放行）
    model_for_capability = requested_model or (cli_default_model or "")
    if model_for_capability and execution_target:
        runner_id = execution_target.split(":", 1)[0]
        if not bridge_capability_allows(
                conn, runner_id=runner_id, backend=backend,
                model_id=model_for_capability):
            raise ModelNotAllowed(
                f"目标桥 {execution_target} 自报不支持模型"
                f"（MODEL_NOT_ALLOWED）: {model_for_capability!r}")

    return requested_model or (cli_default_model or "")


def _backend_of_target(execution_target: str) -> str:
    if ":" in (execution_target or ""):
        backend = execution_target.split(":", 1)[1]
        if backend in MODEL_KEY_BACKENDS:
            return backend
    return ""


def enforce_model_allowed(conn: sqlite3.Connection, model: str) -> str:
    """兼容入口（旧签名）：OPEN/ALLOWLIST 策略校验，无合同/桥上下文。

    新代码一律走 validate_model_request；本函数保留给尚未
    迁移的调用点与存量测试。
    """
    return validate_model_request(conn, requested_model=model)


def _template_model_ids(conn: sqlite3.Connection, runner_id: str) -> set[str]:
    """目标桥已获授权的凭证模板覆盖的 CLI 原生模型 id 集。

    只读元数据投影：不触碰 auth_token_enc，不返回任何凭证字段；
    deny 与未授权均视为不可自动补齐（与 credentials_for_bridge 的
    fail-closed 语义一致）。
    """
    rows = conn.execute(
        "SELECT c.models FROM llm_credentials c"
        " JOIN llm_cred_grants g ON g.cred_id=c.cred_id"
        " WHERE c.enabled=1 AND g.bridge_id=? AND g.decision='allow'",
        (runner_id,)).fetchall()
    model_ids: set[str] = set()
    for row in rows:
        try:
            values = json.loads(row["models"] or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(values, list):
            continue
        model_ids.update(str(value) for value in values
                         if str(value or "").strip())
    return model_ids


def available_models(conn: sqlite3.Connection, *,
                     include_stale: bool = False,
                     runner_id: str | None = None) -> list[dict]:
    """本 realm 可执行模型视图：ALLOWLIST=白名单行；OPEN=目录全量
    （显式 Deny 除外）——客户端选择器数据源。

    生命周期（评审 P1-2）：先惰性 reconcile（超 TTL/离线桥 → stale），
    每行附 has_active_capability 标注；include_stale=False 时把"有
    能力行但全部 stale/不可用"的模型从选择器滤掉（桥下线不显示可用），
    完全无能力行的模型保留（能力未知 ≠ 不可用，宽松期语义）。

    runner_id（host:backend）：按目标桥本机能力过滤。该桥完全没有能力
    行时回落 realm 全量视图（旧桥/未上报兼容）；有行但全部 stale 则
    返回空列表。返回 dict 附 template_available，供桥判断凭证模板
    是否已授权到该桥（元数据不含 token 明文）。

    未指定 runner_id（客户端选择器口径）时不做「目标桥已知」判定：
    库里存在任何能力行都不代表目标桥认这些模型，只按每个模型自身的
    能力行判 stale/不可用，零能力行的模型一律按未知保留。
    """
    reconcile_capability_statuses(conn)
    policy = get_policy(conn)
    if policy["mode"] == "allowlist":
        rows = conn.execute(
            "SELECT c.model_key, c.model_id, c.backend, c.display_name,"
            " c.cost_tier, c.source, c.routable_scope, g.updated_at"
            " FROM model_catalog c JOIN realm_model_grants g"
            "   ON g.model_key = c.model_key AND g.realm_id = ?"
            " WHERE g.decision='allow' AND g.enabled=1"
            " ORDER BY c.model_key", (realm_id_of(conn),)).fetchall()
    else:
        rows = conn.execute(
            "SELECT c.model_key, c.model_id, c.backend, c.display_name,"
            " c.cost_tier, c.source, c.routable_scope,"
            " c.created_at AS updated_at"
            " FROM model_catalog c"
            " WHERE NOT EXISTS (SELECT 1 FROM realm_model_grants g"
            "   WHERE g.model_key=c.model_key AND g.realm_id=?"
            "   AND g.decision='deny')"
            " ORDER BY c.model_key", (realm_id_of(conn),)).fetchall()
    models = [dict(row) for row in rows]
    cap_rows = conn.execute(
        "SELECT runner_id, model_id, available, status"
        " FROM runner_model_capabilities").fetchall()
    if runner_id:
        runner_caps = [cap for cap in cap_rows
                       if cap["runner_id"] == runner_id]
        # 目标桥有无能力行只有显式指定 runner 时才可知；未指定时不能拿
        # 全库能力行冒充「目标桥已知」，否则零能力行的模型（目录新增、
        # 尚无桥上报）会被当成「目标桥下线」误滤（2026-12-24 k3.2-flash 实证）
        runner_known = bool(runner_caps)
    else:
        runner_caps = cap_rows
        runner_known = False
    template_ids = _template_model_ids(conn, runner_id) if runner_id \
        else set()
    by_model: dict[str, list] = {}
    for cap in cap_rows:
        by_model.setdefault(cap["model_id"], []).append(cap)
    visible = []
    for model in models:
        caps = [cap for cap in runner_caps
                if cap["model_id"] == model["model_id"]]
        active = any(cap["status"] == "active"
                     and cap["available"] for cap in caps)
        model["template_available"] = model["model_id"] in template_ids
        model["has_active_capability"] = active if caps else None
        # 桥下线不显示可用：有能力行但全部 stale/不可用 → 选择器滤掉；
        # 无能力行（未知）保留——宽松期未知 ≠ 不可用
        if not include_stale and runner_known and not active:
            continue
        if not include_stale and caps and not active:
            continue
        visible.append(model)
    return visible


def available_model_ids(conn: sqlite3.Connection) -> set[str]:
    return {m["model_id"] for m in available_models(conn)}


def resolve_default_model(conn: sqlite3.Connection) -> str | None:
    """realm 默认模型（展示用）：ALLOWLIST=白名单首个；OPEN=目录首个。"""
    models = available_models(conn)
    return models[0]["model_id"] if models else None


# ---------- 网关路由发现（新路由标记 discovered，不自动入池） ----------

def load_discovered_routes(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT value FROM dispatcher_meta WHERE key=?",
        (DISPATCHER_META_DISCOVERED_KEY,)).fetchone()
    if not row:
        return {"routes": [], "last_sync_at": None}
    try:
        data = json.loads(row["value"])
    except (ValueError, TypeError):
        return {"routes": [], "last_sync_at": None}
    return {"routes": data.get("routes") or [],
            "last_sync_at": data.get("last_sync_at")}


def sync_discovered_routes(conn: sqlite3.Connection,
                           gateway_route_ids: list[str]) -> dict:
    """比对网关路由与 catalog：新路由标记 discovered 不自动入池。
    gateway_route_ids 为空/拉取失败由调用方决定（本函数不触网）。"""
    catalog_ids = {row["model_id"] for row in conn.execute(
        "SELECT model_id FROM model_catalog")}
    prev = set(load_discovered_routes(conn)["routes"])
    discovered = sorted((set(gateway_route_ids) - catalog_ids) | prev)
    now = _now_iso()
    conn.execute(
        "INSERT INTO dispatcher_meta (key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        " updated_at=excluded.updated_at",
        (DISPATCHER_META_DISCOVERED_KEY,
         json.dumps({"routes": discovered, "last_sync_at": now},
                    ensure_ascii=False), now))
    return {"discovered": discovered,
            "gateway_routes": sorted(set(gateway_route_ids)),
            "synced_at": now}
