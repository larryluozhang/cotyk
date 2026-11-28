"""Owner 三档撤回（G15 v2 委托批准的撤回机制）。

三档（任务合同 §4）：
1. 全局开关   global_off       —— 关整个 G15 委托自动批准（所有 tier）
2. scope 撤销  scope_revoke     —— 撤某一档（tier）的委托（high/critical/...）
3. 单 MR 撤销  mr_revoke        —— 撤单个 MR 的委托批准

语义（递增 epoch + 失效在途 job + 阻止未执行 merge + 记录）：
- 每档撤回都递增 g15_revoke_state.epoch（与 delegation_epoch 独立计数，
  收结果重验时一并比对，epoch 变 → 在途 job stale 拒收）；
- 在途 job（PENDING/REVIEWING/ELIGIBILITY_CHECK）按档位命中即置 REJECTED
  （stale_at 落原因），下一 tick 按新证据自动重审；
- 未执行 merge 的 DELEGATED_APPROVED（status=approved 且未 merged）MR 命中
  即回 g15_status=blocked + status 回 open（批准作废，走人工），已 merged
  的不动（已合并走独立 revert 机制，不在本模块）；
- 全部写 g15_revoke_log（追加式）+ events（realm 事件，KPI 契约）。

恢复（restore=True）只翻全局/scope 开关，不回捞已 REJECTED 的 job——
job 由新证据哈希自动重审（INV-04 的另一面）。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timezone

VALID_SCOPES = ("global", "tier:high", "tier:critical", "tier:standard",
                "tier:low", "mr")


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_revoke_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_revoke_state (
          scope        TEXT PRIMARY KEY,      -- global / tier:<t> / mr:<id>
          revoked      INTEGER NOT NULL DEFAULT 0,
          epoch        INTEGER NOT NULL DEFAULT 0,
          reason       TEXT,
          actor_id     TEXT,
          updated_at   TEXT NOT NULL
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_revoke_log (
          log_id       TEXT PRIMARY KEY,
          scope        TEXT NOT NULL,
          action       TEXT NOT NULL,          -- revoke / restore
          epoch        INTEGER NOT NULL,
          mr_id        TEXT,
          reason       TEXT,
          actor_id     TEXT,
          created_at   TEXT NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_revoke_log_scope"
                 " ON g15_revoke_log(scope, created_at)")


def current_epoch(conn: sqlite3.Connection, scope: str = "global") -> int:
    ensure_revoke_schema(conn)
    row = conn.execute(
        "SELECT epoch FROM g15_revoke_state WHERE scope=?",
        (scope,)).fetchone()
    return int(row[0]) if row else 0


def is_revoked(conn: sqlite3.Connection, *, tier: str | None = None,
               mr_id: str | None = None) -> tuple[bool, str]:
    """判定某 MR/tier 是否被撤回命中。返回 (revoked, hit_scope)。
    优先级：单 MR > scope(tier) > 全局。"""
    ensure_revoke_schema(conn)
    if mr_id and tier is None:
        row = conn.execute(
            "SELECT risk_tier FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        if row and row[0]:
            tier = row[0]
    if mr_id:
        row = conn.execute(
            "SELECT revoked FROM g15_revoke_state WHERE scope=?",
            (f"mr:{mr_id}",)).fetchone()
        if row and row[0]:
            return True, f"mr:{mr_id}"
    if tier:
        row = conn.execute(
            "SELECT revoked FROM g15_revoke_state WHERE scope=?",
            (f"tier:{tier}",)).fetchone()
        if row and row[0]:
            return True, f"tier:{tier}"
    row = conn.execute(
        "SELECT revoked FROM g15_revoke_state WHERE scope='global'"
    ).fetchone()
    if row and row[0]:
        return True, "global"
    return False, ""


def _bump_epoch(conn: sqlite3.Connection, scope: str, revoked: bool,
                reason: str, actor_id: str) -> int:
    now = _iso()
    conn.execute(
        "INSERT INTO g15_revoke_state (scope, revoked, epoch, reason,"
        " actor_id, updated_at) VALUES (?,?,1,?,?,?)"
        " ON CONFLICT(scope) DO UPDATE SET revoked=?,"
        " epoch=epoch+1, reason=?, actor_id=?, updated_at=?",
        (scope, 1 if revoked else 0, reason, actor_id, now,
         1 if revoked else 0, reason, actor_id, now))
    row = conn.execute(
        "SELECT epoch FROM g15_revoke_state WHERE scope=?",
        (scope,)).fetchone()
    return int(row[0])


def _log(conn: sqlite3.Connection, scope: str, action: str, epoch: int,
         mr_id: str | None, reason: str, actor_id: str) -> str:
    log_id = f"rvk-{secrets.token_hex(8)}"
    conn.execute(
        "INSERT INTO g15_revoke_log (log_id, scope, action, epoch, mr_id,"
        " reason, actor_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (log_id, scope, action, epoch, mr_id, reason, actor_id, _iso()))
    return log_id


def _invalidate_jobs(conn: sqlite3.Connection, *, tier: str | None,
                     mr_id: str | None, reason: str) -> int:
    """失效在途 job（PENDING/REVIEWING/ELIGIBILITY_CHECK → REJECTED）。
    按档位命中：mr_id 精确 / tier 匹配 / 全局全部。返回失效数。"""
    from ledger.g15_jobs import ACTIVE_STATUSES, JOB_REJECTED, ensure_g15_jobs_schema
    ensure_g15_jobs_schema(conn)
    iso_now = _iso()
    if mr_id:
        where, args = "merge_request_id=?", (mr_id,)
    elif tier:
        where, args = "risk_tier=?", (tier,)
    else:
        where, args = "1=1", ()
    cur = conn.execute(
        f"UPDATE g15_jobs SET status=?, stale_at=?, stale_reason=?,"
        f" updated_at=? WHERE status IN ({','.join('?' * len(ACTIVE_STATUSES))})"
        f" AND {where}",
        (JOB_REJECTED, iso_now, f"owner_revoke:{reason}", iso_now,
         *ACTIVE_STATUSES, *args))
    return cur.rowcount


def _block_unmerged_mrs(conn: sqlite3.Connection, *, tier: str | None,
                        mr_id: str | None, reason: str) -> int:
    """阻止未执行 merge 的委托批准 MR：status=approved 且未 merged →
    g15_status=blocked + status 回 open（批准作废，走人工）。已 merged 不动
    （已合并走独立 revert 机制）。"""
    if mr_id:
        where, args = "merge_request_id=?", (mr_id,)
    elif tier:
        where, args = "risk_tier=?", (tier,)
    else:
        where, args = "1=1", ()
    cur = conn.execute(
        f"UPDATE merge_requests SET g15_status='blocked', status='open',"
        f" approved_by=NULL, approved_at=NULL, updated_at=?"
        f" WHERE status='approved' AND g15_status='approved' AND {where}",
        (_iso(), *args))
    return cur.rowcount


def revoke(conn: sqlite3.Connection, *, scope: str, reason: str,
           actor_id: str, mr_id: str | None = None,
           tier: str | None = None) -> dict:
    """owner 撤回（三档统一入口）。scope ∈ {global, tier:<t>, mr}。
    返回 {ok, epoch, jobs_invalidated, mrs_blocked, log_id}。"""
    ensure_revoke_schema(conn)
    if scope not in ("global", "tier", "mr"):
        raise ValueError(f"非法 scope: {scope}（须为 global/tier/mr）")
    if scope == "tier" and tier not in ("high", "critical", "standard", "low"):
        raise ValueError(f"非法 tier: {tier}")
    if scope == "mr" and not mr_id:
        raise ValueError("scope=mr 必须给 mr_id")
    full_scope = (f"tier:{tier}" if scope == "tier"
                  else f"mr:{mr_id}" if scope == "mr" else "global")
    epoch = _bump_epoch(conn, full_scope, True, reason, actor_id)
    jobs = _invalidate_jobs(conn, tier=tier if scope == "tier" else None,
                            mr_id=mr_id if scope == "mr" else None,
                            reason=reason)
    mrs = _block_unmerged_mrs(conn, tier=tier if scope == "tier" else None,
                              mr_id=mr_id if scope == "mr" else None,
                              reason=reason)
    log_id = _log(conn, full_scope, "revoke", epoch,
                  mr_id if scope == "mr" else None, reason, actor_id)
    # realm 事件（KPI 契约；与 delegation 撤回同流，供审计回放）
    try:
        from ledger.event_writer import insert_event
        insert_event(conn, "realm", "g15-revoke", "g15.revoke",
                     actor_type="human", actor_id=actor_id,
                     occurred_at=_iso(), recorded_at=_iso(),
                     payload={"scope": full_scope, "epoch": epoch,
                              "reason": reason, "jobs_invalidated": jobs,
                              "mrs_blocked": mrs})
    except Exception:
        pass                                # 老库无 events 表不阻断撤回
    return {"ok": True, "scope": full_scope, "epoch": epoch,
            "jobs_invalidated": jobs, "mrs_blocked": mrs, "log_id": log_id}


def restore(conn: sqlite3.Connection, *, scope: str, actor_id: str,
            reason: str = "restore") -> dict:
    """恢复委托（只翻开关，不回捞已 REJECTED 的 job——新证据自动重审）。"""
    ensure_revoke_schema(conn)
    full_scope = scope
    epoch = _bump_epoch(conn, full_scope, False, reason, actor_id)
    log_id = _log(conn, full_scope, "restore", epoch, None, reason, actor_id)
    return {"ok": True, "scope": full_scope, "epoch": epoch, "log_id": log_id}


def list_revoke_state(conn: sqlite3.Connection) -> list[dict]:
    """管理台数据源：当前撤回状态 + 最近 50 条日志。"""
    ensure_revoke_schema(conn)
    states = [dict(r) for r in conn.execute(
        "SELECT * FROM g15_revoke_state ORDER BY updated_at DESC")]
    logs = [dict(r) for r in conn.execute(
        "SELECT * FROM g15_revoke_log ORDER BY created_at DESC LIMIT 50")]
    return {"states": states, "logs": logs}
