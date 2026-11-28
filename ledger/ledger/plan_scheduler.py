"""计划调度器（FIX-13a）：run_mode=scheduled/auto 的自动启动。

FIX-32：tick 末尾执行 close_completed_plans——materialized+已启动 且
全部 stage task ∈ {merged,cancelled} 的计划自动闭环到 completed
（写 completed_at + plan_completed 事件，幂等）。选择 tick 而非 GET
/plans 惰性计算：闭环是写路径副作用，放只读 API 会在每次列表刷新
产生隐式写与事件噪音；tick 既有周期语义天然承载。

- run_at='free_window' → 进入免费窗（23-09 Asia/Shanghai）即启动；
- run_at=ISO → 到点启动；
- run_mode='auto' → 立即尝试启动；
- 到点但依赖未满足 → 保持等待，每 30 分钟通知一次（sched_last_notify 节流），
  原因写入 plans.start_blocked_reason（inbox plan_item 可见）。

免费窗判定：本模块定义 in_free_window（东八区 23:00-次日 09:00），
与 recovery 的挂起窗口（quota hold_until）互不复用——前者是时段窗，
后者是绝对到期时间；语义不同，各自维护。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os

from ledger import plan_ops

BJT = timezone(timedelta(hours=8))

NOTIFY_INTERVAL_MINUTES = 30


def in_free_window(now: datetime | None = None) -> bool:
    """免费窗判定：北京时间 23:00-次日 09:00（含 23 点，不含 9 点）。"""
    now = now or datetime.now(timezone.utc)
    hour = now.astimezone(BJT).hour
    return hour >= 23 or hour < 9


def _due(row, now: datetime) -> bool:
    run_mode = row["run_mode"]
    if run_mode == "auto":
        return True
    if run_mode != "scheduled":
        return False
    run_at = row["run_at"]
    if not run_at:
        return False
    if run_at == "free_window":
        return in_free_window(now)
    try:
        due = datetime.fromisoformat(run_at)
    except ValueError:
        return False
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return now >= due


def _should_notify(row, now: datetime) -> bool:
    last = row["sched_last_notify"]
    if not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:
        return True
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    return now - last_dt >= timedelta(minutes=NOTIFY_INTERVAL_MINUTES)


def _release_stage_tasks(db: str | Path, plan_id: str, revision: int) -> list[str]:
    """FIX-26：计划启动后把仍处 draft 的 stage 任务放行到 pending。

    Dispatcher 只派 status='pending' 的任务（materialize 建的是 draft），
    内部依赖由 Dispatcher 的 ready_tasks 按 task_dependencies 再核一道。
    幂等：仅 draft 参与放行，重复 tick 不会重复迁移。
    """
    from ledger.core import Ledger
    led = Ledger(db)
    released = []
    try:
        rows = led.conn.execute(
            "SELECT task_id FROM tasks WHERE plan_id=? AND plan_revision=?"
            " AND status='draft'", (plan_id, revision)).fetchall()
        for r in rows:
            led.transition_task(r["task_id"], "pending",
                                actor_type="system", actor_id="plan_scheduler")
            released.append(r["task_id"])
    finally:
        led.close()
    return released


def tick(db: str | Path = plan_ops.DEFAULT_DB, notify=None,
         now: datetime | None = None) -> dict:
    """调度 tick：扫描待启动的 scheduled/auto 计划，逐个尝试启动。

    返回 {started: [...], waiting: [...], skipped: n}。notify 失败不阻断。
    """
    notify = notify or (lambda *_: None)
    now = now or datetime.now(timezone.utc)
    conn = plan_ops._connect(db)
    started, waiting, skipped = [], [], 0
    completed = []
    # ADR-REALM-003 控制面单写者租约（防备份恢复脑裂）：拿不到租约本 tick 不写。
    from ledger import realm as ledger_realm
    try:
        ledger_realm.migrate_up(conn)
        takeover: list = []
        ledger_realm.acquire_control_plane_lease(  # FIX-20261121-2：与 dispatch.tick 同 holder——同进程两组件共用 realm 租约，异名互相 fencing 致派单全瘫
            conn, f"runner:{os.getpid()}", takeover_reason_out=takeover)
        if takeover and takeover[0]:  # FIX-20261128：死 holder/过期接管可见化
            print(f"[plan_scheduler] control-plane lease taken over"
                  f" ({takeover[0]})", flush=True)
    except ledger_realm.ControlPlaneFenced as exc:
        print(f"[plan_scheduler] control-plane fenced: {exc}", flush=True)
        conn.close()
        return {"started": [], "waiting": [], "skipped": 0, "fenced": True}
    except Exception as exc:  # 老库迁移失败不阻断原语义（渐进迁移）
        print(f"[plan_scheduler] realm lease unavailable: {exc}", flush=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            completed = plan_ops.close_completed_plans(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        for item in completed:
            try:
                notify("✅ 计划已完成：%s Rev%d（全部节点终态，自动闭环）"
                       % (item["plan_id"], item["revision"]))
            except Exception as e:
                print(f"[plan_scheduler] notify failed: {e}", flush=True)
        rows = conn.execute(
            "SELECT plan_id, revision, run_mode, run_at, started_at,"
            " sched_last_notify FROM plans WHERE status='materialized'"
            " AND started_at IS NULL AND run_mode IN ('auto','scheduled')"
            " ORDER BY created_at").fetchall()
        for row in rows:
            if not _due(row, now):
                skipped += 1
                continue
            prefix = row["plan_id"]
            try:
                result = plan_ops.start_plan(prefix, actor="scheduler",
                                             db=db)
                result["released_tasks"] = _release_stage_tasks(
                    db, result["plan_id"], result["revision"])
                started.append(result)
                try:
                    notify("⏰ 计划到点自动启动：%s Rev%d" % (
                        result["plan_id"], result["revision"]))
                except Exception as e:
                    print(f"[plan_scheduler] notify failed: {e}", flush=True)
            except plan_ops.PlanOpsError as e:
                # 保持等待：记原因；通知按 30 分钟节流（只有真通知才重锚）
                should_notify = _should_notify(row, now)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if should_notify:
                        conn.execute(
                            "UPDATE plans SET start_blocked_reason=?,"
                            " sched_last_notify=? WHERE plan_id=? AND"
                            " revision=?",
                            (e.detail, now.isoformat(), row["plan_id"],
                             row["revision"]))
                    else:
                        conn.execute(
                            "UPDATE plans SET start_blocked_reason=?"
                            " WHERE plan_id=? AND revision=?",
                            (e.detail, row["plan_id"], row["revision"]))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                waiting.append({"plan_id": row["plan_id"],
                                "revision": row["revision"],
                                "reason": e.detail,
                                "notified": should_notify})
                if should_notify:
                    try:
                        notify("⏳ 计划 %s 到点但暂不能启动，保持等待：%s"
                               % (row["plan_id"], e.detail))
                    except Exception as e:
                        print(f"[plan_scheduler] notify failed: {e}",
                              flush=True)
    finally:
        conn.close()
    return {"started": started, "waiting": waiting, "skipped": skipped,
            "completed": completed}
