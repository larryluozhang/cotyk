"""批量合并审批（T6b）：一个 Plan 的多个 MR 全过门禁 → 一键整批。

- evaluate_batches(L)：每 tick 扫描 materialized 计划——全部任务
  status='awaiting_merge' 且有 open MR → 就绪；生成 batch_token +
  batch_mrs 快照（[{mr_id, head_sha}]），发一条批量审批通知；
- approve_batch(prefix, token, actor)：校验 token + 快照里每个 MR 仍
  open 且 head_sha 与快照一致 → 逐 MR 置 approved（复用既有
  merge_requests 状态机，merge gate tick 逐个合并 + push）；任一
  不一致 → 拒绝并指出哪个 MR 变了（防"批了之后又被塞新 MR"）；
- 每 tick 重估：已发 token 但 readiness 破坏（有新 MR / 有 MR 被单独
  批 / 任务离开 awaiting_merge）→ 作废 token，已发卡失效需重新生成；
- 全部合并完成（计划下无 open MR）→ 清 token + 完成通知；plans.status
  保持 materialized，不新增状态。

六条纪律：不动 per_mr 语义与 merge gate 单 MR 合并路径；批组只是
"批量置 approved"，合并仍走既有 _execute_approved（含 push/add-add
自救）；幂等：重复批组同 token 不重复置（MR 已 approved/merged 跳过）；
可回滚（token 作废即失效）。
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "task-ledger.db"


class BatchMergeError(Exception):
    """批组错误。code: 400 参数 / 403 token / 404 不存在 / 409 歧义或状态。"""

    def __init__(self, detail: str, code: int = 409):
        super().__init__(detail)
        self.detail = detail
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _columns(conn, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except Exception:
        return set()


def ensure_batch_columns(conn) -> None:
    """plans.batch_token/batch_mrs 幂等补列（迁移遗漏时兜底）。"""
    cols = _columns(conn, "plans")
    if not cols:
        return
    for col in ("batch_token", "batch_mrs"):
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE plans ADD COLUMN {col} TEXT")
            except Exception:
                pass  # 列已存在（并发/重复启动）


def _event(c, plan_id: str, event_type: str, payload: dict | None = None) -> None:
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再 MAX+1
    from ledger import event_writer as _event_writer
    _event_writer.insert_event(
        c, "plan", plan_id, event_type, actor_type="system",
        occurred_at=_now(), recorded_at=_now(), payload=payload or {})


def _plan_tasks(c, plan_id: str, revision: int) -> list:
    return c.execute(
        "SELECT task_id, status FROM tasks WHERE plan_id=? AND plan_revision=?",
        (plan_id, revision)).fetchall()


def _open_mrs(c, plan_id: str, revision: int) -> list:
    return c.execute(
        "SELECT mr.merge_request_id, mr.head_sha, t.title"
        " FROM merge_requests mr JOIN tasks t ON t.task_id=mr.task_id"
        " WHERE t.plan_id=? AND t.plan_revision=? AND mr.status='open'"
        " ORDER BY mr.created_at", (plan_id, revision)).fetchall()


def _snapshot_of(opens) -> list[dict]:
    return [{"mr_id": r["merge_request_id"], "head_sha": r["head_sha"]}
            for r in opens]


def _snap_set(snap: list[dict]) -> set[tuple[str, str]]:
    return {(s.get("mr_id") or "", s.get("head_sha") or "") for s in snap}


def _mr_status(c, mr_id: str) -> str | None:
    row = c.execute(
        "SELECT status FROM merge_requests WHERE merge_request_id=?",
        (mr_id,)).fetchone()
    return row["status"] if row else None


def _clear_batch(c, plan_id: str, revision: int, event_type: str,
                 payload: dict | None = None) -> None:
    c.execute(
        "UPDATE plans SET batch_token=NULL, batch_mrs=NULL"
        " WHERE plan_id=? AND revision=?", (plan_id, revision))
    _event(c, plan_id, event_type,
           {"revision": revision, **(payload or {})})


def evaluate_batches(L, notify=None) -> None:
    """每 tick 重估所有 materialized 计划的批组就绪状态（幂等）。"""
    notify = notify or (lambda t: print(t, flush=True))
    c = L.conn
    ensure_batch_columns(c)
    for plan in c.execute(
            "SELECT * FROM plans WHERE status='materialized'"
            " ORDER BY created_at").fetchall():
        pid, rev = plan["plan_id"], plan["revision"]
        tasks = _plan_tasks(c, pid, rev)
        if not tasks:
            continue
        token = plan["batch_token"]
        ready = all(t["status"] == "awaiting_merge" for t in tasks)
        opens = _open_mrs(c, pid, rev)

        if token:
            if not opens:
                snap = json.loads(plan["batch_mrs"] or "[]")
                merged = all(_mr_status(c, s["mr_id"]) == "merged"
                             for s in snap)
                _clear_batch(c, pid, rev, "plan_batch_completed",
                             {"mr_count": len(snap), "all_merged": merged})
                if merged:
                    notify(f"🎉 [Plan {pid} 批量合并完成] "
                           f"{len(snap)} 个 MR 全部合入")
                continue
            stored = json.loads(plan["batch_mrs"] or "[]")
            if not ready or _snap_set(stored) != _snap_set(_snapshot_of(opens)):
                _clear_batch(c, pid, rev, "plan_batch_revoked",
                             {"reason": "readiness_broken",
                              "mr_count": len(stored)})
                notify(f"⚠️ [Plan {pid}] 批组已作废（就绪状态被破坏），"
                       "原批量卡失效，就绪后重新生成")
                token = None
            else:
                continue  # 仍就绪且快照一致，等待批准

        if ready and opens:
            new_token = secrets.token_hex(16)
            snap = _snapshot_of(opens)
            c.execute(
                "UPDATE plans SET batch_token=?, batch_mrs=?"
                " WHERE plan_id=? AND revision=?",
                (new_token, json.dumps(snap, ensure_ascii=False), pid, rev))
            _event(c, pid, "plan_batch_ready",
                   {"revision": rev, "mr_count": len(snap)})
            notify("[Plan %s 批量合并待审批] %d 个 MR 全过门禁，"
                   "回复：批组 %s %s" % (pid, len(snap), pid, new_token))


def approve_batch(prefix: str, token: str, actor: str = "app",
                  db: str | Path = DEFAULT_DB, notify=None) -> dict:
    """批组批准：快照一致性校验全过 → 逐 MR 置 approved（幂等）。"""
    if not token:
        raise BatchMergeError("缺少 token", 400)
    from ledger import plan_flow
    notify = notify or (lambda t: print(t, flush=True))
    conn = plan_flow._connect(db)
    try:
        try:
            row = plan_flow._resolve_plan(conn, prefix,
                                          expect_status="materialized")
        except plan_flow.PlanFlowError as e:
            raise BatchMergeError(e.detail, e.code)
        plan_id, revision = row["plan_id"], row["revision"]
        stored = row["batch_token"]
        if not stored or not secrets.compare_digest(token, stored):
            raise BatchMergeError("token 不匹配", 403)
        snap = json.loads(row["batch_mrs"] or "[]")
        if not snap:
            raise BatchMergeError("批组快照为空，无法批准", 409)
        snap_ids = {s["mr_id"] for s in snap}
        changed, to_approve, skipped = [], [], []
        for s in snap:
            mr = conn.execute(
                "SELECT * FROM merge_requests WHERE merge_request_id=?",
                (s["mr_id"],)).fetchone()
            if mr is None:
                changed.append(f"{s['mr_id'][:8]}（不存在）")
                continue
            if mr["status"] in ("approved", "merged"):
                skipped.append(s["mr_id"])  # 幂等：已批/已合跳过
                continue
            if mr["status"] != "open":
                changed.append(f"{s['mr_id'][:8]}（status={mr['status']}）")
            elif mr["head_sha"] != s["head_sha"]:
                changed.append(f"{s['mr_id'][:8]}（head_sha 已漂移）")
            else:
                to_approve.append(s["mr_id"])
        if changed:
            raise BatchMergeError(
                "批组拒绝，以下 MR 与快照不一致：" + "、".join(changed), 409)
        extra = [r["merge_request_id"][:8] for r in _open_mrs(conn, plan_id,
                                                              revision)
                 if r["merge_request_id"] not in snap_ids]
        if extra:
            raise BatchMergeError(
                "批组拒绝，快照外新增 open MR：" + "、".join(extra), 409)
        now = _now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for mr_id in to_approve:
                conn.execute(
                    "UPDATE merge_requests SET status='approved',"
                    " approved_by=?, approved_at=?, updated_at=?"
                    " WHERE merge_request_id=? AND status='open'",
                    (actor, now, now, mr_id))
            _event(conn, plan_id, "plan_batch_approved",
                   {"revision": revision, "actor": actor,
                    "approved": to_approve, "skipped": skipped})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        notify("✅ [Plan %s] 批组已批准：%d 个 MR 置 approved"
               "（合并由 merge gate 逐个执行）" % (plan_id, len(to_approve)))
        return {"plan_id": plan_id, "revision": revision,
                "approved": to_approve, "approved_count": len(to_approve),
                "skipped": skipped}
    finally:
        conn.close()


def inbox_batch_cards(conn) -> list[dict]:
    """inbox 批量卡：batch_token 非空且仍就绪的 materialized 计划。"""
    ensure_batch_columns(conn)
    items = []
    for plan in conn.execute(
            "SELECT * FROM plans WHERE status='materialized'"
            " AND batch_token IS NOT NULL AND batch_token != ''"
            " ORDER BY created_at").fetchall():
        pid, rev = plan["plan_id"], plan["revision"]
        tasks = _plan_tasks(conn, pid, rev)
        if not tasks or not all(t["status"] == "awaiting_merge"
                                for t in tasks):
            continue
        opens = _open_mrs(conn, pid, rev)
        if not opens:
            continue
        snap = json.loads(plan["batch_mrs"] or "[]")
        snap_map = {s["mr_id"]: s["head_sha"] for s in snap}
        mrs = []
        for r in opens:
            mr = conn.execute(
                "SELECT status, head_sha FROM merge_requests"
                " WHERE merge_request_id=?", (r["merge_request_id"],)
            ).fetchone()
            mrs.append({
                "mr_prefix": r["merge_request_id"],
                "title": r["title"],
                "sha_consistent": bool(
                    mr and mr["status"] == "open"
                    and snap_map.get(r["merge_request_id"]) == mr["head_sha"]),
            })
        items.append({
            "kind": "batch_merge",
            "severity": "high",
            "plan_prefix": pid,
            "plan_id": pid,
            "revision": rev,
            "mr_count": len(opens),
            "mrs": mrs,
            "batch_token": plan["batch_token"],
        })
    return items
