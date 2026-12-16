"""DEP-GATE-01：派单入口同仓依赖强制闸门。

入账前（建任务/plan 前置）检测同仓在途任务；命中时必须二选一，否则拒收并
回显检测到的任务清单：
  * --deps <前序任务id前缀,...>：内容先后依赖（调度器阻塞至前序 merged）；
  * --parallel-confirm：确认无内容依赖、接受冲突风险并行——记审计留痕。

在途定义：status NOT IN ('completed','cancelled','rejected')。
同仓判定 v1：合同 repo 绝对路径相等；若新任务带 allowed_paths，再查与在途
任务 allowed_paths 的前缀交集。

系统内部创建 v1 豁免（DEP-GATE-EXEMPT，见各调用处注释）：
  * plan_compiler.materialize 的 stage 物化（计划内部有 depends_on 结构，
    且 plan_gate H1 已校验）——不挂闸门；
  * 合并管道拆单、recovery 重派（均转现有任务/计划物化，不新增用户派单）。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

# 在途：未达任何终态。按账本状态机，真正终态为 merged/superseded/cancelled
# （completed/rejected 非本库合法 status，保留以兼容外部语义）；其余
# draft/pending/dispatched/running/reviewing/changes_requested/awaiting_merge/
# cancel_requested/blocked/failed 均视为在途（活跃或可复活）。
_TERMINAL = ("completed", "cancelled", "rejected", "merged", "superseded")


class DepGateRejected(Exception):
    """同仓在途任务命中且未声明依赖/并行确认——拒收（不建任务/plan）。"""

    def __init__(self, inflight: list[dict]):
        super().__init__(_reject_message(inflight))
        self.inflight = inflight


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _contract_repo(contract: dict) -> str | None:
    repo = contract.get("repo") if isinstance(contract, dict) else None
    return str(repo).strip() if repo else None


def _contract_allowed_paths(contract: dict) -> list[str]:
    if not isinstance(contract, dict):
        return []
    ap = contract.get("allowed_paths") or []
    if isinstance(ap, str):
        ap = [p.strip() for p in ap.split(",") if p.strip()]
    return [str(p).strip() for p in ap if str(p).strip()]


def _parse_contract(text: str) -> dict:
    """tasks.contract 是 JSON 文本（或旧式 "--repo ... --task ..." 串）。"""
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _prefix_overlap(a: list[str], b: list[str]) -> bool:
    """两个 allowed_paths 集合是否存在一方是另一方的路径前缀（同仓判定）。

    语义：任务 A 声明可改 ./foo，任务 B 声明可改 ./foo/bar，二者落盘有交集，
    视为同仓冲突候选。一方空（不限制=可改任意路径）另一方非空 → 也交集；
    双方皆空（无路径信号）→ 不构成 allowed_paths 交集，交由 repo 相等判定。"""
    if not a and not b:
        return False
    if not a or not b:
        return True
    for pa in a:
        for pb in b:
            if pa == pb or pa.startswith(pb.rstrip("/") + "/") \
                    or pb.startswith(pa.rstrip("/") + "/"):
                return True
    return False


def same_repo_pair(new_contract: dict, inflight_contract: dict) -> bool:
    """同仓判定 v1：repo 绝对路径相等，或 allowed_paths 前缀交集。"""
    new_repo = _contract_repo(new_contract)
    old_repo = _contract_repo(inflight_contract)
    if new_repo and old_repo and new_repo == old_repo:
        return True
    if new_repo or old_repo:
        # repo 都不齐全则退回 allowed_paths 判定
        pass
    return _prefix_overlap(_contract_allowed_paths(new_contract),
                           _contract_allowed_paths(inflight_contract))


def find_inflight_same_repo(conn: sqlite3.Connection,
                            new_contract: dict) -> list[dict]:
    """查同仓在途任务。返回 [{task_id,title,status,repo,allowed_paths}]。

    conn 只读亦可；闸门在派单入口（建任务/plan 前置）执行，不建任务。
    """
    placeholders = ",".join("?" * len(_TERMINAL))
    rows = conn.execute(
        f"SELECT task_id, title, status, contract FROM tasks"
        f" WHERE status NOT IN ({placeholders})",
        tuple(_TERMINAL)).fetchall()
    inflight = []
    for r in rows:
        old = _parse_contract(r["contract"])
        if same_repo_pair(new_contract, old):
            inflight.append({
                "task_id": r["task_id"],
                "title": r["title"],
                "status": r["status"],
                "repo": _contract_repo(old),
                "allowed_paths": _contract_allowed_paths(old),
            })
    return inflight


def _reject_message(inflight: list[dict]) -> str:
    lines = ["DEP-GATE-01：同仓在途任务命中，未声明 --deps 依赖或"
             " --parallel-confirm 并行确认，拒收。检测到在途任务："]
    for t in inflight:
        ap = ",".join(t["allowed_paths"]) or "(不限)"
        lines.append(f"  - {t['task_id'][:8]} [{t['status']}] {t['title']}"
                     f" repo={t['repo']} allowed_paths={ap}")
    lines.append("请二选一：1) --deps <前序任务id前缀>（内容先后依赖，调度器阻塞"
                 "至前序 merged）；2) --parallel-confirm（确认无内容依赖、接受"
                 "冲突风险并行，服务端记审计留痕）。")
    return "\n".join(lines)


def record_parallel_confirm(conn: sqlite3.Connection, owner_id: str,
                            inflight: list[dict], actor: str) -> None:
    """parallel-confirm 豁免审计留痕：events 表写一条审计。

    payload 注明豁免的任务对（新任务/计划 owner_id ↔ 在途任务 id）+时间+操作者，
    支持事后按 aggregate_type='dep_gate' 查询。需在调用方写事务内执行。
    """
    from ledger import event_writer as _event_writer
    now = _now()
    payload = {
        "exempt": "parallel_confirm",
        "new_task_id": owner_id,
        "pairs": [{"inflight_task_id": t["task_id"],
                   "title": t.get("title", ""), "status": t.get("status", "")}
                  for t in inflight],
        "time": now,
        "operator": actor,
    }
    _event_writer.insert_event(
        conn, "dep_gate", owner_id, "dep_gate.parallel_confirm",
        actor_type="agent", actor_id=actor or "unknown",
        occurred_at=now, recorded_at=now, payload=payload)


def check_dep_gate(conn: sqlite3.Connection, new_contract: dict, *,
                   deps: list[str] | None = None,
                   parallel_confirm: bool = False,
                   owner_id: str = "pending",
                   actor: str = "dispatch_cli") -> list[dict]:
    """闸门主入口：派单入口在创建任务/plan 前置调用。

    返回命中的在途任务清单（空=无命中，放行）。命中且未给 --deps 且未给
    --parallel-confirm → 抛 DepGateRejected 拒收。给了 --parallel-confirm →
    同事务写审计（调用方需持有写事务）。--deps 声明内容依赖由调度器阻塞，
    闸门放行。
    """
    inflight = find_inflight_same_repo(conn, new_contract)
    if not inflight:
        return []
    if deps:
        # --deps 声明内容先后依赖，调度器负责阻塞至前序 merged——放行。
        return inflight
    if parallel_confirm:
        record_parallel_confirm(conn, owner_id, inflight, actor=actor)
        return inflight
    raise DepGateRejected(inflight)


def query_parallel_confirm_audit(conn: sqlite3.Connection,
                                 owner_id: str | None = None) -> list[dict]:
    """事后查询 parallel-confirm 审计（aggregate_type='dep_gate'）。"""
    sql = ("SELECT aggregate_id, event_id, actor_id, payload_json, recorded_at"
           " FROM events WHERE aggregate_type='dep_gate'"
           " AND event_type='dep_gate.parallel_confirm'")
    args: tuple = ()
    if owner_id:
        sql += " AND aggregate_id=?"
        args = (owner_id,)
    sql += " ORDER BY recorded_at"
    out = []
    for r in conn.execute(sql, args):
        try:
            payload = json.loads(r["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        out.append({
            "aggregate_id": r["aggregate_id"],
            "event_id": r["event_id"],
            "actor_id": r["actor_id"],
            "recorded_at": r["recorded_at"],
            "payload": payload,
        })
    return out
