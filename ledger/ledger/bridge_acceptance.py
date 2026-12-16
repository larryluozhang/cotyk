"""BRIDGE-REG-P1：向导闭环收尾 + 验收链 G0-G3（管理台加桥向导服务端）。

设计定稿 §4：
- 向导在健康检查后追加：写 Registry(status=registered) → 发布 generation
  → 调 reload → 查 config/status 确认 applied；
- 验收链：
  G0 安装身份——healthz 返回 bridge_id/host/backend/version；错误 token
    必须 401/403；与向导声明身份比对防误连；
  G1 注册发布——Registry 有记录 + 双派生文件 generation 一致；
  G2 调度器应用——config/status applied=目标 generation；
  G3 canary 真实派单——桥置 validating 态（禁止普通派单、允许 canary
    派单）；canary 任务全链跑通 → 置 active；失败停留并显示
    「已安装未通过调度验收」；
- 向导每 Gate 记录状态（passed/pending/failed），G3 通过才显示「可调度」。

实现：每桥验收状态持久化在 bridge_acceptance 表（与注册表同库同事务
纪律），gates JSON 记录每 Gate {status, detail, checked_at}。
"""
from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ledger import bridge_registry as _br

GATES = ("G0", "G1", "G2", "G3")
GATE_PASSED = "passed"
GATE_PENDING = "pending"
GATE_FAILED = "failed"

# G0 身份探测超时（秒）
G0_TIMEOUT_S = 5.0

