"""IDEA-CORE-01：创意箱语境化讨论核心。

第三轮冻结决策（2026-11-19）落地：
- Context Resolver：最终路由表（in_place / steering 排队 / Context-Pack /
  快照+memos / 捕获来源继承 / cotyk-main 推断），Lineage 有效性四项确定性检查。
- Context Assembler：三段式 Context Package（原始 turn±3 + 最近约 15k 字符
  按消息边界 + pinned memos 全带 + 普通 top5 + 相关活动任务）。
- Discussion Session：经既有 Bridge Session API 创建/恢复，幂等键
  idea:{idea_id}:discussion:{generation}，owner_type=idea 接口位，只读边界。
- Dossier：七节结构，Artifacts 版本化不可覆盖，finalize 幂等（同内容不重发）。
- 生命周期 events 与 FIX-26 计划草稿接入（不直接建 Task）。

不做（冻结）：向量库、LLM turn 排序、Golden 硬门禁、新路由 profile、
独立 Discussion 表（Session 归属以 anchor 热列 + events 表达）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

BJT = timezone(timedelta(hours=8))

DEFAULT_PROJECT = "cotyk-main"
DEFAULT_STEERING_WAIT_SECONDS = 120
RECENT_WINDOW_CHARS = 15_000
DOSSIER_SECTIONS = ("original_idea", "real_problem", "tradeoffs",
                    "constraints_and_sources", "open_questions",
                    "acceptance_direction", "readiness_assessment")

IDEA_EVENT_TYPES = (
    "idea.discussion_started", "idea.discussion_routed",
    "idea.discussion_turn_completed", "idea.dossier_published",
    "idea.readiness_assessed", "idea.plan_requested",
)


class IdeaContextError(Exception):
    def __init__(self, detail: str, code: int = 409):
        super().__init__(detail)
        self.detail = detail
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bjt_now() -> str:
    return datetime.now(timezone.utc).astimezone(BJT).isoformat()


def canonical_json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def content_hash(payload) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(payload).encode()).hexdigest()


# ---------------------------------------------------------------- 迁移

_ARTIFACT_OWNER_COLUMNS = (
    ("owner_type", "TEXT"),
    ("owner_id", "TEXT"),
    ("artifact_type", "TEXT"),
    ("version", "INTEGER"),
    ("content_hash", "TEXT"),
)


def _table_sql(conn, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    return row[0] if row else ""


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate_up(conn: sqlite3.Connection) -> None:
    """artifacts 补通用归属/版本列（老库走重建，保留全部行）。幂等。"""
    from ledger.ideas import migrate_up as _ideas_migrate_up
    _ideas_migrate_up(conn)
    existing = _columns(conn, "artifacts")
    missing = [name for name, _ in _ARTIFACT_OWNER_COLUMNS if name not in existing]
    if not missing:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(artifacts)")]
        owner_defs = ",\n  ".join(f"{name} {ddl}" for name, ddl in _ARTIFACT_OWNER_COLUMNS)
        conn.execute(f"""
CREATE TABLE artifacts_migrating (
  artifact_id TEXT PRIMARY KEY,
  task_id     TEXT,
  attempt_id  TEXT,
  kind        TEXT NOT NULL,
  uri         TEXT NOT NULL,
  sha256      TEXT,
  meta_json   TEXT NOT NULL DEFAULT '{{}}',
  created_at  TEXT NOT NULL,
  {owner_defs}
)""")
        conn.execute(
            f"INSERT INTO artifacts_migrating ({', '.join(cols)}) "
            f"SELECT {', '.join(cols)} FROM artifacts")
        conn.execute("DROP TABLE artifacts")
        conn.execute("ALTER TABLE artifacts_migrating RENAME TO artifacts")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_artifacts_owner_version
  ON artifacts(owner_type, owner_id, artifact_type, version)
  WHERE owner_type IS NOT NULL""")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


# ---------------------------------------------------------------- 锚

def anchor_of(idea_row) -> dict:
    raw = idea_row["context_anchor"] if "context_anchor" in idea_row.keys() else None
    return json.loads(raw) if raw else {}


