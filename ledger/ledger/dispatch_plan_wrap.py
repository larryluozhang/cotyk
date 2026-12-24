"""派工→计划缝合（FIX-26）：把派工合同 wrap 成单 stage 计划，先入 plan 审批。

- wrap_dispatch_plan：contract dict + title → plan JSON（纯函数，不碰库）；
  plan_id=disp-<uuid8>，由合同关键内容 uuid5 派生——同一派工句/合同重发
  得到同一 plan_id，天然幂等（重复提交被 submit_wrapped 的状态检查拦住）；
- submit_wrapped：幂等提交。已有 plan 非 rejected → 原样返回不重复建；
  rejected → revision+1 重提。停在 awaiting_approval，批准后由
  plan_scheduler（run_mode=auto）自动 start 并把 stage 任务放行到 pending，
  Dispatcher 照常派单。

字段与 plan_compiler.compile_task_contract 的消费逐一对齐：
- backend/host/allowed_paths/prompt 只放 stage；
- judge/gates/repo/branch_base/g0_command 放 stage.contract_overrides；
- judge/judge_backend 双写（runtime gates 读 judge_backend，plan_gate H1 查 judge）；
- branch_base 缺省 main；target_branch/deadline_minutes 等运行时键透传。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from ledger.plan_flow import PlanFlowError, submit_plan
from ledger.contract_preflight import release_gates_for

# 参与 plan_id 派生的合同键：内容相同 → 同一计划；prompt 变了 → 新计划
_IDENTITY_KEYS = ("title", "backend", "host", "repo", "prompt", "g0_command",
                  "gates", "allowed_paths", "judge", "judge_backend")

# 透传进 stage.contract_overrides 的键（CONTRACT_KEYS 之外的运行时键也带上，
# plan_compiler 物化后任务合同与直派合同逐字段一致）
_OVERRIDE_KEYS = ("judge", "judge_backend", "gates", "repo", "branch_base",
                  "g0_command", "target_branch", "deadline_minutes",
                  "max_silent_minutes", "skip_preflight", "release_assets")

_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "task-ledger:dispatch_plan_wrap")


def _identity_text(title: str, contract: dict) -> str:
    payload = {k: contract.get(k) for k in _IDENTITY_KEYS}
    payload["title"] = title
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def plan_id_for(title: str, contract: dict) -> str:
    """同一派工内容 → 同一 plan_id（幂等的关键）。"""
    return "disp-" + uuid.uuid5(_NAMESPACE, _identity_text(title, contract)).hex[:8]


def route_summary(plan: dict) -> str:
    """单行阶段路由摘要（stdout/通知共用）。"""
    lines = []
    for s in plan.get("stages") or []:
        lines.append("%s %s@%s repo=%s allowed_paths=%s" % (
            s.get("key") or s.get("stage_id"), s.get("backend"), s.get("host"),
            s.get("repo"), json.dumps(s.get("allowed_paths") or [],
                                      ensure_ascii=False)))
    return "\n".join(lines)


def wrap_dispatch_plan(title: str, contract: dict, revision: int = 1) -> dict:
    """派工合同 → 单 stage 计划 JSON（纯函数）。缺 judge/branch_base 兜底。

    REL 合同（标题/objective/prompt 含 REL/发版/release）自动附加发布类
    门禁 REL-release-assets / REL-endpoint-wiring（rel-1.1.16 空转与
    wire-canonical-01 端点没通的教训：发布类验收不能只靠 judge 事后发现）。
    """
    backend = contract["backend"]
    host = contract["host"]
    judge = contract.get("judge_backend") or contract.get("judge") or "codex"
    overrides = {}
    for k in _OVERRIDE_KEYS:
        v = contract.get(k)
        if v not in (None, "", []):
            overrides[k] = v
    overrides.setdefault("judge", judge)
    overrides.setdefault("judge_backend", judge)
    # TARGET-BRANCH-HEAL-20261222：branch_base 不再缺省写死 "main"。
    # 仓库默认分支不是 main（unwalled-api=che、skill-library=master）时，
    # 门禁/合并拿到不存在的 ref 会把真交付误判成 empty_delivery（12-21 两
    # 个 MR 实证）。缺省就留空，由 ledger/target_branch.py 按远端实际默认
    # 分支解析，探测不到则显式转人工——绝不猜。stage key 仍叫 "main"，
    # 那只是阶段名，不是分支名。
    overrides.pop("branch_base", None)
    overrides.pop("target_branch", None)
    for key in ("branch_base", "target_branch"):
        value = contract.get(key)
        if isinstance(value, str) and value.strip():
            overrides[key] = value.strip()
    overrides["repo"] = contract["repo"]
    overrides["g0_command"] = contract.get("g0_command") or "true"
    base_gates = list(contract.get("gates") or ["G0", "G1"])
    rel_gates = [g for g in release_gates_for(contract, title)
                 if g not in base_gates]
    gates = base_gates + rel_gates
    overrides["gates"] = gates
    if rel_gates:
        assets = contract.get("release_assets") or {}
        overrides.setdefault("release_assets",
                             {"dist_dir": assets.get("dist_dir") or "dist"})
    stage = {
        "key": "main",
        "stage_id": "main",
        "objective": title,
        "backend": backend,
        "host": host,
        "repo": contract["repo"],
        "allowed_paths": contract.get("allowed_paths") or ["./"],
        "prompt": contract["prompt"],
        "contract_overrides": overrides,
    }
    return {
        "plan_id": plan_id_for(title, contract),
        "revision": revision,
        "objective": title,
        "mode": "M1",
        "risk": "low",
        "run_mode": "auto",
        "stages": [stage],
    }


def existing_plan(db: str | Path, plan_id: str) -> dict | None:
    """查已有计划最新 revision 的 (status, revision, approval_token)；无表返回 None。"""
    from ledger import db as _db
    conn = _db.connect(str(db), read_only=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
        if "approval_token" not in cols:
            return None
        row = conn.execute(
            "SELECT plan_id, revision, status, approval_token FROM plans"
            " WHERE plan_id=? ORDER BY revision DESC LIMIT 1",
            (plan_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def submit_wrapped(title: str, contract: dict, db: str | Path,
                   actor: str = "dispatch", notify=None) -> dict:
    """幂等提交 wrapped plan：非 rejected 已存在 → 原样返回；rejected → 下一版。"""
    existing = existing_plan(db, plan_id_for(title, contract))
    revision = 1
    if existing:
        if existing["status"] != "rejected":
            return {"plan_id": existing["plan_id"],
                    "revision": existing["revision"],
                    "status": existing["status"],
                    "approval_token": existing.get("approval_token"),
                    "idempotent": True}
        revision = existing["revision"] + 1
    plan = wrap_dispatch_plan(title, contract, revision=revision)
    try:
        result = submit_plan(plan, actor=actor, db=db, notify=notify)
    except PlanFlowError as e:
        raise PlanFlowError(f"wrapped plan 提交失败：{e.detail}", e.code) from e
    result["route_summary"] = route_summary(plan)
    return result
