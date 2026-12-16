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
import secrets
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
        if client.ping():
            result.update({"online": True, "status": "online",
                           "last_heartbeat": _now()})
            try:
                sessions = client.sessions()
                busy, activity = _session_activity(sessions)
                result.update({"busy_sessions": busy,
                               "session_count": len(sessions),
                               "status": "busy" if busy else "online"})
                if activity:
                    result["last_heartbeat"] = activity
            except Exception as exc:
                # ping is the health source; a privileged/session API failure
                # must not turn a reachable bridge into a false offline result.
                result["session_error"] = type(exc).__name__
    except Exception as exc:
        result["health_error"] = type(exc).__name__
    if not result["online"]:
        # 桥健康检查失败 → 能力行 stale（桥下线不显示可用，评审 P1-2）；
        # 恢复上报经 record_runner_capabilities 自动回 active。
        _mark_capability_stale_on_offline(route)
    return result


def _mark_capability_stale_on_offline(route: str) -> None:
    """桥离线时把该桥能力行置 stale。best-effort：DB 不可达/无表不阻断
    健康检查主流程（能力标记是观测副作用，非健康判定本身）。"""
    try:
        import os as _os
        if not (_os.environ.get("LEDGER_DB") or _os.environ.get("LEDGER_REALM")):
            return  # 无库配置（纯管理面/测试）：无能力表可标记
        from ledger.api import _connect_rw, _db_path
        from ledger.model_pool import mark_runner_offline
        conn = _connect_rw(_db_path())
        try:
            mark_runner_offline(conn, route)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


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



# ---------- DEPLOY-UX C 段：服务端代跑桥安装（SSH 可达时的一键远程安装） ----------
#
# 安全红线：
# - ssh_host 只允许 [A-Za-z0-9._-] 且必须命中服务端 ~/.ssh/config 的 Host
#   白名单（任意主机一律 400，绝不代连未知目标）；
# - ssh 命令永远以参数数组传递（shell=False），ssh_host 永远不会变成 shell 代码；
# - install_token 只出现在发往目标机的那一条远程命令里：审计正文、job 状态、
#   异常消息一律不得包含它（见 _scrub_token 的兜底脱敏）。
#
# job 状态保存在本模块的进程级内存 dict：重启即丢（可接受——安装 job 寿命为
# 分钟级；丢后前端按 404 回落到「复制命令手动执行」流程，审计仍保留最终结果）。

REMOTE_INSTALL_OSES = ("linux", "mac", "windows")
SSH_HOST_RE = re.compile(r"[A-Za-z0-9._-]{1,255}")
SSH_CONFIG_PATH = Path.home() / ".ssh" / "config"
# 远程安装最坏情况（下载/包管理器）放宽到 300s；探测 8s 足够一次握手。
REMOTE_INSTALL_TIMEOUT_S = 300.0
SSH_PROBE_TIMEOUT_S = 8.0
_TAIL_LIMIT = 2048          # 回报输出尾部上限（2KB）
_SSH_TAIL_KEEP = 256        # 失败原因引用上限

_install_jobs: dict[str, dict] = {}
_install_jobs_lock = threading.Lock()


def ssh_config_hosts(path: Path | None = None) -> set[str]:
    """解析 ssh config 的 Host 白名单；通配符行（含 * 或 ?）不参与匹配。

    白名单语义：只有被显式列名的 Host 才允许代装——通配行是配置便利，
    不能当作「任意主机皆可连」的授权。
    """
    path = path or SSH_CONFIG_PATH
    hosts: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return hosts
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if parts and parts[0].lower() == "host":
            for name in parts[1:]:
                if name and not name.startswith("!") and "*" not in name \
                        and "?" not in name:
                    hosts.add(name)
    return hosts


def _scrub_token(text: str, install_token: str) -> str:
    """任何对外可见文本的兜底脱敏：token 绝不进状态/审计/日志。"""
    return text.replace(install_token, "<redacted>") if install_token else text


def _tail(text: str, limit: int = _TAIL_LIMIT) -> str:
    return text[-limit:] if len(text) > limit else text