def update_anchor(conn, idea_id: str, **fields) -> dict:
    """更新锚字段（整体重写 context_anchor JSON 并 bump anchor_version）。
    SAVEPOINT：既支持裸连接独立事务，也支持被外层事务（如 triage）嵌套调用。"""
    conn.execute("SAVEPOINT anchor_update")
    try:
        row = conn.execute("SELECT * FROM ideas WHERE id=?", (idea_id,)).fetchone()
        if row is None:
            raise IdeaContextError("创意不存在: " + idea_id, 404)
        anchor = anchor_of(row)
        anchor.update(fields)
        sets = ["context_anchor=?", "anchor_version=anchor_version+1"]
        args = [canonical_json(anchor)]
        # 路由热列与 JSON 锚同步写（GET 直读热列）。
        for name in ("active_discussion_id", "discussion_session_id",
                     "latest_context_package_id", "latest_dossier_artifact_id",
                     "linked_plan_id"):
            if name in fields:
                sets.append(f"{name}=?")
                args.append(fields[name])
        args.append(idea_id)
        conn.execute(f"UPDATE ideas SET {', '.join(sets)} WHERE id=?", args)
        conn.execute("RELEASE SAVEPOINT anchor_update")
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT anchor_update")
        conn.execute("RELEASE SAVEPOINT anchor_update")
        raise
    return anchor


def _record_event(conn, idea_id: str, event_type: str, payload: dict,
                  *, actor: str = "app", idempotency_key: str | None = None) -> str:
    """idea 聚合事件。R2.5：版本走统一 writer（heads upsert RETURNING），
    不再 MAX+1（FIX-42 的防撞目标由 heads 原子分配达成）。"""
    # R2.5：版本走统一 writer（heads upsert RETURNING）
    from ledger import event_writer as _event_writer
    event_id, _ = _event_writer.insert_event(
        conn, "idea", idea_id, event_type,
        actor_type="human" if actor == "app" else actor, actor_id=actor,
        idempotency_key=idempotency_key,
        occurred_at=_now(), recorded_at=_now(), payload=payload)
    return event_id


# ---------------------------------------------------------------- Resolver

@dataclass
class SessionView:
    """Lineage 绑定会话的确定性视图；四项检查的输入。"""
    session_id: str | None = None
    state: str = "RELEASED"          # task_sessions 状态
    project_id: str | None = None    # 会话所属项目
    backend: str = ""
    host_id: str = ""
    generation: int = 0
    busy: bool = False
    pending_steering: bool = False
    messages_readable: bool = False  # 历史可读（未 GC 或 tombstone 前可取）
    messages: list[dict] = field(default_factory=list)  # [{role, text}]


@dataclass
class RouteDecision:
    decision: str                    # in_place/steering/context_pack/snapshot/inferred_default
    session_id: str | None
    project_id: str | None
    lineage_id: str | None
    reason: str
    inferred: bool = False
    checks: dict = field(default_factory=dict)
    wait_timed_out: bool = False


def default_session_view(conn, lineage_id: str, project_id: str | None,
                         bridge=None) -> SessionView:
    """默认视图来源：task_sessions（lineage_id 即其所属 task_id 的会话链）。
    Lineage 是长期逻辑身份，Session 可被 GC 替换（冻结决策 Q1.3）：
    含 RELEASED 行，历史可读性以 bridge 消息查询为准。"""
    row = conn.execute(
        "SELECT * FROM task_sessions WHERE task_id=?"
        " ORDER BY generation DESC LIMIT 1", (lineage_id,)).fetchone()
    if row is None:
        return SessionView(messages_readable=False)
    view = SessionView(
        session_id=row["session_id"], state=row["state"],
        backend=row["backend"], host_id=row["host_id"],
        generation=row["generation"], project_id=project_id,
        messages_readable=False)
    if view.session_id and bridge is not None:
        try:
            info = bridge.session_info(view.session_id)
            view.busy = bool(info.get("busy"))
            view.messages = _bridge_messages(bridge, view.session_id)
            view.messages_readable = bool(view.messages) or \
                view.state in ("ACTIVE", "SUSPECT")
        except Exception:
            view.messages_readable = False
    return view


def _bridge_messages(bridge, session_id: str, page_size: int = 50) -> list[dict]:
    import urllib.error
    import urllib.request
    try:
        response = bridge._req(
            "GET", f"/api/v1/sessions/{session_id}/messages?page_size={page_size}")
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return []
    messages = []
    for message in (response.get("data") or {}).get("items") or []:
        texts = [c.get("text") for c in message.get("content") or []
                 if isinstance(c, dict) and c.get("type") == "text" and c.get("text")]
        if texts:
            messages.append({"role": message.get("role") or "user",
                             "text": "\n".join(texts)})
    return list(reversed(messages))  # 时间正序


