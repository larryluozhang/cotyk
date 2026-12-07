"""BRIDGE-REG-P1（2026-11-29 设计定稿）：权威桥注册表 + 派生视图发布协议。

BRIDGE-REG-P2（2026-11-29）：撤桥对称生命周期（本模块下半部）——
active→draining→disabled/retired，禁止 Delete；drain 完成判定六项全过才
可退役；token 版本化（tokens/<bridge_id>-v<N>.token，轮换签发新版、旧任务
用旧版至 drain 完成再吊销）；fail closed（调度器未确认应用不得显示撤桥
成功/不得提前吊销 token）；人工强制隔离必须二次确认并明确标注会中断在途。

病灶：管理台加桥向导只装桥不注册（runner.json/resource_registry.json 都不
写）→ 幽灵桥；两个注册文件是双源真相、无双写协议；调度器只在启动时读
runner.json，注册生效必须重启（重启有租约围栏/在跑监控中断血泪史）。

设计（owner+ChatGPT 评审定稿）：
1. **权威注册表（SQLite，同事务优势）**：bridge_registry 表为唯一真相源；
   注册变更与 generation 记录同一事务提交（BEGIN IMMEDIATE…COMMIT），
   配 config_outbox 事件表解耦发布。
2. **派生视图发布协议（可恢复发布，不做文件回滚）**：runner.json 与
   resource_registry.json 改由 Registry 生成（generation 一致的派生视图），
   文件头写 {generation, generated_from:"bridge_registry"}；发布流程 =
   staging 生成双文件 → 校验 → 原子替换（tempfile+fsync+rename，父目录
   fsync）→ manifest 最后发布；失败标 publication_pending，恢复任务
   （调度器 tick 低频钩子）发现未发布 generation 继续发。
3. **迁移兼容**：首次上线把现有 runner.json bridges + valid_pairs 一次性
   导入 bridge_registry（status=active，幂等，已存在跳过）；导入前两个
   旧文件保持可读。
4. **对账**：config_reconcile 增加「派生文件 vs Registry」比对（原有检测
   保留）。

明确不做：撤桥生命周期（P2）；不删 runner.json/registry.json 文件本体
（派生视图保留，消费方渐进迁移）。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

# ---------- 常量 ----------
STATUSES = ("pending", "registered", "validating", "active",
            "draining", "disabled", "retired")
# 可调度状态机允许迁移（撤桥生命周期 P2 再做 draining→retired 全流程，
# 这里只列本段用到的合法迁移，未列出的一律非法拒绝）
ALLOWED_TRANSITIONS = {
    "pending": {"registered", "disabled"},
    "registered": {"validating", "disabled"},
    "validating": {"active", "registered", "disabled"},  # 失败停留→可回 registered 重验
    "active": {"draining", "disabled"},
    "draining": {"active", "disabled", "retired"},  # P2：drain 完成→retired
    "disabled": {"registered", "retired"},          # 停用桥可直接退役
    "retired": set(),
}
DISPATCHABLE_STATUS = "active"     # 普通派单唯一放行状态
CANARY_STATUS = "validating"       # canary 派单放行状态

# P2 drain 阻断新派单（draining 仍进派生视图供在途任务用旧 client 跑完，
# 但派单门禁一律拒）；retired 永不出现在任何派生视图。
DRAIN_BLOCKED_STATUS = "draining"

# 在途终止/恢复流程的恢复决定状态（recovery_decisions.status）
RECOVERY_OPEN_STATUSES = ("CREATED", "EVIDENCE_READY", "PENDING",
                          "PROPOSED", "AWAITING_HUMAN", "APPROVED",
                          "EXECUTING")
# attempt 在途状态（派单引用）
ATTEMPT_INFLIGHT_STATUSES = ("created", "launching", "running", "suspected")

GENERATION_PENDING = "pending"
GENERATION_PUBLISHED = "published"
GENERATION_PUBLICATION_PENDING = "publication_pending"

OUTBOX_PUBLISH = "publish_generation"
OUTBOX_RELOAD = "reload_scheduler"

DDL = """
CREATE TABLE IF NOT EXISTS bridge_registry (
  bridge_id           TEXT PRIMARY KEY,          -- host:backend（与 runner 键同规范）
  host                TEXT NOT NULL,
  backend             TEXT NOT NULL,
  base_url            TEXT NOT NULL,
  token_file          TEXT NOT NULL DEFAULT '',
  default_model       TEXT NOT NULL DEFAULT '',
  status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
    ('pending','registered','validating','active','draining','disabled','retired')),
  capabilities        TEXT NOT NULL DEFAULT '{}',  -- JSON
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  retired_at          TEXT,
  retirement_reason   TEXT,
  realm_id            TEXT NOT NULL DEFAULT 'default',  -- ADR-REALM-v1 M4：桥 realm 归属（服务端事实）
  token_mode          TEXT NOT NULL DEFAULT 'legacy_static' CHECK (token_mode IN
    ('legacy_static','capability')),                     -- M4：token 模式（轮换状态机）
  token_rotation_state TEXT NOT NULL DEFAULT 'none',     -- M4：轮换窗口状态
  UNIQUE (host, backend)
);
CREATE TABLE IF NOT EXISTS bridge_realm_grants (
  -- ADR-REALM-v1 D2 例外通道：桥归属（realm_id）之外的跨 realm 共享授权。
  -- 桥单 Realm 原则不变；共享是显式授权的例外（grant 存在才可见），
  -- 与归属正交，不修改 bridge_registry.realm_id。
  bridge_id   TEXT NOT NULL,
  realm_id    TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  created_by  TEXT NOT NULL DEFAULT 'owner',
  PRIMARY KEY (bridge_id, realm_id)
);
CREATE TABLE IF NOT EXISTS bridge_config_generations (
  generation          INTEGER PRIMARY KEY AUTOINCREMENT,
  status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
    ('pending','published','publication_pending')),
  created_at          TEXT NOT NULL,
  published_at        TEXT
);
CREATE TABLE IF NOT EXISTS config_outbox (
  outbox_id           TEXT PRIMARY KEY,
  generation          INTEGER NOT NULL REFERENCES bridge_config_generations(generation),
  kind                TEXT NOT NULL,
  status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
    ('pending','done','failed')),
  payload             TEXT NOT NULL DEFAULT '{}',
  created_at          TEXT NOT NULL,
  done_at             TEXT
);
CREATE INDEX IF NOT EXISTS idx_config_outbox_pending
  ON config_outbox(status, kind);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BridgeRegistryError(Exception):
    """注册表领域错误（消息可安全展示给管理台）。"""