def build_remote_install_command(*, bridge_id: str, os_name: str, cli: str,
                                 endpoint: str, script_url: str, registry: str,
                                 realm: str, install_token: str,
                                 host_name: str = "",
                                 release_base_url: str = "",
                                 version: str = "") -> tuple[str, str]:
    """组装经 ssh 远端执行的安装命令，返回 (审计安全摘要, 远端命令串)。

    远端命令作为 ssh 的单个参数传输（ssh 在目标机用登录 shell 解释它，
    这是唯一一层 shell）；所有插值先过白名单校验或 shlex.quote，且
    ssh_host 永不参与该串拼接（它只作为 argv 数组里的独立元素）。
    linux/mac → install-bridge.sh；windows → install-bridge.ps1 -SkipFirewall。
    """
    if os_name == "windows":
        # 经绝对 URL 下载 ps1 到临时文件再 -File 执行（docs/Windows软件远程安装SOP：
        # 复杂 PowerShell 必须落 .ps1 再 -File，多层内联引号必碎）。ps1 由部署层
        # 与 install-bridge.sh 同源暴露（/static/install-bridge.ps1）。
        ps_url = script_url.replace(".sh", ".ps1").replace("'", "''")
        esc = lambda v: v.replace("'", "''")
        # 下载用 curl.exe 而非 iwr：目标机系统代理启用但代理进程未运行时
        # iwr 全线"无法连接到远程服务器"（X1 7890 代理实测），curl.exe 忽略
        # IE 代理设置且 Win10+ 自带；局域网/中继地址必须直连。
        remote = ("powershell -NoProfile -ExecutionPolicy Bypass -Command \""
                  "$f = Join-Path $env:TEMP 'install-bridge.ps1'; "
                  "curl.exe -s -m 120 -o $f '" + ps_url + "'; "
                  "& $f -BridgeId '" + esc(bridge_id) + "'"
                  " -Cli '" + esc(cli) + "'"
                  " -Endpoint '" + esc(endpoint) + "'"
                  " -InstallToken '" + esc(install_token) + "'"
                  + (" -ReleaseBaseUrl '" + esc(release_base_url) + "'"
                     if release_base_url else "")
                  + (" -Version '" + esc(version) + "'" if version else "")
                  + " -SkipFirewall\"")
        summary = ("install-bridge.ps1 -BridgeId " + bridge_id
                   + " -Cli " + cli + " -SkipFirewall")
        return summary, remote
    remote = ("curl -sSf " + shlex.quote(script_url) + " | bash -s --"
              + " --bridge-id " + shlex.quote(bridge_id)
              + " --cli " + shlex.quote(cli)
              + " --registry " + shlex.quote(registry)
              + " --realm " + shlex.quote(realm)
              + " --endpoint " + shlex.quote(endpoint)
              + " --install-token " + shlex.quote(install_token))
    summary = ("install-bridge.sh --bridge-id " + bridge_id
               + " --cli " + cli + " --endpoint " + endpoint)
    if host_name:
        remote += " --host-name " + shlex.quote(host_name)
        summary += " --host-name " + host_name
    return summary, remote


def _default_probe(ssh_host: str) -> tuple[bool, str]:
    """真实 SSH 可达性探测（BatchMode 禁交互，不会卡在密码提示）。"""
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             ssh_host, "hostname"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=SSH_PROBE_TIMEOUT_S,
            check=False, shell=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"SSH 探测失败: {type(exc).__name__}"
    if proc.returncode != 0:
        return False, _tail((proc.stderr or proc.stdout or "ssh 不可达").strip(),
                            _SSH_TAIL_KEEP)
    return True, ""


def _default_runner(ssh_host: str, remote_cmd: str, timeout: float
                    ) -> tuple[int, str, str]:
    """真实代跑：argv 数组 + shell=False；ssh_host 永远只是独立参数。"""
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_host, remote_cmd],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout,
            check=False, shell=False)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"安装超时（>{int(timeout)}s），请到目标机确认现场"
    except OSError as exc:
        return 127, "", f"ssh 启动失败: {type(exc).__name__}"