def resolve_route(conn, idea_row, *,
                  request_project_id: str | None = None,
                  session_view: SessionView | None = None,
                  bridge=None,
                  session_view_provider=None) -> RouteDecision:
    """最终路由表（冻结决策 Q1.1）。四项检查均为确定性判断，不用 LLM。"""
    anchor = anchor_of(idea_row)
    project_id = (request_project_id or anchor.get("project_id"))
    lineage_id = anchor.get("conversation_lineage_id")

    if lineage_id:
        view = session_view or (session_view_provider(conn, idea_row, lineage_id)
                                if session_view_provider
                                else default_session_view(conn, lineage_id,
                                                          project_id, bridge))
        checks = {
            "project_match": (project_id is None
                              or view.project_id is None
                              or view.project_id == project_id),
            "recoverable": view.state in ("ACTIVE", "SUSPECT")
                           and view.messages_readable,
            "target_compatible": bool(view.session_id) and view.generation > 0,
            "conversation_idle": not view.busy and not view.pending_steering,
        }
        if view.state == "UNKNOWN":
            return RouteDecision("stop", view.session_id, project_id, lineage_id,
                                 "会话状态 UNKNOWN，暂停路由（规则：停）", checks=checks)
        if view.state == "RELEASED" or not view.session_id:
            if view.messages_readable:
                return RouteDecision("context_pack", view.session_id, project_id,
                                     lineage_id, "会话已释放但历史可读",
                                     checks=checks)
            return RouteDecision("snapshot", None, project_id, lineage_id,
                                 "会话 GC 且历史不可取：来源快照 + memos",
                                 checks=checks)
        if not checks["project_match"]:
            return RouteDecision("snapshot", view.session_id, project_id,
                                 lineage_id, "会话项目与 Idea 不一致，禁跨项目复用",
                                 checks=checks)
        if checks["project_match"] and checks["recoverable"] \
                and checks["target_compatible"] and checks["conversation_idle"]:
            return RouteDecision("in_place", view.session_id, project_id,
                                 lineage_id, "绑定 lineage 空闲且有效",
                                 checks=checks)
        if checks["recoverable"] and checks["target_compatible"]:
            return RouteDecision("steering", view.session_id, project_id,
                                 lineage_id, "会话忙碌：turn 边界排队",
                                 checks=checks)
        return RouteDecision("context_pack", view.session_id, project_id,
                             lineage_id, "会话不可恢复，转独立 Context-Pack",
                             checks=checks)

    # 未绑定：捕获来源优先（显式指定 > 锚内项目 > origin refs 线索）
    clues = [request_project_id, project_id, anchor.get("origin_project_id")]
    clue = next((c for c in clues if c), None)
    if clue:
        return RouteDecision("context_pack", None, clue, None,
                             "未绑定 lineage：继承捕获来源项目语境")
    return RouteDecision("inferred_default", None, DEFAULT_PROJECT, None,
                         "无线索：默认 cotyk-main（推断路由）", inferred=True)


# ---------------------------------------------------------------- Assembler

def _tail_by_message(messages: list[dict], max_chars: int) -> list[dict]:
    """从尾部按完整消息边界取最近 max_chars 字符，不截断单条消息。"""
    picked, used = [], 0
    for message in reversed(messages):
        size = len(message["text"])
        if used + size > max_chars and picked:
            break
        picked.append(message)
        used += size
    return list(reversed(picked))


def default_memos_provider(conn, idea_row) -> dict:
    """账本内无 memos 存储（冻结决策：不建新表/向量库）；
    返回空集并显式标记缺失，由外部 MemOS 侧经 provider 注入。"""
    return {"pinned": [], "normal": [], "missing": ["memos_store_unavailable"]}


def _related_active_tasks(conn, idea_row, project_id: str | None,
                          repo_ids: list[str]) -> list[dict]:
    anchor = anchor_of(idea_row)
    tasks = []
    if anchor.get("conversation_lineage_id"):
        rows = conn.execute(
            "SELECT task_id, title, status FROM tasks WHERE task_id=?",
            (anchor["conversation_lineage_id"],)).fetchall()
        tasks += [dict(r) for r in rows]
    for repo_id in repo_ids or []:
        rows = conn.execute(
            "SELECT t.task_id, t.title, t.status FROM tasks t"
            " JOIN dispatch_contracts dc ON dc.task_id = t.task_id"
            " WHERE dc.repo_id=? AND t.status IN"
            " ('pending','dispatched','running','blocked')"
            " ORDER BY t.updated_at DESC LIMIT 5", (repo_id,)).fetchall()
        tasks += [dict(r) for r in rows]
    seen, unique = set(), []
    for task in tasks:
        if task["task_id"] not in seen:
            seen.add(task["task_id"])
            unique.append(task)
    return unique


