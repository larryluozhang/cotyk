"""RC-07a：验收器 LLM 显式配置面（三级覆盖 + 模型目录 + 成本护栏 + 变更审计）。

RC-07 管路由决策逻辑，本模块管验收器（G1.5 风险审查 / Recovery 分诊 /
G2 评判）的 LLM 配置从哪来、怎么管、怎么审计：

- 三级覆盖：全局默认 → 按 gate（g15_recovery_judge / recovery_triage / g2_judge）
  → 按任务 risk_tier（low/high）。解析优先级：tier > gate > global > 内置默认。
- 存储：verifier_llm_config 表（realm_id 归属 + version 递增，变更插新版本
  不覆盖，可回滚）。
- 变更审计：每次写/清覆盖都写 events（aggregate_type='verifier_config'，
  payload 含新旧值 diff）。
- 消费缓存：resolve 结果 60s 刷新；模型目录 300s 缓存，拉取失败降级上次缓存。
- 内置默认 = 现有行为（无配置行时 complete_for_verifier 直接走
  model_provider.complete_for_purpose，与 RC-07a 之前完全一致）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
import uuid
from typing import Optional

VERIFIER_GATES = ("g15_recovery_judge", "recovery_triage", "g2_judge")
RISK_TIERS = ("low", "high")
SCOPES = ("global", "gate", "tier")

# 消费端解析缓存 TTL 与目录缓存 TTL
RESOLVE_TTL_S = 60
CATALOG_TTL_S = 300

# 内置默认（= 现有行为：G2 llm 评判走 delivery_review 路由）
BUILTIN_DEFAULT = {
    "model_id": None,          # None → 走 model_provider 现有路由
    "gateway_url": None,
    "concurrency_limit": 2,
    "timeout_s": 170,
    "per_call_budget_usd": 0.5,
    "daily_budget_usd": 5.0,
}

_GATE_TO_LEGACY_PURPOSE = {
    "g2_judge": "delivery_review",
    "g15_recovery_judge": "delivery_review",
    "recovery_triage": "plan_review",
}

MIGRATE_SQL = """
CREATE TABLE IF NOT EXISTS verifier_llm_config (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  realm_id           TEXT NOT NULL DEFAULT 'default',
  scope              TEXT NOT NULL CHECK (scope IN ('global','gate','tier')),
  gate               TEXT,
  risk_tier          TEXT CHECK (risk_tier IS NULL OR risk_tier IN ('low','high')),
  model_id           TEXT NOT NULL,
  gateway_url        TEXT,
  concurrency_limit  INTEGER,
  timeout_s          INTEGER,
  per_call_budget_usd REAL,
  daily_budget_usd   REAL,
  version            INTEGER NOT NULL,
  updated_by         TEXT,
  updated_at         TEXT NOT NULL,
  UNIQUE (realm_id, scope, gate, risk_tier, version)
);
CREATE INDEX IF NOT EXISTS idx_verifier_cfg_lookup
  ON verifier_llm_config (realm_id, scope, gate, risk_tier, version);