DDL = """
CREATE TABLE IF NOT EXISTS bridge_acceptance (
  bridge_id    TEXT PRIMARY KEY,   -- 逻辑引用 bridge_registry（G0 失败时注册行尚不存在，不挂 FK）
  gates        TEXT NOT NULL DEFAULT '{}',    -- {G0:{status,detail,checked_at},...}
  overall      TEXT NOT NULL DEFAULT 'pending' CHECK (overall IN
    ('pending','in_progress','passed','failed')),
  canary_task_id TEXT,
  updated_at   TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def migrate_up(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    conn.commit()


def ensure_schema(conn) -> None:
    if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='bridge_acceptance'").fetchone():
        migrate_up(conn)


# ---------- 状态读写 ----------
def get_acceptance(conn, bridge_id: str) -> dict:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT * FROM bridge_acceptance WHERE bridge_id=?",
        (bridge_id,)).fetchone()
    if row is None:
        return {"bridge_id": bridge_id, "gates": {}, "overall": "pending",
                "canary_task_id": None, "updated_at": None}
    return {"bridge_id": bridge_id, "gates": json.loads(row["gates"] or "{}"),
            "overall": row["overall"], "canary_task_id": row["canary_task_id"],
            "updated_at": row["updated_at"]}


def _save(conn, bridge_id: str, gates: dict, overall: str,
          canary_task_id: str | None) -> None:
    conn.execute(
        "INSERT INTO bridge_acceptance (bridge_id, gates, overall,"
        " canary_task_id, updated_at) VALUES (?,?,?,?,?)"
        " ON CONFLICT(bridge_id) DO UPDATE SET gates=excluded.gates,"
        " overall=excluded.overall, canary_task_id=excluded.canary_task_id,"
        " updated_at=excluded.updated_at",
        (bridge_id, json.dumps(gates, ensure_ascii=False), overall,
         canary_task_id, _now()))
    conn.commit()


def record_gate(conn, bridge_id: str, gate: str, status: str,
                detail: str = "", *, canary_task_id: str | None = None) -> dict:
    """记录单 Gate 结果并推 overall：全 passed→passed；任一 failed→failed。"""
    if gate not in GATES:
        raise ValueError(f"未知 gate: {gate}")
    if status not in (GATE_PASSED, GATE_PENDING, GATE_FAILED):
        raise ValueError(f"非法 gate 状态: {status}")
    ensure_schema(conn)
    acc = get_acceptance(conn, bridge_id)
    gates = acc["gates"]
    gates[gate] = {"status": status, "detail": detail, "checked_at": _now()}
    if any(g.get("status") == GATE_FAILED for g in gates.values()):
        overall = "failed"
    elif all(gates.get(g, {}).get("status") == GATE_PASSED for g in GATES):
        overall = "passed"
    else:
        overall = "in_progress"
    _save(conn, bridge_id, gates, overall,
          canary_task_id if canary_task_id is not None
          else acc["canary_task_id"])
    return get_acceptance(conn, bridge_id)


def is_dispatchable(conn, bridge_id: str) -> bool:
    """「可调度」唯一判定：G3 通过（overall=passed）且 Registry active。"""
    acc = get_acceptance(conn, bridge_id)
    if acc["overall"] != "passed":
        return False
    row = _br.get_bridge(conn, bridge_id)
    return bool(row and row["status"] == _br.DISPATCHABLE_STATUS)


# ---------- G0：安装身份验收 ----------
def _http_status(url: str, token: str, timeout: float) -> tuple[int, dict]:
    req = urllib.request.Request(
        url, method="GET",
        headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            try:
                return resp.status, json.loads(resp.read().decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                return resp.status, {}
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception as e:
        raise ConnectionError(f"{type(e).__name__}: {e}") from e


def check_g0_identity(bridge_id: str, base_url: str, token: str, *,
                      declared_host: str | None = None,
                      declared_backend: str | None = None,
                      timeout: float = G0_TIMEOUT_S,
                      fetch=None) -> dict:
    """G0：healthz 身份 + 错误 token 必须 401/403 + 声明身份比对防误连。

    返回 {passed, identity, checks, detail}；fetch 可注入（测试零外网）。
    """
    fetch = fetch or _http_status
    base = base_url.rstrip("/")
    checks: dict = {}
    # 1) healthz 身份：返回 bridge_id/host/backend/version
    try:
        status, body = fetch(base + "/api/v1/healthz", token, timeout)
    except ConnectionError as e:
        return {"passed": False, "identity": None, "checks": checks,
                "detail": f"healthz 不可达: {e}"}
    checks["healthz_status"] = status
    if status != 200:
        return {"passed": False, "identity": None, "checks": checks,
                "detail": f"healthz 返回 {status}（正确 token 应 200）"}
    identity = {k: body.get(k) for k in ("bridge_id", "host", "backend",
                                         "version")}
    checks["identity"] = identity
    if not any(identity.values()):
        return {"passed": False, "identity": identity, "checks": checks,
                "detail": "healthz 未返回身份信息（bridge_id/host/backend/"
                          "version 全空）——旧版桥？请升级桥后重验"}
    # 2) 错误 token 必须 401/403（裸奔桥拒收）
    bad_status, _ = fetch(base + "/api/v1/healthz",
                          "definitely-wrong-token-g0", timeout)
    checks["bad_token_status"] = bad_status
    if bad_status not in (401, 403):
        return {"passed": False, "identity": identity, "checks": checks,
                "detail": f"错误 token 返回 {bad_status}（必须 401/403）——"
                          f"桥未启用鉴权，拒绝验收"}
    # 3) 声明身份比对（防误连：向导声明 host/backend 与桥自报一致）
    host, backend = _br.split_route(bridge_id)
    declared_host = declared_host or host
    if declared_backend is None:
        # bridge_id 后缀是已知 CLI 名才可当 backend 声明（mac:claude）；
        # 实例编号类后缀（mac:n1/new1）不作 backend 声明依据
        declared_backend = backend if backend in ("claude", "codex", "kimi") \
            else None
    mismatches = []
    if identity.get("host") and identity["host"] != declared_host:
        mismatches.append(f"host: 声明 {declared_host} vs 桥自报 "
                          f"{identity['host']}")
    if declared_backend and identity.get("backend") \
            and identity["backend"] != declared_backend:
        mismatches.append(f"backend: 声明 {declared_backend} vs 桥自报 "
                          f"{identity['backend']}")
    if identity.get("bridge_id") and identity["bridge_id"] != bridge_id \
            and ":" in bridge_id \
            and bridge_id.rpartition(":")[2] in ("claude", "codex", "kimi"):
        # 仅路由形态 bridge_id（host:cli）参与自报比对；实例编号形态
        # （mac:n1）与桥自报身份命名空间不同，不强行比对
        mismatches.append(f"bridge_id: 声明 {bridge_id} vs 桥自报 "
                          f"{identity['bridge_id']}")
    if mismatches:
        return {"passed": False, "identity": identity, "checks": checks,
                "detail": "身份比对不符（可能误连他桥）：" + "；".join(mismatches)}
    return {"passed": True, "identity": identity, "checks": checks,
            "detail": f"G0 通过：{identity.get('bridge_id') or bridge_id} "
                      f"@ {identity.get('host') or declared_host}/"
                      f"{identity.get('backend') or declared_backend} "
                      f"version={identity.get('version') or 'unknown'}"}


# ---------- G1：注册发布验收 ----------
def check_g1_registered_published(conn, bridge_id: str, *,
                                  data_root: Path | None = None,
                                  runner_path: Path | None = None,
                                  registry_path: Path | None = None) -> dict:
    """G1：Registry 有记录 + 双派生文件 generation 一致且等于最新发布代次。"""
    from ledger.runner import ROOT
    data_root = Path(data_root) if data_root else ROOT / "data"
    runner_path = Path(runner_path) if runner_path else data_root / "runner.json"
    registry_path = (Path(registry_path) if registry_path
                     else data_root / "resource_registry.json")
    row = _br.get_bridge(conn, bridge_id)
    if row is None:
        return {"passed": False,
                "detail": f"Registry 无 {bridge_id} 记录（先完成注册）"}
    pub = _br.published_generation(conn)
    if pub is None:
        return {"passed": False, "detail": "尚无已发布 generation"}
    gens = {}
    for label, path in (("runner.json", runner_path),
                        ("resource_registry.json", registry_path)):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {"passed": False,
                    "detail": f"{label} 不可读（派生视图未发布）"}
        if data.get(_br.DERIVED_HEADER_KEY) != _br.DERIVED_SOURCE:
            return {"passed": False,
                    "detail": f"{label} 非 Registry 派生（缺 generated_from 头）"}
        gens[label] = data.get("generation")
    if gens["runner.json"] != gens["resource_registry.json"]:
        return {"passed": False,
                "detail": f"双派生文件 generation 不一致: {gens}"}
    if gens["runner.json"] != pub["generation"]:
        return {"passed": False,
                "detail": f"派生文件 generation={gens['runner.json']} ≠ 最新"
                          f"已发布 generation={pub['generation']}"}
    return {"passed": True, "generation": pub["generation"],
            "detail": f"G1 通过：Registry 在册 + 双派生文件 generation="
                      f"{pub['generation']} 一致"}


# ---------- G2：调度器应用验收 ----------
def check_g2_applied(conn, *, state=None) -> dict:
    """G2：config/status 的 applied generation == 目标（最新）generation。"""
    from ledger import config_reload as _cr
    state = state or _cr.STATE
    snap = state.snapshot(conn)
    desired = snap.get("desired_generation")
    applied = snap.get("applied_generation")
    if desired is None:
        return {"passed": False, "detail": "无 desired generation"}
    if applied != desired:
        return {"passed": False,
                "detail": f"调度器 applied={applied} ≠ desired={desired}"
                          f"（last_error={snap.get('last_error') or '无'}）"}
    return {"passed": True, "generation": applied,
            "detail": f"G2 通过：调度器已应用 generation={applied}"}


# ---------- G3：canary 派单验收 ----------
CANARY_CONTRACT_MARKER = "bridge-canary"


def build_canary_contract(bridge_id: str, repo: str) -> dict:
    """G3 canary 任务合同：真实派单全链跑通（最小交付，不动真代码）。"""
    host, backend = _br.split_route(bridge_id)
    return {
        "repo": repo,
        "host": host,
        "backend": backend,
        "allowed_targets": [bridge_id],
        "canary": True,
        "prompt": (
            f"【{CANARY_CONTRACT_MARKER}】这是桥验收 canary 任务（G3）："
            f"验证 {bridge_id} 调度全链。请在当前 worktree 根目录创建文件 "
            f"CANARY_OK.txt，内容为一行 \"{bridge_id} canary ok\"，然后按"
            f"交付纪律提交（git add/commit，worktree 干净）。不要做其他改动。"
        ),
    }


def start_g3_canary(conn, ledger, bridge_id: str, *, repo: str,
                    actor: str = "admin") -> dict:
    """G3 启动：桥置 validating（禁普通派单、允许 canary），建 canary 任务。

    返回 {canary_task_id, acceptance}；任务全链跑通由轮询端点判定
    （check_g3_canary_result），通过即置 active。
    """
    row = _br.get_bridge(conn, bridge_id)
    if row is None:
        raise _br.BridgeRegistryError(f"Registry 无 {bridge_id} 记录")
    if row["status"] not in ("registered", "validating", "active"):
        raise _br.BridgeRegistryError(
            f"桥 {bridge_id} 状态 {row['status']} 不允许启动 G3 canary")
    if row["status"] == "registered":
        _br.transition_status(conn, bridge_id, "validating", actor=actor)
    contract = build_canary_contract(bridge_id, repo)
    # DEP-GATE-EXEMPT: 桥 G3 canary 验收任务——系统内部基建验收（force_dup
    # 合法重复+审计），非用户派单，不挂同仓依赖闸门。
    task_id = ledger.create_task(
        title=f"{CANARY_CONTRACT_MARKER}: {bridge_id} G3 调度验收",
        contract=json.dumps(contract, ensure_ascii=False), actor=actor,
        force_dup=True)   # canary 重验合法重复（同标题查重旁路+审计）
    record_gate(conn, bridge_id, "G3", GATE_PENDING,
                f"canary 任务 {task_id[:8]} 已建，等待全链跑通",
                canary_task_id=task_id)
    return {"canary_task_id": task_id,
            "acceptance": get_acceptance(conn, bridge_id)}


def check_g3_canary_result(conn, ledger, bridge_id: str, *,
                           actor: str = "admin") -> dict:
    """G3 判定：canary 任务 merged/完成 → 置 active + G3 passed；
    failed/blocked → G3 failed 停留（显示「已安装未通过调度验收」）。"""
    acc = get_acceptance(conn, bridge_id)
    task_id = acc.get("canary_task_id")
    if not task_id:
        return {"passed": False, "status": "no_canary",
                "detail": "尚未启动 canary（先调 G3 启动端点）"}
    task = ledger.get_task(task_id)
    status = task["status"]
    if status in ("merged", "awaiting_merge"):
        _br.transition_status(conn, bridge_id, "active", actor=actor)
        # active 后发布新 generation 让派生视图带上该桥（registered/
        # validating 不进派生视图）
        _br.bump_generation(conn, actor=actor,
                            payload={"op": "g3_passed", "bridge_id": bridge_id})
        conn.commit()
        record_gate(conn, bridge_id, "G3", GATE_PASSED,
                    f"canary 任务 {task_id[:8]} 状态 {status}，桥已置 active")
        return {"passed": True, "task_status": status,
                "detail": f"G3 通过：桥 {bridge_id} 已 active 可调度"}
    if status in ("failed", "blocked", "cancelled"):
        # 失败停留 validating（「已安装未通过调度验收」），不置 active
        record_gate(conn, bridge_id, "G3", GATE_FAILED,
                    f"canary 任务 {task_id[:8]} 状态 {status}——已安装未通过"
                    f"调度验收，桥停留 validating")
        return {"passed": False, "task_status": status,
                "detail": f"G3 未通过：canary {status}（已安装未通过调度验收）"}
    return {"passed": False, "task_status": status, "in_progress": True,
            "detail": f"canary 任务 {task_id[:8]} 进行中（{status}）"}


# ---------- 向导闭环总装 ----------
def wizard_close_loop(conn, ledger, bridge_id: str, *, base_url: str,
                      token: str, token_file: str = "",
                      default_model: str = "",
                      declared_host: str | None = None,
                      declared_backend: str | None = None,
                      repo: str = "",
                      data_root: Path | None = None,
                      dispatcher=None,
                      state=None,
                      g0_fetch=None,
                      run_g3: bool = True,
                      actor: str = "admin") -> dict:
    """向导闭环（设计定稿 §4 主流程）：

    健康检查（G0）→ 写 Registry(registered) → 发布 generation（G1）→
    调 reload（G2，dispatcher 注入时同步应用；否则等调度器恢复钩子）→
    canary 派单（G3，run_g3 时）。每 Gate 落状态；任一步失败即停并记
    failed，绝不含糊放行。
    """
    from ledger.runner import ROOT
    data_root = Path(data_root) if data_root else ROOT / "data"
    steps: dict = {}
    # G0 安装身份
    g0 = check_g0_identity(bridge_id, base_url, token,
                           declared_host=declared_host,
                           declared_backend=declared_backend,
                           fetch=g0_fetch)
    steps["G0"] = g0
    if not g0["passed"]:
        record_gate(conn, bridge_id, "G0", GATE_FAILED, g0["detail"])
        return {"ok": False, "failed_gate": "G0", "steps": steps,
                "acceptance": get_acceptance(conn, bridge_id)}
    record_gate(conn, bridge_id, "G0", GATE_PASSED, g0["detail"])
    # 写 Registry（registered）+ generation 同事务
    reg = _br.register_and_publish(
        conn, bridge_id, base_url=base_url, token_file=token_file,
        default_model=default_model,
        capabilities={"host_declared": declared_host,
                      "backend_declared": declared_backend},
        actor=actor)
    generation = reg["generation"]
    # 发布 generation（G1）
    try:
        pub = _br.publish_generation(conn, generation, data_root=data_root)
    except _br.BridgeRegistryError as exc:
        record_gate(conn, bridge_id, "G1", GATE_FAILED, str(exc))
        return {"ok": False, "failed_gate": "G1", "steps": steps,
                "generation": generation,
                "acceptance": get_acceptance(conn, bridge_id)}
    g1 = check_g1_registered_published(conn, bridge_id, data_root=data_root)
    steps["G1"] = g1
    record_gate(conn, bridge_id, "G1",
                GATE_PASSED if g1["passed"] else GATE_FAILED, g1["detail"])
    if not g1["passed"]:
        return {"ok": False, "failed_gate": "G1", "steps": steps,
                "generation": generation,
                "acceptance": get_acceptance(conn, bridge_id)}
    # reload（G2）：dispatcher 在进程内（同进程部署/测试）即同步应用；
    # 跨进程形态由调度器恢复钩子消费 outbox reload 事件
    if dispatcher is not None:
        from ledger import config_reload as _cr
        try:
            _cr.apply_generation(conn, dispatcher, generation, state=state)
        except _cr.ConfigReloadError as exc:
            record_gate(conn, bridge_id, "G2", GATE_FAILED, str(exc))
            return {"ok": False, "failed_gate": "G2", "steps": steps,
                    "generation": generation,
                    "acceptance": get_acceptance(conn, bridge_id)}
    g2 = check_g2_applied(conn, state=state)
    steps["G2"] = g2
    if g2["passed"]:
        record_gate(conn, bridge_id, "G2", GATE_PASSED, g2["detail"])
    else:
        # 跨进程形态：调度器尚未应用属正常瞬态——记 pending 不记 failed，
        # 由轮询端点收敛
        record_gate(conn, bridge_id, "G2", GATE_PENDING, g2["detail"])
    # G3 canary（可选启动；判定走轮询端点）
    g3 = None
    if run_g3 and repo:
        g3 = start_g3_canary(conn, ledger, bridge_id, repo=repo, actor=actor)
        steps["G3"] = {"started": True, "canary_task_id": g3["canary_task_id"]}
    return {"ok": True, "generation": generation, "steps": steps,
            "publication": pub,
            "acceptance": get_acceptance(conn, bridge_id)}