class IllegalBridgeTransition(BridgeRegistryError):
    pass


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等建表（老库同通道升级；Ledger.__init__ 与独立调用方共用）。

    ADR-REALM-v1 M4：bridge_registry 补 realm_id/token_mode/
    token_rotation_state 三列（ALTER 幂等，存量行落 default realm +
    legacy_static 模式——迁移零感知，逐桥灰度由 assign_bridge_realms /
    token 轮换端点推进）。"""
    conn.executescript(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bridge_registry)")}
    if "realm_id" not in cols:
        conn.execute("ALTER TABLE bridge_registry ADD COLUMN realm_id"
                     " TEXT NOT NULL DEFAULT 'default'")
    if "token_mode" not in cols:
        conn.execute("ALTER TABLE bridge_registry ADD COLUMN token_mode"
                     " TEXT NOT NULL DEFAULT 'legacy_static'")
    if "token_rotation_state" not in cols:
        conn.execute("ALTER TABLE bridge_registry ADD COLUMN"
                     " token_rotation_state TEXT NOT NULL DEFAULT 'none'")
    # D2 例外通道初始共享（owner 定规）：mac:codex → family。桥存在才
    # 落（未注册该桥的部署不产生悬挂 grant）；INSERT OR IGNORE 可重放幂等。
    if _table_exists(conn, "bridge_registry") and conn.execute(
            "SELECT 1 FROM bridge_registry WHERE bridge_id='mac:codex'"
    ).fetchone():
        conn.execute(
            "INSERT OR IGNORE INTO bridge_realm_grants"
            " (bridge_id, realm_id, created_at, created_by)"
            " VALUES ('mac:codex', 'family', ?, 'owner')", (_now(),))
    conn.commit()


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def ensure_schema(conn) -> None:
    """惰性建表（调度器/对账等只读为主路径不想触发全量 Ledger 迁移时用）。"""
    if not _table_exists(conn, "bridge_registry"):
        migrate_up(conn)


# ---------- 基础读写 ----------
def get_bridge(conn, bridge_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM bridge_registry WHERE bridge_id=?",
        (bridge_id,)).fetchone()
    return dict(row) if row else None


def list_bridges(conn, *, include_retired: bool = True) -> list[dict]:
    sql = "SELECT * FROM bridge_registry"
    if not include_retired:
        sql += " WHERE status != 'retired'"
    return [dict(r) for r in conn.execute(sql + " ORDER BY bridge_id")]


# ---------- ADR-REALM-v1 M4：base_url SSRF 防线路由劫持 ----------
#
# 病灶（ChatGPT 增量评审）：runner.json/bridge_registry 的 base_url 若可
# 写任意 URL，攻击者（或误操作）把桥 base 指到公网/localhost/内网他机，
# 调度器持桥 token 转发即把凭证送给劫持者（SSRF 送 token）。收紧：
# - scheme 仅 http/https；
# - host 仅允许 Tailscale CGNAT 段（100.64.0.0/10，tailnet 节点）或
#   显式白名单主机名（LEDGER_BRIDGE_URL_HOSTS，逗号分隔；默认空=
#   仅 Tailscale IP）；
# - 端口仅白名单（默认 9000-9999 桥服务段 + 80/443；可用
#   LEDGER_BRIDGE_URL_PORTS 覆盖）；
# - 明确拒绝 localhost/127.0.0.0/8/0.0.0.0/私网 RFC1918/公网 IP/
#   无端口 URL——base_url 必须显式带白名单端口。

TAILSCALE_CGNAT = "100.64.0.0/10"
DEFAULT_BRIDGE_PORTS = frozenset({80, 443} | set(range(9000, 10000)))


def _allowed_bridge_hosts() -> frozenset:
    raw = __import__("os").environ.get("LEDGER_BRIDGE_URL_HOSTS", "")
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def _allowed_bridge_ports() -> frozenset:
    """LEDGER_BRIDGE_URL_PORTS：逗号分隔端口/范围（如 9100,9200-9299）。"""
    raw = __import__("os").environ.get("LEDGER_BRIDGE_URL_PORTS", "")
    if not raw.strip():
        return DEFAULT_BRIDGE_PORTS
    ports = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            if lo.strip().isdigit() and hi.strip().isdigit():
                ports.update(range(int(lo), int(hi) + 1))
        elif part.isdigit():
            ports.add(int(part))
    return frozenset(ports) or DEFAULT_BRIDGE_PORTS


def validate_bridge_base_url(base_url: str) -> str:
    """base_url 写入校验（SSRF 防线）：仅 Tailscale 节点 IP/白名单主机 +
    白名单端口；拒绝任意 URL/localhost/私网/公网。返回规范化 URL。"""
    import ipaddress
    from urllib.parse import urlparse
    raw = str(base_url or "").strip()
    if not raw:
        raise BridgeRegistryError("base_url 必填")
    parsed = urlparse(raw if "://" in raw else "http://" + raw)
    if parsed.scheme not in ("http", "https"):
        raise BridgeRegistryError(
            f"base_url scheme 仅允许 http/https: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise BridgeRegistryError("base_url 缺少主机")
    port = parsed.port
    if port is None:
        raise BridgeRegistryError(
            "base_url 必须显式带端口（桥服务端口白名单 "
            f"{min(_allowed_bridge_ports())}-{max(_allowed_bridge_ports())}）")
    if port not in _allowed_bridge_ports():
        raise BridgeRegistryError(
            f"base_url 端口 {port} 不在白名单（SSRF 防线；可用 "
            "LEDGER_BRIDGE_URL_PORTS 覆盖）")
    # localhost / 未指定地址一律拒绝（桥绝不在账本回环上）
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise BridgeRegistryError("base_url 拒绝 localhost（SSRF 防线）")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        # IP 字面量严格闸（路由劫持送 token 的主通道）：仅 Tailscale
        # CGNAT 段节点；回环/未指定/私网/公网一律拒绝。
        if ip.is_loopback or ip.is_unspecified:
            raise BridgeRegistryError(
                f"base_url 拒绝回环/未指定地址 {host}（SSRF 防线）")
        if ip not in ipaddress.ip_network(TAILSCALE_CGNAT):
            raise BridgeRegistryError(
                f"base_url IP {host} 不在 Tailscale {TAILSCALE_CGNAT} 段"
                "（SSRF 防线：桥凭证绝不出 tailnet；如确需例外请走 "
                "LEDGER_BRIDGE_URL_HOSTS 白名单主机名 + 人工评审）")
    else:
        # 主机名：tailnet MagicDNS 短名（mac/146/x1）解析到 100.x，
        # 由 tailnet 保证；拒绝明显公网域名的兜底是显式白名单 env。
        # 含点号的 FQDN 必须在白名单内（防 attacker.com 之类公网域）。
        if "." in host and host not in _allowed_bridge_hosts():
            raise BridgeRegistryError(
                f"base_url 域名 {host!r} 不在白名单（LEDGER_BRIDGE_URL_HOSTS；"
                "SSRF 防线：只接受 tailnet 主机短名或显式登记域名）")
    return f"{parsed.scheme}://{host}:{port}"


# ---------- ADR-REALM-v1 M4：桥 realm 归属 ----------

# host 前缀 → realm 归属规则（迁移脚本+人工确认清单的数据源）：
# x1:*（ThinkPad P52s 家人机）归 family realm；其余归 default。
# 规则只认 host 段（bridge_id 冒号前），与 backend 无关。
REALM_HOST_RULES = (("x1", "family"),)


def realm_for_bridge_host(host: str) -> str:
    """host → realm 归属（host 前缀规则；未命中归 default）。"""
    host = str(host or "").strip().lower()
    for prefix, realm in REALM_HOST_RULES:
        if host == prefix or host.startswith(prefix + "-")                 or host.startswith(prefix + "."):
            return realm
    return "default"


def assign_bridge_realms(conn, *, actor: str = "admin",
                         dry_run: bool = False) -> dict:
    """桥 realm 归属迁移（M4）：按 REALM_HOST_RULES 回填 realm_id。

    返回 {assigned: [{bridge_id, host, realm_id, previous}], skipped,
    dry_run}——dry_run=True 只出人工确认清单不落库（合同：迁移脚本按
    host 前缀规则+人工确认清单）。幂等：已正确归属的行跳过。
    """
    ensure_schema(conn)
    assigned, skipped = [], []
    rows = conn.execute(
        "SELECT bridge_id, host, realm_id FROM bridge_registry"
        " ORDER BY bridge_id").fetchall()
    for row in rows:
        want = realm_for_bridge_host(row["host"])
        if row["realm_id"] == want:
            skipped.append({"bridge_id": row["bridge_id"],
                            "realm_id": row["realm_id"]})
            continue
        assigned.append({"bridge_id": row["bridge_id"], "host": row["host"],
                         "realm_id": want,
                         "previous": row["realm_id"]})
        if not dry_run:
            conn.execute(
                "UPDATE bridge_registry SET realm_id=?, updated_at=?"
                " WHERE bridge_id=?", (want, _now(), row["bridge_id"]))
    if not dry_run and assigned:
        conn.commit()
        _write_lifecycle_event(
            conn, "*", "bridge_admin.realm_assigned",
            {"assigned": assigned, "actor": actor}, actor=actor)
        conn.commit()
    return {"assigned": assigned, "skipped": skipped, "dry_run": dry_run,
            "rule": "host 前缀规则 " + ",".join(
                f"{p}:*→{r}" for p, r in REALM_HOST_RULES)
            + "；其余→default（需人工确认清单复核）"}


def bridges_for_realm(conn, realm_id: str, *,
                      include_retired: bool = False) -> list[dict]:
    """realm 可见桥集合（服务端事实）：调度路由/available-hosts/
    manifest 的统一过滤数据源。

    ADR-REALM-v1 D2 例外通道：本 realm 归属桥 + 存在共享 grant 的桥
    （bridge_realm_grants 显式授权，fence 默认拒绝/grant 放行口径）。"""
    ensure_schema(conn)
    sql = ("SELECT * FROM bridge_registry WHERE (realm_id=? OR bridge_id IN"
           " (SELECT bridge_id FROM bridge_realm_grants WHERE realm_id=?))")
    if not include_retired:
        sql += " AND status != 'retired'"
    return [dict(r) for r in conn.execute(
        sql + " ORDER BY bridge_id", (realm_id, realm_id))]


def dispatchable_routes_for_realm(conn, realm_id: str, *,
                                  canary: bool = False) -> set[str]:
    """realm 过滤后的派单路由集合（调度路由 realm 过滤数据源）。

    ADR-REALM-v1 D2 例外通道：与 bridges_for_realm 同口径
    （归属 OR 共享 grant）。"""
    wanted = (DISPATCHABLE_STATUS, CANARY_STATUS) if canary \
        else (DISPATCHABLE_STATUS,)
    placeholders = ",".join("?" for _ in wanted)
    ensure_schema(conn)
    return {r["bridge_id"] for r in conn.execute(
        f"SELECT bridge_id FROM bridge_registry WHERE"
        f" (realm_id=? OR bridge_id IN"
        f" (SELECT bridge_id FROM bridge_realm_grants WHERE realm_id=?))"
        f" AND status IN ({placeholders})",
        (realm_id, realm_id, *wanted))}


# ---------- ADR-REALM-v1 D2 例外通道：跨 realm 共享授权 ----------

def grant_bridge_share(conn, bridge_id: str, realm_id: str,
                       *, actor: str = "owner") -> dict:
    """把桥显式共享给目标 realm（归属不变；重复共享幂等）。

    桥不存在 → BridgeRegistryError（调用方映射 404）；目标 realm 与桥
    归属相同 → 幂等 no-op（grant 无意义但无害）。"""
    ensure_schema(conn)
    if get_bridge(conn, bridge_id) is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    conn.execute(
        "INSERT OR IGNORE INTO bridge_realm_grants"
        " (bridge_id, realm_id, created_at, created_by) VALUES (?,?,?,?)",
        (bridge_id, realm_id, _now(), actor))
    conn.commit()
    return {"bridge_id": bridge_id, "realm_id": realm_id,
            "created_by": actor}


def revoke_bridge_share(conn, bridge_id: str, realm_id: str) -> bool:
    """撤销共享 grant（返回是否确有删除；重复撤销幂等）。"""
    ensure_schema(conn)
    cur = conn.execute(
        "DELETE FROM bridge_realm_grants WHERE bridge_id=? AND realm_id=?",
        (bridge_id, realm_id))
    conn.commit()
    return cur.rowcount > 0


def realm_has_grant(conn, bridge_id: str, realm_id: str) -> bool:
    """桥是否已共享给目标 realm（派单闸的 grant 放行判定）。"""
    try:
        ensure_schema(conn)
        return conn.execute(
            "SELECT 1 FROM bridge_realm_grants WHERE bridge_id=? AND realm_id=?",
            (bridge_id, realm_id)).fetchone() is not None
    except Exception:
        return False   # 判定故障 fail closed（与 fence 默认拒绝口径一致）


def split_route(bridge_id: str) -> tuple[str, str]:
    """bridge_id → (host, backend)；裸 host 规范化为 host:claude。"""
    route = str(bridge_id or "").strip()
    host, sep, backend = route.partition(":")
    if sep and backend:
        return host, backend
    return host, "claude"


def upsert_bridge(conn, bridge_id: str, *, base_url: str, token_file: str = "",
                  default_model: str = "", status: str = "registered",
                  capabilities: dict | None = None,
                  actor: str = "admin") -> dict:
    """注册/更新桥（幂等 upsert）。

    新记录 → 指定 status（向导路径=registered）；已存在且非 retired →
    更新连接字段、状态不变（除非显式 transition）；retired 拒绝复活
    （P2 撤桥语义，先复活需人工）。
    与 generation 同事务由调用方包（register_and_publish）；单独调用只
    做记录变更。
    """
    bridge_id = str(bridge_id or "").strip()
    if not bridge_id or len(bridge_id) > 64:
        raise BridgeRegistryError("bridge_id 必填且 ≤64 字符")
    host, backend = split_route(bridge_id)
    if status not in STATUSES:
        raise BridgeRegistryError(f"非法 status: {status}")
    base_url = validate_bridge_base_url(base_url)
    now = _now()
    caps = json.dumps(capabilities or {}, ensure_ascii=False)
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT status FROM bridge_registry WHERE bridge_id=?",
            (bridge_id,)).fetchone()
        created = row is None
        if created:
            conn.execute(
                "INSERT INTO bridge_registry (bridge_id, host, backend,"
                " base_url, token_file, default_model, status, capabilities,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (bridge_id, host, backend, base_url.rstrip("/"), token_file,
                 default_model or "", status, caps, now, now))
        else:
            if row["status"] == "retired":
                raise BridgeRegistryError(
                    f"桥 {bridge_id} 已 retired（P2 撤桥终态），禁止 upsert 复活")
            conn.execute(
                "UPDATE bridge_registry SET base_url=?, token_file=?,"
                " default_model=?, capabilities=?, updated_at=?"
                " WHERE bridge_id=?",
                (base_url.rstrip("/"), token_file, default_model or "",
                 caps, now, bridge_id))
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    out = get_bridge(conn, bridge_id)
    out["created"] = created
    return out


def transition_status(conn, bridge_id: str, to: str, *,
                      reason: str = "", actor: str = "admin") -> dict:
    """状态机迁移（G 链门禁用：registered→validating→active…）。

    P2 铁律：→retired 一律走 finalize_retire（drain 完成判定 fail closed），
    本函数拒收裸 retired 迁移；→draining 走 start_drain（发布+应用确认）。
    """
    if to not in STATUSES:
        raise BridgeRegistryError(f"非法 status: {to}")
    _refuse_lifecycle_shortcut(to)
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT status FROM bridge_registry WHERE bridge_id=?",
            (bridge_id,)).fetchone()
        if row is None:
            raise BridgeRegistryError(f"桥不存在: {bridge_id}")
        frm = row["status"]
        if to not in ALLOWED_TRANSITIONS.get(frm, set()):
            raise IllegalBridgeTransition(
                f"桥 {bridge_id}: {frm} → {to} 非法")
        now = _now()
        conn.execute(
            "UPDATE bridge_registry SET status=?, updated_at=?,"
            " retired_at=CASE WHEN ?='retired' THEN ? ELSE retired_at END,"
            " retirement_reason=CASE WHEN ?='' THEN retirement_reason"
            "   ELSE ? END WHERE bridge_id=?",
            (to, now, to, now, reason, reason, bridge_id))
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    return get_bridge(conn, bridge_id)


def dispatchable_routes(conn, *, canary: bool = False) -> set[str]:
    """派单门禁数据源：active（普通）/ validating（canary）路由集合。"""
    wanted = (DISPATCHABLE_STATUS, CANARY_STATUS) if canary \
        else (DISPATCHABLE_STATUS,)
    placeholders = ",".join("?" for _ in wanted)
    return {r["bridge_id"] for r in conn.execute(
        f"SELECT bridge_id FROM bridge_registry WHERE status IN ({placeholders})",
        wanted)}


# ---------- generation：注册变更与代次同事务 + outbox 解耦发布 ----------
def current_generation(conn) -> dict | None:
    """最新 generation 记录（desired）。"""
    row = conn.execute(
        "SELECT * FROM bridge_config_generations ORDER BY generation DESC"
        " LIMIT 1").fetchone()
    return dict(row) if row else None


def published_generation(conn) -> dict | None:
    row = conn.execute(
        "SELECT * FROM bridge_config_generations WHERE status=?"
        " ORDER BY generation DESC LIMIT 1", (GENERATION_PUBLISHED,)).fetchone()
    return dict(row) if row else None


def bump_generation(conn, *, actor: str = "admin",
                    payload: dict | None = None) -> int:
    """在调用方事务内新建 generation + outbox 发布/热加载事件。

    铁律（设计定稿 §1）：注册变更与 generation 记录同一事务提交——本函数
    绝不自带 BEGIN/COMMIT，由 register_and_publish 等外层包事务。
    """
    now = _now()
    cur = conn.execute(
        "INSERT INTO bridge_config_generations (status, created_at)"
        " VALUES (?, ?)", (GENERATION_PENDING, now))
    generation = cur.lastrowid
    for kind in (OUTBOX_PUBLISH, OUTBOX_RELOAD):
        conn.execute(
            "INSERT INTO config_outbox (outbox_id, generation, kind, status,"
            " payload, created_at) VALUES (?,?,?,?,?,?)",
            (uuid.uuid4().hex, generation, kind, "pending",
             json.dumps({"actor": actor, **(payload or {})},
                        ensure_ascii=False), now))
    return generation


def register_and_publish(conn, bridge_id: str, *, base_url: str,
                         token_file: str = "", default_model: str = "",
                         capabilities: dict | None = None,
                         actor: str = "admin") -> dict:
    """向导注册闭环：upsert(registered) + generation + outbox 同一事务。

    返回 {bridge, generation}；发布/热加载由 outbox 消费者异步完成
    （publish_pending_generations + 调度器 /internal/config/reload）。
    """
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        bridge = upsert_bridge(conn, bridge_id, base_url=base_url,
                               token_file=token_file,
                               default_model=default_model,
                               status="registered", capabilities=capabilities,
                               actor=actor)
        generation = bump_generation(conn, actor=actor,
                                     payload={"bridge_id": bridge_id,
                                              "op": "register"})
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    return {"bridge": bridge, "generation": generation}


# ---------- 派生视图发布协议 ----------
DERIVED_HEADER_KEY = "generated_from"
DERIVED_SOURCE = "bridge_registry"


def render_runner_view(conn, base_cfg: dict | None = None) -> dict:
    """由 Registry 生成 runner.json 派生视图（保留非 bridges 段）。

    视图只含 active/validating/draining 桥（disabled/retired/pending/
    registered 不进调度配置——registered 等 G 链验收通过转 active 后随
    下一次 generation 发布进入）。
    """
    cfg = dict(base_cfg or {})
    bridges = {}
    for b in list_bridges(conn, include_retired=False):
        if b["status"] not in (DISPATCHABLE_STATUS, CANARY_STATUS, "draining"):
            continue
        entry = {"base": b["base_url"], "token_file": b["token_file"]}
        if b["default_model"]:
            entry["default_model"] = b["default_model"]
        caps = json.loads(b.get("capabilities") or "{}")
        for k in ("service", "launchd_label", "ssh_host", "data_dir"):
            if caps.get(k):
                entry[k] = caps[k]
        bridges[b["bridge_id"]] = entry
    cfg["bridges"] = bridges
    cfg[DERIVED_HEADER_KEY] = DERIVED_SOURCE
    cfg["generation"] = None   # 由 publish 填实际代次
    return cfg


def render_registry_view(conn, base_registry: dict | None = None) -> dict:
    """由 Registry 生成 resource_registry.json 派生视图。"""
    reg = dict(base_registry or {})
    pairs = []
    for b in list_bridges(conn, include_retired=False):
        if b["status"] in (DISPATCHABLE_STATUS, CANARY_STATUS, "draining"):
            pairs.append([b["host"], b["backend"]])
    reg["valid_pairs"] = pairs
    reg[DERIVED_HEADER_KEY] = DERIVED_SOURCE
    reg["generation"] = None
    return reg


def _atomic_write_json(path: Path, data: dict) -> None:
    """tempfile + fsync + rename（父目录 fsync）原子替换。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".derived-", suffix=".json",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _validate_derived(runner_view: dict, registry_view: dict) -> None:
    """发布前校验：双视图 generation 语义一致、bridges/pairs 互相覆盖。"""
    routes = set(runner_view.get("bridges") or {})
    pairs = {(h, b) for h, b in
             (tuple(p) for p in registry_view.get("valid_pairs") or [])}
    pair_routes = {f"{h}:{b}" for h, b in pairs}
    if routes != pair_routes:
        raise BridgeRegistryError(
            f"派生视图不一致：runner bridges={sorted(routes)} vs "
            f"registry pairs={sorted(pair_routes)}")


