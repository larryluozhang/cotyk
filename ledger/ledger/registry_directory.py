"""注册表目录访问（realm 绑定服务凭证，ADR-REALM-v1 §7-4 T4）。

背景（2026-12-14 实证）：
- 注册表 GET /api/v1/realms/{realm}/bridges 要求 realm 绑定 service
  credential（`registry/app.py:132-134`，来源 REGISTRY_REALM_TOKENS 或
  REGISTRY_MEMBER_TOKEN）；但 cotyk-registry.service 此前没有 EnvironmentFile，
  一枚凭证都没配 → 任何调用方 401 "service credential required"。
- 账本侧两处调用（admin_api.registry_bridges 主机目录代理 /
  bridge_admin._default_online_check 装桥上线判定）都是裸 urlopen，不带
  Authorization → 即便注册表配了凭证也仍是 401。
- realm 键不一致：账本 default realm 的 realm_state 是 M0 冻结 UUID
  `realm-6b1f...`，而注册表内已注册的桥全挂在字面 "default" 下——不归一的
  话，凭证接对了也只能拿到空目录（还会把新装的桥注册成第二个 realm）。

本模块是账本侧访问注册表目录的唯一入口：realm 归一 + 凭证读取 + 带 Bearer
请求。地址仍走 LEDGER_REGISTRY_URL（部署注入）。
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

DEFAULT_REGISTRY_URL = "http://localhost:9400"


def registry_url() -> str:
    return os.environ.get("LEDGER_REGISTRY_URL", DEFAULT_REGISTRY_URL)


def normalize_realm(realm_id: str) -> str:
    """账本 realm 键 → 注册表 realm 键。

    default realm 的 realm_state 真源是 UUID，注册表侧统一用字面 "default"
    （与 bridge_registry.realm_id 的 'default' 口径一致，见 dispatch._task_realm_id）。
    """
    from ledger import auth as _la
    if not realm_id or realm_id == _la.DEFAULT_REALM_ID:
        return "default"
    return realm_id


def service_token(realm: str | None = None) -> str | None:
    """取 realm 绑定服务凭证。

    优先级：
    1. LEDGER_REGISTRY_TOKEN（部署注入的单 realm 服务 token）；
    2. REGISTRY_REALM_TOKENS JSON（与注册表同源；按 realm 键取，另接受
       'default' 作为 default realm 的别名）。
    """
    token = (os.environ.get("LEDGER_REGISTRY_TOKEN") or "").strip()
    if token:
        return token
    raw = os.environ.get("REGISTRY_REALM_TOKENS", "")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    if realm:
        value = parsed.get(realm)
        if value:
            return str(value)
        if realm == "default":
            from ledger import auth as _la
            value = parsed.get(_la.DEFAULT_REALM_ID)
            if value:
                return str(value)
    return None


def fetch_directory(realm_id: str, *, timeout: float = 8.0,
                    url: str | None = None) -> dict:
    """GET 注册表目录。返回原响应 dict（含 realm_id/bridges）。

    凭证缺失时不发请求，直接抛 RuntimeError（明确报错，不静默 401）。
    """
    realm = normalize_realm(realm_id)
    base = (url or registry_url()).rstrip("/")
    target = f"{base}/api/v1/realms/{urllib.parse.quote(realm, safe='')}/bridges"
    token = service_token(realm)
    if not token:
        raise RuntimeError(
            "注册表服务凭证未配置：请在账本与注册表服务环境里配置 "
            "LEDGER_REGISTRY_TOKEN / REGISTRY_REALM_TOKENS")
    req = urllib.request.Request(target)
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def fetch_bridges(realm_id: str, *, timeout: float = 8.0,
                  url: str | None = None) -> list[dict]:
    data = fetch_directory(realm_id, timeout=timeout, url=url)
    return list(data.get("bridges") or data.get("items") or [])
