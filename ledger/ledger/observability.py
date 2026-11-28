"""KPI 事件契约（v1.0 规格书 §6）辅助写入。

公共字段：schema_version / occurred_at≠recorded_at / correlation_id+causation_id
/ actor / host / provider / model / contract_hash。
事件不可原地修改，纠偏走新事件——本模块只 INSERT，不 UPDATE。
host/provider/model/contract_hash 落 payload_json（events 表结构不动，主链路零影响）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

KPI_SCHEMA_VERSION = 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_event(
    conn,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    occurred_at: str | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    actor_type: str = "system",
    actor_id: str | None = None,
    host: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    contract_hash: str | None = None,
    payload: dict | None = None,
    idempotency_key: str | None = None,
    schema_version: int = KPI_SCHEMA_VERSION,
) -> str | None:
    """按 KPI 契约写一条事件；幂等键命中时返回 None（不重复写）。

    occurred_at 默认取当前时间；调用方从外部证据回填时应传证据时间，
    使 occurred_at ≠ recorded_at 成立（外部视角 vs 入账视角）。
    """
    if idempotency_key:
        row = conn.execute(
            "SELECT event_id FROM events WHERE idempotency_key=?",
            (idempotency_key,)).fetchone()
        if row:
            return None
    now = _now()
    occurred = occurred_at or now
    ctx = {k: v for k, v in (("host", host), ("provider", provider),
                             ("model", model), ("contract_hash", contract_hash))
          if v}
    body = dict(payload or {})
    if ctx:
        body["_ctx"] = ctx
    # 负版本段旁路（R2.5 登记例外，理由见 docs/allocator-exceptions.md）：
    # KPI 观测流是旁路信号，不占聚合状态机的正版本段（否则 KPI 噪声会
    # 改变状态版本序列，破坏重放确定性）。版本向下生长：min(0, 现有最小)-1。
    from ledger import event_writer as _event_writer
    event_id, _ = _event_writer.insert_negative_version_event(
        conn, aggregate_type, aggregate_id, event_type,
        actor_type=actor_type, actor_id=actor_id, idempotency_key=idempotency_key,
        occurred_at=occurred, recorded_at=now, payload=body)
    return event_id


# ---------- FIX-19b：合同闸 KPI 观测契约（入 AUTO-1 事件流） ----------
#
# ⚠️ GPT 修正红线：preflight_rejections 拒单率高 ≠ 坏事——拒单是把合同笔误
# 拦在入账前，本身是闸在工作；不给拒单率设"越低越好"目标。北极星是
# Contract Escape Rate：过闸派单后仍冒出合同错误的比例。

ESCAPE_RATE_EVENT = "kpi.contract_escape_rate"


def kpi_preflight_rejections(conn) -> int:
    """preflight_rejections：拒单总数（观测值，不设好坏目标）。"""
    r = conn.execute("SELECT COUNT(*) c FROM events"
                     " WHERE event_type='contract.preflight_rejected'").fetchone()
    return int(r["c"])


def kpi_suggestion_adoption_rate(conn) -> float:
    """L1 建议采纳率 = 已采纳建议 artifact / 全部建议 artifact。"""
    r = conn.execute(
        "SELECT COUNT(*) total, SUM(CASE WHEN json_extract(meta_json,"
        " '$.adopted')=1 THEN 1 ELSE 0 END) adopted FROM artifacts"
        " WHERE kind='contract_fix_suggestion'").fetchone()
    total = r["total"] or 0
    return (r["adopted"] or 0) / total if total else 0.0


def kpi_auto_adoption_count(conn) -> int:
    """指纹信任自动采纳次数（contract_auto_adopted 事件）。"""
    r = conn.execute("SELECT COUNT(*) c FROM events"
                     " WHERE event_type='contract_auto_adopted'").fetchone()
    return int(r["c"])


def kpi_avg_contract_revisions(conn) -> float:
    """平均合同修订次数：每任务最大 revision 的均值（dispatch_contracts）。"""
    r = conn.execute(
        "SELECT AVG(rev) a FROM (SELECT task_id, MAX(revision) rev"
        " FROM dispatch_contracts WHERE task_id IS NOT NULL"
        " GROUP BY task_id)").fetchone()
    return round(r["a"] or 0.0, 3)


def kpi_contract_escape_rate(conn) -> float:
    """Contract Escape Rate（北极星）：已过闸派单（sealed 合同）中，
    派单后仍冒出 contract_infra_error 的比例。

    分母 = 有 sealed 合同且已派单（存在 attempt）的任务数；
    分子 = 其中产生 contract_infra_error artifact 的任务数。
    escape=1 意味着闸没拦住本该拦的合同笔误——目标趋近 0。
    """
    r = conn.execute(
        "SELECT COUNT(DISTINCT dc.task_id) dispatched,"
        " COUNT(DISTINCT a.task_id) escaped"
        " FROM dispatch_contracts dc"
        " LEFT JOIN artifacts a ON a.task_id=dc.task_id"
        "  AND a.kind='contract_infra_error'"
        " WHERE dc.sealed=1 AND dc.task_id IS NOT NULL"
        "  AND EXISTS (SELECT 1 FROM attempts at WHERE at.task_id=dc.task_id)"
        ).fetchone()
    dispatched = r["dispatched"] or 0
    return (r["escaped"] or 0) / dispatched if dispatched else 0.0


def kpi_contract_snapshot(conn) -> dict:
    """五项 KPI 汇总（拒绝率只观测不设目标；escape 越低越好）。"""
    return {
        "contract_escape_rate": kpi_contract_escape_rate(conn),
        "preflight_rejections": kpi_preflight_rejections(conn),
        "suggestion_adoption_rate": round(kpi_suggestion_adoption_rate(conn), 3),
        "auto_adoption_count": kpi_auto_adoption_count(conn),
        "avg_contract_revisions": kpi_avg_contract_revisions(conn),
    }


def record_contract_kpi_snapshot(conn) -> dict:
    """KPI 快照写入事件流（kpi.contract_snapshot，aggregate=contract:global）。"""
    snap = kpi_contract_snapshot(conn)
    write_event(conn, event_type="kpi.contract_snapshot",
                aggregate_type="contract", aggregate_id="global",
                actor_type="system", actor_id="observability",
                payload=snap)
    return snap