def publish_generation(conn, generation: int, *, data_root: Path,
                       runner_path: Path | None = None,
                       registry_path: Path | None = None) -> dict:
    """发布指定 generation 的派生视图（可恢复：staging→校验→原子替换→manifest 最后）。

    失败把 generation 标 publication_pending（恢复任务下轮继续发），
    绝不做文件回滚（旧文件在 manifest 更新前本来就是上一个完整代次）。
    """
    data_root = Path(data_root)
    runner_path = runner_path or data_root / "runner.json"
    registry_path = registry_path or data_root / "resource_registry.json"
    row = conn.execute(
        "SELECT * FROM bridge_config_generations WHERE generation=?",
        (generation,)).fetchone()
    if row is None:
        raise BridgeRegistryError(f"generation 不存在: {generation}")
    try:
        base_cfg = {}
        if runner_path.exists():
            try:
                base_cfg = json.loads(runner_path.read_text())
            except (OSError, json.JSONDecodeError):
                base_cfg = {}
        base_reg = {}
        if registry_path.exists():
            try:
                base_reg = json.loads(registry_path.read_text())
            except (OSError, json.JSONDecodeError):
                base_reg = {}
        runner_view = render_runner_view(conn, base_cfg)
        registry_view = render_registry_view(conn, base_reg)
        runner_view["generation"] = generation
        registry_view["generation"] = generation
        _validate_derived(runner_view, registry_view)
        # staging → 原子替换双文件；manifest（generation 状态）最后发布
        _atomic_write_json(runner_path, runner_view)
        _atomic_write_json(registry_path, registry_view)
    except BaseException as exc:
        conn.execute(
            "UPDATE bridge_config_generations SET status=?"
            " WHERE generation=?",
            (GENERATION_PUBLICATION_PENDING, generation))
        conn.execute(
            "UPDATE config_outbox SET status='failed'"
            " WHERE generation=? AND kind=? AND status='pending'",
            (generation, OUTBOX_PUBLISH))
        conn.commit()
        if isinstance(exc, BridgeRegistryError):
            raise
        raise BridgeRegistryError(
            f"派生视图发布失败（gen {generation} 已标 "
            f"publication_pending，恢复任务将继续）: "
            f"{type(exc).__name__}: {exc}") from exc
    now = _now()
    conn.execute(
        "UPDATE bridge_config_generations SET status=?, published_at=?"
        " WHERE generation=?", (GENERATION_PUBLISHED, now, generation))
    conn.execute(
        "UPDATE config_outbox SET status='done', done_at=?"
        " WHERE generation=? AND kind=? AND status IN ('pending','failed')",
        (now, generation, OUTBOX_PUBLISH))
    conn.commit()
    return {"generation": generation, "status": GENERATION_PUBLISHED,
            "runner_path": str(runner_path),
            "registry_path": str(registry_path), "published_at": now}