def _default_online_check(bridge_id: str, *, registry: str, realm: str) -> bool:
    """上线判定：轮询注册表心跳（与向导「等待上线」同一事实源）。

    任何异常一律视作未上线，绝不把网络抖动误报成桥已就绪。
    E2-REG-DIR（2026-12-15）：注册表 GET 目录要求 realm 绑定服务凭证
    （ADR-REALM-v1 §7-4 T4）；此前这里裸 urlopen 不带 Authorization，
    恒 401 → bridge_online 恒 false（装桥向导永远等不到上线）。
    凭证走 ledger.registry_directory，与其他调用点同源。
    """
    from ledger import registry_directory as _regdir
    try:
        items = _regdir.fetch_bridges(realm, timeout=5, url=registry)
        return any((b.get("bridge_id") or "") == bridge_id for b in items)
    except Exception:
        return False


def _audit_install(db_path: str, *, actor: str, bridge_id: str, ssh_host: str,
                   event_type: str, payload: dict,
                   install_token: str = "") -> str:
    """代装审计（best-effort）：token 永不入审计正文，失败不吞主流程结果。"""
    from ledger.api import _connect_rw
    conn = _connect_rw(db_path)
    try:
        safe = {k: v for k, v in payload.items() if k != "install_token"}
        for key, value in list(safe.items()):
            if isinstance(value, str):
                safe[key] = _scrub_token(value, install_token)
        safe["ssh_host"] = ssh_host
        event_id = _audit(conn, bridge_id, actor, event_type, safe)
        conn.commit()
        return event_id
    finally:
        conn.close()


def _job_view(job: dict, *, online: bool | None = None) -> dict:
    return {"job_id": job["job_id"], "bridge_id": job["bridge_id"],
            "ssh_host": job["ssh_host"], "os": job["os"], "cli": job["cli"],
            "status": job["status"], "tail": job["tail"],
            "error": job["error"],
            "bridge_online": job["bridge_online"] if online is None else online,
            "started_at": job["started_at"], "finished_at": job["finished_at"]}


def _finish_job(db_path: str, job: dict, *, status: str, tail: str,
                error: str, actor: str, bridge_online: bool = False) -> None:
    with _install_jobs_lock:
        job["status"] = status
        job["tail"] = tail
        job["error"] = error
        job["bridge_online"] = bridge_online
        job["finished_at"] = _now()
    _audit_install(db_path, actor=actor, bridge_id=job["bridge_id"],
                   ssh_host=job["ssh_host"],
                   event_type="bridge_admin.remote_install." + status,
                   payload={"job_id": job["job_id"], "status": status,
                            "tail": tail, "error": error,
                            "bridge_online": bridge_online},
                   install_token=job["install_token"])


def _remote_install_worker(job: dict, *, actor: str, db_path: str,
                           runner, online_check) -> None:
    """后台线程：执行远程安装并回报上线状态。任何路径都不落 token。"""
    install_token = job["install_token"]
    try:
        rc, out, err = runner(job["ssh_host"], job["remote_cmd"],
                              REMOTE_INSTALL_TIMEOUT_S)
        tail = _tail(_scrub_token(((out or "") + ("\n" + err if err else ""))
                                  .strip(), install_token))
        if rc != 0:
            _finish_job(db_path, job, status="failed", tail=tail,
                        error=f"远程安装退出码 {rc}", actor=actor)
            return
        online = bool(online_check())
        _finish_job(db_path, job, status="done", tail=tail, error="",
                    actor=actor, bridge_online=online)
    except Exception as exc:  # 兜底：worker 线程绝不能无声死掉
        _finish_job(db_path, job, status="failed", tail="",
                    error=f"worker 异常: {type(exc).__name__}", actor=actor)


def _validate_remote_target(ssh_host: str) -> str:
    """ssh_host 双重闸：字符白名单 + ~/.ssh/config Host 白名单。"""
    ssh_host = (ssh_host or "").strip()
    if not SSH_HOST_RE.fullmatch(ssh_host):
        raise BridgeAdminError(400, "invalid_ssh_host",
                               "ssh_host 只允许 [A-Za-z0-9._-] 且 ≤255 字符")
    if ssh_host not in ssh_config_hosts():
        raise BridgeAdminError(
            400, "ssh_host_not_whitelisted",
            f"ssh_host 不在服务端 ~/.ssh/config 白名单内（{ssh_host}）；"
            "请先配置免密 Host 或改用复制命令模式")
    return ssh_host