def assemble_context_package(conn, idea_row, route: RouteDecision, *,
                             bridge=None,
                             memos_provider=default_memos_provider,
                             active_tasks_provider=None) -> dict:
    """三段式（冻结决策 Q2 修正 1-3）：origin±3 + 最近 ~15k 字符（消息边界）
    + pinned memos 全带 + 普通 top5 + 相关活动任务清单。"""
    anchor = anchor_of(idea_row)
    session_view = default_session_view(conn, route.lineage_id or "",
                                        route.project_id, bridge) \
        if route.session_id else None
    missing = []

    origin_turns = []
    for ref in anchor.get("origin_refs") or []:
        text = ref.get("text")
        if not text:
            missing.append(f"origin_turn:{ref.get('session_id')}:{ref.get('turn')}")
            continue
        origin_turns.append({"session_id": ref.get("session_id"),
                             "turn": ref.get("turn"), "text": text})

    recent_messages = []
    if route.session_id and session_view:
        if session_view.messages:
            recent_messages = _tail_by_message(session_view.messages,
                                               RECENT_WINDOW_CHARS)
        elif not session_view.messages_readable:
            missing.append(f"session_history:{route.session_id}")
    else:
        missing.append("session_history:unbound")

    memos = memos_provider(conn, idea_row)
    missing += [f"memos:{item}" for item in memos.get("missing") or []]

    repo_ids = anchor.get("repo_ids") or []
    active_tasks = (active_tasks_provider or
                    (lambda: _related_active_tasks(conn, idea_row,
                                                   route.project_id, repo_ids)))()

    context_confidence = "normal"
    if missing or not recent_messages:
        context_confidence = "degraded"

    package = {
        "package_id": "ctx-" + uuid.uuid4().hex[:12],
        "idea_id": idea_row["id"],
        "route": {"decision": route.decision, "session_id": route.session_id,
                  "project_id": route.project_id, "reason": route.reason,
                  "inferred": route.inferred, "checks": route.checks},
        "origin_turns": origin_turns,
        "recent_messages": recent_messages,
        "pinned_memos": memos.get("pinned") or [],
        "normal_memos_top5": (memos.get("normal") or [])[:5],
        "active_tasks": active_tasks,
        "source_refs": ([f"session:{route.session_id}"] if route.session_id else [])
                       + [f"origin:{ref.get('session_id')}:{ref.get('turn')}"
                          for ref in origin_turns]
                       + [f"memo:{m.get('id')}" for m in
                          (memos.get("pinned") or []) + (memos.get("normal") or [])[:5]],
        "missing_sources": sorted(set(missing)),
        "context_confidence": context_confidence,
        "created_at": _bjt_now(),
    }
    return package


def save_context_package(conn, idea_row, package: dict) -> str:
    """Context Package 落 artifacts（版本化，artifact_type=context_package）。"""
    artifact_id = _save_owned_artifact(
        conn, idea_row["id"], "context_package", package,
        meta_extra={"route": package["route"]})
    update_anchor(conn, idea_row["id"],
                  latest_context_package_id=artifact_id)
    return artifact_id


def _save_owned_artifact(conn, idea_id: str, artifact_type: str, content: dict,
                         *, meta_extra: dict | None = None) -> str:
    version_row = conn.execute(
        "SELECT COALESCE(MAX(version),0)+1 FROM artifacts"
        " WHERE owner_type='idea' AND owner_id=? AND artifact_type=?",
        (idea_id, artifact_type)).fetchone()
    artifact_id = "art-" + uuid.uuid4().hex[:12]
    now = _now()
    digest = content_hash(content)
    meta = {"content_hash": digest, "created_at_bjt": _bjt_now(),
            "content": content, **(meta_extra or {})}
    conn.execute(
        "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind, uri,"
        " sha256, meta_json, created_at, owner_type, owner_id, artifact_type,"
        " version, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (artifact_id, None, None, artifact_type,
         f"ledger://idea/{idea_id}/{artifact_type}/v{version_row[0]}",
         digest, json.dumps(meta, ensure_ascii=False), now,
         "idea", idea_id, artifact_type, version_row[0], digest))
    return artifact_id


# ---------------------------------------------------------------- 讨论会话