def pending_publications(conn) -> list[int]:
    """未发布完成的 generation（恢复任务数据源）。"""
    return [r["generation"] for r in conn.execute(
        "SELECT generation FROM bridge_config_generations WHERE status IN"
        " (?,?) ORDER BY generation",
        (GENERATION_PENDING, GENERATION_PUBLICATION_PENDING))]


def publish_pending_generations(conn, *, data_root: Path,
                                runner_path: Path | None = None,
                                registry_path: Path | None = None) -> dict:
    """恢复钩子：把所有未发布 generation 发到最新（中间代次直接跳过——
    派生视图是全量快照，只发最新即收敛；旧代次标 published 补齐语义）。"""
    pending = pending_publications(conn)
    if not pending:
        return {"published": [], "skipped": 0}
    latest = pending[-1]
    result = publish_generation(conn, latest, data_root=data_root,
                                runner_path=runner_path,
                                registry_path=registry_path)
    skipped = 0
    now = _now()
    for gen in pending[:-1]:
        conn.execute(
            "UPDATE bridge_config_generations SET status=?, published_at=?"
            " WHERE generation=? AND status != ?",
            (GENERATION_PUBLISHED, now, gen, GENERATION_PUBLISHED))
        conn.execute(
            "UPDATE config_outbox SET status='done', done_at=?"
            " WHERE generation=? AND kind=? AND status IN ('pending','failed')",
            (now, gen, OUTBOX_PUBLISH))
        skipped += 1
    conn.commit()
    return {"published": [latest], "skipped": skipped, **result}


def pending_reloads(conn) -> list[dict]:
    """未完成的 reload 事件（调度器周期恢复数据源）。"""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM config_outbox WHERE kind=? AND status IN"
        " ('pending','failed') ORDER BY generation", (OUTBOX_RELOAD,))]


