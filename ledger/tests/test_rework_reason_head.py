"""REWORK-REASON-FULL：owner 返工理由全文投递，不做压缩。

2026-12-10 实证（MR 8557eb5b）：owner 写的 3195 字打回理由里，"结论"在开头、
"返工路径"在中段，`reason[-1200:]` 只留尾部 → 工人只看到半截命令文本。
先改为头尾保留 + 4000 上限，owner 随后明确要求取消压缩（"不要非作1200字的限制"）。

锁住：
1. owner_reject 长理由（远超 4000）原样全文投递，不出现省略标注；
2. 短理由原样保留；
3. 超过 REASON_HARD_LIMIT 的病态输入才截断，且必须显式标注；
4. llm_g15_judge 维持 1200 上限（模型输出，无固定结构）。
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import Ledger  # noqa: E402
from ledger.retry import RetryManager  # noqa: E402

MR = "mr" + "1" * 29
HEAD = "a" * 40
BASE = "b" * 40

LONG = ("【结论】必须做历史剥离。\n" + ("中间细节。" * 800)
        + "\n【返工路径】git filter-repo --invert-paths --path-glob 'data/*.token'")


def _setup(tmp_path):
    L = Ledger(Path(tmp_path) / "ledger.db")
    from ledger.change_risk import ensure_pipeline_schema
    ensure_pipeline_schema(L.conn)
    contract = json.dumps({"repo": "/tmp/r", "prompt": "p", "host": "h"})
    t = L.create_task("T", contract)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.transition_task(t, "changes_requested", actor_type="d")
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (MR, t, aid, HEAD, "main", BASE, "sha256:x", "approved", "blocked",
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return L, t, aid


def _add_decision(L, aid, decision, reason):
    L.conn.execute(
        "INSERT INTO merge_decisions (decision_id, merge_request_id, task_id,"
        " decision, tier, policy_version, head_sha, base_sha, evidence,"
        " created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"md-{uuid.uuid4().hex[:8]}", MR,
         L.conn.execute("SELECT task_id FROM merge_requests WHERE"
                        " merge_request_id=?", (MR,)).fetchone()[0],
         decision, "high", "test", HEAD, BASE,
         json.dumps({"reason": reason, "verdict": "REJECT"}, ensure_ascii=False),
         "2026-01-02T00:00:00+00:00"))


def test_owner_reject_keeps_head_and_tail(tmp_path):
    """owner 长理由全文投递：头、中、尾都在，且无省略标注。"""
    L, t, aid = _setup(tmp_path)
    _add_decision(L, aid, "owner_reject", LONG)
    m = RetryManager(L, {})
    latest = {"attempt_id": aid}
    m._record_rework_feedback(t, latest)
    row = L.conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND"
        " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1", (t,)).fetchone()
    comments = json.loads(row["meta_json"])["comments"]
    joined = "\n".join(comments)
    assert "【结论】必须做历史剥离" in joined, "头部结论被截掉了"
    assert "git filter-repo" in joined, "尾部返工路径被截掉了"
    assert "……（理由超过" not in joined, "6000 字理由不该触发护栏"
    assert LONG in joined, "owner 理由应逐字全文投递"


def test_short_reason_preserved_verbatim(tmp_path):
    L, t, aid = _setup(tmp_path)
    short = "【结论】只需补 README 横幅，其余不动。"
    _add_decision(L, aid, "owner_reject", short)
    RetryManager(L, {})._record_rework_feedback(t, {"attempt_id": aid})
    row = L.conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND"
        " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1", (t,)).fetchone()
    joined = "\n".join(json.loads(row["meta_json"])["comments"])
    assert short in joined
    assert "……（理由超过" not in joined, "短理由不该被标截断"


def test_pathological_reason_still_guarded(tmp_path):
    """超过 REASON_HARD_LIMIT 的程序误写才截断，且必须显式标注。"""
    L, t, aid = _setup(tmp_path)
    from ledger.retry import REASON_HARD_LIMIT
    huge = "头" + ("x" * (REASON_HARD_LIMIT + 5000)) + "尾"
    _add_decision(L, aid, "owner_reject", huge)
    RetryManager(L, {})._record_rework_feedback(t, {"attempt_id": aid})
    row = L.conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND"
        " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1", (t,)).fetchone()
    joined = "\n".join(json.loads(row["meta_json"])["comments"])
    assert "……（理由超过" in joined, "护栏触发必须标注，工人不能误以为是全文"
    assert len(joined) < len(huge)


def test_llm_judge_reason_still_tail_limited(tmp_path):
    """模型拒因维持 1200 上限（无固定结构，头部不一定更有用）。"""
    L, t, aid = _setup(tmp_path)
    long_judge = "START" + ("x" * 3000) + "END"
    _add_decision(L, aid, "llm_g15_judge", long_judge)
    RetryManager(L, {})._record_rework_feedback(t, {"attempt_id": aid})
    row = L.conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND"
        " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1", (t,)).fetchone()
    joined = "\n".join(json.loads(row["meta_json"])["comments"])
    assert len(joined) < 1500, "模型拒因应维持 1200 量级上限"