def discussion_idempotency_key(idea_id: str, generation: int) -> str:
    return f"idea:{idea_id}:discussion:{generation}"


def start_discussion(conn, idea_row, *, bridge=None,
                     request_project_id: str | None = None,
                     steering_wait_seconds: int = DEFAULT_STEERING_WAIT_SECONDS,
                     poll_interval_seconds: float = 1.0,
                     session_view_provider=None) -> dict:
    """POST /ideas/{id}/discussion 主体：幂等开讨论，按路由表执行。
    只读边界：permission_mode 固定 plan（无写码/派工/审批权）。"""
    idea_id = idea_row["id"]
    anchor = anchor_of(idea_row)
    if anchor.get("active_discussion_id"):
        existing = _discussion_payload(conn, idea_row, anchor["active_discussion_id"])
        if existing:
            existing["idempotent_reuse"] = True
            return existing  # 重复点击讨论不多开会话

    route = resolve_route(conn, idea_row,
                          request_project_id=request_project_id,
                          bridge=bridge,
                          session_view_provider=session_view_provider)
    if route.decision == "stop":
        raise IdeaContextError(route.reason, 409)

    generation = int(anchor.get("discussion_generation") or 0) + 1
    if idea_row["status"] in ("inbox", "triaged"):
        conn.execute("UPDATE ideas SET status='discussing' WHERE id=?",
                     (idea_id,))
    update_anchor(conn, idea_id, discussion_generation=generation,
                  project_id=route.project_id,
                  conversation_lineage_id=route.lineage_id
                  or anchor.get("conversation_lineage_id"))
    discussion_id = "disc-" + uuid.uuid4().hex[:12]

    _record_event(conn, idea_id, "idea.discussion_started",
                  {"discussion_id": discussion_id, "route": route.decision},
                  idempotency_key=discussion_idempotency_key(idea_id, generation)
                  + ":started")
    # LOCK-SNAP-HEAL（2026-11-30）：进入桥交互前先提交释放写锁——API 进程
    # _connect_rw 为隐式事务（isolation_level=""），首个写语句即持 RESERVED
    # 锁直到 commit；steering 轮询最长 120s / context-pack 建会话两次桥 HTTP
    # 全部在锁内的话，调度器 busy/retry 预算耗尽 → tick error → exit42
    # crash-loop（2026-11-30 晨 146 实证）。分段提交：慢 IO 前必放锁。
    conn.commit()

    if route.decision in ("in_place", "steering"):
        # steering：带 idea_id 的请求排入现有队列，等 turn 边界；超时降级。
        injected = _steer_in_place(conn, idea_row, route, bridge,
                                   generation, steering_wait_seconds,
                                   poll_interval_seconds)
        if not injected:
            route = RouteDecision("context_pack", route.session_id,
                                  route.project_id, route.lineage_id,
                                  "排队超时：转独立 Context-Pack",
                                  wait_timed_out=True, checks=route.checks)
            update_anchor(conn, idea_id,
                          discussion_transferred_to="context_pack",
                          transferred_from_steering_key=_steer_key(idea_id,
                                                                   generation))
            conn.commit()  # 放锁后再进 context-pack 的桥 HTTP（同上纪律）
    if route.decision in ("context_pack", "snapshot", "inferred_default"):
        return _open_context_pack_session(conn, idea_row, route, bridge,
                                          discussion_id, generation)

    # in_place：不重注入整个 Package，只带 Idea 原文与来源关联
    update_anchor(conn, idea_id, active_discussion_id=discussion_id,
                  discussion_session_id=route.session_id)
    _record_event(conn, idea_id, "idea.discussion_routed",
                  {"discussion_id": discussion_id, "decision": "in_place",
                   "session_id": route.session_id})
    conn.commit()
    return {"discussion_id": discussion_id, "route": route.__dict__,
            "session_id": route.session_id}


def _steer_key(idea_id: str, generation: int) -> str:
    return f"idea:{idea_id}:discussion:{generation}:steer"


