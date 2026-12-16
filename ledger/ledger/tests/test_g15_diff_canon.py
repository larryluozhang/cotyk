"""G15-DIFF-CANON / G15-SSH-INJECT：二审收结果侧的采集口径契约。

病灶（2026-12-10，MR 8557eb5b 实证）：`revalidate_job` 与 `_run_g15` 入队
用的**不是同一条采集链**，于是 high/critical 二审 100% 判 stale_binding：

- 入队：`change_risk.collect_full_diff()`（排除二进制/锁文件 + 80KB 截断）
  → `diff_hash`；`analyze(files, diff_text, binary_sizes, ...)` → risk_scan_hash
- 重验（旧）：裸 `git diff` 全文 → diff_hash；`analyze(files, full_diff, {}, ...)`
  → 空 binary_sizes 且喂全量正文，risk_scan_hash 必然漂移

本文件锁住：重验必须走 `collect_diff_via_ssh`（与 `_run_g15` 同一函数、同一
cwd 解析），且未注入 ssh 通道时必须显式 stale 而不是静默假通过。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import Ledger  # noqa: E402
from ledger import g15_jobs as gj  # noqa: E402

MR_ID = "mr" + "1" * 29
TASK_ID = "t" * 32
BASE_SHA = "b" * 40
HEAD_SHA = "a" * 40

DIFF_TEXT = (
    "diff --git a/ledger/a.py b/ledger/a.py\n"
    "--- a/ledger/a.py\n+++ b/ledger/a.py\n"
    "@@ -1 +1,2 @@\n"
    "+def hello():\n"
)
README_DIFF = (
    "diff --git a/README.md b/README.md\n"
    "--- a/README.md\n+++ b/README.md\n"
    "@@ -1 +1,2 @@\n"
    "+# title\n"
)
BIN_DIFF = (
    "diff --git a/logo.png b/logo.png\n"
    "Binary files a/logo.png and b/logo.png differ\n"
)


def _conn():
    """用真实 Ledger 建库（tasks/merge_requests 等表与非空约束都由它保证）。"""
    tmp = tempfile.mkdtemp(prefix="g15canon-")
    L = Ledger(Path(tmp) / "ledger.db")
    conn = L.conn
    gj.ensure_g15_jobs_schema(conn)
    contract = json.dumps({"host": "h", "repo": "/repo"})
    tid = L.create_task("T", contract)
    L.transition_task(tid, "pending", actor_type="planner")
    aid = L.create_attempt(tid, dispatch_id=f"{tid}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(tid, st, actor_type="d")
    conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (MR_ID, tid, aid, HEAD_SHA, "main", BASE_SHA, "sha256:x",
         "approved", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return conn, tid


def _fake_ssh(full_diff: str):
    """模拟一台主机：git diff 输出由调用方决定。"""
    calls = []

    def fn(host, cmd):
        calls.append(cmd)
        return 0, full_diff
    fn.calls = calls
    return fn


def _enqueue_with_same_chain(conn, raw_diff: str, tid: str = ""):
    """按 _run_g15 的口径入队：先采集，再取 full_diff 算哈希。"""
    from ledger.change_risk import collect_diff_via_ssh, analyze
    ssh = _fake_ssh(raw_diff)
    data = collect_diff_via_ssh(ssh, "h", "/repo", BASE_SHA, HEAD_SHA)
    assert data is not None
    report = analyze(data["files"], data["diff_text"], data["binary_sizes"], None)
    gj.enqueue(conn, MR_ID, tid or TASK_ID, head_sha=HEAD_SHA,
               diff_text=data["full_diff"], objective="T ",
               risk_report=report,
               prompt_json={}, files=data["files"],
               file_list=["ledger/a.py"], binary_list=[], tier=report["tier"],
               policy_version=gj.G15_POLICY_VERSION)
    return data, report


def _job(conn):
    return dict(conn.execute("SELECT * FROM g15_jobs").fetchone())


def test_revalidate_matches_enqueue_when_binary_excluded():
    """含二进制文件的交付：旧实现必然 stale（空 binary_sizes + 全量正文）。"""
    raw = DIFF_TEXT + README_DIFF + BIN_DIFF
    conn, tid = _conn()
    _enqueue_with_same_chain(conn, raw, tid)
    job = _job(conn)
    gj.configure_ssh(_fake_ssh(raw))
    try:
        live = gj.revalidate_job(conn, job)
    finally:
        gj.configure_ssh(None)
    assert live["ok"] is True, live["checks"]
    assert live["terminal_stale"] is False


def test_revalidate_stales_when_ssh_channel_missing():
    """调度器没注入 ssh 通道时必须显式 stale，绝不静默判通过。"""
    conn, tid = _conn()
    _enqueue_with_same_chain(conn, DIFF_TEXT, tid)
    job = _job(conn)
    gj.configure_ssh(None)
    live = gj.revalidate_job(conn, job)
    assert live["ok"] is False
    assert live["reason"] == "ssh_channel_missing"
    assert live["terminal_stale"] is True


def test_revalidate_stales_on_evidence_change():
    """现场 diff 真的变了 → 必须 stale（口径统一不能把绑定校验变成永真）。"""
    conn, tid = _conn()
    _enqueue_with_same_chain(conn, DIFF_TEXT, tid)
    job = _job(conn)
    gj.configure_ssh(_fake_ssh(DIFF_TEXT + README_DIFF))
    try:
        live = gj.revalidate_job(conn, job)
    finally:
        gj.configure_ssh(None)
    assert live["ok"] is False
    assert live["terminal_stale"] is True