def mark_reload_done(conn, generation: int) -> None:
    conn.execute(
        "UPDATE config_outbox SET status='done', done_at=?"
        " WHERE generation=? AND kind=? AND status IN ('pending','failed')",
        (_now(), generation, OUTBOX_RELOAD))
    conn.commit()


# ---------- 迁移导入（首次上线幂等） ----------
def import_legacy_configs(conn, *, runner_path: Path,
                          registry_path: Path,
                          actor: str = "migration") -> dict:
    """把现有 runner.json bridges + valid_pairs 一次性导入 bridge_registry。

    幂等：已存在的 bridge_id 跳过（不覆盖手工登记的状态/字段）。导入即
    active（存量桥本就在调度）；导入完成后由调用方决定是否立即发布派生
    视图——导入本身绝不写两个旧文件（导入前旧文件保持可读可回退）。
    """
    ensure_schema(conn)
    imported, skipped = [], []
    bridges_cfg: dict = {}
    try:
        bridges_cfg = json.loads(Path(runner_path).read_text()).get("bridges") or {}
    except (OSError, json.JSONDecodeError):
        bridges_cfg = {}
    pairs: list[tuple[str, str]] = []
    try:
        reg = json.loads(Path(registry_path).read_text())
        for p in reg.get("valid_pairs") or []:
            if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] and p[1]:
                pairs.append((str(p[0]), str(p[1])))
    except (OSError, json.JSONDecodeError):
        pairs = []
    # runner 键是真相（含 base/token_file）；valid_pairs 补登 runner 漏配
    # 的 pair（如 146:9101 codex 幽灵——有 pair 无 runner 条目，导入为
    # active 但 base_url 缺失时跳过并记入 missing，由对账卡指引人工补全）
    candidates: dict[str, dict] = {}
    for key, entry in bridges_cfg.items():
        if not isinstance(entry, dict):
            continue
        host, backend = split_route(str(key))
        route = f"{host}:{backend}"
        candidates[route] = {
            "base_url": entry.get("base") or "",
            "token_file": entry.get("token_file") or "",
            "default_model": entry.get("default_model") or "",
            "capabilities": {k: entry[k] for k in
                             ("service", "launchd_label", "ssh_host",
                              "data_dir") if entry.get(k)},
        }
    missing_base = []
    for host, backend in pairs:
        route = f"{host}:{backend}"
        if route not in candidates:
            missing_base.append(route)
    now = _now()
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for route, spec in sorted(candidates.items()):
            if not spec["base_url"]:
                skipped.append(route)
                continue
            exists = conn.execute(
                "SELECT 1 FROM bridge_registry WHERE bridge_id=?",
                (route,)).fetchone()
            if exists:
                skipped.append(route)
                continue
            host, backend = split_route(route)
            conn.execute(
                "INSERT INTO bridge_registry (bridge_id, host, backend,"
                " base_url, token_file, default_model, status, capabilities,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,'active',?,?,?)",
                (route, host, backend, spec["base_url"].rstrip("/"),
                 spec["token_file"], spec["default_model"],
                 json.dumps(spec["capabilities"], ensure_ascii=False),
                 now, now))
            imported.append(route)
        if imported:
            generation = bump_generation(
                conn, actor=actor,
                payload={"op": "legacy_import", "count": len(imported)})
        else:
            generation = None
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    return {"imported": imported, "skipped": skipped,
            "missing_base_url": missing_base, "generation": generation}


# ---------- 对账：派生文件 vs Registry ----------
def diff_derived_views(conn, *, runner_path: Path,
                       registry_path: Path) -> list[dict]:
    """派生文件 vs Registry 比对（config_reconcile 新增检测项复用）。

    返回漂移项列表 [{kind, subject, detail, suggested_action}]：
    - derived_runner_stale：runner.json generation 落后 Registry 最新已
      发布 generation，或桥集合不一致（有 Registry 记录无文件条目）；
    - derived_registry_stale：resource_registry.json 同理；
    - 文件头 generated_from 缺失（仍是手工时代文件）→ derived_not_managed。
    """
    drifts: list[dict] = []
    ensure_schema(conn)
    latest_pub = published_generation(conn)
    managed_routes = {b["bridge_id"] for b in list_bridges(conn)
                      if b["status"] in (DISPATCHABLE_STATUS, CANARY_STATUS,
                                         "draining")}
    for path, label, extract in (
            (Path(runner_path), "runner.json",
             lambda d: {f"{split_route(k)[0]}:{split_route(k)[1]}"
                        for k in (d.get("bridges") or {})}),
            (Path(registry_path), "resource_registry.json",
             lambda d: {f"{p[0]}:{p[1]}" for p in (d.get("valid_pairs") or [])
                        if isinstance(p, (list, tuple)) and len(p) >= 2})):
        kind = ("derived_runner_stale" if label == "runner.json"
                else "derived_registry_stale")
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            if managed_routes:
                drifts.append({
                    "kind": kind, "subject": label,
                    "detail": f"{label} 不存在或不可解析，但 Registry 有 "
                              f"{len(managed_routes)} 条在册桥",
                    "suggested_action": "调度器恢复任务会自动重发派生视图；"
                                        "或手工触发 publish_pending_generations"})
            continue
        if data.get(DERIVED_HEADER_KEY) != DERIVED_SOURCE:
            if managed_routes:
                drifts.append({
                    "kind": "derived_not_managed", "subject": label,
                    "detail": f"{label} 仍非 Registry 派生（缺 "
                              f"generated_from 头），双源真相病灶未收敛",
                    "suggested_action": "跑 bridge_registry 导入 + 发布，"
                                        "把该文件切换为派生视图"})
            continue
        file_routes = extract(data)
        if file_routes != managed_routes:
            missing = sorted(managed_routes - file_routes)
            extra = sorted(file_routes - managed_routes)
            drifts.append({
                "kind": kind, "subject": label,
                "detail": f"{label} 与 Registry 不一致：缺 {missing or '无'}，"
                          f"多 {extra or '无'}",
                "suggested_action": "发布最新 generation 派生视图（恢复任务"
                                    "会自动补发 publication_pending 代次）"})
        if latest_pub and data.get("generation") != latest_pub["generation"]:
            drifts.append({
                "kind": kind, "subject": label,
                "detail": f"{label} generation={data.get('generation')} 落后"
                          f" Registry 已发布 generation="
                          f"{latest_pub['generation']}",
                "suggested_action": "等恢复任务补发或手工 publish_generation"})
    return drifts


# =====================================================================
# BRIDGE-REG-P2：撤桥对称生命周期（Drain→Retire，禁止 Delete）
# =====================================================================
#
# 对称语义（与 P1 注册链一一对应）：
#   注册：G0 身份 → registered → validating → active（发布+应用确认）
#   撤桥：active → draining（发布+应用确认，fail closed）→ 六项判定全过
#         → retired（retired_at+retirement_reason 落账，记录永久保留审计）
#   旁路：draining→disabled（可选暂停）；disabled→retired（停用桥直退）；
#         人工强制隔离 = draining + 显式确认会中断在途任务。
# 铁律：
#   - retired 终态记录永不删除，bridge_id 永不复用——upsert 拒 retired、
#     import_legacy_configs 对已存在（含 retired）记录跳过，重新装机走新
#     registration（新 bridge_id）或 reactivate_bridge 显式流程；
#   - fail closed：Registry 已 draining 但调度器未确认应用时，绝不算撤桥
#     成功、绝不在此阶段吊销 token（token 吊销只在 retired 之后）；
#   - token 版本化：tokens/<bridge_id>-v<N>.token；轮换=签发 v<N+1>+新配置
#     引用新版+旧任务继续用旧版至 drain 完成→再吊销旧版；吊销=远端鉴权
#     拒绝（桥侧 token 失效），本地文件删除只是清扫。

_LIFECYCLE_FORBIDDEN_TARGETS = {"retired", "draining"}


def _refuse_lifecycle_shortcut(to: str) -> None:
    """裸 transition_status 不得直达 P2 生命周期态（必须走专用入口）。"""
    if to == "retired":
        raise BridgeRegistryError(
            "retired 只能经 finalize_retire 达成（drain 完成判定 fail closed）")
    if to == "draining":
        raise BridgeRegistryError(
            "draining 只能经 start_drain 达成（发布+调度器应用确认，"
            "fail closed）")