def _steer_in_place(conn, idea_row, route: RouteDecision, bridge,
                    generation: int, wait_seconds: int,
                    poll_interval_seconds: float) -> bool:
    """现有 steering 队列路径：幂等键注入；busy 等到 turn 边界或超时。"""
    if bridge is None:
        return False
    idea_id = idea_row["id"]
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            info = bridge.session_info(route.session_id)
            busy = bool(info.get("busy"))
        except Exception:
            return False  # 状态未知即停，不冒险注入
        if not busy:
            text = (f"[Idea 讨论 @{idea_id}] 请基于以下创意原文继续讨论"
                    f"（只读讨论：不写文件、不派工、不审批）。\n\n"
                    f"创意原文：\n{idea_row['content']}")
            bridge.send_prompt(route.session_id, text,
                               permission_mode="plan",
                               idempotency_key=_steer_key(idea_id, generation))
            _record_event(conn, idea_id, "idea.discussion_turn_completed",
                          {"decision": "in_place",
                           "session_id": route.session_id,
                           "idempotency_key": _steer_key(idea_id, generation)})
            update_anchor(conn, idea_id, active_discussion_id=None,
                          discussion_session_id=route.session_id)
            # 先提交再放行后续路由（超时降级会转 context-pack 桥 HTTP）
            conn.commit()
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval_seconds)


def _open_context_pack_session(conn, idea_row, route: RouteDecision, bridge,
                               discussion_id: str, generation: int) -> dict:
    """默认独立 Context-Pack 会话：经既有 Bridge Session API 创建，
    幂等键 idea:{id}:discussion:{generation}；owner_type=idea 接口位
    （桥侧通用归属为前置单，本单只预留字段）。"""
    idea_id = idea_row["id"]
    package = assemble_context_package(conn, idea_row, route, bridge=bridge)
    package_id = save_context_package(conn, idea_row, package)
    # LOCK-SNAP-HEAL：package 落库即提交，桥建会话/下发 prompt 的 HTTP
    # 不得持有写锁（后续锚更新/事件走新隐式事务，末尾统一 commit）。
    conn.commit()

    session_id = None
    if bridge is not None and route.decision != "snapshot":
        request = {
            "idempotency_key": discussion_idempotency_key(idea_id, generation),
            "request_hash": hashlib.sha256(
                discussion_idempotency_key(idea_id, generation).encode()).hexdigest(),
            "reason_code": "FIRST_SESSION",
            "owner_type": "idea",        # 接口位：桥侧通用归属（前置单）
            "owner_id": idea_id,
            "metadata": {"purpose": "idea_discussion",
                         "discussion_id": discussion_id,
                         "context_package_id": package_id,
                         "readonly": True},
        }
        from ledger.session_allocator import create_idea_discussion_session
        session_id = create_idea_discussion_session(bridge, request)
        prompt = (f"[Idea 讨论 {discussion_id}] 只读讨论：不写文件、不派工、"
                  f"不审批。请基于 Context Package 讨论以下创意。\n\n"
                  f"创意原文：\n{idea_row['content']}\n\n"
                  f"Context Package：\n{canonical_json(package)}")
        bridge.send_prompt(session_id, prompt, permission_mode="plan",
                           idempotency_key=discussion_idempotency_key(
                               idea_id, generation) + ":turn1")

    update_anchor(conn, idea_id, active_discussion_id=discussion_id,
                  discussion_session_id=session_id,
                  latest_context_package_id=package_id)
    _record_event(conn, idea_id, "idea.discussion_routed",
                  {"discussion_id": discussion_id,
                   "decision": route.decision, "session_id": session_id,
                   "context_package_id": package_id,
                   "inferred": route.inferred})
    conn.commit()
    return {"discussion_id": discussion_id, "route": route.__dict__,
            "session_id": session_id, "context_package_id": package_id}


def _discussion_payload(conn, idea_row, discussion_id: str) -> dict | None:
    row = conn.execute(
        "SELECT payload_json FROM events WHERE aggregate_type='idea'"
        " AND aggregate_id=? AND event_type='idea.discussion_started'"
        " ORDER BY aggregate_version DESC LIMIT 1", (idea_row["id"],)).fetchone()
    if row is None:
        return None
    payload = json.loads(row[0])
    anchor = anchor_of(idea_row)
    return {"discussion_id": discussion_id,
            "session_id": anchor.get("discussion_session_id"),
            "context_package_id": anchor.get("latest_context_package_id"),
            "route": {"decision": payload.get("route"),
                      "session_id": anchor.get("discussion_session_id")}}


# ---------------------------------------------------------------- Dossier

