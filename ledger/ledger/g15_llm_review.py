"""G15-LLM-A：critical/high 审批接入 LLM 复核（A 保守档，owner 定案）。

接线位置：merge_gate._run_g15 确定性扫描 blocking=false 之后。分级执行：
- high：LLM 审 diff。approve → 自动批准合并（审计 llm_auto_merge）；
  reject → g15 blocked 附理由转人工。
- critical：LLM 只出预审建议（verdict/理由），附在审批卡上供 owner 参考；
  任何 verdict 都不自动、无倒计时，g15 流程照旧等人工。
- LLM 调用失败/超时/预算尽 → fail-closed 转人工（evidence 记 ESCALATE_HUMAN），
  绝不静默放行。
- 幂等：同一 MR 的 LLM 复核只调一次（merge_decisions 存在 llm_g15_judge
  即跳过）。
- 红线：critical 永不自动；每次 LLM 判断落审计含 model_id 与耗时。

LLM 调用走 RecoveryLLMRouter（gate='g15_recovery_judge'，verifier_config
三级覆盖的既有 gate 域）。verifier_config 的 tier 合法值是 low/high，本模块
把变更风险档位映射为：high → llm_tier='high'（用高配模型审），
critical → llm_tier='low'（建议性质，不用高配档）。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

GATE = "g15_recovery_judge"
DECISION_JUDGE = "llm_g15_judge"
DECISION_AUTO = "llm_auto_merge"

DIFF_MAX_CHARS = 6000        # diff 摘要截断上限（防撑爆 prompt）
FILELIST_MAX = 50            # 文件清单截断上限
REASON_MAX_CHARS = 500       # 理由落库截断上限

_VERDICT_RE = re.compile(r"VERDICT\s*:\s*(APPROVE|REJECT)", re.IGNORECASE)

_SYSTEM_PROMPT_PATH = (Path(__file__).resolve().parent / "prompts"
                       / "g15_recovery_judge_system.txt")


def load_system_prompt() -> str:
    return _SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")


def build_review_prompt(mr, report: dict, data: dict) -> str:
    """组装复核 prompt：diff 摘要 + 文件清单 + 确定性扫描结果。
    JUDGE-EVPACK：critical/high 档附全量 diff（排除二进制/锁文件，超
    FULL_DIFF_MAX_CHARS 截断并标注 truncated）；low/standard 不带，
    省 token。全量 diff 缺失（采集降级）时标注，绝不静默当空 diff。"""
    from ledger.change_risk import FULL_DIFF_MAX_CHARS
    # files 的两种来源口径不同：change_risk.analyze 给 [(status, path)]，
    # 而调用方也可能传 [path] 或 [(path, kind)]。原实现写死 `f, _kind`
    # 取首元素，把 "A"/"M" 当成路径渲染——一审 prompt 的文件清单因此
    # 一直是 ``- A / - M``（2026-12-08 实测）。这里统一归一成路径。
    files = []
    for item in (data.get("files") or []):
        if isinstance(item, dict):
            path = item.get("path") or item.get("file") or ""
        elif isinstance(item, (list, tuple)):
            if not item:
                continue
            # 两元素时：路径通常在第 2 位（status, path）；若第 2 位不是
            # 路径形态（无 / 无扩展名）而第 1 位像路径，则反过来。
            first, second = str(item[0]), str(item[-1])
            looks_like_status = first.upper() in ("A", "M", "D", "R", "C",
                                                  "T", "U", "X")
            path = second if looks_like_status else first
        else:
            path = str(item)
        if path:
            files.append(path)
    shown_files = files[:FILELIST_MAX]
    file_list = "\n".join(f"  - {f}" for f in shown_files)
    if len(files) > FILELIST_MAX:
        file_list += f"\n  …（共 {len(files)} 个文件，仅列前 {FILELIST_MAX}）"
    diff_text = (data.get("diff_text") or "")[:DIFF_MAX_CHARS]
    if len(data.get("diff_text") or "") > DIFF_MAX_CHARS:
        diff_text += "\n...（diff 截断）"
    hits = report.get("hits") or []
    hit_lines = "\n".join(
        f"  - [{h.get('severity')}] {h.get('check')}: {h.get('detail')}"
        for h in hits) or "  （无命中）"
    prompt = (
        f"【MR】{mr['merge_request_id'][:8]}  任务 {mr['task_id'][:8]}\n"
        f"【目标分支】{mr['target_branch']}  "
        f"基线 {mr['target_base_sha'][:12]} → HEAD {mr['head_sha'][:12]}\n"
        f"【风险档位】{report.get('tier')}（blocking={report.get('blocking')}）\n"
        f"【文件清单】（{len(files)} 个）\n{file_list}\n"
        f"【G1.5 扫描命中】\n{hit_lines}\n"
        f"【diff 摘要】\n{diff_text or '（空 diff）'}"
    )
    if report.get("tier") not in ("critical", "high"):
        return prompt
    full = data.get("full_diff")
    meta = data.get("full_diff_meta") or {}
    if not full:
        return (prompt + "\n【diff 全量】\n（未提供——仅依清单与摘要裁决，"
                          "拿不准按纪律 REJECT）")
    note = []
    if meta.get("excluded"):
        note.append(f"已排除 {meta['excluded']} 个二进制/锁文件")
    if meta.get("truncated"):
        note.append(f"超 {FULL_DIFF_MAX_CHARS // 1024}KB 上限已截断，"
                    f"原文 {meta.get('original_chars', 0)} 字符")
    banner = f"（{'；'.join(note)}）" if note else ""
    return (prompt + f"\n【diff 全量】{banner}\n"
                     f"```diff\n{full}\n```")


def parse_verdict(text: str) -> tuple[str | None, str]:
    """从 LLM 输出解析 (verdict, reason)；解析失败返回 (None, 原始摘录)。"""
    m = _VERDICT_RE.search(text or "")
    verdict = m.group(1).upper() if m else None
    reason = ""
    for line in (text or "").splitlines():
        if line.upper().startswith("REASON"):
            reason = line.split(":", 1)[-1].strip()
            break
    if not reason:
        reason = (text or "").strip().replace("\n", " ")[:REASON_MAX_CHARS]
    return verdict, reason[:REASON_MAX_CHARS]


def llm_tier_for(risk_tier: str | None) -> str:
    """变更风险档位 → verifier_config LLM tier：high 用高配档，critical
    的复核只是预审建议，映射 low 档（不配高配模型）。"""
    return "high" if risk_tier == "high" else "low"


def judge_recorded(conn, mr_id: str) -> bool:
    """幂等：merge_decisions 已存在 llm_g15_judge 即跳过复核。"""
    try:
        return conn.execute(
            "SELECT 1 FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=? LIMIT 1", (mr_id, DECISION_JUDGE)).fetchone() \
            is not None
    except Exception:
        return False


def latest_judge_evidence(conn, mr_id: str) -> dict | None:
    """取该 MR 最近一条 llm_g15_judge 审计 evidence（审批卡 llm_review 用）。"""
    try:
        row = conn.execute(
            "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=? ORDER BY created_at DESC LIMIT 1",
            (mr_id, DECISION_JUDGE)).fetchone()
    except Exception:
        return None
    if not row or not row["evidence"]:
        return None
    try:
        return json.loads(row["evidence"])
    except json.JSONDecodeError:
        return None


def run_llm_judge(conn, mr, report: dict, data: dict,
                  router=None) -> dict:
    """调 RecoveryLLMRouter 复核一次。返回统一形状：

    {verdict, reason, model_id, fail_closed, error, elapsed_s, attempt_log}
    - ok：verdict ∈ {APPROVE, REJECT}
    - fail_closed=True：调用失败/超时/预算尽/解析失败——绝不静默放行，
      由调用方转人工并落 ESCALATE_HUMAN 审计。
    - router 默认 None → 内部惰性构造（真网关）；测试用注入 mock。
      调用方 merge_gate._g15_llm_review 是惰性 router 持有者，
      不在方法签名里传 router 参数。
    """
    from ledger.recovery_llm_router import RecoveryLLMRouter
    if router is None:
        router = RecoveryLLMRouter(conn=conn)
    started = time.monotonic()
    try:
        result = router.route(
            build_review_prompt(mr, report, data),
            system=load_system_prompt(),
            risk_tier=llm_tier_for(report.get("tier")))
    except Exception as e:                    # 路由层配置/传输不可恢复错误
        return {"verdict": None, "reason": f"router exception: {e}",
                "model_id": None, "fail_closed": True,
                "error": f"router_exception:{type(e).__name__}",
                "elapsed_s": round(time.monotonic() - started, 3),
                "attempt_log": []}
    elapsed = round(time.monotonic() - started, 3)
    if not result.ok:
        # 预算尽/降级链走完 → fail-closed 转人工（绝不静默放行）
        return {"verdict": None,
                "reason": result.reason or "llm call failed",
                "model_id": result.model_id,
                "fail_closed": True,
                "error": f"router_fail_closed:{result.reason}",
                "elapsed_s": elapsed,
                "attempt_log": result.attempt_log}
    verdict, reason = parse_verdict(result.text)
    if verdict is None:
        return {"verdict": None, "reason": reason, "model_id": result.model_id,
                "fail_closed": True, "error": "verdict_parse_failed",
                "elapsed_s": elapsed, "attempt_log": result.attempt_log}
    return {"verdict": verdict, "reason": reason, "model_id": result.model_id,
            "fail_closed": False, "error": None,
            "elapsed_s": elapsed, "attempt_log": result.attempt_log}


def llm_review_card(evidence: dict) -> dict:
    """从审计 evidence 提取审批卡 llm_review 字段（缺字段容忍）。"""
    return {
        "verdict": evidence.get("verdict"),
        "reason": evidence.get("reason"),
        "model_id": evidence.get("model_id"),
        "fail_closed": bool(evidence.get("fail_closed")),
        "elapsed_s": evidence.get("elapsed_s"),
        "is_precheck": bool(evidence.get("is_precheck")),
    }
