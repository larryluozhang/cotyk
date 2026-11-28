"""CP-WEB-02 bridge administration.

The scheduler's ``runner.json`` is the only source of configured routes.  A
request can never select a host, executable or service name.  The two optional
operations accept runner entries as follows::

    "146:claude": {"service": "claude-bridge", ...}
    "mac:claude": {"ssh_host": "mac",
                   "launchd_label": "com.cherrot.claude-bridge", ...}

Unknown 146 routes fail closed rather than interpolating a route into a shell
command.  A mac route without an explicit launchd label returns manual SSH
instructions.  In particular, this module does not guess that a process is
managed by launchd merely because it runs on a Mac.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ledger.observability import write_event
from ledger.targets import route_host_backend

# These are local service-unit names, not user input or shell fragments.
LINUX_SERVICES = {"claude": "claude-bridge", "codex": "codex-bridge"}
MAC_MANUAL_SSH_HOST = "ssh cherrot@100.73.220.23"
# Serialize read-modify-write within this API process. runner.json has no
# transaction log; cross-process writers still require deployment-side locking.
_config_lock = threading.Lock()


class BridgeAdminError(Exception):
    """Expected admin failure with a safe, displayable message."""

    def __init__(self, status_code: int, code: str, message: str,
                 **details):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def _root() -> Path:
    from ledger.runner import ROOT
    return ROOT


def config_path() -> Path:
    # Explicit deployment/test override; ordinary deployments use runner.ROOT.
    return Path(os.environ.get("LEDGER_RUNNER_CONFIG",
                               str(_root() / "data" / "runner.json")))


def load_config(path: Path | None = None) -> dict:
    path = path or config_path()
    try:
        cfg = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise BridgeAdminError(503, "config_unavailable",
                               f"runner 配置不存在: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise BridgeAdminError(503, "config_unavailable",
                               f"runner 配置不可读: {type(exc).__name__}") from exc
    if not isinstance(cfg.get("bridges"), dict):
        raise BridgeAdminError(503, "config_unavailable",
                               "runner.json 缺少 bridges 表")
    return cfg


def route_for(key: str) -> str:
    host, backend = route_host_backend(key)
    return f"{host}:{backend}"


def bridge_entry(route: str, cfg: dict | None = None) -> tuple[str, dict]:
    """Resolve only a configured route, including the bare-host claude alias."""
    cfg = cfg if cfg is not None else load_config()
    for key, entry in cfg["bridges"].items():
        if route_for(key) == route and isinstance(entry, dict):
            return key, entry
    raise BridgeAdminError(404, "bridge_not_found",
                           f"未配置的桥: {route}")


def _token_path(key: str, entry: dict) -> Path:
    raw = entry.get("token_file") or ""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = _root() / path
    return path


def _read_token(key: str, entry: dict) -> str:
    try:
        return _token_path(key, entry).read_text().strip()
    except OSError:
        return ""


def mask_token(token: str) -> str | None:
    return "••••" + token[-4:] if token else None


def make_client(key: str, entry: dict):
    from ledger.bridge_client import BridgeClient
    return BridgeClient(entry["base"], _read_token(key, entry), host_id=key,
                        backend=route_for(key).partition(":")[2],
                        default_model=entry.get("default_model") or "")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_list(data) -> list:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    for key in ("items", "sessions", "devices", "bridges"):
        if isinstance(payload.get(key), list):
            return payload[key]
    return []


def _session_activity(sessions: list) -> tuple[int, str | None]:
    busy = sum(1 for s in sessions if isinstance(s, dict) and s.get("busy"))
    stamps = [s.get(field) for s in sessions if isinstance(s, dict)
              for field in ("last_activity", "last_activity_at",
                            "updated_at", "last_seen_at") if s.get(field)]
    return busy, max(stamps, default=None)


def bridge_snapshot(key: str, entry: dict, *, client=None) -> dict:
    """Read health without ever exposing the token to the caller."""
    route = route_for(key)
    result = {
        "route": route, "config_key": key, "base_url": entry.get("base"),
        "backend": route.partition(":")[2], "online": False, "status": "offline",
        "busy_sessions": None, "session_count": None,
        "default_model": entry.get("default_model") or None,
        "last_heartbeat": None, "token_masked": None, "token_last4": None,
        "token_readable": False,
        "data_dir": entry.get("data_dir") or "~/.claude-bridge",
        "restart_supported": restart_plan(route, entry)["supported"],
    }
    try:
        client = client or make_client(key, entry)
        token = getattr(client, "token", "")
        result.update({"token_masked": mask_token(token),
                       "token_last4": token[-4:] if token else None,
                       "token_readable": bool(token)})
        if not client.ping():
            return result
        result.update({"online": True, "status": "online",
                       "last_heartbeat": _now()})
        try:
            sessions = client.sessions()
            busy, activity = _session_activity(sessions)
            result.update({"busy_sessions": busy, "session_count": len(sessions),
                           "status": "busy" if busy else "online"})
            if activity:
                result["last_heartbeat"] = activity
        except Exception as exc:
            # ping is the health source; a privileged/session API failure must
            # not turn a reachable bridge into a false offline result.
            result["session_error"] = type(exc).__name__
    except Exception as exc:
        result["health_error"] = type(exc).__name__
    return result


def list_bridges() -> dict:
    cfg = load_config()
    items = [bridge_snapshot(key, entry) for key, entry in cfg["bridges"].items()]
    return {"items": items, "count": len(items), "generated_at": _now(),
            "refresh_seconds": 30}


def update_default_model(route: str, model: str) -> dict:
    with _config_lock:
        return _update_default_model(route, model)


def _update_default_model(route: str, model: str) -> dict:
    model = model.strip()
    if not model or len(model) > 200 or any(c in model for c in "\r\n\x00"):
        raise BridgeAdminError(400, "invalid_model",
                               "default_model 须为 1–200 字符的非空单行字符串")
    path = config_path()
    cfg = load_config(path)
    key, entry = bridge_entry(route, cfg)
    old = entry.get("default_model") or None
    if old == model:
        return {"changed": False, "route": route, "default_model": model,
                "restart_required": False}
    # Atomic replacement avoids leaving a half-written runner config.  Never
    # copy the source file's potentially broad permissions onto the new file.
    import tempfile
    entry["default_model"] = model
    fd, tmp_name = tempfile.mkstemp(prefix=".runner-", suffix=".json",
                                    dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {"changed": True, "route": route, "config_key": key,
            "old_default_model": old, "default_model": model,
            "restart_required": True,
            "notice": "已写回 runner.json；请重启调度器使其生效。"}


# ---------- restart safety gate and narrowly scoped command execution ----------


def active_attempts(conn, route: str) -> list[dict]:
    """running attempts plus task-dispatched attempts awaiting a process lease."""
    rows = conn.execute(
        "SELECT a.attempt_id,a.task_id,a.host_id,a.status,a.attempt_no,t.title"
        " FROM attempts a JOIN tasks t ON t.task_id=a.task_id"
        " WHERE a.status='running' OR t.status='dispatched'").fetchall()
    return [{"attempt_id": r["attempt_id"], "task_id": r["task_id"],
             "task_title": r["title"], "attempt_no": r["attempt_no"],
             "route": r["host_id"], "status": r["status"]}
            for r in rows if r["host_id"] == route]


def restart_plan(route: str, entry: dict) -> dict:
    host, _, backend = route.partition(":")
    if host == "146":
        service = entry.get("service") or entry.get("service_name")
        if service is None:
            service = LINUX_SERVICES.get(backend)
        if service not in LINUX_SERVICES.values():
            return {"supported": False, "manual": True,
                    "message": "该桥没有受信的 systemd user 服务映射，请手动重启。"}
        return {"supported": True, "kind": "systemd_user", "service": service,
                "command": ["systemctl", "--user", "restart", service]}
    if host == "mac":
        label = entry.get("launchd_label")
        ssh_host = entry.get("ssh_host") or MAC_MANUAL_SSH_HOST
        manual = {"supported": False, "manual": True,
                  "message": "该桥为手动启动，请 ssh 重启",
                  "ssh_host": ssh_host,
                  "command_example": f"ssh {shlex.quote(ssh_host)}"}
        if label:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", str(label)):
                return manual
            # The remote shell expands the uid; the validated label is a
            # positional argument, never interpolated into shell source.
            command = ["ssh", "-o", "BatchMode=yes", ssh_host,
                       "sh", "-c", 'launchctl kickstart -k "gui/$(id -u)/$1"',
                       "bridge-admin", label]
            return {"supported": True, "kind": "launchd_ssh", "service": label,
                    "command": command}
        return manual
    return {"supported": False, "manual": True,
            "message": "该主机无自动重启映射，请 ssh 重启"}


def _run_restart(command: list[str]) -> subprocess.CompletedProcess:
    # shell=False is intentional: route/config data can never become shell code.
    return subprocess.run(command, capture_output=True, text=True, timeout=45,
                          check=False, shell=False)


def _audit(conn, route: str, actor: str, event_type: str, payload: dict) -> str:
    return write_event(conn, event_type=event_type,
                       aggregate_type="bridge_admin", aggregate_id=route,
                       actor_type="human" if actor else "system",
                       actor_id=actor, host=route.partition(":")[0],
                       provider=route.partition(":")[2], payload=payload) or ""


def _audit_result(db_path: str, route: str, actor: str, event_type: str,
                  payload: dict) -> None:
    # Result audit is best-effort after the external command.  It must not mask
    # the actual command result, but API tests/production can inspect failures
    # in the response's audit_event_id field.
    from ledger.api import _connect_rw
    conn = _connect_rw(db_path)
    try:
        payload = dict(payload)
        payload["audit_event_id"] = _audit(conn, route, actor, event_type, payload)
        conn.commit()
    finally:
        conn.close()


def _health_recheck(db_path: str, route: str, actor: str, attempts: int,
                    delay: float = 10.0) -> None:
    """Post-restart probe, isolated from the request and the scheduler loop."""
    time.sleep(delay)
    healthy = False
    error = ""
    try:
        key, entry = bridge_entry(route)
        healthy = bool(bridge_snapshot(key, entry)["online"])
    except Exception as exc:
        error = type(exc).__name__
    payload = {"actor": actor, "route": route, "pre_attempt_count": attempts,
               "healthy": healthy, "check_after_seconds": delay,
               "result": "online" if healthy else "offline", "error": error}
    try:
        _audit_result(db_path, route, actor, "bridge_admin.health_recheck", payload)
    except Exception:
        pass


def restart_bridge(route: str, *, confirm_route: str, confirmed: bool,
                   conn, actor: str, db_path: str, runner=None,
                   recheck: bool = True) -> dict:
    key, entry = bridge_entry(route)
    plan = restart_plan(route, entry)
    if confirm_route != route:
        raise BridgeAdminError(400, "route_confirmation_required",
                               "二次确认失败：confirm_route 必须与 route 完全一致",
                               route=route)
    attempts = active_attempts(conn, route)
    base = {"actor": actor, "route": route, "pre_attempt_count": len(attempts),
            "pre_attempt_ids": [a["attempt_id"] for a in attempts],
            "confirmed": confirmed}
    if attempts and not confirmed:
        event_id = _audit(conn, route, actor, "bridge_admin.restart_blocked", {
            **base, "result": "blocked_active_attempts", "attempts": attempts})
        conn.commit()
        raise BridgeAdminError(409, "active_attempts",
                               "该桥存在 running/dispatched attempt；"
                               "请核对清单后显式 confirm=true 二次确认",
                               attempts=attempts, audit_event_id=event_id)
    if not plan["supported"]:
        # Manual guidance is also a two-step flow when attempts are active: a
        # caller must never get a restart instruction without seeing the gate.
        event_id = _audit(conn, route, actor, "bridge_admin.restart_manual", {
            **base, "result": "manual_required", "message": plan["message"],
            "command_example": plan.get("command_example")})
        conn.commit()
        return {"ok": False, "restarted": False, "manual_required": True,
                "route": route, "message": plan["message"],
                "command_example": plan.get("command_example"),
                "active_attempts": attempts, "audit_event_id": event_id}
    base.update({"service": plan.get("service"), "confirmed": confirmed})
    try:
        proc = (runner or _run_restart)(plan["command"])
        ok = proc.returncode == 0
        error = "" if ok else (f"command exited {proc.returncode}: "
                               f"{(proc.stderr or proc.stdout or 'restart failed')[-500:]}")
    except Exception as exc:
        ok = False
        error = f"{type(exc).__name__}: {exc}"[:500]
    payload = {**base, "result": "restarted" if ok else "failed", "error": error}
    event_id = _audit(conn, route, actor, "bridge_admin.restart", payload)
    conn.commit()
    if not ok:
        raise BridgeAdminError(502, "restart_failed",
                               f"桥重启失败: {error}", route=route,
                               audit_event_id=event_id)
    if recheck:
        thread = threading.Thread(target=_health_recheck,
                                  args=(db_path, route, actor, len(attempts)),
                                  daemon=True, name=f"bridge-health-{route}")
        thread.start()
    return {"ok": True, "restarted": True, "route": route,
            "service": plan.get("service"), "active_attempts": attempts,
            "health_recheck_after_seconds": 10, "audit_event_id": event_id}


# ---------- federation read-only projection ----------


def _device(route: str, raw: dict) -> dict:
    """Allowlist the public pairing projection, excluding auth/push credentials."""
    device_id = raw.get("bridge_id") or raw.get("device_id") or raw.get("id")
    paired = raw.get("paired")
    if paired is None:
        paired = raw.get("pairing_status") == "paired" \
            if raw.get("pairing_status") is not None else None
    activity = (raw.get("last_activity") or raw.get("last_activity_at")
                or raw.get("last_seen") or raw.get("last_seen_at"))
    return {"route": route, "bridge_id": device_id,
            "role": raw.get("role"), "paired": paired,
            "pairing_status": raw.get("pairing_status")
            or ("paired" if paired else "unpaired" if paired is False else "unknown"),
            "last_activity": activity}


def federation(conn, clients: dict | None = None) -> dict:
    from ledger.api import route_targets_bridges
    from ledger import realm
    realm_id, epoch = realm.get_realm_state(conn)
    clients = clients if clients is not None else route_targets_bridges()
    cfg = load_config()
    devices, bridges = [], []
    for key, entry in cfg["bridges"].items():
        route = route_for(key)
        client = clients.get(key)
        if client is None:
            client = make_client(key, entry)
        try:
            payload = client._req("GET", "/api/v1/devices")
            items = [_device(route, d) for d in _as_list(payload)
                     if isinstance(d, dict)]
            devices.extend(items)
            bridges.append({"route": route, "available": True,
                            "device_count": len(items)})
        except Exception as exc:
            bridges.append({"route": route, "available": False,
                            "error": type(exc).__name__})
    paired = sum(1 for d in devices if d["paired"] is True)
    return {"realm": {"realm_id": realm_id, "realm_epoch": epoch},
            "devices": devices, "bridges": bridges,
            "device_count": len(devices), "paired_device_count": paired,
            "read_only": True, "generated_at": _now()}