def _write_lifecycle_event(conn, bridge_id: str, event_type: str,
                           payload: dict, *, actor: str = "admin",
                           idempotency_key: str | None = None) -> None:
    """生命周期审计事件（best-effort：events 表缺失的老库/测试库跳过）。"""
    if not _table_exists(conn, "events"):
        return
    from ledger.observability import write_event
    write_event(conn, event_type=event_type, aggregate_type="bridge_admin",
                aggregate_id=bridge_id,
                actor_type="human" if actor else "system", actor_id=actor,
                host=split_route(bridge_id)[0],
                provider=split_route(bridge_id)[1],
                payload=payload, idempotency_key=idempotency_key)


# ---------- drain 完成判定（六项，全部满足才可 retired） ----------
def _inflight_attempts(conn, bridge_id: str) -> list[dict]:
    """引用该桥的 running/launching attempt（含 created/suspected 在途态）。

    引用键：host_id=bridge_id（现行派单写入），或 P1 入账的
    dispatch_bridge_id（热加载世代窗口内旧 client 路由归一化）。
    """
    if not _table_exists(conn, "attempts"):
        return []
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)")}
    ph = ",".join("?" for _ in ATTEMPT_INFLIGHT_STATUSES)
    cond = "host_id=?"
    params: list = [bridge_id]
    if "dispatch_bridge_id" in cols:
        cond = "(host_id=? OR dispatch_bridge_id=?)"
        params.append(bridge_id)
    rows = conn.execute(
        f"SELECT attempt_id, task_id, status, host_id, wait_kind"
        f" FROM attempts WHERE status IN ({ph}) AND {cond}",
        (*ATTEMPT_INFLIGHT_STATUSES, *params)).fetchall()
    return [dict(r) for r in rows]


def _open_recovery_decisions(conn, bridge_id: str) -> list[dict]:
    """该桥任务上的在途恢复流程（recovery_decisions 开放状态）。"""
    if not _table_exists(conn, "recovery_decisions"):
        return []
    ph = ",".join("?" for _ in RECOVERY_OPEN_STATUSES)
    rows = conn.execute(
        f"SELECT d.decision_id, d.task_id, d.attempt_id, d.status"
        f" FROM recovery_decisions d"
        f" WHERE d.status IN ({ph}) AND ("
        f"   d.attempt_id IN (SELECT attempt_id FROM attempts"
        f"                    WHERE host_id=?)"
        f"   OR d.task_id IN (SELECT task_id FROM attempts"
        f"                    WHERE host_id=?))",
        (*RECOVERY_OPEN_STATUSES, bridge_id, bridge_id)).fetchall()
    return [dict(r) for r in rows]


def evaluate_drain(conn, bridge_id: str, *, client=None) -> dict:
    """drain 完成判定（设计 §1 六项，全部 ok 才 complete=True）。

    1. no_inflight_attempts：无 running/launching（含 created/suspected）
       attempt 引用该桥；
    2. no_pending_result_backfill：无「任务 dispatched 但桥侧无在跑 attempt」
       的未完成结果回传（回传通道挂起）；
    3. no_waiting_response：无等待 worker/session 响应的任务（在途 attempt
       wait_kind ∈ WAIT_MACHINE/WAIT_EXTERNAL/UNKNOWN）；
    4. no_open_recovery：无在途终止/恢复流程（recovery_decisions 开放态）；
    5. no_orphan_sessions：桥上无孤儿 CLI 进程（经桥 API 查活跃会话，
       桥不可达=无法证明无孤儿 → 不算完成，fail closed）；
    6. applied_confirmed：调度器已确认应用 draining 代次（fail closed：
       未确认应用绝不算撤桥就绪）。
    """
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    checks: dict[str, dict] = {}

    inflight = _inflight_attempts(conn, bridge_id)
    checks["no_inflight_attempts"] = {
        "ok": not inflight, "count": len(inflight),
        "attempts": [{"attempt_id": a["attempt_id"], "task_id": a["task_id"],
                      "status": a["status"]} for a in inflight]}

    dispatched_tasks = []
    if _table_exists(conn, "tasks"):
        rows = conn.execute(
            "SELECT DISTINCT t.task_id FROM tasks t"
            " JOIN attempts a ON a.task_id=t.task_id"
            " WHERE t.status='dispatched' AND a.host_id=?",
            (bridge_id,)).fetchall()
        inflight_tasks = {a["task_id"] for a in inflight}
        dispatched_tasks = [r["task_id"] for r in rows
                            if r["task_id"] not in inflight_tasks]
    checks["no_pending_result_backfill"] = {
        "ok": not dispatched_tasks, "count": len(dispatched_tasks),
        "task_ids": dispatched_tasks}

    waiting = [a for a in inflight
               if (a.get("wait_kind") or "") in
               ("WAIT_MACHINE", "WAIT_EXTERNAL", "UNKNOWN")]
    checks["no_waiting_response"] = {
        "ok": not waiting, "count": len(waiting),
        "attempts": [{"attempt_id": a["attempt_id"],
                      "wait_kind": a.get("wait_kind")} for a in waiting]}

    open_recovery = _open_recovery_decisions(conn, bridge_id)
    checks["no_open_recovery"] = {
        "ok": not open_recovery, "count": len(open_recovery),
        "decisions": open_recovery}

    orphan: dict = {"ok": False, "count": None, "sessions": [],
                    "detail": "未探测"}
    try:
        if client is None:
            client = _make_probe_client(bridge)
        sessions = client.sessions()
        active = [s for s in sessions if isinstance(s, dict)
                  and not s.get("archived") and not s.get("deleted")]
        orphan = {"ok": not active, "count": len(active),
                  "sessions": [{"id": s.get("id") or s.get("session_id"),
                                "busy": bool(s.get("busy"))}
                               for s in active],
                  "detail": "" if not active else
                  f"桥上仍有 {len(active)} 个活跃会话/CLI 进程"}
    except Exception as exc:
        orphan = {"ok": False, "count": None, "sessions": [],
                  "detail": f"桥会话探测失败（fail closed，无法证明无孤儿）: "
                            f"{type(exc).__name__}"}
    checks["no_orphan_sessions"] = orphan

    applied_ok, applied_detail = _drain_applied_confirmed(conn, bridge_id)
    checks["applied_confirmed"] = {"ok": applied_ok, "detail": applied_detail}

    blockers = [name for name, c in checks.items() if not c["ok"]]
    return {"bridge_id": bridge_id, "status": bridge["status"],
            "complete": not blockers, "blockers": blockers, "checks": checks,
            "inflight_count": len(inflight),
            "evaluated_at": _now()}


def _make_probe_client(bridge: dict):
    """drain 判定用的桥 API 探测 client（token 取注册表 token_file 现行版）。"""
    from ledger.bridge_client import BridgeClient
    token = ""
    token_file = bridge.get("token_file") or ""
    if token_file:
        path = Path(token_file)
        if not path.is_absolute():
            from ledger.runner import ROOT
            path = ROOT / path
        try:
            token = path.read_text().strip()
        except OSError:
            token = ""
    return BridgeClient(bridge["base_url"], token,
                        host_id=bridge["bridge_id"],
                        backend=bridge["backend"])


def _drain_applied_confirmed(conn, bridge_id: str) -> tuple[bool, str]:
    """fail closed 判定：调度器已确认应用 draining 代次。

    判定源 = config_outbox 中该桥 op=drain 代次的 reload 事件已被调度器
    消费（status=done，apply_generation 应用后落 done）。同进程形态另比对
    RuntimeConfigState.applied_generation ≥ drain 代次；跨进程形态（API
    侧无调度器实例）只认 outbox done——恢复钩子应用后同样落 done。
    """
    from ledger import config_reload as _cr
    if not _table_exists(conn, "config_outbox"):
        return False, "config_outbox 不可用（fail closed）"
    # 该桥最近一次 drain 代次（payload op=drain + bridge_id 匹配）
    drain_row = conn.execute(
        "SELECT MAX(generation) AS gen FROM config_outbox"
        " WHERE payload LIKE ? AND payload LIKE ?",
        (f'%"op": "drain"%', f'%"bridge_id": "{bridge_id}"%')).fetchone()
    drain_gen = drain_row["gen"] if drain_row is not None else None
    if drain_gen is None:
        return False, ("无该桥 drain 代次记录——未经 start_drain 流程"
                       "（fail closed：不得显示撤桥成功）")
    done_row = conn.execute(
        "SELECT 1 FROM config_outbox WHERE generation=? AND kind=?"
        " AND status='done'", (drain_gen, OUTBOX_RELOAD)).fetchone()
    if done_row is None:
        return False, (f"drain 代次 {drain_gen} 的 reload 事件尚未被调度器"
                       "消费（fail closed：不得显示撤桥成功、不得提前吊销"
                       " token；可重试发布/应用）")
    state_gen = _cr.STATE.applied_generation
    if state_gen is not None and state_gen < drain_gen:
        return False, (f"调度器 applied_generation={state_gen} 落后于 drain "
                       f"代次 {drain_gen}（fail closed）")
    return True, f"drain 代次 {drain_gen} 已被调度器确认应用"


