"""RC-03：Scheduler 证据归并与不可变快照（ADR-RECOVERY-v1 §4）。

输入分别是 RC-02 的结构化交付报告、G0/G1 结果和 Scheduler 观测到的
Git 事实。本模块不做模型调用，也不把工人自述改写成已验证事实；调用方必须
为每份输入提供 provenance。5–20KB 的证据包直接存入 artifacts.meta_json.content
（小证据同样直存），不依赖外部文件，超过 20KB 明确拒绝而不静默截断。

保存时 artifact、RECOVERY_* 事件和 recovery_decisions 查询投影在同一事务中
提交。内容相同是幂等重试，内容变化生成新 artifact；旧证据禁止 UPDATE/DELETE。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .recovery_decisions import (
    AGGREGATE_TYPE,
    EVENT_EVIDENCE_READY,
    EVENT_EVIDENCE_SNAPSHOT,
    ST_CREATED,
    ST_EVIDENCE_READY,
    ST_PENDING,
    ConcurrencyError,
    RecoveryDecisionError,
    _insert_event,
    _now,
)

EVIDENCE_SCHEMA_VERSION = 1
INLINE_MIN_BYTES = 5 * 1024
INLINE_MAX_BYTES = 20 * 1024
ARTIFACT_TYPE = "recovery_evidence_snapshot"


class EvidenceSnapshotError(RecoveryDecisionError):
    """证据包缺字段、越界或身份不匹配。"""


def _canonical(evidence: dict) -> str:
    if not isinstance(evidence, dict):
        raise EvidenceSnapshotError("evidence 须为 dict")
    try:
        return json.dumps(evidence, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise EvidenceSnapshotError(f"evidence 不是有限、可序列化的 JSON: {exc}") from exc


def assemble_evidence(*, task_id: str, contract_version: int,
                      delivery_report: dict | None,
                      gate_results: dict, git_facts: dict,
                      provenance: str | dict) -> dict:
    """归并三源输入；保留 RC-02 的 parse_status/evidence_status，不做推断。

    ``contract_version`` 是触发本次恢复时冻结的 task/contract 版本。缺证据可以
    用 None/NOT_AVAILABLE 如实表示，但不能省略三源键或伪造 provenance。
    """
    if not isinstance(task_id, str) or not task_id.strip():
        raise EvidenceSnapshotError("task_id 必填")
    if isinstance(contract_version, bool) or not isinstance(contract_version, int) \
            or contract_version < 1:
        raise EvidenceSnapshotError("contract_version 须为正整数")
    if delivery_report is not None and not isinstance(delivery_report, dict):
        raise EvidenceSnapshotError("delivery_report 须为 RC-02 dict 或 None")
    if not isinstance(gate_results, dict) or not isinstance(git_facts, dict):
        raise EvidenceSnapshotError("gate_results/git_facts 须为 dict")
    if not provenance or not isinstance(provenance, (str, dict)):
        raise EvidenceSnapshotError("provenance 必填且须为非空字符串或 dict")
    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "task_id": task_id,
        "contract_version": contract_version,
        "provenance": provenance,
        "delivery_report": delivery_report,
        "gates": {"G0": gate_results.get("G0"),
                  "G1": gate_results.get("G1")},
        "git": git_facts,
        "collected_at": _now(),
    }


def snapshot_recovery_evidence(conn, decision_id: str, evidence: dict, *,
                               expected_task_version: int | None = None,
                               actor_id: str | None = None) -> dict:
    """原子保存证据快照并推进查询投影；不包含任何模型/外部服务调用。

    返回 artifact_id/sha256/bytes/created。重复提交完全相同的内容不会新增事件
    或改变投影；不同内容以新 artifact_id 保存，原证据保持可读、不可变。
    expected_task_version 可用来丢弃过期调度 tick 组装出的证据。
    """
    body = _canonical(evidence)
    for key in ("task_id", "contract_version", "provenance", "delivery_report",
                "gates", "git"):
        if key not in evidence:
            raise EvidenceSnapshotError(f"evidence 缺字段: {key}")
    raw = body.encode("utf-8")
    if len(raw) > INLINE_MAX_BYTES:
        raise EvidenceSnapshotError(
            f"evidence {len(raw)} bytes 超过 {INLINE_MAX_BYTES} bytes 直存上限；"
            "不得静默截断，请先拆分证据")
    digest = hashlib.sha256(raw).hexdigest()
    # 同 decision + 同内容有稳定身份，进程崩溃后的重试不会生成重复证据。
    artifact_id = "recovery-evidence-" + hashlib.sha256(
        f"{decision_id}\0{digest}".encode()).hexdigest()[:24]
    uri = f"ledger://recovery-evidence/{decision_id}/{artifact_id}"

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT task_id, attempt_id, task_version, status FROM"
            " recovery_decisions WHERE decision_id=?", (decision_id,)).fetchone()
        if not row:
            raise EvidenceSnapshotError(f"unknown decision {decision_id}")
        if evidence["task_id"] != row["task_id"]:
            raise EvidenceSnapshotError("evidence.task_id 与 decision 不一致")
        if evidence["contract_version"] != row["task_version"]:
            raise EvidenceSnapshotError("evidence.contract_version 与 task_version 不一致")
        if expected_task_version is not None \
                and row["task_version"] != expected_task_version:
            raise ConcurrencyError(
                f"{decision_id}: task_version={row['task_version']},"
                f" expected={expected_task_version}")

        existing = conn.execute(
            "SELECT sha256, meta_json FROM artifacts WHERE artifact_id=?",
            (artifact_id,)).fetchone()
        if existing:
            # 稳定 ID 命中但摘要不一致只能由哈希碰撞/带外篡改造成，绝不覆盖。
            if existing["sha256"] != digest:
                raise EvidenceSnapshotError(f"artifact 摘要不一致: {artifact_id}")
            conn.execute("COMMIT")
            return {"artifact_id": artifact_id, "sha256": digest,
                    "bytes": len(raw), "created": False}

        version = conn.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM artifacts WHERE"
            " owner_type=? AND owner_id=? AND artifact_type=?",
            (AGGREGATE_TYPE, decision_id, ARTIFACT_TYPE)).fetchone()[0]
        meta = {
            "provenance": evidence["provenance"],
            "task_id": evidence["task_id"],
            "contract_version": evidence["contract_version"],
            "content": evidence,
            "content_bytes": len(raw),
        }
        conn.execute(
            "INSERT INTO artifacts (artifact_id, task_id, attempt_id, kind, uri,"
            " sha256, meta_json, owner_type, owner_id, artifact_type, version,"
            " content_hash, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (artifact_id, row["task_id"], row["attempt_id"], "recovery_evidence",
             uri, digest, json.dumps(meta, ensure_ascii=False, allow_nan=False),
             AGGREGATE_TYPE, decision_id, ARTIFACT_TYPE, version, digest, _now()))
        _insert_event(
            conn, decision_id, EVENT_EVIDENCE_SNAPSHOT, actor_id=actor_id,
            idempotency_key=f"recovery:{decision_id}:evidence:{artifact_id}",
            payload={"task_id": row["task_id"], "artifact_id": artifact_id,
                     "uri": uri, "sha256": digest, "content_bytes": len(raw),
                     "contract_version": evidence["contract_version"],
                     "provenance": evidence["provenance"]})

        # 快照本身不是状态转移；首次证据另记 EVIDENCE_READY，保证事件回放
        # 与投影一致。已有 EVIDENCE_READY 的新证据只追加快照事件。
        status = row["status"]
        if status in (ST_CREATED, ST_PENDING):
            _insert_event(
                conn, decision_id, EVENT_EVIDENCE_READY, actor_id=actor_id,
                idempotency_key=f"recovery:{decision_id}:evidence-ready:{artifact_id}",
                payload={"from": status, "to": ST_EVIDENCE_READY,
                         "task_id": row["task_id"], "artifact_id": artifact_id,
                         "evidence_sha256": digest})
            status = ST_EVIDENCE_READY
        elif status != ST_EVIDENCE_READY:
            raise EvidenceSnapshotError(
                f"状态 {status} 已消费诊断输入；变化证据须开新 decision")
        conn.execute(
            "UPDATE recovery_decisions SET status=?, evidence_sha256=?,"
            " evidence_json=?, updated_at=? WHERE decision_id=?",
            (status, digest, body, _now(), decision_id))
        conn.execute("COMMIT")
        return {"artifact_id": artifact_id, "sha256": digest,
                "bytes": len(raw), "created": True}
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def load_recovery_evidence(conn, artifact_id: str) -> dict:
    """读取直存证据并校验 SHA-256；拒绝把 ledger:// URI 当本地路径打开。"""
    row = conn.execute(
        "SELECT sha256, meta_json FROM artifacts WHERE artifact_id=?"
        " AND artifact_type=?", (artifact_id, ARTIFACT_TYPE)).fetchone()
    if not row:
        raise EvidenceSnapshotError(f"unknown recovery evidence {artifact_id}")
    meta = json.loads(row["meta_json"])
    body = _canonical(meta.get("content"))
    if hashlib.sha256(body.encode("utf-8")).hexdigest() != row["sha256"]:
        raise EvidenceSnapshotError(f"recovery evidence 校验失败: {artifact_id}")
    return meta["content"]
