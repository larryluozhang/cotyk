"""计划启动/改派/调度配置（FIX-13a）：发布/停放/依赖门禁的账本侧 API 底座。

- start_plan：事务内强制校验，全部满足才放行，否则 409 列缺项：
  已批准+已物化 → 未启动 → 依赖快照满足（前序节点/任务全 completed；
  FAILED/CANCELLED 不满足——ON_SUCCESS 语义）→ 无重复启动
  （幂等键 plan_start:{plan_id}:{revision}）；
- close_completed_plans（FIX-32）：materialized 且已启动的计划，
  全部 stage task ∈ {merged,cancelled} → status='completed' +
  completed_at + plan_completed 事件（幂等，completed 无出边）；
- ensure_plan_nodes：启动时从 plan_json stages 物化 plan_nodes 子表
  （node_id/plan_id/seq/title/assigned_route/depends_on/acceptance/status）；
- configure_run：run_mode(auto|manual|scheduled) / run_at(ISO 或 "free_window")
  / assigned_route(host:backend，合法枚举校验)；
- reassign_node：未启动节点的 assigned_route 可改（started_at 为空且节点
  非 running/completed）；
- inbox_plan_items：等待启动/被拦 409 的原因 → inbox kind=plan_item
  （Owner Inbox 可见性）。

依赖语义：plans.dependency_snapshot 与 task_dependencies 里的前序任务，
跨计划前序（predecessor.plan_id != 本计划）要求 status='merged' 才算
completed；本计划内部 stage 依赖由节点调度在运行期管理，不拦启动。
免费窗（23-09 Asia/Shanghai）判定见 plan_scheduler.in_free_window。
"""
from __future__ import annotations

import os
import json
import re
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ledger import plan_layer

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "task-ledger.db"

# REASSIGN-CONSISTENCY（2026-11-24 事故档 manual-reassign-unknown-binding）：
# 手改派曾把 host/backend 改去新路由而 repo 保持旧主机本地路径——mac 工人
# 永远跑不起来（146 路径在 mac 不存在）。改派必须整组一致写：
# host/backend/repo 三字段同事务同步到目标主机注册表路径。
DEFAULT_REGISTRY_PATH = ROOT / "data" / "resource_registry.json"


class PlanOpsError(Exception):
    """启动/改派错误。code: 400 参数 / 404 不存在 / 409 状态或依赖缺项。"""

    def __init__(self, detail: str, code: int = 409, missing: list | None = None):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.missing = missing or []


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(db: str | Path) -> sqlite3.Connection:
    from ledger import db as _db
    conn = _db.connect(str(db), isolation_level=None)
    conn.row_factory = sqlite3.Row
    plan_layer.migrate_up(conn)
    return conn


def _event(c, plan_id: str, event_type: str, actor: str,
           payload: dict | None = None,
           idempotency_key: str | None = None) -> None:
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1
    from ledger import event_writer as _event_writer
    _event_writer.insert_event(
        c, "plan", plan_id, event_type,
        actor_type="human" if actor in ("app", "human") else "system",
        idempotency_key=idempotency_key,
        occurred_at=_now(), recorded_at=_now(), payload=payload or {})


def _resolve_plan(conn: sqlite3.Connection, prefix: str) -> sqlite3.Row:
    """前缀解析（FIX-29）：委托 plan_flow._resolve_plan 共用活跃 revision
    优先语义，错误转 PlanOpsError（approve/revise/start 三入口同一解析）。"""
    from ledger.plan_flow import _resolve_plan as _flow_resolve
    try:
        return _flow_resolve(conn, prefix, error_cls=PlanOpsError)
    except PlanOpsError:
        raise
    except Exception as e:  # 兜底保持调用方契约
        raise PlanOpsError(str(e), 409)


def _validate_route(route: str | None) -> None:
    if route is None:
        return
    if route not in plan_layer.VALID_ROUTES:
        raise PlanOpsError(
            f"assigned_route 非法: {route!r}（合法：host:backend，"
            f"host ∈ {plan_layer.VALID_HOSTS}，"
            f"backend ∈ {plan_layer.VALID_BACKENDS}）", 400)