"""


def migrate_up(conn) -> None:
    conn.executescript(MIGRATE_SQL)
    conn.commit()


def _now_bj() -> str:
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))) \
        .isoformat(timespec="seconds")


def _realm_id() -> str:
    return os.environ.get("LEDGER_REALM") or "default"


def _layer_where(realm_id: str, scope: str, gate: str | None,
                 risk_tier: str | None) -> tuple:
    return ("SELECT * FROM verifier_llm_config WHERE realm_id=? AND scope=?"
            " AND gate IS ? AND risk_tier IS ?"
            " ORDER BY version DESC LIMIT 1",
            (realm_id, scope, gate, risk_tier))


def resolve(conn, gate: str, risk_tier: str | None = None,
            realm_id: str | None = None) -> dict:
    """三级展开解析（不缓存，供 API 精确读）；优先级 tier > gate > global > 内置。"""
    if gate not in VERIFIER_GATES:
        raise ValueError(f"未知验收器 gate: {gate}")
    if risk_tier is not None and risk_tier not in RISK_TIERS:
        raise ValueError(f"未知 risk_tier: {risk_tier}")
    realm = realm_id or _realm_id()
    merged = dict(BUILTIN_DEFAULT)
    merged.update({"gate": gate, "source": "builtin",
                   "version": None, "updated_by": None,
                   "updated_at": None})
    for scope, g, t in (("global", None, None), ("gate", gate, None),
                        ("tier", gate, risk_tier)):
        if scope == "tier" and t is None:
            continue
        sql, params = _layer_where(realm, scope, g, t)
        try:
            row = conn.execute(sql, params).fetchone()
        except sqlite3.OperationalError:
            # 表未迁移（如内存兜底库/旧库）：该层视同无覆盖
            row = None
        if row is None:
            continue
        for k in ("model_id", "gateway_url", "concurrency_limit",
                  "timeout_s", "per_call_budget_usd", "daily_budget_usd"):
            if row[k] is not None:
                merged[k] = row[k]
        merged.update({"source": scope, "version": row["version"],
                       "updated_by": row["updated_by"],
                       "updated_at": row["updated_at"]})
    return merged


_resolve_cache: dict = {}


def _config_version(conn, realm: str, gate: str, risk_tier: str | None):
    """轻量版本指纹：层级或 version 任一变化都穿透缓存。"""
    if conn is None:
        return None
    versions = []
    for scope, g, t in (("global", None, None), ("gate", gate, None),
                        ("tier", gate, risk_tier)):
        if scope == "tier" and t is None:
            continue
        try:
            row = conn.execute(*_layer_where(realm, scope, g, t)).fetchone()
        except sqlite3.OperationalError:
            row = None
        versions.append((scope, None if row is None else row["version"]))
    return tuple(versions)


def resolve_cached(gate: str, risk_tier: str | None = None,
                   conn=None) -> dict:
    """60s 刷新 + version 指纹即时穿透；按数据库身份隔离缓存。"""
    realm = _realm_id()
    key = (realm, gate, risk_tier, id(conn))
    entry = _resolve_cache.get(key)
    now = time.time()
    version = _config_version(conn, realm, gate, risk_tier)
    if entry and now - entry[0] < RESOLVE_TTL_S \
            and entry[2] == version:
        hit = dict(entry[1])
        hit["cache_hit"] = True
        return hit
    opened = False
    try:
        if conn is None:
            from ledger.api import _connect, _db_path
            conn = _connect(_db_path())
            opened = True
        resolved = resolve(conn, gate, risk_tier, realm_id=realm)
    except Exception:
        # 库不可用（如 LEDGER_DB 未设置/库不存在）：回内置默认（=现有行为）
        resolved = resolve(_empty_conn(), gate, risk_tier, realm_id=realm)
    finally:
        if opened and conn is not None:
            conn.close()
    resolved["cache_hit"] = False
    _resolve_cache[key] = (now, resolved, version)
    return resolved


def _empty_conn():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def invalidate_resolve_cache() -> None:
    _resolve_cache.clear()


def _validate_layer_values(model_id: str, gateway_url: str | None,
                           concurrency_limit: int | None, timeout_s: int | None,
                           per_call_budget_usd: float | None,
                           daily_budget_usd: float | None) -> None:
    """配置写入口统一校验；任何非法预算/并发/URL 都不能落库。"""
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("model_id 不能为空")
    if gateway_url is not None:
        from urllib.parse import urlparse
        parsed = urlparse(gateway_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("gateway_url 必须是合法 http(s) URL")
    if concurrency_limit is not None and concurrency_limit < 1:
        raise ValueError("concurrency_limit 必须 >= 1")
    if timeout_s is not None and timeout_s < 1:
        raise ValueError("timeout_s 必须 >= 1")
    for name, value in (("per_call_budget_usd", per_call_budget_usd),
                        ("daily_budget_usd", daily_budget_usd)):
        if value is not None and value < 0:
            raise ValueError(f"{name} 不能为负数")
    if per_call_budget_usd is not None and daily_budget_usd is not None \
            and per_call_budget_usd > daily_budget_usd:
        raise ValueError("per_call_budget_usd 不能大于 daily_budget_usd")


def put_override(conn, scope: str, *, model_id: str,
                 gateway_url: str | None = None,
                 concurrency_limit: int | None = None,
                 timeout_s: int | None = None,
                 per_call_budget_usd: float | None = None,
                 daily_budget_usd: float | None = None,
                 gate: str | None = None, risk_tier: str | None = None,
                 updated_by: str | None = None,
                 realm_id: str | None = None) -> dict:
    """写某层覆盖：插新版本不覆盖（旧版本保留可回滚）。返回 (old, new)。"""
    if scope not in SCOPES:
        raise ValueError(f"非法 scope: {scope}")
    if scope in ("gate", "tier") and gate not in VERIFIER_GATES:
        raise ValueError(f"非法 gate: {gate}")
    if scope == "tier":
        if risk_tier not in RISK_TIERS:
            raise ValueError(f"非法 risk_tier: {risk_tier}")
    else:
        risk_tier = None
    if scope == "global":
        gate = None
    _validate_layer_values(model_id, gateway_url, concurrency_limit, timeout_s,
                           per_call_budget_usd, daily_budget_usd)
    realm = realm_id or _realm_id()
    old_row = conn.execute(*_layer_where(realm, scope, gate, risk_tier)) \
        .fetchone()
    old = _row_to_dict(old_row)
    next_version = (old_row["version"] + 1) if old_row else 1
    new = {
        "scope": scope, "gate": gate, "risk_tier": risk_tier,
        "model_id": model_id, "gateway_url": gateway_url,
        "concurrency_limit": concurrency_limit,
        "timeout_s": timeout_s,
        "per_call_budget_usd": per_call_budget_usd,
        "daily_budget_usd": daily_budget_usd,
        "version": next_version,
        "updated_by": updated_by,
        "updated_at": _now_bj(),
    }
    conn.execute(
        "INSERT INTO verifier_llm_config (realm_id, scope, gate, risk_tier,"
        " model_id, gateway_url, concurrency_limit, timeout_s,"
        " per_call_budget_usd, daily_budget_usd, version, updated_by,"
        " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (realm, scope, gate, risk_tier, model_id, gateway_url,
         concurrency_limit, timeout_s, per_call_budget_usd,
         daily_budget_usd, next_version, updated_by, new["updated_at"]))
    return {"old": old, "new": new}


def clear_override(conn, scope: str, gate: str | None = None,
                   risk_tier: str | None = None,
                   realm_id: str | None = None) -> dict | None:
    """清除某层覆盖（回默认）：删除该层全部版本。返回被删的生效值。"""
    realm = realm_id or _realm_id()
    if scope == "global":
        gate, risk_tier = None, None
    elif scope == "gate":
        risk_tier = None
    old_row = conn.execute(*_layer_where(realm, scope, gate, risk_tier)) \
        .fetchone()
    conn.execute(
        "DELETE FROM verifier_llm_config WHERE realm_id=? AND scope=?"
        " AND gate IS ? AND risk_tier IS ?",
        (realm, scope, gate, risk_tier))
    return _row_to_dict(old_row)


def _row_to_dict(row) -> dict | None:
    if row is None:
        return None
    return {
        "scope": row["scope"], "gate": row["gate"],
        "risk_tier": row["risk_tier"],
        "model_id": row["model_id"], "gateway_url": row["gateway_url"],
        "concurrency_limit": row["concurrency_limit"],
        "timeout_s": row["timeout_s"],
        "per_call_budget_usd": row["per_call_budget_usd"],
        "daily_budget_usd": row["daily_budget_usd"],
        "version": row["version"], "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def write_audit_event(conn, *, layer_id: str, event_type: str,
                      old: dict | None, new: dict | None,
                      actor_id: str | None = None) -> str:
    """变更审计：events 落 diff（aggregate_type='verifier_config'）。"""
    diff = {}
    for k in ("model_id", "gateway_url", "concurrency_limit", "timeout_s",
              "per_call_budget_usd", "daily_budget_usd"):
        old_v = old.get(k) if old else None
        new_v = new.get(k) if new else None
        if old_v != new_v:
            diff[k] = {"old": old_v, "new": new_v}
    now = _now_bj()
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1。
    # event_id 保留既有稳定 ID 语义（evt-verifier-<hex12>，admin_api 引用）。
    from ledger import event_writer as _event_writer
    event_id, _ = _event_writer.insert_event(
        conn, "verifier_config", layer_id, event_type,
        actor_type="human" if actor_id else "system", actor_id=actor_id,
        occurred_at=now, recorded_at=now,
        event_id=f"evt-verifier-{uuid.uuid4().hex[:12]}",
        payload={"diff": diff, "old": old, "new": new})
    return event_id


# ---------- 模型目录（GET /api/v1/admin/models 数据源） ----------

_catalog_cache: dict = {"fetched_at": 0.0, "items": [], "stale": False}


def fetch_model_catalog(gateway_url: str | None = None,
                        force: bool = False) -> dict:
    """从网关拉可用模型清单（300s 缓存）；失败降级上次缓存并标 stale。"""
    now = time.time()
    if not force and now - _catalog_cache["fetched_at"] < CATALOG_TTL_S:
        return {"items": _catalog_cache["items"],
                "cached": True, "stale": False,
                "fetched_at": _catalog_cache["fetched_at"]}
    base = (gateway_url or os.environ.get("UNWALLED_GATEWAY_URL")
            or "http://100.111.255.71:3001").rstrip("/")
    from ledger.model_provider import UnwalledProvider
    try:
        key = UnwalledProvider()._key()
    except Exception:
        key = ""
    cmd = ["curl", "-sS", "-m", "10", f"{base}/v1/models"]
    if key:
        cmd += ["-H", f"Authorization: Bearer {key}"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"curl rc={proc.returncode}")
        data = json.loads(proc.stdout)
        items = [{"id": m.get("id"), "owned_by": m.get("owned_by")}
                 for m in (data.get("data") or []) if m.get("id")]
        _catalog_cache.update({"fetched_at": now, "items": items,
                               "stale": False})
        return {"items": items, "cached": False, "stale": False,
                "fetched_at": now}
    except Exception:
        if _catalog_cache["items"]:
            return {"items": _catalog_cache["items"], "cached": True,
                    "stale": True, "fetched_at": _catalog_cache["fetched_at"]}
        return {"items": [], "cached": False, "stale": True,
                "fetched_at": None}


# ---------- 消费入口 ----------

def complete_for_verifier(gate: str, prompt: str,
                          risk_tier: str | None = None,
                          system: str | None = None):
    """验收器 LLM 统一入口：读 verifier_llm_config（60s 缓存）。

    有显式配置行 → 按 gateway_url + model_id 直调网关；无配置（builtin）
    → 完整回落 model_provider.complete_for_purpose 现有路由（行为不变）。
    """
    cfg = resolve_cached(gate, risk_tier)
    if cfg["source"] == "builtin" or not cfg.get("model_id"):
        from ledger.model_provider import complete_for_purpose
        if system is None:
            return complete_for_purpose(
                _GATE_TO_LEGACY_PURPOSE[gate], prompt)
        return complete_for_purpose(
            _GATE_TO_LEGACY_PURPOSE[gate], prompt, system=system)
    from ledger.model_provider import ModelRequest, UnwalledProvider
    provider = UnwalledProvider(base_url=cfg.get("gateway_url") or None,
                                model=cfg["model_id"])
    request = ModelRequest(
        purpose=_GATE_TO_LEGACY_PURPOSE[gate], prompt=prompt, system=system,
        timeout_s=int(cfg.get("timeout_s") or 170))
    resp = provider.complete(request)
    resp.raw["verifier_config_version"] = cfg.get("version")
    resp.raw["verifier_config_source"] = cfg.get("source")
    return resp