# ---------- drain 生命周期入口 ----------
def start_drain(conn, bridge_id: str, *, data_root: Path,
                dispatcher=None, actor: str = "admin",
                reason: str = "") -> dict:
    """active→draining：立即停止该桥新派单（门禁+调度双侧生效）。

    流程：状态迁移+generation+outbox 同事务 → 发布派生视图 → 调度器应用
    （同进程同步 apply；跨进程由恢复钩子应用，返回 applied=False 明示
    fail closed：管理台不得显示撤桥成功、不得提前吊销 token）。
    在途任务继续用旧 client 跑完（draining 仍在派生视图/调度配置内）。
    """
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    if bridge["status"] == "draining":
        # 幂等：重复 drain 请求直接返回当前 drain 进度（发布/应用重试可走
        # retry_drain_publication）
        return {"bridge": bridge, "drain": evaluate_drain(conn, bridge_id),
                "already_draining": True, "applied": None,
                "generation": None}
    if bridge["status"] != "active":
        raise IllegalBridgeTransition(
            f"桥 {bridge_id}: {bridge['status']} → draining 非法"
            f"（只有 active 可撤桥；disabled 请先重新启用）")
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        now = _now()
        conn.execute(
            "UPDATE bridge_registry SET status='draining', updated_at=?"
            " WHERE bridge_id=?", (now, bridge_id))
        generation = bump_generation(
            conn, actor=actor,
            payload={"op": "drain", "bridge_id": bridge_id,
                     "reason": reason})
        _write_lifecycle_event(
            conn, bridge_id, "bridge_admin.drain_started",
            {"reason": reason, "generation": generation}, actor=actor)
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    # 发布派生视图（draining 仍在视图内：在途任务继续用旧 client）
    publish_generation(conn, generation, data_root=data_root)
    applied = None
    if dispatcher is not None:
        from ledger import config_reload as _cr
        result = _cr.apply_generation(conn, dispatcher, generation)
        applied = bool(result.get("applied"))
    return {"bridge": get_bridge(conn, bridge_id),
            "generation": generation, "applied": applied,
            "drain": evaluate_drain(conn, bridge_id),
            "already_draining": False,
            "notice": ("已进入 draining：新派单已阻断（门禁+调度双侧），"
                       "在途任务继续用旧 client 跑完。"
                       + ("" if applied else
                          "调度器尚未确认应用（fail closed）：不得视为撤桥"
                          "成功，不得提前吊销 token；可重试发布/应用或等"
                          "恢复钩子。"))}


def retry_drain_publication(conn, bridge_id: str, *, data_root: Path,
                            dispatcher=None) -> dict:
    """draining 状态下重试发布/应用（fail closed 的可恢复半边）。"""
    bridge = get_bridge(conn, bridge_id)
    if bridge is None or bridge["status"] != "draining":
        raise BridgeRegistryError(
            f"桥 {bridge_id} 不在 draining（无法重试撤桥发布）")
    pub = publish_pending_generations(conn, data_root=data_root)
    applied = None
    pending = pending_reloads(conn)
    if dispatcher is not None and pending:
        from ledger import config_reload as _cr
        result = _cr.apply_generation(
            conn, dispatcher, pending[-1]["generation"])
        applied = bool(result.get("applied"))
    return {"published": pub, "applied": applied,
            "drain": evaluate_drain(conn, bridge_id)}


def finalize_retire(conn, bridge_id: str, *, reason: str,
                    actor: str = "admin") -> dict:
    """draining/disabled→retired：正式退役（drain 完成判定 fail closed）。

    - draining：六项判定全过才放行；任何一项不过即拒绝并列出 blockers；
    - disabled：本就不接新派单且无在途语义，允许直接退役（记录原因）；
    - 记 retired_at + retirement_reason；retired 记录永久保留审计，
      bridge_id 永不复用；token 吊销在此之后由管理台显式触发（不在本
      函数内自动吊销——吊销=远端鉴权拒绝，需桥侧配合）。
    """
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    if bridge["status"] == "retired":
        return {"bridge": bridge, "already_retired": True}
    if not reason or not str(reason).strip():
        raise BridgeRegistryError("retirement_reason 必填（审计要求）")
    drain_report = None
    if bridge["status"] == "draining":
        drain_report = evaluate_drain(conn, bridge_id)
        if not drain_report["complete"]:
            raise BridgeRegistryError(
                "drain 未完成，禁止退役（fail closed）: blockers="
                + ",".join(drain_report["blockers"]))
    elif bridge["status"] != "disabled":
        raise IllegalBridgeTransition(
            f"桥 {bridge_id}: {bridge['status']} → retired 非法"
            f"（先走 draining 完成判定，或 disabled 直退）")
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        now = _now()
        conn.execute(
            "UPDATE bridge_registry SET status='retired', retired_at=?,"
            " retirement_reason=?, updated_at=? WHERE bridge_id=?",
            (now, str(reason).strip(), now, bridge_id))
        generation = bump_generation(
            conn, actor=actor,
            payload={"op": "retire", "bridge_id": bridge_id,
                     "reason": str(reason).strip()})
        _write_lifecycle_event(
            conn, bridge_id, "bridge_admin.retired",
            {"reason": str(reason).strip(), "generation": generation,
             "from_status": bridge["status"]}, actor=actor)
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    return {"bridge": get_bridge(conn, bridge_id), "generation": generation,
            "already_retired": False, "drain": drain_report}


def force_isolate(conn, bridge_id: str, *, confirmed: bool,
                  data_root: Path, dispatcher=None,
                  actor: str = "admin", reason: str = "") -> dict:
    """人工强制隔离（draining 的暴力入口）：可能中断在途任务。

    铁律：必须二次确认（confirmed=True），否则拒绝；确认语义=操作者已
    知晓「该桥在途任务可能中断」。隔离后状态=draining（新派单立即阻断），
    在途任务由人工/恢复链收尾；随后仍走 evaluate_drain→finalize_retire。
    """
    if not confirmed:
        raise BridgeRegistryError(
            "强制隔离需二次确认（confirmed=true）：该操作可能中断该桥全部"
            "在途任务")
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    if bridge["status"] == "retired":
        raise BridgeRegistryError(f"桥 {bridge_id} 已 retired")
    inflight = _inflight_attempts(conn, bridge_id)
    if bridge["status"] in ("active",):
        result = start_drain(conn, bridge_id, data_root=data_root,
                             dispatcher=dispatcher, actor=actor,
                             reason=reason or "force_isolate")
    elif bridge["status"] == "draining":
        result = {"bridge": bridge, "already_draining": True,
                  "applied": None, "generation": None,
                  "drain": evaluate_drain(conn, bridge_id)}
    else:
        raise IllegalBridgeTransition(
            f"桥 {bridge_id}: {bridge['status']} 不支持强制隔离"
            f"（仅 active/draining）")
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        _write_lifecycle_event(
            conn, bridge_id, "bridge_admin.force_isolated",
            {"reason": reason, "confirmed": True,
             "inflight_at_isolation": len(inflight),
             "inflight_attempt_ids": [a["attempt_id"] for a in inflight],
             "may_interrupt_inflight": True}, actor=actor)
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    result["force_isolated"] = True
    result["may_interrupt_inflight"] = True
    result["inflight_at_isolation"] = len(inflight)
    return result