def remote_install_probe(ssh_host: str, *, prober=None) -> dict:
    """dry_run 探测：只验证白名单 + SSH 可达性，不签发 token、不执行安装。"""
    ssh_host = _validate_remote_target(ssh_host)
    prober = prober or _default_probe
    ok, reason = prober(ssh_host)
    return {"ssh_host": ssh_host, "reachable": ok, "reason": reason,
            "dry_run": True}


def start_remote_install(body, *, actor: str, db_path: str,
                         install_token: str, registry: str, realm: str,
                         script_url: str, endpoint: str,
                         prober=None, runner=None, online_check=None,
                         host_name: str = "") -> dict:
    """校验 → 探测 → 起后台 job；立即返回 job_id（进度走 get_remote_install）。"""
    ssh_host = _validate_remote_target(body.ssh_host)
    if body.os not in REMOTE_INSTALL_OSES:
        raise BridgeAdminError(400, "invalid_os",
                               "os 只允许 linux/mac/windows")
    prober = prober or _default_probe
    reachable, reason = prober(ssh_host)
    if not reachable:
        _audit_install(db_path, actor=actor, bridge_id=body.bridge_id,
                       ssh_host=ssh_host,
                       event_type="bridge_admin.remote_install.probe_failed",
                       payload={"status": "probe_failed", "reason": reason},
                       install_token=install_token)
        raise BridgeAdminError(502, "ssh_unreachable",
                               f"服务端到 {ssh_host} SSH 不可达: {reason}；"
                               "请改用复制命令模式")

    summary, remote_cmd = build_remote_install_command(
        release_base_url=(getattr(body, "release_base_url", None) or ""),
        version=(getattr(body, "version", None) or ""),
        bridge_id=body.bridge_id, os_name=body.os, cli=body.cli,
        endpoint=endpoint, script_url=script_url, registry=registry,
        realm=realm, install_token=install_token, host_name=host_name)
    job = {
        "job_id": secrets.token_hex(8), "bridge_id": body.bridge_id,
        "ssh_host": ssh_host, "os": body.os, "cli": body.cli,
        "endpoint": endpoint, "status": "running",
        "tail": "", "error": "", "bridge_online": False,
        "started_at": _now(), "finished_at": None,
        "install_token": install_token,   # 仅内存，绝不序列化
        "remote_cmd": remote_cmd,
        "command_summary": summary,       # 审计安全版（不含 token）
    }
    with _install_jobs_lock:
        # 容量上限：进程级 dict 只留最近 100 个 job，防长驻进程内存膨胀
        if len(_install_jobs) >= 100:
            for stale in sorted(_install_jobs.values(),
                                key=lambda j: j["started_at"])[:20]:
                _install_jobs.pop(stale["job_id"], None)
        _install_jobs[job["job_id"]] = job

    check = online_check or (lambda: _default_online_check(
        body.bridge_id, registry=registry, realm=realm))
    thread = threading.Thread(
        target=_remote_install_worker,
        args=(job,), kwargs={"actor": actor, "db_path": db_path,
                             "runner": runner or _default_runner,
                             "online_check": check},
        daemon=True, name=f"bridge-install-{job['job_id']}")
    thread.start()
    return {"job_id": job["job_id"], "status": "running",
            "bridge_id": body.bridge_id, "ssh_host": ssh_host,
            "command_summary": summary,
            "notice": "install_token 仅注入目标机一次性命令，服务端不保存明文；"
                      "轮询 GET /bridge-install-remote/{job_id} 看进度。"}


def get_remote_install(job_id: str, *, online_check=None) -> dict:
    """回报 job 状态；running 时顺带做一次实时上线探测（bridge_online）。"""
    with _install_jobs_lock:
        job = _install_jobs.get(job_id)
        if job is None:
            raise BridgeAdminError(
                404, "job_not_found",
                f"未知安装 job: {job_id}（job 存内存，服务重启即失效）")
        view = _job_view(job)
    if view["status"] == "running" and online_check is not None:
        try:
            view["bridge_online"] = bool(online_check())
        except Exception:
            pass
    return view


def reset_remote_install_jobs() -> None:
    """测试隔离用：清空进程级 job 表。"""
    with _install_jobs_lock:
        _install_jobs.clear()