def finalize_dossier(conn, idea_row, dossier: dict, *, actor: str = "app") -> dict:
    """七节 Dossier：版本化不可覆盖；同版本内容幂等不重发。
    meta 带 context_package_id / source_refs / missing_sources / confidence。"""
    idea_id = idea_row["id"]
    missing_sections = [s for s in DOSSIER_SECTIONS
                        if s not in dossier or dossier[s] is None]
    if missing_sections:
        raise IdeaContextError("Dossier 缺少节: " + ", ".join(missing_sections), 400)

    anchor = anchor_of(idea_row)
    latest = conn.execute(
        "SELECT artifact_id, content_hash FROM artifacts"
        " WHERE owner_type='idea' AND owner_id=? AND artifact_type='idea_dossier'"
        " ORDER BY version DESC LIMIT 1", (idea_id,)).fetchone()
    digest = content_hash(dossier)
    if latest and latest["content_hash"] == digest:
        return {"dossier_artifact_id": latest["artifact_id"],
                "version": None, "idempotent": True}

    package_meta = {}
    package_id = anchor.get("latest_context_package_id")
    if package_id:
        prow = conn.execute("SELECT meta_json FROM artifacts WHERE artifact_id=?",
                            (package_id,)).fetchone()
        if prow:
            package_meta = json.loads(prow[0])
    artifact_id = _save_owned_artifact(
        conn, idea_id, "idea_dossier", dossier,
        meta_extra={
            "context_package_id": package_id,
            "source_refs": (dossier.get("source_refs")
                            or package_meta.get("content", {}).get("source_refs") or []),
            "missing_sources": (dossier.get("missing_sources")
                                or package_meta.get("content", {}).get("missing_sources") or []),
            "context_confidence": (dossier.get("context_confidence")
                                   or package_meta.get("content", {}).get("context_confidence")
                                   or "normal"),
        })
    version_row = conn.execute(
        "SELECT version FROM artifacts WHERE artifact_id=?",
        (artifact_id,)).fetchone()
    readiness = assess_readiness(dossier)
    update_anchor(conn, idea_id, latest_dossier_artifact_id=artifact_id)
    if idea_row["status"] in ("inbox", "triaged"):
        conn.execute("UPDATE ideas SET status='discussing' WHERE id=?",
                     (idea_id,))
    _record_event(conn, idea_id, "idea.dossier_published",
                  {"artifact_id": artifact_id, "version": version_row[0],
                   "content_hash": digest}, actor=actor)
    _record_event(conn, idea_id, "idea.readiness_assessed",
                  {"artifact_id": artifact_id, **readiness}, actor=actor)
    conn.commit()
    return {"dossier_artifact_id": artifact_id,
            "version": version_row[0], "readiness": readiness,
            "idempotent": False}


def assess_readiness(dossier: dict) -> dict:
    """就绪评估 = 评估结果（非独立状态，无独立端点）。确定性规则。"""
    constraints = dossier.get("constraints_and_sources") or {}
    has_sources = bool(constraints.get("依据和来源") or
                       constraints.get("sources"))
    unresolved = dossier.get("open_questions") or {}
    blocking = unresolved.get("blocking") if isinstance(unresolved, dict) \
        else None
    if blocking:
        level = "blocked"
    elif has_sources and dossier.get("acceptance_direction"):
        level = "ready"
    else:
        level = "partial"
    return {"readiness": level,
            "constraints_sourced": has_sources,
            "blocking_open_questions": bool(blocking)}


# ---------------------------------------------------------------- Plan（FIX-26）

def request_plan(conn, idea_row, *, owner_confirmed: bool,
                 actor: str = "app", db: str | None = None, submit=...) -> dict:
    """Owner 确认 → FIX-26 计划草稿流程（submit_plan），不直接建 Task。
    未确认绝不产生 Task（验收硬性项）。"""
    idea_id = idea_row["id"]
    if not owner_confirmed:
        raise IdeaContextError("需 Owner 确认后才能转 Plan（FIX-26 草稿流程）", 403)
    anchor = anchor_of(idea_row)
    dossier_id = anchor.get("latest_dossier_artifact_id")
    if not dossier_id:
        raise IdeaContextError("尚无已发布 Dossier，不能转 Plan", 409)
    dossier_row = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?",
                               (dossier_id,)).fetchone()
    dossier = json.loads(_artifact_content(dossier_row))
    readiness = assess_readiness(dossier)
    if readiness["readiness"] == "blocked":
        raise IdeaContextError("Dossier 就绪评估为 blocked，不能转 Plan", 409)

    plan_id = f"idea-{idea_id[:8]}-plan"
    plan = _draft_plan_from_dossier(idea_row, dossier, plan_id, anchor)
    submit = submit if submit is not ... else (lambda p: _default_submit_plan(p, db))
    plan_result = submit(plan)
    linked_plan = plan_result.get("plan_id", plan_id)
    conn.execute("UPDATE ideas SET status='planned', linked_plan_id=?"
                 " WHERE id=?", (linked_plan, idea_id))
    conn.commit()
    update_anchor(conn, idea_id, linked_plan_id=linked_plan)
    _record_event(conn, idea_id, "idea.plan_requested",
                  {"plan_id": linked_plan,
                   "source_idea_id": idea_id,
                   "source_dossier_id": dossier_id,
                   "gate_overall": plan_result.get("gate", {}).get("overall"),
                   "status": plan_result.get("status")}, actor=actor)
    conn.commit()
    return {"plan_id": linked_plan,
            "plan_status": plan_result.get("status"),
            "gate": plan_result.get("gate"),
            "source_idea_id": idea_id, "source_dossier_id": dossier_id}