def reactivate_bridge(conn, bridge_id: str, *, reason: str,
                      actor: str = "admin") -> dict:
    """retired→disabled 显式重新激活流程（审计留痕；bridge_id 不复用给新桥）。

    语义：同一物理桥重新上线=恢复原注册记录（不是新注册）；激活后落
    disabled，需重新走 G 链验收（disabled→registered→validating→active）
    才可调度。退役审计字段（retired_at/retirement_reason）保留不清空，
    激活事件另记 lifecycle 事件。
    """
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    if bridge["status"] != "retired":
        raise IllegalBridgeTransition(
            f"桥 {bridge_id}: {bridge['status']} → 重新激活 非法"
            f"（仅 retired 可重新激活）")
    if not reason or not str(reason).strip():
        raise BridgeRegistryError("重新激活 reason 必填（审计要求）")
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        now = _now()
        conn.execute(
            "UPDATE bridge_registry SET status='disabled', updated_at=?"
            " WHERE bridge_id=?", (now, bridge_id))
        generation = bump_generation(
            conn, actor=actor,
            payload={"op": "reactivate", "bridge_id": bridge_id,
                     "reason": str(reason).strip()})
        _write_lifecycle_event(
            conn, bridge_id, "bridge_admin.reactivated",
            {"reason": str(reason).strip(), "generation": generation,
             "prior_retired_at": bridge.get("retired_at"),
             "prior_retirement_reason": bridge.get("retirement_reason")},
            actor=actor)
        if own_tx:
            conn.execute("COMMIT")
    except BaseException:
        if own_tx:
            conn.execute("ROLLBACK")
        raise
    return {"bridge": get_bridge(conn, bridge_id), "generation": generation,
            "notice": "已重新激活为 disabled；需重新走 G 链验收后才可调度"
                      "（bridge_id 未复用给新桥，原注册记录恢复）。"}


# ---------- token 版本化 ----------
TOKEN_VERSION_RE = re.compile(r"^(?P<stem>.+)-v(?P<version>\d+)\.token$")


def token_version_path(token_dir: Path, bridge_id: str, version: int) -> Path:
    """版本化 token 路径规范：tokens/<bridge_id>-v<N>.token。"""
    safe = bridge_id.replace("/", "_")
    return Path(token_dir) / f"{safe}-v{int(version)}.token"


def latest_token_version(token_dir: Path, bridge_id: str) -> int:
    """扫描 tokens/ 目录得到该桥最新版本号（无版本化文件→0）。"""
    token_dir = Path(token_dir)
    safe = bridge_id.replace("/", "_")
    latest = 0
    if not token_dir.is_dir():
        return 0
    for entry in token_dir.iterdir():
        m = TOKEN_VERSION_RE.match(entry.name)
        if m and m.group("stem") == safe:
            latest = max(latest, int(m.group("version")))
    return latest


def issue_token_version(conn, bridge_id: str, *, token_dir: Path,
                        token: str, make_current: bool = True,
                        actor: str = "admin") -> dict:
    """签发 v<N+1> token 文件（0o600 原子写）。

    make_current=True（轮换）：把 Registry.token_file 指向新版——此后新
    派单/新配置引用 v<N+1>；旧任务持有的旧版 client 继续用旧版至 drain
    完成（在跑 attempt 引用旧 client 实例，token 轮换不触碰）。
    make_current=False（预签发）：只落文件不改引用。
    本函数绝不吊销旧版——吊销=远端鉴权拒绝，由 revoke_token_version 在
    drain 完成后显式执行。
    """
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    if bridge["status"] == "retired":
        raise BridgeRegistryError(
            f"桥 {bridge_id} 已 retired，禁止签发新 token（如重新装机请走"
            f" reactivate_bridge 或新 registration）")
    token = str(token or "").strip()
    if not token or len(token) > 512 or any(c in token for c in "\r\n\x00"):
        raise BridgeRegistryError("token 须为非空单行字符串（≤512 字符）")
    version = latest_token_version(token_dir, bridge_id) + 1
    path = token_version_path(token_dir, bridge_id, version)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".token-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    old_ref = bridge.get("token_file") or ""
    if make_current:
        own_tx = not conn.in_transaction
        if own_tx:
            conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE bridge_registry SET token_file=?, updated_at=?"
                " WHERE bridge_id=?",
                (str(path), _now(), bridge_id))
            bump_generation(conn, actor=actor,
                            payload={"op": "token_rotate",
                                     "bridge_id": bridge_id,
                                     "version": version})
            _write_lifecycle_event(
                conn, bridge_id, "bridge_admin.token_rotated",
                {"version": version, "token_file": str(path),
                 "previous_token_file": old_ref}, actor=actor)
            if own_tx:
                conn.execute("COMMIT")
        except BaseException:
            if own_tx:
                conn.execute("ROLLBACK")
            raise
    return {"bridge_id": bridge_id, "version": version,
            "token_file": str(path), "previous_token_file": old_ref,
            "make_current": make_current,
            "notice": ("已签发 v%d 并切换 Registry 引用；旧版在 drain 完成"
                       "前保持有效（旧任务继续用旧版），drain 完成后调"
                       " revoke_token_version 做远端吊销。" % version
                       if make_current else
                       "已预签发 v%d（未切换引用）。" % version)}


def revoke_token_version(conn, bridge_id: str, version: int, *,
                         token_dir: Path, remote_revoker=None,
                         local_remove: bool = True,
                         actor: str = "admin") -> dict:
    """吊销指定版本 token：吊销=远端鉴权拒绝（桥侧 token 失效）。

    铁律（fail closed）：
    - 该桥必须已 retired（drain 完成判定全过），否则拒绝——旧任务可能仍
      在用旧版，提前吊销=中断在途；
    - remote_revoker 不可达/失败 → 吊销失败，绝不只删本地文件冒充吊销
      （本地文件删除只是清扫，remote_revoked=False 时明示未完成）；
    - remote_revoker 缺省（桥侧暂未提供吊销 API 的部署）：明示
      remote_revoked=False + manual_required，管理台不得显示吊销成功。
    """
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    if bridge["status"] != "retired":
        raise BridgeRegistryError(
            f"桥 {bridge_id} 状态 {bridge['status']}：token 吊销只在 retired"
            f"（drain 完成）后允许——提前吊销会中断在途任务（fail closed）")
    path = token_version_path(token_dir, bridge_id, version)
    remote_revoked = False
    remote_detail = "未配置桥侧吊销通道（manual_required）"
    if remote_revoker is not None:
        try:
            remote_revoker(bridge, version, path)
            remote_revoked = True
            remote_detail = "桥侧已拒绝该版本 token（远端鉴权失效）"
        except Exception as exc:
            raise BridgeRegistryError(
                f"远端吊销失败（{type(exc).__name__}: {exc}）——吊销未完成，"
                f"本地文件保留；绝不只删本地文件冒充吊销") from exc
    removed = False
    if local_remove and remote_revoked and path.exists():
        try:
            path.unlink()
            removed = True
        except OSError:
            removed = False
    _write_lifecycle_event(
        conn, bridge_id, "bridge_admin.token_revoked",
        {"version": int(version), "token_file": str(path),
         "remote_revoked": remote_revoked, "remote_detail": remote_detail,
         "local_file_removed": removed}, actor=actor)
    conn.commit()
    return {"bridge_id": bridge_id, "version": int(version),
            "remote_revoked": remote_revoked, "remote_detail": remote_detail,
            "local_file_removed": removed,
            "manual_required": not remote_revoked,
            "notice": ("吊销完成：远端鉴权已拒绝该版本。" if remote_revoked
                       else "远端吊销未完成：请在桥侧吊销该版本 token（吊销="
                            "远端鉴权拒绝，不是只删本地文件）。")}


def lifecycle_view(conn, bridge_id: str, *, client=None) -> dict:
    """管理台生命周期投影：状态 + drain 进度 + 可执行动作。"""
    bridge = get_bridge(conn, bridge_id)
    if bridge is None:
        raise BridgeRegistryError(f"桥不存在: {bridge_id}")
    status = bridge["status"]
    actions: list[str] = []
    if status == "active":
        actions = ["drain", "disable", "force_isolate"]
    elif status == "draining":
        actions = ["retry_publication", "force_isolate", "disable",
                   "retire（drain 完成后）"]
    elif status == "disabled":
        actions = ["registered（重新启用走 G 链）", "retire"]
    elif status == "retired":
        actions = ["reactivate（显式重新激活）", "revoke_token"]
    view = {"bridge": bridge, "status": status, "actions": actions,
            "retired_at": bridge.get("retired_at"),
            "retirement_reason": bridge.get("retirement_reason")}
    if status == "draining":
        try:
            view["drain"] = evaluate_drain(conn, bridge_id, client=client)
        except Exception as exc:
            view["drain"] = {"complete": False,
                             "error": f"{type(exc).__name__}: {exc}"}
    return view