def _load_registry(registry_path: str | Path | None) -> dict:
    """加载主机→repo 注册表；显式入参优先，否则 LEDGER_REGISTRY_PATH env，
    否则仓库 data/resource_registry.json；缺失/坏 JSON 返回 {}（repo 保持
    原值，由 contract_preflight 环境校验兜底）。"""
    if registry_path is None:
        import os
        registry_path = os.environ.get("LEDGER_REGISTRY_PATH")
    path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _repo_remote_name(repo: str) -> str | None:
    """读取仓库 origin remote 并归一化（去 .git、协议/用户前缀）；失败返回 None。

    归一化规则：git@host:path → ssh://git@host/path → https://host/path
    统一为小写 host/path（路径中首个 ':' 视为 scp 分隔符）。
    供 remote 身份精确匹配（repos.remotes / repo_aliases 未来映射的降级前基）。
    """
    try:
        out = subprocess.run(
            ["git", "-C", repo, "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    url = (out.stdout or "").strip() if out.returncode == 0 else ""
    if not url:
        return None
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    url = re.sub(r"^[a-zA-Z]+://", "", url)  # https:// / ssh:// / git://
    url = re.sub(r"^[^@]+@", "", url)        # user@
    if ":" in url:
        url = url.replace(":", "/", 1)        # scp: git@h:p → h/p
    return url.lower()


def _mapped_to_orig(candidate: str, orig: str) -> str | None:
    """candidate 在目标主机上对应原仓库 orig 的路径；不同仓库返回 None。

    匹配规则：取 candidate 的 basename，在 orig 的路径分量里找最后一个同名
    分量，其后缀（如 .../bridge 子目录）拼回 candidate——实现同 basename 直配
    与 `kimi-mobile-app/bridge` 子目录匹配两类场景。
    """
    cand = (candidate or "").rstrip("/")
    orig_parts = [p for p in (orig or "").split("/") if p]
    cand_base = os.path.basename(cand)
    if not cand_base:
        return None
    idx = None
    for i in range(len(orig_parts) - 1, -1, -1):
        if os.path.basename(orig_parts[i]) == cand_base:
            idx = i
            break
    if idx is None:
        return None
    suffix = orig_parts[idx + 1:]
    return cand + ("/" + "/".join(suffix) if suffix else "")


def _repos_same_project(a: str | None, b: str | None) -> bool:
    """两个仓库是否同一项目：basename 相等，或一方是另一方的子目录（bridge），
    或归一化 origin remote 相等。任一命中即视为同仓。"""
    a = (a or "").rstrip("/")
    b = (b or "").rstrip("/")
    if not a or not b:
        return False
    if os.path.basename(a) == os.path.basename(b):
        return True
    if _mapped_to_orig(b, a) is not None or _mapped_to_orig(a, b) is not None:
        return True
    ra, rb = _repo_remote_name(a), _repo_remote_name(b)
    if ra and rb and ra == rb:
        return True
    return False


def _match_candidate_repos(orig_repo: str, candidates: list) -> list[tuple[str, str]]:
    """在目标主机候选仓库里按仓库身份找同仓，返回去重 [(candidate, mapped)]。

    - 先按 basename/子目录身份匹配（_mapped_to_orig）；
    - 若有多义命中，尝试用归一化 remote 收敛到唯一同仓。
    """
    matched: list[tuple[str, str]] = []
    seen = set()
    for c in candidates:
        mapped = _mapped_to_orig(c, orig_repo)
        if mapped and mapped not in seen:
            matched.append((c, mapped))
            seen.add(mapped)
    if len(matched) > 1:
        orig_remote = _repo_remote_name(orig_repo)
        if orig_remote:
            narrowed = []
            for c, mapped in matched:
                c_remote = _repo_remote_name(c)
                if c_remote == orig_remote:
                    narrowed.append((c, mapped))
            if narrowed:
                matched = narrowed
    return matched


def resolve_repo_for_route(contract: dict, assigned_route: str,
                           registry: dict | None,
                           repo: str | None = None,
                           allow_repo_change: bool = False) -> dict:
    """FIX-REASSIGN-REPO-TOLERANCE：路由解析时仓库身份解析（纯函数，可单测）。

    返回 {host, backend, repo, repo_resolution, repo_mapped_from, repo_mapped_to}。
    - 同主机改派（仅换 backend）：repo 保持原值（same_host_kept）。
    - 跨主机且未显式 repo：按仓库身份在目标机 repos 中匹配同仓
      （matched_basename / matched_remote）；零命中或多义命中抛 409。
      绝不回退到 repos[host][0]，不写库（调用方在 BEGIN 前完成校验）。
    - 显式 repo：同项目 → explicit；跨项目默认 409，仅 allow_repo_change=true
      放行（explicit_forced）。
    """
    h, _, b = assigned_route.partition(":")
    registry = registry or {}
    repos_by_host = registry.get("repos") or {}
    orig_host = contract.get("host")
    orig_repo = contract.get("repo")

    if repo:
        if orig_repo and not _repos_same_project(orig_repo, repo):
            if not allow_repo_change:
                raise PlanOpsError(
                    f"目标仓库与原仓库身份不一致（原：{orig_repo}，显式：{repo}）；"
                    f"如确需跨项目换仓，请显式传 allow_repo_change=true", 409)
            return {"host": h, "backend": b, "repo": repo,
                    "repo_resolution": "explicit_forced",
                    "repo_mapped_from": orig_repo, "repo_mapped_to": repo}
        return {"host": h, "backend": b, "repo": repo,
                "repo_resolution": "explicit",
                "repo_mapped_from": orig_repo, "repo_mapped_to": repo}

    if orig_host == h:
        return {"host": h, "backend": b, "repo": orig_repo,
                "repo_resolution": "same_host_kept",
                "repo_mapped_from": orig_repo, "repo_mapped_to": orig_repo}

    if not orig_repo:
        raise PlanOpsError(
            f"原合同无 repo，跨主机改派无法匹配目标仓库；请显式指定目标机 repo 路径",
            409)
    candidates = repos_by_host.get(h) or []
    matched = _match_candidate_repos(orig_repo, candidates)
    if not matched:
        raise PlanOpsError(
            f"目标主机 {h} 未登记与 {orig_repo} 匹配的仓库"
            f"（候选：{candidates}），请显式指定目标机 repo 路径", 409)
    if len(matched) > 1:
        raise PlanOpsError(
            f"目标主机 {h} 有多个与 {orig_repo} 匹配的仓库"
            f"（候选：{[m[0] for m in matched]}），请显式指定目标机 repo 路径",
            409)
    cand, mapped = matched[0]
    return {"host": h, "backend": b, "repo": mapped,
            "repo_resolution": "matched_basename",
            "repo_mapped_from": orig_repo, "repo_mapped_to": mapped}


def _sync_contract_to_route(contract: dict, assigned_route: str,
                            registry: dict | None,
                            repo: str | None = None,
                            allow_repo_change: bool = False) -> dict:
    """REASSIGN-CONSISTENCY 兼容薄封装：委托 resolve_repo_for_route 后整组写回。

    跨主机改派缺同仓候选时抛 PlanOpsError（409），绝不静默取 repos[host][0]。
    """
    res = resolve_repo_for_route(contract, assigned_route, registry,
                                 repo=repo, allow_repo_change=allow_repo_change)
    contract["host"] = res["host"]
    contract["backend"] = res["backend"]
    contract["repo"] = res["repo"]
    return contract


def _contract_hash(text: str) -> str:
    return "sha256:" + __import__("hashlib").sha256(text.encode()).hexdigest()


# REASSIGN-CONSISTENCY：运行期改派/人工恢复释放绑定共用的终止码，
# 登记进 allocator 白名单 → 释放后下一 tick 可按 ROUTE_ROTATION 正常重建
# （不落入 NO_AUTHORIZED_CREATE_REASON 静默卡死）。
RELEASE_TERMINAL_REASON = "OWNER_ROUTE_REASSIGN"


def _stage_route(stage: dict) -> str | None:
    host, backend = stage.get("host"), stage.get("backend")
    return f"{host}:{backend}" if host and backend else None


def ensure_plan_nodes(conn: sqlite3.Connection, plan_id: str,
                      revision: int) -> list[dict]:
    """plan_nodes 为空则从 plan_json stages 物化（幂等）；返回节点行列表。

    - seq 按 stages 顺序；assigned_route 取 stage host:backend；
    - depends_on 存前序 task_id 列表（task_dependencies 为准）；
    - acceptance 取 stage 的 acceptance 字段（缺省 {"gate": "G1"}）；
    - 无依赖节点置 ready，有依赖置 waiting。
    """
    existing = conn.execute(
        "SELECT * FROM plan_nodes WHERE plan_id=? AND plan_revision=?"
        " ORDER BY seq", (plan_id, revision)).fetchall()
    if existing:
        return [dict(r) for r in existing]
    plan_row = conn.execute(
        "SELECT plan_json FROM plans WHERE plan_id=? AND revision=?",
        (plan_id, revision)).fetchone()
    if plan_row is None:
        raise PlanOpsError(f"计划不存在: {plan_id}", 404)
    stages = json.loads(plan_row["plan_json"]).get("stages") or []
    task_ids = {
        r["stage_key"]: r["task_id"] for r in conn.execute(
            "SELECT stage_key, task_id FROM tasks WHERE plan_id=? AND"
            " plan_revision=?", (plan_id, revision))
    }
    deps_by_succ: dict[str, list[str]] = {}
    for r in conn.execute(
            "SELECT successor_task_id, predecessor_task_id FROM"
            " task_dependencies WHERE plan_id=? AND plan_revision=?",
            (plan_id, revision)):
        deps_by_succ.setdefault(r["successor_task_id"], []).append(
            r["predecessor_task_id"])
    now = _now()
    nodes = []
    for seq, stage in enumerate(stages):
        key = stage.get("key")
        task_id = task_ids.get(key)
        deps = deps_by_succ.get(task_id, []) if task_id else []
        node = {
            "node_id": f"{plan_id}:{revision}:{key}",
            "plan_id": plan_id, "plan_revision": revision, "seq": seq,
            "title": key, "assigned_route": _stage_route(stage),
            "depends_on": json.dumps(deps, ensure_ascii=False),
            "acceptance": json.dumps(
                stage.get("acceptance") or {"gate": "G1"}, ensure_ascii=False),
            "status": "ready" if not deps else "waiting",
            "task_id": task_id, "updated_at": now,
        }
        conn.execute(
            "INSERT INTO plan_nodes (node_id, plan_id, plan_revision, seq,"
            " title, assigned_route, depends_on, acceptance, status,"
            " task_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            tuple(node[c] for c in ("node_id", "plan_id", "plan_revision",
                                    "seq", "title", "assigned_route",
                                    "depends_on", "acceptance", "status",
                                    "task_id", "updated_at")))
        nodes.append(node)
    return nodes


