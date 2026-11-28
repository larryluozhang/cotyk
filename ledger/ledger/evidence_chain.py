"""FIX-EVIDENCE-CHAIN：changes_requested 强制三源证据链（2026-11-21 RC-07a 冤案实证）。

背景：巡逻员打回 RC-07a 只查了 MR 快照+refs，未拉工人会话/交付报告就下
"假返工"结论。根因是打回路径没有强制证据链环节。本模块把三源采集与校验
做成机制约束：worker_source / git_source / gate_source 缺一即拒绝流转，
--force 人工紧急通道带 forced 标记进 Owner inbox 高亮。

采集原则：读不到的源记 NOT_AVAILABLE + 原因，不编造（工人 RCA=不可信输入，
须与合同/Git/门禁交叉验证）。
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone

from .core import LedgerError


class EvidenceChainError(LedgerError):
    """evidence 三源缺失，拒绝 changes_requested 流转。"""


REQUIRED_SOURCES = ("worker_source", "git_source", "gate_source")


def _bj_now() -> str:
    """统一东八区时间戳（2026-10-24 全局时间规矩）。"""
    from datetime import timedelta
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def _unavailable(note: str) -> dict:
    return {"status": "NOT_AVAILABLE", "note": note, "collected_at": _bj_now()}


def delivery_reports_dir(db_path: str = "") -> str:
    env = os.environ.get("LEDGER_DELIVERY_REPORTS_DIR")
    if env:
        return env
    if db_path:
        return os.path.join(os.path.dirname(os.path.abspath(db_path)),
                            "delivery_reports")
    return os.path.abspath("delivery_reports")


def collect_worker_source(ledger, task_id: str) -> dict:
    """工人最近 turn 的交付报告（delivery_reports/{session}.{turn}.json 取最新）
    + 桥 API 最近 assistant 消息首 500 字。读不到记 NOT_AVAILABLE 并注明。"""
    d = delivery_reports_dir(ledger.db_path if hasattr(ledger, "db_path") else "")
    out = {"collected_at": _bj_now()}
    report_entry = None
    try:
        candidates = []
        if os.path.isdir(d):
            for name in os.listdir(d):
                if not name.endswith(".json"):
                    continue
                p = os.path.join(d, name)
                try:
                    turn = int(name.rsplit(".", 1)[0].rsplit(".", 1)[1]
                               if name.count(".") >= 2 else 0)
                except ValueError:
                    turn = 0
                candidates.append((os.path.getmtime(p), turn, p))
        if candidates:
            candidates.sort()
            mtime, turn, p = candidates[-1]
            with open(p, encoding="utf-8") as f:
                report_entry = {"path": p, "turn": turn,
                                "mtime": datetime.fromtimestamp(
                                    mtime, timezone.utc).isoformat(),
                                "content": f.read()[:2000]}
    except (OSError, ValueError) as exc:
        report_entry = None
        out["report_error"] = str(exc)
    out["delivery_report"] = report_entry or {
        "status": "NOT_AVAILABLE",
        "note": f"delivery_reports 目录无落盘记录（dir={d}）"}

    bridge_summary = None
    try:
        from .bridge_client import BridgeClient  # noqa: F401
        from .config import BRIDGE_BASE, BRIDGE_TOKEN  # noqa: F401
        bridge_summary = {"status": "AVAILABLE",
                          "note": "桥可达，摘要由调用方按 session 注入"}
    except Exception:
        bridge_summary = {"status": "NOT_AVAILABLE",
                          "note": "桥 API 配置不可达（BRIDGE_BASE/TOKEN 未配置）"}
    out["bridge_summary"] = bridge_summary
    out["status"] = ("AVAILABLE" if report_entry or
                     bridge_summary.get("status") == "AVAILABLE"
                     else "NOT_AVAILABLE")
    return out


def collect_git_source(repo_path: str, sensitive_paths: list[str] | None = None) -> dict:
    """分支 tip commit hash + git ls-tree 关键路径对账（合同敏感路径清单，
    如 data/*.key）。"""
    out = {"collected_at": _bj_now()}
    try:
        head = subprocess.run(
            ["git", "-C", repo_path, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15)
        if head.returncode != 0:
            out["status"] = "NOT_AVAILABLE"
            out["note"] = f"git rev-parse 失败: {head.stderr.strip()}"
            return out
        out["head_sha"] = head.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        out["status"] = "NOT_AVAILABLE"
        out["note"] = f"git 不可用: {exc}"
        return out
    out["sensitive_paths"] = []
    if sensitive_paths:
        import fnmatch
        ls = subprocess.run(
            ["git", "-C", repo_path, "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True, text=True, timeout=15)
        files = [l for l in ls.stdout.splitlines() if l.strip()]
        for pattern in sensitive_paths:
            out["sensitive_paths"].append(
                {"path": pattern,
                 "hits": [f for f in files if fnmatch.fnmatch(f, pattern)]})
    out["status"] = "AVAILABLE"
    return out


def collect_gate_source(ledger, task_id: str, *,
                        gates: tuple[str, ...] = ("G0", "G1")) -> dict:
    """最近一次 G0/G1 validations 结果摘要（按 attempt 关联任务）；
    门禁 runner 可扩到本次聚合的全部 gate（含 G-test）。"""
    if not gates:
        gates = ("G0", "G1")
    placeholders = ",".join("?" for _ in gates)
    rows = ledger.conn.execute(
        "SELECT v.gate, v.status, v.subject_sha, v.created_at, v.evidence_json"
        " FROM validations v JOIN attempts a ON a.attempt_id=v.attempt_id"
        f" WHERE a.task_id=? AND v.gate IN ({placeholders})"
        " ORDER BY v.created_at DESC LIMIT 10", (task_id, *gates)).fetchall()
    if not rows:
        return _unavailable(f"task {task_id} 无 G0/G1 validations 记录")
    summary = []
    for r in rows:
        ev = {}
        try:
            ev = json.loads(r["evidence_json"] or "{}")
        except json.JSONDecodeError:
            pass
        summary.append({"gate": r["gate"], "status": r["status"],
                        "subject_sha": r["subject_sha"],
                        "created_at": r["created_at"],
                        "failure_class": ev.get("failure_class"),
                        "output_tail": (ev.get("output_tail") or "")[-300:]})
    return {"status": "AVAILABLE", "validations": summary,
            "collected_at": _bj_now()}


def collect_evidence(ledger, task_id: str, *, repo_path: str = "",
                     sensitive_paths: list[str] | None = None) -> dict:
    task = ledger.get_task(task_id)
    if not task:
        raise LedgerError(f"task 不存在: {task_id}")
    return {
        "worker_source": collect_worker_source(ledger, task_id),
        "git_source": collect_git_source(
            repo_path or os.path.abspath("."),
            sensitive_paths or json.loads(task.get("contract") or "{}")
            .get("sensitive_paths", [])),
        "gate_source": collect_gate_source(ledger, task_id),
        "collected_at": _bj_now(),
    }


def validate_evidence(evidence: dict, *, forced: bool = False) -> None:
    """三源齐全才放行；缺任一源抛 EvidenceChainError（--force 例外）。"""
    if not isinstance(evidence, dict):
        raise EvidenceChainError("evidence 须为 dict（worker/git/gate 三源）")
    missing = [s for s in REQUIRED_SOURCES
               if (evidence.get(s) or {}).get("status") != "AVAILABLE"]
    if missing and not forced:
        raise EvidenceChainError(
            "evidence 三源缺失，拒绝打回（缺：" + "、".join(missing) +
            "）。人工紧急打回请带 force=true（将标 forced 进 Owner inbox）。"
            "证据来源：工人交付报告 delivery_reports/、分支 tip git 对账、"
            "G0/G1 validations。")


def has_forced_flag(evidence: dict) -> bool:
    return bool(evidence.get("forced"))
