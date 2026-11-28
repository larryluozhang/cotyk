"""CP-AUTHZ-SRV：设备授权管理服务端（角色/主机清单管理 + 可见主机下发）。

- 聚合各桥 GET /api/v1/devices 为全 fleet 设备表
  （device_id/名称/角色/主机清单/桥/最后活动）；
- PUT 写回对应桥改 role/allowed_hosts；桥缺该端点（HTTP 404/405/501）
  报 "桥未升级"（bridge_not_upgraded, 501）；
- visible-hosts：设备 allowed_hosts 非空直接下发；为空按角色默认矩阵
  （viewer=只读车道清单可配，operator=全部工作车道，owner=全量）。
  默认表可用 runner.json 顶层 device_role_matrix 覆盖（值为主机
  route 清单或 "*"，以及保留字 work_lanes / read_only_lanes）；
- 每次授权变更写 events（aggregate_type='device_auth'，含操作者与
  新旧值）。角色/设备不识别时默认空清单，绝不隐式扩大可见范围。
"""
from __future__ import annotations

import urllib.error
from datetime import datetime, timezone

from ledger import bridge_admin as _ba
from ledger.observability import write_event

# 角色默认矩阵（代码内兜底；runner.json device_role_matrix 可覆盖）。
# "*" = 全量已配置桥；"work_lanes" = 全部工作车道（已配置桥 route）；
# "read_only_lanes" = 只读车道清单，默认空、由配置提供具体清单。
DEFAULT_ROLE_MATRIX = {
    "viewer": "read_only_lanes",
    "operator": "work_lanes",
    "owner": "*",
}

NOT_UPGRADED_HTTP_CODES = (404, 405, 501)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_role_matrix(cfg: dict | None = None) -> dict:
    """默认矩阵 + runner.json device_role_matrix 覆盖（服务端可改）。"""
    cfg = cfg if cfg is not None else _ba.load_config()
    matrix = dict(DEFAULT_ROLE_MATRIX)
    override = cfg.get("device_role_matrix")
    if isinstance(override, dict):
        for role, value in override.items():
            if isinstance(value, list):
                matrix[str(role)] = [str(v) for v in value]
            elif value is not None:
                matrix[str(role)] = value
    return matrix


def _resolve_hosts(spec, all_routes: list[str]) -> list[str]:
    if spec in ("*", "work_lanes"):
        return sorted(all_routes)
    if isinstance(spec, list):
        # 配置错写/已下线 route 不得经默认矩阵下发；显式设备授权仍原样保留，
        # 避免在 Owner 尚未写回桥前悄悄改变授权内容。
        return sorted(set(spec).intersection(all_routes))
    # read_only_lanes（无显式配置）、未知角色和非法配置都失败关闭。
    return []


def _default_clients(cfg: dict) -> dict:
    # 与 load_config 使用同一份配置，不能从另一路径装配令牌/地址。
    return {key: _ba.make_client(key, entry)
            for key, entry in cfg["bridges"].items()}


def _device_entry(route: str, raw: dict) -> dict:
    device_id = raw.get("device_id") or raw.get("bridge_id") or raw.get("id")
    hosts = raw.get("allowed_hosts") or []
    if not isinstance(hosts, list):
        hosts = []
    return {"device_id": device_id,
            "name": raw.get("name") or raw.get("display_name") or "",
            "role": raw.get("role"),
            "allowed_hosts": [str(h) for h in hosts],
            "bridge": route,
            "last_activity": (raw.get("last_activity")
                              or raw.get("last_activity_at")
                              or raw.get("last_seen")
                              or raw.get("last_seen_at"))}


def _bridge_devices(route: str, client) -> list:
    """调桥 GET /devices；缺端点视作桥未升级。"""
    try:
        response = client.devices()
    except urllib.error.HTTPError as exc:
        if exc.code in NOT_UPGRADED_HTTP_CODES:
            raise _ba.BridgeAdminError(
                501, "bridge_not_upgraded",
                f"桥未升级：{route} 缺 GET /api/v1/devices 端点") from exc
        raise _ba.BridgeAdminError(
            502, "bridge_http_error", f"桥 devices 查询失败: HTTP {exc.code}",
            route=route) from exc
    if isinstance(response, dict) and response.get("code") not in (None, 0):
        raise _ba.BridgeAdminError(502, "bridge_error",
                                   f"桥 devices 查询失败: {response.get('msg')}")
    data = response.get("data") if isinstance(response, dict) else None
    if isinstance(data, list):
        return data
    return (data or {}).get("items") or []


def list_devices(clients: dict | None = None) -> dict:
    """全 fleet 设备表：聚合各桥 GET /api/v1/devices。"""
    cfg = _ba.load_config()
    clients = clients if clients is not None else _default_clients(cfg)
    devices: list[dict] = []
    bridges: list[dict] = []
    for key, entry in cfg["bridges"].items():
        route = _ba.route_for(key)
        client = clients.get(key) or _ba.make_client(key, entry)
        try:
            raw_items = [d for d in _bridge_devices(route, client)
                         if isinstance(d, dict)]
            devices.extend(_device_entry(route, d) for d in raw_items)
            bridges.append({"route": route, "available": True,
                            "device_count": len(raw_items)})
        except _ba.BridgeAdminError as exc:
            bridges.append({"route": route, "available": False,
                            "error": exc.code, "message": exc.message})
        except Exception as exc:
            bridges.append({"route": route, "available": False,
                            "error": type(exc).__name__})
    return {"devices": devices, "bridges": bridges,
            "device_count": len(devices), "generated_at": _now()}


