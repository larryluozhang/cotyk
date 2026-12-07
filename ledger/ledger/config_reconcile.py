"""配置对账（CONFIG-DRIFT，2026-11-29 双幽灵实证）：三类配置漂移自动发现。

背景实证（两起同型事故，均靠用户肉眼发现）：
- realm 幽灵：data/realms/family/ 手工建库（task-ledger.db 存在）但
  realms.json 未登记 → realm_db router is_registered=False → 管理台
  realm 下拉只见 default，"东西存在但界面看不见"；
- 桥幽灵：146:9101 codex 桥实际在跑、resource_registry valid_pairs 含
  [146,codex]，但 runner.json bridges 漏配 "146:codex" → 调度器/
  管理台 available-hosts 都没有该路由。

设计（只发现+指引，绝不自动登记——realm 注册涉及迁移与 token，runner.json
写入有桥管理台专属通道，均必须人工确认）：
- 三类漂移检测，产 config_drift 卡：
  1. realm_ghost（medium）：data/realms/*/task-ledger.db 存在但
     realm_db router 索引（realms.json）未登记；
  2. bridge_missing_in_runner（medium）：resource_registry valid_pairs
     逐对经 bridge_admin.route_for 语义比对 runner.json bridges 键，
     有 pair 无 runner 条目（detail 含建议条目模板）；反向
     bridge_missing_in_registry（low）；
  3. bridge_unhealthy（low）：runner.json 全桥 healthz/ping 探测
     （3s 超时），连续 N 次（跨对账周期，默认 3）不可达才出卡；
- 去重与自核销：漂移项持久化在 config_drift_cards 表（每 realm 库
  自持，migrate_up 幂等建表）。同一漂移项（kind+主体）已有未决卡不
  重复刷（更新 detail/last_seen 即可）；漂移消失（本轮未检出）自动
  核销（status=resolved，inbox 投影只出未决卡，自然消卡）；
- 调用时机：runner 启动时跑一次 + tick 内挂低频钩子（默认每 24h，
  绝不每 20s 都跑）；API inbox 只读投影（无副作用）。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ledger.realm_db import DB_FILENAME, REGISTRY_FILENAME, validate_realm_id

# ---------- 常量 ----------
KIND_REALM_GHOST = "realm_ghost"
KIND_BRIDGE_MISSING_IN_RUNNER = "bridge_missing_in_runner"
KIND_BRIDGE_MISSING_IN_REGISTRY = "bridge_missing_in_registry"
KIND_BRIDGE_UNHEALTHY = "bridge_unhealthy"

SEVERITY = {
    KIND_REALM_GHOST: "medium",
    KIND_BRIDGE_MISSING_IN_RUNNER: "medium",
    KIND_BRIDGE_MISSING_IN_REGISTRY: "low",
    KIND_BRIDGE_UNHEALTHY: "low",
}
# BRIDGE-REG-P1 新增：派生文件 vs Registry 漂移（severity 与同类对齐）
SEVERITY.update({
    "derived_runner_stale": "medium",
    "derived_registry_stale": "medium",
    "derived_not_managed": "low",
})

# 桥连续不可达次数阈值（跨对账周期；默认 3，env 可调）
UNHEALTHY_THRESHOLD = max(1, int(os.environ.get(
    "CONFIG_RECONCILE_UNHEALTHY_THRESHOLD", "3")))
# 对账周期（秒）：默认每日一次；runner 启动时另跑一次
RECONCILE_INTERVAL_S = float(os.environ.get(
    "CONFIG_RECONCILE_INTERVAL_S", str(24 * 3600)))
# healthz 探测超时（秒）
HEALTHZ_TIMEOUT_S = float(os.environ.get("CONFIG_RECONCILE_HEALTHZ_TIMEOUT_S",
                                         "3"))

DDL = """
CREATE TABLE IF NOT EXISTS config_drift_cards (
  card_id      TEXT PRIMARY KEY,          -- drift:<kind>:<subject>
  kind         TEXT NOT NULL,
  subject      TEXT NOT NULL,             -- realm_id / route / pair
  severity     TEXT NOT NULL,
  detail       TEXT NOT NULL DEFAULT '',
  suggested_action TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved')),
  fail_count   INTEGER NOT NULL DEFAULT 0,  -- 桥健康连续失败计数（其他 kind 恒 0）
  first_seen_at TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  resolved_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_config_drift_status
  ON config_drift_cards(status, kind);
"""

RECONCILE_VERSION = "config-reconcile-v1"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def migrate_up(conn) -> None:
    """建表（幂等；老库同通道升级）。"""
    conn.executescript(DDL)
    conn.commit()


# ---------- 输入装载（全部只读，绝不写 runner.json/realms.json） ----------
def load_registry_pairs(path: Path) -> list[tuple[str, str]]:
    """resource_registry.json valid_pairs → [(host, backend), ...]。"""
    try:
        registry = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return []
    pairs = []
    for p in registry.get("valid_pairs") or []:
        if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] and p[1]:
            pairs.append((str(p[0]), str(p[1])))
    return pairs


def load_runner_bridges(path: Path) -> dict:
    """runner.json bridges 段（只读；缺失/损坏返回 {}——对账不崩主链路）。"""
    try:
        cfg = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    bridges = cfg.get("bridges")
    return bridges if isinstance(bridges, dict) else {}


def runner_routes(bridges_cfg: dict) -> dict[str, str]:
    """runner.json bridges 键 → {route(host:backend): config_key}。

    经 bridge_admin.route_for 语义归一（裸 host 键 = host 默认 claude），
    与调度器/管理台 available-hosts 同一口径。
    """
    from ledger.bridge_admin import route_for
    routes = {}
    for key in bridges_cfg.keys():
        try:
            routes[route_for(str(key))] = str(key)
        except Exception:
            continue
    return routes


def ghost_realms(data_root: Path) -> list[str]:
    """realm 幽灵：data/realms/<name>/task-ledger.db 存在但 realms.json 未登记。"""
    data_root = Path(data_root)
    realms_root = data_root / "realms"
    if not realms_root.is_dir():
        return []
    registered = set()
    registry_path = realms_root / REGISTRY_FILENAME
    try:
        registry = json.loads(registry_path.read_text())
        registered = set((registry.get("realms") or {}).keys())
    except (OSError, json.JSONDecodeError):
        registered = set()      # 索引缺失/损坏：凡有库目录皆幽灵
    ghosts = []
    for child in sorted(realms_root.iterdir()):
        if not child.is_dir():
            continue
        name = child.name
        try:
            validate_realm_id(name)
        except Exception:
            continue            # 非法目录名不归本机制管（人工清理）
        if not (child / DB_FILENAME).exists():
            continue
        if name not in registered:
            ghosts.append(name)
    return ghosts


def missing_runner_routes(pairs: list[tuple[str, str]],
                          routes: dict[str, str]) -> list[str]:
    """有 valid_pair 无 runner 条目（经 route_for 语义比对）。"""
    out = []
    for host, backend in pairs:
        route = f"{host}:{backend}"
        if route not in routes:
            out.append(route)
    return sorted(set(out))


def stale_registry_pairs(pairs: list[tuple[str, str]],
                         routes: dict[str, str]) -> list[str]:
    """反向漂移：runner.json 有路由但 valid_pairs 无对应 pair（low）。"""
    pair_routes = {f"{h}:{b}" for h, b in pairs}
    return sorted(r for r in routes if r not in pair_routes)


# ---------- 桥健康探测 ----------
def probe_bridge(base: str, timeout: float = HEALTHZ_TIMEOUT_S) -> tuple[bool, str]:
    """healthz/ping 探测（3s 默认超时）。返回 (ok, last_error)。

    依次试 <base>/healthz、/health（桥/服务端健康端点命名未统一）；
    都 404 回落 ping 语义（GET /api/v1/sessions?page_size=1，任何 HTTP
    响应都算进程活着——与 BridgeClient.ping 同一判定口径）。
    """
    base = (base or "").rstrip("/")
    if not base:
        return False, "empty base url"
    saw_404 = False
    for path in ("/healthz", "/health"):
        try:
            req = urllib.request.Request(base + path, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return (200 <= resp.status < 500), ""
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                saw_404 = True
                continue
            return True, ""     # 桥活着并应答（401/403/500 也算进程就绪）
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
    if not saw_404:
        return False, "unreachable"
    # 两端点均 404：老桥无健康端点，回落 ping 语义
    try:
        req = urllib.request.Request(base + "/api/v1/sessions?page_size=1",
                                     method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200, ""
    except urllib.error.HTTPError:
        return True, ""          # HTTP 错误响应 = 进程活着
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------- 建议动作（卡片直接可照抄执行） ----------
def _realm_ghost_action(name: str) -> str:
    return (f"若为既有合法 realm：realms.json 补 "
            f'{{"{name}":{{"realm_epoch":1}}}} 后重跑 provision_realm 幂等补全'
            f"（python3 -c \"from ledger.realm_db import RealmDatabaseRouter;"
            f" from ledger.realm_provision import provision_realm;"
            f" provision_realm(RealmDatabaseRouter('data'), '{name}')\"）；"
            f"若确为残留请先归档（mv data/realms/{name} data/backups/）")


def _missing_runner_action(route: str) -> str:
    host, _, backend = route.partition(":")
    return ("runner.json bridges 补条目（管理台保存或手工编辑后调度器下 tick "
            f"热加载生效）：\"{route}\": {{\"base\": \"http://<{host}>:<port>\", "
            f"\"token_file\": \"data/bridge-{host}.token\"}}")


def _stale_registry_action(route: str) -> str:
    return (f"resource_registry.json valid_pairs 补 [\"{route.partition(':')[0]}\", "
            f"\"{route.partition(':')[2]}\"]；若该桥已下线则从 runner.json 移除条目")


def _unhealthy_action(route: str, base: str, last_error: str) -> str:
    return (f"检查桥进程与网络（{base}）：ssh 到目标机 systemctl status "
            f"*-bridge / launchctl list | grep bridge；最后错误: {last_error}")


# ---------- 持久化：去重 + 自核销 ----------
def _card_id(kind: str, subject: str) -> str:
    return f"drift:{kind}:{subject}"


def _upsert_drift(conn, kind: str, subject: str, detail: str,
                  suggested_action: str, now: str,
                  fail_count: int = 0) -> dict:
    """同一漂移项（kind+subject）未决卡不重复刷：更新 detail/last_seen。"""
    cid = _card_id(kind, subject)
    row = conn.execute(
        "SELECT status FROM config_drift_cards WHERE card_id=?",
        (cid,)).fetchone()
    if row and row["status"] == "open":
        conn.execute(
            "UPDATE config_drift_cards SET detail=?, suggested_action=?,"
            " severity=?, last_seen_at=?, fail_count=? WHERE card_id=?",
            (detail, suggested_action, SEVERITY[kind], now, fail_count, cid))
        return {"card_id": cid, "kind": kind, "drift_kind": kind,
                "subject": subject, "severity": SEVERITY[kind],
                "detail": detail, "suggested_action": suggested_action,
                "reopened": False}
    conn.execute(
        "INSERT INTO config_drift_cards (card_id, kind, subject, severity,"
        " detail, suggested_action, status, fail_count, first_seen_at,"
        " last_seen_at) VALUES (?,?,?,?,?,?, 'open', ?, ?, ?)"
        " ON CONFLICT(card_id) DO UPDATE SET status='open', detail=excluded.detail,"
        " suggested_action=excluded.suggested_action, severity=excluded.severity,"
        " fail_count=excluded.fail_count, last_seen_at=excluded.last_seen_at,"
        " resolved_at=NULL",
        (cid, kind, subject, SEVERITY[kind], detail, suggested_action,
         fail_count, now, now))
    return {"card_id": cid, "kind": kind, "drift_kind": kind,
            "subject": subject, "severity": SEVERITY[kind],
            "detail": detail, "suggested_action": suggested_action,
            "reopened": True}


def _resolve_absent(conn, active_ids: set[str], now: str) -> list[str]:
    """漂移消失自动核销：本轮未检出的未决卡 → resolved。返回核销的 card_id。"""
    rows = conn.execute(
        "SELECT card_id FROM config_drift_cards WHERE status='open'").fetchall()
    resolved = []
    for r in rows:
        cid = r["card_id"]
        if cid in active_ids:
            continue
        conn.execute(
            "UPDATE config_drift_cards SET status='resolved', resolved_at=?"
            " WHERE card_id=?", (now, cid))
        resolved.append(cid)
    return resolved


# ---------- 主对账例程 ----------
def reconcile(conn, *, data_root: Path, runner_cfg_path: Path,
              registry_path: Path,
              probe: bool = True,
              unhealthy_threshold: int = UNHEALTHY_THRESHOLD,
              now: str | None = None) -> dict:
    """配置对账主例程：三类漂移检测 + 产卡/去重/自核销。

    conn：当前 realm 账本连接（config_drift_cards 表所在库；表不存在时
    自动 migrate_up）。返回 {"cards": [...], "resolved": [...],
    "drift_count": n}。只读 runner.json/realms.json/resource_registry.json，
    绝不写任何配置文件。
    """
    migrate_up(conn)
    now = now or _now()
    data_root = Path(data_root)
    active: set[str] = set()
    cards = []

    # 1. realm 幽灵
    for name in ghost_realms(data_root):
        detail = (f"data/realms/{name}/{DB_FILENAME} 存在但 realms.json 未登记"
                  f"（realm_db router is_registered('{name}')=False →"
                  f" 管理台 realm 下拉不可见）")
        c = _upsert_drift(conn, KIND_REALM_GHOST, name, detail,
                          _realm_ghost_action(name), now)
        active.add(c["card_id"])
        cards.append(c)

    # 2. registry↔runner 桥漂移
    bridges_cfg = load_runner_bridges(runner_cfg_path)
    routes = runner_routes(bridges_cfg)
    pairs = load_registry_pairs(registry_path)
    for route in missing_runner_routes(pairs, routes):
        detail = (f"resource_registry valid_pairs 含 {route} 但 runner.json "
                  f"bridges 无条目（调度器/管理台 available-hosts 均无该路由）")
        c = _upsert_drift(conn, KIND_BRIDGE_MISSING_IN_RUNNER, route,
                          detail, _missing_runner_action(route), now)
        active.add(c["card_id"])
        cards.append(c)
    for route in stale_registry_pairs(pairs, routes):
        detail = (f"runner.json bridges 含 {route} 但 resource_registry "
                  f"valid_pairs 无对应 pair（计划门禁将拒该路由派单）")
        c = _upsert_drift(conn, KIND_BRIDGE_MISSING_IN_REGISTRY, route,
                          detail, _stale_registry_action(route), now)
        active.add(c["card_id"])
        cards.append(c)

    # 3. 桥健康：连续 N 次不可达才产卡（fail_count 跨对账周期持久化）
    if probe:
        for route, key in sorted(routes.items()):
            entry = bridges_cfg.get(key) or {}
            base = entry.get("base") or ""
            ok, last_error = probe_bridge(base)
            cid = _card_id(KIND_BRIDGE_UNHEALTHY, route)
            if ok:
                # 可达：清零计数（未决卡由 _resolve_absent 统一核销）
                conn.execute(
                    "UPDATE config_drift_cards SET fail_count=0,"
                    " last_seen_at=? WHERE card_id=?", (now, cid))
                continue
            row = conn.execute(
                "SELECT fail_count FROM config_drift_cards WHERE card_id=?",
                (cid,)).fetchone()
            fail_count = (row["fail_count"] if row else 0) + 1
            if fail_count >= unhealthy_threshold:
                detail = (f"桥 {route}（{base}）连续 {fail_count} 次对账不可达"
                          f"（阈值 {unhealthy_threshold}；最后错误: {last_error}）")
                c = _upsert_drift(conn, KIND_BRIDGE_UNHEALTHY, route, detail,
                                  _unhealthy_action(route, base, last_error),
                                  now, fail_count=fail_count)
                active.add(c["card_id"])
                cards.append(c)
            else:
                # 未达阈值：只记数不产卡（既有未决卡仍活跃，防核销抖动）
                if row:
                    conn.execute(
                        "UPDATE config_drift_cards SET fail_count=?,"
                        " last_seen_at=? WHERE card_id=?",
                        (fail_count, now, cid))
                else:
                    conn.execute(
                        "INSERT INTO config_drift_cards (card_id, kind,"
                        " subject, severity, detail, suggested_action,"
                        " status, fail_count, first_seen_at, last_seen_at)"
                        " VALUES (?,?,?,?,?, '', 'open', ?, ?, ?)",
                        (cid, KIND_BRIDGE_UNHEALTHY, route,
                         SEVERITY[KIND_BRIDGE_UNHEALTHY],
                         f"桥 {route} 第 {fail_count} 次不可达（未达阈值）",
                         fail_count, now, now))
                # 未达阈值但已有未决卡：保持活跃不核销
                if row:
                    active.add(cid)


    # 4. BRIDGE-REG-P1：派生文件 vs Registry 比对（原有检测保留，新增本类）
    #    Registry 有在册桥才启用——未迁移部署不误报
    try:
        from ledger import bridge_registry as _br
        if _br._table_exists(conn, "bridge_registry"):
            for d in _br.diff_derived_views(
                    conn, runner_path=runner_cfg_path,
                    registry_path=registry_path):
                c = _upsert_drift(conn, d["kind"], d["subject"], d["detail"],
                                  d["suggested_action"], now)
                active.add(c["card_id"])
                cards.append(c)
    except Exception as exc:
        # 对账自身故障不炸主链路（与既有的 probe 异常纪律一致）
        print(f"[config-reconcile] derived-vs-registry check error:"
              f" {type(exc).__name__}: {exc}", flush=True)

    resolved = _resolve_absent(conn, active, now)
    conn.commit()
    return {"cards": cards, "resolved": resolved,
            "drift_count": len(cards), "version": RECONCILE_VERSION}


# ---------- inbox 投影（api 只读；未决卡出列） ----------
def inbox_config_drift_cards(conn) -> list[dict]:
    """config_drift 未决卡投影（kind=config_drift；detail/suggested_action
    直接可照抄执行）。表不存在时静默跳过（老库未跑对账前无该表）。"""
    try:
        rows = conn.execute(
            "SELECT card_id, kind AS drift_kind, subject, severity, detail,"
            " suggested_action, first_seen_at, last_seen_at"
            " FROM config_drift_cards WHERE status='open'"
            " ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1"
            " ELSE 2 END, last_seen_at").fetchall()
    except Exception:
        return []
    cards = []
    for r in rows:
        cards.append({
            "kind": "config_drift",
            "severity": r["severity"],
            "drift_kind": r["drift_kind"],
            "subject": r["subject"],
            "detail": r["detail"],
            "suggested_action": r["suggested_action"],
            "first_seen_at": r["first_seen_at"],
            "last_seen_at": r["last_seen_at"],
        })
    return cards


# ---------- runner 低频钩子 ----------
class ConfigReconcileHook:
    """runner 启动一次 + tick 内节流（默认每日一次）的低频钩子。

    tick 每 20s 一次，对账绝不随 tick 高频跑——reconcile() 内桥 healthz
    探测是网络 IO，高频跑既慢又放大告警面。启动时立即跑一次（scheduler
    up 即对账），之后按 RECONCILE_INTERVAL_S（默认 24h）节流。
    """

    def __init__(self, *, interval_s: float = RECONCILE_INTERVAL_S,
                 notify=None):
        self.interval_s = interval_s
        self.notify = notify or (lambda text: None)
        self._last_run_mono: float | None = None

    def due(self, now_mono: float) -> bool:
        return (self._last_run_mono is None
                or now_mono - self._last_run_mono >= self.interval_s)

    def maybe_run(self, conn, *, data_root: Path, runner_cfg_path: Path,
                  registry_path: Path, now_mono: float) -> dict | None:
        """到点则跑对账并返回结果；未到点返回 None。异常隔离不炸 tick。"""
        if not self.due(now_mono):
            return None
        self._last_run_mono = now_mono
        try:
            result = reconcile(
                conn, data_root=data_root, runner_cfg_path=runner_cfg_path,
                registry_path=registry_path)
        except Exception as exc:
            print(f"[config-reconcile] error: {type(exc).__name__}: {exc}",
                  flush=True)
            return None
        if result["drift_count"] or result["resolved"]:
            kinds = sorted({c["drift_kind"] for c in result["cards"]})
            text = (f"[config-reconcile] 配置漂移 {result['drift_count']} 项"
                    f"（{', '.join(kinds) or '无'}），自动核销 "
                    f"{len(result['resolved'])} 项——详见 inbox config_drift 卡")
            print(text, flush=True)
            try:
                self.notify(text)
            except Exception:
                pass
        return result