def _default_submit_plan(plan: dict, db: str | None = None) -> dict:
    from ledger.plan_flow import submit_plan, PlanFlowError
    try:
        return submit_plan(plan, actor="app", db=db or _default_db())
    except PlanFlowError as e:
        raise IdeaContextError(str(e), e.code) from e


def _default_db() -> str:
    import os
    from ledger.plan_flow import DEFAULT_DB
    return os.environ.get("LEDGER_DB") or str(DEFAULT_DB)


def _draft_plan_from_dossier(idea_row, dossier: dict, plan_id: str,
                             anchor: dict) -> dict:
    """FIX-26 计划草稿：从 Dossier 编译单 stage 计划（不直接建 Task）。"""
    stage_prompt = (f"[来源 Idea] {idea_row['id']}\n"
                    f"[原始想法] {dossier.get('original_idea', '')}\n"
                    f"[真正的问题] {dossier.get('real_problem', '')}\n"
                    f"[方案取舍] {json.dumps(dossier.get('tradeoffs', {}), ensure_ascii=False)}\n"
                    f"[约束] {json.dumps(dossier.get('constraints_and_sources', {}), ensure_ascii=False)}\n"
                    f"[验收方向] {json.dumps(dossier.get('acceptance_direction', {}), ensure_ascii=False)}")
    stage = {
        "stage_id": "idea-core",
        "backend": "codex",
        "host": "mac",
        "repo": anchor.get("repo_ids") or ["task-ledger"],
        "allowed_paths": ["**"],
        "prompt": stage_prompt,
    }
    return {
        "plan_id": plan_id,
        "revision": 1,
        "schema_version": 1,
        "objective": dossier.get("real_problem") or idea_row["content"][:200],
        "mode": "M1",
        "risk": "low",
        "stages": [stage],
        "source_idea_id": idea_row["id"],
        "source_dossier_id": anchor.get("latest_dossier_artifact_id"),
        "context_package_id": anchor.get("latest_context_package_id"),
    }


def _artifact_content(row) -> str:
    uri = row["uri"]
    if uri.startswith("ledger://"):
        # 内容经 meta_json 引用；实际内容保存在 artifacts.meta_json.content
        meta = json.loads(row["meta_json"])
        return json.dumps(meta.get("content") or {}, ensure_ascii=False)
    with open(uri, "r", encoding="utf-8") as handle:
        return handle.read()


def get_idea_view(conn, idea_id: str) -> dict:
    """GET /ideas/{id}：透出锚/讨论/dossier/就绪/linked_plan。"""
    row = conn.execute("SELECT * FROM ideas WHERE id=?", (idea_id,)).fetchone()
    if row is None:
        raise IdeaContextError("创意不存在: " + idea_id, 404)
    idea = dict(row)
    anchor = anchor_of(row)
    readiness = None
    dossier = anchor.get("latest_dossier_artifact_id")
    if dossier:
        art = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?",
                           (dossier,)).fetchone()
        if art:
            meta = json.loads(art["meta_json"])
            readiness = assess_readiness(json.loads(_artifact_content(art)))
            readiness["artifact_meta"] = {
                "context_package_id": meta.get("context_package_id"),
                "source_refs": meta.get("source_refs"),
                "missing_sources": meta.get("missing_sources"),
                "context_confidence": meta.get("context_confidence"),
            }
    idea["context_anchor"] = anchor
    idea["discussion_id"] = anchor.get("active_discussion_id")
    idea["discussion_session_id"] = anchor.get("discussion_session_id")
    idea["latest_dossier_artifact_id"] = dossier
    idea["readiness_assessment"] = readiness
    idea["linked_plan_id"] = anchor.get("linked_plan_id") or idea.get("linked_plan_id")
    return idea