def _find_device(device_id: str, clients: dict | None = None) -> dict:
    fleet = list_devices(clients)
    matches = [d for d in fleet["devices"] if d["device_id"] == device_id]
    if len(matches) > 1:
        raise _ba.BridgeAdminError(
            409, "ambiguous_device_id",
            f"设备 ID 在多座桥上重复，拒绝隐式选择: {device_id}",
            bridges=sorted(d["bridge"] for d in matches))
    if matches:
        return matches[0]
    raise _ba.BridgeAdminError(404, "device_not_found",
                               f"设备不存在: {device_id}")


def _client_for_route(route: str, cfg: dict, clients: dict | None):
    for key, entry in cfg["bridges"].items():
        if _ba.route_for(key) == route:
            client = (clients or {}).get(key)
            return client or _ba.make_client(key, entry)
    raise _ba.BridgeAdminError(404, "bridge_not_found", f"未配置的桥: {route}")


def _put_device(route: str, client, device_id: str, body: dict) -> dict:
    try:
        response = client.update_device(device_id, body)
    except urllib.error.HTTPError as exc:
        if exc.code in NOT_UPGRADED_HTTP_CODES:
            raise _ba.BridgeAdminError(
                501, "bridge_not_upgraded",
                f"桥未升级：{route} 缺 PUT /api/v1/devices/{{device_id}} 端点"
                ) from exc
        raise _ba.BridgeAdminError(
            502, "bridge_http_error", f"桥设备更新失败: HTTP {exc.code}",
            route=route, device_id=device_id) from exc
    if isinstance(response, dict) and response.get("code") not in (None, 0):
        raise _ba.BridgeAdminError(502, "bridge_error",
                                   f"桥设备更新失败: {response.get('msg')}")
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict):
        data = {**(body or {})}
    return data


def update_device(device_id: str, *, role: str | None = None,
                  allowed_hosts: list[str] | None = None,
                  actor: str = "", conn=None, clients: dict | None = None) -> dict:
    """改设备 role/allowed_hosts：写回对应桥 + 审计事件（含新旧值）。"""
    if role is None and allowed_hosts is None:
        raise _ba.BridgeAdminError(400, "empty_update", "未提供任何变更字段")
    if role is not None and role not in DEFAULT_ROLE_MATRIX:
        raise _ba.BridgeAdminError(
            400, "invalid_role",
            f"非法 role: {role}（须为 {'/'.join(DEFAULT_ROLE_MATRIX)}）")
    device = _find_device(device_id, clients)
    cfg = _ba.load_config()
    clients = clients if clients is not None else _default_clients(cfg)
    client = _client_for_route(device["bridge"], cfg, clients)
    body: dict = {}
    if role is not None:
        body["role"] = role
    if allowed_hosts is not None:
        body["allowed_hosts"] = [str(h) for h in allowed_hosts]
    updated = _put_device(device["bridge"], client, device_id, body)
    before = {"role": device["role"],
              "allowed_hosts": device["allowed_hosts"]}
    after = {"role": updated.get("role", body.get("role", device["role"])),
             "allowed_hosts": [str(h) for h in
                               (updated.get("allowed_hosts")
                                if updated.get("allowed_hosts") is not None
                                else body.get("allowed_hosts",
                                              device["allowed_hosts"]))]}
    payload = {"device_id": device_id, "bridge": device["bridge"],
               "actor": actor, "before": before, "after": after}
    audit_event_id = ""
    if conn is None:
        raise _ba.BridgeAdminError(
            503, "audit_unavailable", "设备授权已写桥，但审计连接不可用；请立即核查")
    audit_event_id = write_event(
        conn, event_type="device_auth.updated",
        aggregate_type="device_auth", aggregate_id=device_id,
        actor_type="human" if actor else "system", actor_id=actor,
        host=device["bridge"].partition(":")[0],
        provider=device["bridge"].partition(":")[2],
        payload=payload) or ""
    conn.commit()
    return {"ok": True, "device_id": device_id,
            "bridge": device["bridge"],
            "before": before, "after": after,
            "audit_event_id": audit_event_id, "updated_at": _now()}


def visible_hosts(device_id: str, clients: dict | None = None) -> dict:
    """设备可见主机清单：allowed_hosts 优先，空则按角色默认矩阵解析。"""
    device = _find_device(device_id, clients)
    if device["allowed_hosts"]:
        hosts = sorted(device["allowed_hosts"])
        source = "device"
    else:
        cfg = _ba.load_config()
        matrix = load_role_matrix(cfg)
        all_routes = [_ba.route_for(key) for key in cfg["bridges"]]
        role = device["role"] or ""
        spec = matrix.get(role)
        hosts = _resolve_hosts(spec, all_routes)
        source = f"role_default:{role or 'unknown'}"
    return {"device_id": device_id, "role": device["role"],
            "source": source, "hosts": hosts,
            "host_count": len(hosts), "generated_at": _now()}