_TERMINAL_TASK_STATUSES = ("merged", "cancelled")


def all_stages_terminal(conn: sqlite3.Connection, plan_id: str,
                        revision: int) -> bool:
    """FIX-32：全部 stage 对应 task 均 ∈ {merged,cancelled}（无 task 不算）。

    真值只由 task 状态决定（与 plan_read 节点展示的回退规则不同），
    避免"未派单 stage 回退 ready"导致未跑完的计划被误判完成。
    """
    rows = conn.execute(
        "SELECT status FROM tasks WHERE plan_id=? AND plan_revision=?",
        (plan_id, revision)).fetchall()
    return bool(rows) and all(
        r["status"] in _TERMINAL_TASK_STATUSES for r in rows)


def close_completed_plans(conn: sqlite3.Connection) -> list[dict]:
    """FIX-32：闭包扫描——materialized+已启动 且全部 stage 终态 → completed。

    只提升不降低；completed 为终态（PLAN_TRANSITIONS 无出边），
    tick 重复执行幂等。返回本次闭环的 [{plan_id, revision, completed_at}]。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
    if "completed_at" not in cols or "started_at" not in cols:
        return []
    closed = []
    rows = conn.execute(
        "SELECT plan_id, revision FROM plans WHERE status='materialized'"
        " AND started_at IS NOT NULL").fetchall()
    for row in rows:
        plan_id, revision = row["plan_id"], row["revision"]
        if not all_stages_terminal(conn, plan_id, revision):
            continue
        now = _now()
        conn.execute(
            "UPDATE plans SET status='completed', completed_at=?"
            " WHERE plan_id=? AND revision=?", (now, plan_id, revision))
        _event(conn, plan_id, "plan_completed", "system",
               {"revision": revision})
        closed.append({"plan_id": plan_id, "revision": revision,
                       "completed_at": now})
    return closed


def _unmet_dependencies(conn: sqlite3.Connection, plan_id: str,
                        revision: int) -> list[str]:
    """跨计划前序未满足清单（ON_SUCCESS：仅 merged 算 completed）。"""
    rows = conn.execute(
        "SELECT DISTINCT dep.predecessor_task_id, t.status, t.plan_id AS p_plan"
        " FROM task_dependencies dep JOIN tasks t"
        " ON t.task_id=dep.predecessor_task_id"
        " JOIN tasks succ ON succ.task_id=dep.successor_task_id"
        " WHERE succ.plan_id=? AND succ.plan_revision=?"
        " AND COALESCE(t.plan_id,'') <> ?",
        (plan_id, revision, plan_id)).fetchall()
    missing = []
    for r in rows:
        if r["status"] != "merged":
            missing.append(
                f"前序 {r['predecessor_task_id']} 状态 {r['status']}"
                f"（要求 completed/merged，FAILED/CANCELLED 不满足）")
    return missing


def start_plan(prefix: str, actor: str = "app", db: str | Path = DEFAULT_DB,
               notify=None) -> dict:
    """启动计划：事务内全部门禁通过才放行，否则 409（detail 列缺项）。"""
    notify = notify or (lambda *_: None)
    conn = _connect(db)
    try:
        row = _resolve_plan(conn, prefix)
        plan_id, revision = row["plan_id"], row["revision"]
        missing: list[str] = []
        if row["status"] == "awaiting_approval":
            missing.append("计划待批准（awaiting_approval）")
        elif row["status"] in ("proposed", "shadow_reviewed", "validated"):
            missing.append(f"计划未批准（{row['status']}）")
        elif row["status"] in ("rejected", "cancelled", "superseded"):
            missing.append(f"计划已终态（{row['status']}）")
        elif row["status"] != "materialized":
            missing.append(f"计划未物化（{row['status']}）")
        if row["started_at"]:
            if row["status"] == "completed" or all_stages_terminal(
                    conn, plan_id, revision):
                raise PlanOpsError("计划已完成，不可重复启动", 409,
                                   missing=["已完成，重复启动被拒"])
            # FIX-32：materialized+已启动且未完成 → 幂等返回当前状态，
            # 不重复触发启动副作用（事件/节点物化/retry 计数等）
            nodes = ensure_plan_nodes(conn, plan_id, revision)
            return {"plan_id": plan_id, "revision": revision,
                    "status": "started", "started_at": row["started_at"],
                    "idempotent_noop": True,
                    "nodes": [{"node_id": n["node_id"], "title": n["title"],
                               "status": n["status"],
                               "assigned_route": n["assigned_route"]}
                              for n in nodes]}
        if row["status"] == "materialized":
            missing.extend(_unmet_dependencies(conn, plan_id, revision))
        if missing:
            conn.execute(
                "UPDATE plans SET start_blocked_reason=? WHERE plan_id=?"
                " AND revision=?", ("; ".join(missing), plan_id, revision))
            conn.commit()
            raise PlanOpsError("启动被拦，缺项：" + "；".join(missing), 409,
                               missing=missing)
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 幂等键兜底（并发双击）：events.idempotency_key UNIQUE
            try:
                _event(conn, plan_id, "plan_started", actor,
                       {"revision": revision},
                       idempotency_key=f"plan_start:{plan_id}:{revision}")
            except sqlite3.IntegrityError:
                # FIX-41：幂等键存在但 started_at 为空 = 手术/异常残留的
                # 陈旧键（重置计划状态时键未清，2026-11-19 三单实证），
                # 不是真重复启动——清键放行一次；键在且 started_at 非空
                # 才是真幂等（走上方早退分支，到不了这里）。
                stale = conn.execute(
                    "SELECT started_at FROM plans WHERE plan_id=?"
                    " AND revision=?", (plan_id, revision)).fetchone()
                if stale is not None and stale["started_at"]:
                    conn.execute("ROLLBACK")
                    raise PlanOpsError(
                        f"计划已启动（幂等键 plan_start:{plan_id}:{revision}），"
                        "拒绝重复启动", 409, missing=["已启动，重复启动被拒"])
                conn.execute(
                    "DELETE FROM events WHERE idempotency_key=?",
                    (f"plan_start:{plan_id}:{revision}",))
                _event(conn, plan_id, "plan_started", actor,
                       {"revision": revision, "stale_key_recleared": True},
                       idempotency_key=f"plan_start:{plan_id}:{revision}")
            now = _now()
            conn.execute(
                "UPDATE plans SET started_at=?, start_blocked_reason=NULL"
                " WHERE plan_id=? AND revision=?", (now, plan_id, revision))
            nodes = ensure_plan_nodes(conn, plan_id, revision)
            conn.execute("COMMIT")
            # FIX-38：手动启动同样要放行 stage 任务。释放逻辑原本只在
            # plan_scheduler 自动启动路径执行，手动 /start 后任务滞留
            # draft 永不派发（2026-11-19 "点了启动计划没反应"实证）。
            from ledger import plan_scheduler as _ps
            released = _ps._release_stage_tasks(db, plan_id, revision)
            if released:
                notify("计划 %s 启动：放行任务 %d 个" % (plan_id, len(released)))
        except PlanOpsError:
            raise
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        try:
            notify("▶️ 计划已启动：%s Rev%d（%d 个节点）" % (
                plan_id, revision, len(nodes)))
        except Exception as e:
            print(f"[plan_ops] notify failed: {e}", flush=True)
        return {"plan_id": plan_id, "revision": revision,
                "status": "started", "started_at": now,
                "nodes": [{"node_id": n["node_id"], "title": n["title"],
                           "status": n["status"],
                           "assigned_route": n["assigned_route"]}
                          for n in nodes]}
    finally:
        conn.close()


def configure_run(prefix: str, run_mode: str | None = None,
                  run_at: str | None = None, assigned_route: str | None = None,
                  actor: str = "app", db: str | Path = DEFAULT_DB) -> dict:
    """发布/停放配置：run_mode / run_at（未启动才可改）。

    FIX-REASSIGN-REPO-TOLERANCE（#4）：plans.assigned_route 仅作展示标签，
    start_plan/派发均不读它，属误导性死配置——/schedule 传 assigned_route
    直接 400 引导使用节点改派接口，杜绝"以为改了实际没改"的静默失效。
    """
    if run_mode is not None and run_mode not in plan_layer.RUN_MODES:
        raise PlanOpsError(
            f"run_mode 非法: {run_mode!r}（合法：{plan_layer.RUN_MODES}）", 400)
    if run_at is not None and run_at != "free_window":
        try:
            datetime.fromisoformat(run_at)
        except ValueError:
            raise PlanOpsError(
                'run_at 须为 ISO 时间或 "free_window"', 400) from None
    if assigned_route is not None:
        raise PlanOpsError(
            "/schedule 不接受 assigned_route（plans.assigned_route 仅作展示"
            "标签，不影响派发）；请用节点改派 POST /plans/{prefix}/nodes/"
            "{node}/reassign", 400)
    conn = _connect(db)
    try:
        row = _resolve_plan(conn, prefix)
        plan_id, revision = row["plan_id"], row["revision"]
        if row["status"] != "materialized":
            raise PlanOpsError(
                f"计划状态为 {row['status']}，仅 materialized 可配置发布", 409)
        if row["started_at"]:
            raise PlanOpsError("计划已启动，发布配置不可再改", 409)
        updates, args = [], []
        if run_mode is not None:
            updates.append("run_mode=?")
            args.append(run_mode)
        if run_at is not None:
            updates.append("run_at=?")
            args.append(run_at)
        if updates:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"UPDATE plans SET {', '.join(updates)} WHERE plan_id=?"
                    " AND revision=?", (*args, plan_id, revision))
                _event(conn, plan_id, "plan_run_configured", actor,
                       {"revision": revision, "run_mode": run_mode,
                        "run_at": run_at})
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        fresh = conn.execute(
            "SELECT run_mode, run_at, assigned_route, started_at FROM plans"
            " WHERE plan_id=? AND revision=?", (plan_id, revision)).fetchone()
        return {"plan_id": plan_id, "revision": revision,
                "run_mode": fresh["run_mode"], "run_at": fresh["run_at"],
                "assigned_route": fresh["assigned_route"],
                "started": bool(fresh["started_at"])}
    finally:
        conn.close()


def _validate_repo(repo: str | None) -> None:
    if repo is None:
        return
    if not repo.startswith("/") or any(ch.isspace() for ch in repo) \
            or repo.endswith("/"):
        raise PlanOpsError("repo 须为目标主机上的绝对路径", 400)


def reassign_node(plan_prefix: str, node_prefix: str, assigned_route: str,
                  actor: str = "app", db: str | Path = DEFAULT_DB,
                  registry_path: str | Path | None = None,
                  repo: str | None = None,
                  allow_repo_change: bool = False) -> dict:
    """改派：未启动节点的 assigned_route 可改（合法 host:backend 枚举校验）。

    REASSIGN-CONSISTENCY（2026-11-24 事故档）：合同联动升级为整组一致写——
    host/backend/repo 同事务同步。FIX-REASSIGN-REPO-TOLERANCE：跨主机改派
    不再静默取 repos[host][0]，按仓库身份匹配同仓，零/多义命中抛 409，
    校验在 BEGIN IMMEDIATE 前完成，失败零副作用。
    """
    _validate_route(assigned_route)
    _validate_repo(repo)
    if not assigned_route:
        raise PlanOpsError("缺少 assigned_route", 400)
    if not node_prefix or not all(
            ch.isalnum() or ch in "-_:" for ch in node_prefix):
        raise PlanOpsError("非法节点前缀", 400)
    registry = _load_registry(registry_path)
    conn = _connect(db)
    try:
        plan = _resolve_plan(conn, plan_prefix)
        plan_id, revision = plan["plan_id"], plan["revision"]
        if plan["started_at"]:
            raise PlanOpsError("计划已启动，节点改派须走运行期流程", 409)
        ensure_plan_nodes(conn, plan_id, revision)
        rows = conn.execute(
            "SELECT * FROM plan_nodes WHERE plan_id=? AND plan_revision=?"
            " AND (node_id LIKE ? OR title LIKE ?) ORDER BY seq",
            (plan_id, revision, node_prefix + "%",
             node_prefix + "%")).fetchall()
        if not rows:
            raise PlanOpsError(f"节点不存在: {node_prefix}", 404)
        if len(rows) > 1:
            raise PlanOpsError(
                f"节点前缀歧义（{len(rows)} 个匹配），请用更长前缀", 409)
        node = rows[0]
        if node["status"] in ("running", "completed"):
            raise PlanOpsError(
                f"节点状态为 {node['status']}，不可改派", 409)
        # FIX-REASSIGN-REPO-TOLERANCE：路由/仓库解析放在写事务之前——
        # 仓库身份校验失败时不得改 plan_nodes / tasks.contract / contract_hash。
        tid = node["task_id"]
        orig_contract: dict = {}
        if tid:
            _r = conn.execute(
                "SELECT contract FROM tasks WHERE task_id=?",
                (tid,)).fetchone()
            if _r is not None:
                orig_contract = json.loads(_r["contract"] or "{}")
        resolved = resolve_repo_for_route(
            orig_contract, assigned_route, registry,
            repo=repo, allow_repo_change=allow_repo_change)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE plan_nodes SET assigned_route=?, updated_at=?"
                " WHERE node_id=?", (assigned_route, _now(), node["node_id"]))
            # FIX-37：改派必须联动已物化任务的合同——dispatch 走的是
            # tasks.contract，只改 plan_nodes 会导致调度仍去旧后端
            # （2026-11-19 用户改派 kimi 仍被 codex 调度实证）。
            # REASSIGN-CONSISTENCY：仅 draft/pending 可改（已派发须走运行期
            # 流程），且 host/backend/repo 整组一致写。
            if tid:
                r = conn.execute(
                    "SELECT contract, status FROM tasks WHERE task_id=?",
                    (tid,)).fetchone()
                if r is not None and r["status"] in ("draft", "pending"):
                    c = json.loads(r["contract"] or "{}")
                    c["host"] = resolved["host"]
                    c["backend"] = resolved["backend"]
                    c["repo"] = resolved["repo"]
                    text = json.dumps(c, ensure_ascii=False)
                    conn.execute(
                        "UPDATE tasks SET contract=?, contract_hash=?,"
                        " updated_at=? WHERE task_id=?",
                        (text, _contract_hash(text), _now(), tid))
            _event(conn, plan_id, "plan_node_reassigned", actor,
                   {"revision": revision, "node_id": node["node_id"],
                    "assigned_route": assigned_route,
                    "old_repo": resolved["repo_mapped_from"],
                    "new_repo": resolved["repo_mapped_to"],
                    "repo_resolution": resolved["repo_resolution"]})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {"plan_id": plan_id, "revision": revision,
                "node_id": node["node_id"], "title": node["title"],
                "assigned_route": assigned_route}
    finally:
        conn.close()


def _release_binding_for_reassign(conn: sqlite3.Connection,
                                  task_id: str, new_route: str,
                                  actor: str) -> list[str]:
    """运行期改派：释放任务占用的旧绑定（REASSIGN-CONSISTENCY）。

    - 旧绑定经 TERMINATING → RELEASED 推进（session_state 视图，
      released_at/terminal_reason_code 由同视图补齐——task_sessions 表上
      有 CHECK (state != 'RELEASED' OR released_at IS NOT NULL ...），
      逐列 UPDATE 会被 CHECK 拒绝），终止码 OWNER_ROUTE_REASSIGN
      （登记白名单 → 下 tick 可按 ROUTE_ROTATION 重建）；
    - 旧 attempt 同步标 stale + attempt.session_terminated 审计事件；
    - 复用既有 release 语义的等效闭环（唯一索引坑位让出、审计留痕），
      但不经 repository.release()——其要求 Ledger 对象与桥侧终止确认，
      改派场景由 owner 决策担保 worker 已停（野路子手改派正是缺这个担保
      才产生 UNKNOWN 孤儿，正规入口补齐后释放是安全且有审计的）。
    返回被释放的 binding_id 列表。
    """
    from ledger.session_policy import ACTIVE_ATTEMPT_STATES, SessionState
    released = []
    rows = conn.execute(
        "SELECT id, state, version FROM task_sessions WHERE task_id=?"
        " AND state != ? ORDER BY created_at",
        (task_id, SessionState.RELEASED.value)).fetchall()
    for row in rows:
        binding_id, state, version = row["id"], row["state"], row["version"]
        now = _now()
        payload = {"reason": "OWNER_ROUTE_REASSIGN", "new_route": new_route,
                   "actor": actor}
        text = json.dumps(payload, ensure_ascii=False)
        if state != SessionState.TERMINATING.value:
            conn.execute(
                "UPDATE task_sessions SET state=?, terminal_reason_code=?,"
                " version=version+1, updated_at=? WHERE id=? AND state=?"
                " AND version=?",
                (SessionState.TERMINATING.value, "OWNER_ROUTE_REASSIGN",
                 now, binding_id, state, version))
            _event(conn, task_id, "session.termination_requested", "human",
                   {"binding_id": binding_id, **payload})
            version += 1
        conn.execute(
            "UPDATE task_sessions SET state=?, released_at=?,"
            " terminal_reason_code=?, version=version+1, updated_at=?"
            " WHERE id=? AND state=? AND version=?",
            (SessionState.RELEASED.value, now, "OWNER_ROUTE_REASSIGN",
             now, binding_id, SessionState.TERMINATING.value, version))
        _event(conn, task_id, "session.terminated", "human",
               {"binding_id": binding_id, **payload})
        # 旧 attempt 标 stale + 审计事件（release 语义闭环）。
        # join 条件含 session_binding_id IS NULL：事故档人工恢复路径的
        # 孤儿 attempt 正是绑定列留 NULL 的残留（created attempt 未挂绑定）。
        placeholders = ",".join("?" for _ in ACTIVE_ATTEMPT_STATES)
        for attempt in conn.execute(
                f"SELECT a.attempt_id, a.status, a.version FROM attempts a"
                f" JOIN task_sessions s ON s.task_id=a.task_id AND s.id=?"
                f" WHERE (a.session_binding_id IS NULL"
                f" OR a.session_binding_id=?) AND a.status IN ({placeholders})",
                (binding_id, binding_id, *ACTIVE_ATTEMPT_STATES)):
            cursor = conn.execute(
                "UPDATE attempts SET status='stale', version=version+1,"
                " updated_at=?, finished_at=?, exit_reason=? WHERE"
                " attempt_id=? AND status=? AND version=?",
                (now, now, "OWNER_ROUTE_REASSIGN", attempt["attempt_id"],
                 attempt["status"], attempt["version"]))
            if cursor.rowcount == 1:
                # R2.5：版本走统一 writer（heads upsert RETURNING），
                # 不再借 attempt.version（CAS 列与事件版本彻底分离）
                from ledger import event_writer as _event_writer
                _event_writer.insert_event(
                    conn, "attempt", attempt["attempt_id"],
                    "attempt.session_terminated", actor_type="dispatcher",
                    occurred_at=now, recorded_at=now,
                    payload={"session_binding_id": binding_id,
                             "terminal_reason_code": "OWNER_ROUTE_REASSIGN",
                             "worker_confirmed_stopped": True})
        released.append(binding_id)
    return released


def reassign_node_runtime(plan_prefix: str, node_prefix: str,
                          assigned_route: str, actor: str = "app",
                          db: str | Path = DEFAULT_DB,
                          registry_path: str | Path | None = None,
                          repo: str | None = None,
                          allow_repo_change: bool = False) -> dict:
    """REASSIGN-CONSISTENCY：运行期改派——已启动计划内 pending/running 节点
    的正规改派入口（事故档 manual-reassign-unknown-binding 修法3）。

    FIX-REASSIGN-REPO-TOLERANCE：仓库身份解析在 BEGIN IMMEDIATE 之前完成，
    跨主机缺同仓候选抛 409 时事务整体未开，plan_nodes / tasks.contract /
    contract_hash 零改动；allow_repo_change=true 显式换仓放行并审计留痕。

    静态期 reassign_node 对 started 计划 409，owner 只能手改 DB 合同走野路子，
    造成 host/backend/repo 错位 + UNKNOWN 孤儿绑定双重损坏（2026-11-24）。
    本入口把 owner 领回正道，单事务完成四步：
    ① plan_nodes.assigned_route + tasks.contract（host/backend/repo 整组一致写）
    ② 旧 attempt 标 stale + 旧 session 绑定 RELEASED（释放唯一索引坑位）
    ③ plan_node_reassigned 事件留痕（新路由）——下一 tick 调度器按新合同
      重新 reserve/重建会话并派发
    未启动计划的节点仍走静态 reassign_node（本函数显式拒绝，防止双路径混淆）。
    """
    _validate_route(assigned_route)
    if not assigned_route:
        raise PlanOpsError("缺少 assigned_route", 400)
    if not node_prefix or not all(
            ch.isalnum() or ch in "-_:" for ch in node_prefix):
        raise PlanOpsError("非法节点前缀", 400)
    registry = _load_registry(registry_path)
    conn = _connect(db)
    try:
        plan = _resolve_plan(conn, plan_prefix)
        plan_id, revision = plan["plan_id"], plan["revision"]
        if not plan["started_at"]:
            raise PlanOpsError(
                "计划未启动，请用静态改派 POST /plans/{prefix}/nodes/{node}/reassign",
                                409)
        _validate_repo(repo)
        rows = conn.execute(
            "SELECT * FROM plan_nodes WHERE plan_id=? AND plan_revision=?"
            " AND (node_id LIKE ? OR title LIKE ?) ORDER BY seq",
            (plan_id, revision, node_prefix + "%",
             node_prefix + "%")).fetchall()
        if not rows:
            raise PlanOpsError(f"节点不存在: {node_prefix}", 404)
        if len(rows) > 1:
            raise PlanOpsError(
                f"节点前缀歧义（{len(rows)} 个匹配），请用更长前缀", 409)
        node = rows[0]
        if node["status"] in ("completed",):
            raise PlanOpsError(
                f"节点状态为 {node['status']}，不可改派", 409)
        # 幂等：同路由再改派是 no-op（app 双击/重试安全）
        if node["assigned_route"] == assigned_route and repo is None:
            return {"plan_id": plan_id, "revision": revision,
                    "node_id": node["node_id"], "title": node["title"],
                    "assigned_route": assigned_route, "runtime": True,
                    "idempotent_noop": True}
        # FIX-REASSIGN-REPO-TOLERANCE：路由/仓库解析放在写事务之前——仓库身份
        # 校验失败时不改 plan_nodes / tasks.contract / contract_hash 任一字段。
        tid = node["task_id"]
        orig_contract: dict = {}
        if tid:
            _r = conn.execute(
                "SELECT contract FROM tasks WHERE task_id=?",
                (tid,)).fetchone()
            if _r is not None:
                orig_contract = json.loads(_r["contract"] or "{}")
        resolved = resolve_repo_for_route(
            orig_contract, assigned_route, registry,
            repo=repo, allow_repo_change=allow_repo_change)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE plan_nodes SET assigned_route=?, status='ready',"
                " updated_at=? WHERE node_id=?",
                (assigned_route, _now(), node["node_id"]))
            if tid:
                r = conn.execute(
                    "SELECT contract FROM tasks WHERE task_id=?",
                    (tid,)).fetchone()
                if r is not None:
                    c = json.loads(r["contract"] or "{}")
                    c["host"] = resolved["host"]
                    c["backend"] = resolved["backend"]
                    c["repo"] = resolved["repo"]
                    text = json.dumps(c, ensure_ascii=False)
                    conn.execute(
                        "UPDATE tasks SET contract=?, contract_hash=?,"
                        " status='pending', updated_at=? WHERE task_id=?",
                        (text, _contract_hash(text), _now(), tid))
            released = (_release_binding_for_reassign(
                            conn, tid, assigned_route, actor)
                        if tid else [])
            _event(conn, plan_id, "plan_node_reassigned", actor,
                   {"revision": revision, "node_id": node["node_id"],
                    "assigned_route": assigned_route, "runtime": True,
                    "binding_released": released,
                    "old_repo": resolved["repo_mapped_from"],
                    "new_repo": resolved["repo_mapped_to"],
                    "repo_resolution": resolved["repo_resolution"]})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {"plan_id": plan_id, "revision": revision,
                "node_id": node["node_id"], "title": node["title"],
                "assigned_route": assigned_route, "runtime": True,
                "bindings_released": released,
                "redispatch": "调度器下一 tick 按新合同重新建会话并派发"}
    finally:
        conn.close()


def inbox_plan_items(conn: sqlite3.Connection) -> list[dict]:
    """inbox plan_item 卡：等待批准之外的启动侧可见性。

    - materialized 未启动：run_mode/调度计划/被拦原因（start_blocked_reason）
      → severity high（被拦）/ medium（正常等待调度）；
    - awaiting_approval 不在此重复（inbox_plan_cards 已出 plan_approval 卡）。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
    if "started_at" not in cols:
        return []
    items = []
    for row in conn.execute(
            "SELECT * FROM plans WHERE status='materialized' AND"
            " started_at IS NULL ORDER BY created_at"):
        reason = row["start_blocked_reason"]
        if not reason:
            run_mode = row["run_mode"] or "manual"
            if run_mode == "scheduled":
                run_at = row["run_at"]
                reason = ("等待调度：run_at=%s（免费窗或到点自动启动）"
                          % (run_at or "未设置"))
            elif run_mode == "auto":
                reason = "等待自动启动（run_mode=auto）"
            else:
                reason = "等待手动启动（run_mode=manual）"
        items.append({
            "kind": "plan_item",
            "severity": "high" if row["start_blocked_reason"] else "medium",
            "plan_prefix": row["plan_id"],
            "plan_id": row["plan_id"],
            "revision": row["revision"],
            "objective": row["objective"],
            "run_mode": row["run_mode"] or "manual",
            "run_at": row["run_at"],
            "assigned_route": row["assigned_route"],
            "reason": reason,
            "blocked": bool(row["start_blocked_reason"]),
        })
    return items


def plan_nodes_status(conn: sqlite3.Connection, plan_id: str,
                      revision: int) -> list[dict]:
    """节点列表（app 证据页/Owner Inbox 用）。"""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM plan_nodes WHERE plan_id=? AND plan_revision=?"
        " ORDER BY seq", (plan_id, revision))]
