"""G15-STALE-RESET：二审 stale 拒收后的有界复位。

病灶（2026-12-10，MR 8557eb5b 实证）：`_g15_jobs_tick` 判 stale 后只落
终态决策 + 通知"下一 tick 按新证据重审"，但 `_execute_approved` 见
`g15_status='blocked'` 直接 continue——复位路径根本不存在，MR 永久卡在
approved+blocked，任务永久 awaiting_merge。

覆盖：
1. 首次 stale → 复位 g15_status=NULL（下一 tick 可重走 _run_g15）；
2. 复位次数达上限 → 不再复位，保持 blocked，落 exhausted 决策；
3. 正在等人工批2 的 MR（带 g15_token、无 stale 拒收）不被复位；
4. 节流：5 分钟内第二次 stale 只写拒收决策，不重复复位；
5. head 已变的 MR 不复位（旧 job 结论与当前 head 无关）。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import Ledger  # noqa: E402
from ledger import g15_jobs as gj  # noqa: E402
from ledger.merge_gate import (DECISION_CARD_REISSUED,  # noqa: E402
                               DECISION_CARD_REISSUED_EXHAUSTED,
                               DECISION_STALE_RESET,
                               DECISION_STALE_RESET_EXHAUSTED,
                               G15_STALE_RESET_MAX, MergeGate)

HEAD = "a" * 40
BASE = "b" * 40
MR = "mr" + "1" * 29


class _Fake:
    """构造一个 approved+g15_blocked 的 MR，并注入一条 stale 二审 job。"""

    def __init__(self, tmp, head=HEAD, token="deadbeef", g15_status="blocked",
                 expires=None):
        self.L = Ledger(Path(tmp) / "ledger.db")
        self.notes: list[str] = []
        g = MergeGate(self.L, notify=self.notes.append, ssh=lambda h, c: (0, ""))
        self.gate = g
        contract = {"repo": "/tmp/x", "prompt": "p", "host": "h",
                    "target_branch": "main"}
        t = self.L.create_task("T", json.dumps(contract))
        self.t = t
        self.L.transition_task(t, "pending", actor_type="planner")
        aid = self.L.create_attempt(t, dispatch_id=f"{t}:a1")
        self.L.transition_task(t, "dispatched", actor_type="d")
        self.L.transition_task(t, "running", actor_type="d")
        self.L.conn.execute("UPDATE attempts SET session_key='s1',"
                            " host_id='h', workspace_id='w1',"
                            " status='completed', version=3"
                            " WHERE attempt_id=?", (aid,))
        self.L.transition_task(t, "reviewing", actor_type="d")
        self.L.transition_task(t, "awaiting_merge", actor_type="d")
        self.aid = aid
        self.L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
            " head_sha, target_branch, target_base_sha, contract_hash, status,"
            " g15_status, g15_token, g15_expires_at, risk_tier,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (MR, t, aid, head, "main", BASE, "sha256:x", "approved",
             g15_status, token, expires, "high",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        gj.ensure_g15_jobs_schema(self.L.conn)
        self.job = {
            "g15_job_id": "g15-" + "0" * 16,
            "merge_request_id": MR, "task_id": t,
            "mr_head_sha": head, "diff_hash": "d" * 64,
            "objective_hash": "e" * 64, "risk_scan_hash": "f" * 64,
            "delegation_epoch": 0, "policy_version": gj.G15_POLICY_VERSION,
            "risk_tier": "high", "status": gj.JOB_ELIGIBILITY,
        }

    def stale(self, reason="stale_binding"):
        """模拟一个刚被判 stale 的 job 走到复位分支。"""
        self.gate._reset_stale_review(
            self.job, {"ok": False, "reason": reason, "checks": [],
                       "terminal_stale": True})

    def mr(self):
        return self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (MR,)).fetchone()

    def decisions(self, name):
        return self.L.conn.execute(
            "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=?", (MR, name)).fetchall()

    def backdate_resets(self, seconds: float):
        """把已有复位决策的时间往前推，绕过节流（模拟时间流逝）。"""
        old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        self.L.conn.execute(
            "UPDATE merge_decisions SET created_at=? WHERE merge_request_id=?"
            " AND decision=?", (old, MR, DECISION_STALE_RESET))


def test_first_stale_resets_g15_status(tmp_path):
    f = _Fake(tmp_path)
    f.stale()
    row = f.mr()
    assert row["status"] == "approved"
    assert row["g15_status"] is None, "stale 后必须复位，否则 _execute_approved 永不重入队"
    assert len(f.decisions(DECISION_STALE_RESET)) == 1
    ev = json.loads(f.decisions(DECISION_STALE_RESET)[0]["evidence"])
    assert ev["head_sha"] == HEAD and ev["reset_count"] == 1


def test_reset_is_bounded(tmp_path):
    f = _Fake(tmp_path)
    for _ in range(G15_STALE_RESET_MAX):
        f.stale()
        f.backdate_resets(10_000)
        # 每次复位后把状态打回 blocked，模拟下一轮又判 stale
        f.L.conn.execute("UPDATE merge_requests SET g15_status='blocked'"
                         " WHERE merge_request_id=?", (MR,))
    assert len(f.decisions(DECISION_STALE_RESET)) == G15_STALE_RESET_MAX
    f.stale()
    assert f.mr()["g15_status"] == "blocked", "达上限后不得再复位"
    assert len(f.decisions(DECISION_STALE_RESET)) == G15_STALE_RESET_MAX
    assert len(f.decisions(DECISION_STALE_RESET_EXHAUSTED)) == 1


def test_throttle_skips_second_reset(tmp_path):
    f = _Fake(tmp_path)
    f.stale()
    f.L.conn.execute("UPDATE merge_requests SET g15_status='blocked'"
                     " WHERE merge_request_id=?", (MR,))
    f.stale()                       # 5 分钟内第二次：只记拒收，不复位
    assert f.mr()["g15_status"] == "blocked"
    assert len(f.decisions(DECISION_STALE_RESET)) == 1


def test_waiting_for_human_not_reset(tmp_path):
    """等人工批2 的 MR（批2 卡仍有效）不该被复位——复位会换 token 作废旧卡。"""
    live_card = (datetime.now(timezone.utc)
                 + timedelta(hours=1)).isoformat()
    f = _Fake(tmp_path, token="cafebabe", expires=live_card)
    f.stale()
    assert f.mr()["g15_status"] == "blocked", "等人工批2 的卡不能被作废"
    assert len(f.decisions(DECISION_STALE_RESET)) == 0


def test_expired_card_does_reset(tmp_path):
    """批2 卡已过期 = 人点不了了，属真死锁，必须复位。"""
    dead_card = (datetime.now(timezone.utc)
                 - timedelta(hours=1)).isoformat()
    f = _Fake(tmp_path, token="cafebabe", expires=dead_card)
    f.stale()
    assert f.mr()["g15_status"] is None
    assert len(f.decisions(DECISION_STALE_RESET)) == 1


def test_head_changed_not_reset(tmp_path):
    """MR 已换新 head 时，旧 job 的 stale 结论与当前 head 无关。"""
    f = _Fake(tmp_path)
    f.job["mr_head_sha"] = "c" * 40
    f.stale()
    assert f.mr()["g15_status"] == "blocked"
    assert len(f.decisions(DECISION_STALE_RESET)) == 0


def test_reset_is_audited_from_db_only(tmp_path):
    """复位次数与节流时刻都从 merge_decisions 取（进程重启不丢）。"""
    f = _Fake(tmp_path)
    f.stale()
    n1 = len(f.decisions(DECISION_STALE_RESET))
    g2 = MergeGate(f.L, notify=lambda t: None, ssh=lambda h, c: (0, ""))
    f.gate = g2                    # 模拟调度器重启：新实例、同一库
    f.L.conn.execute("UPDATE merge_requests SET g15_status='blocked'"
                     " WHERE merge_request_id=?", (MR,))
    f.stale()
    assert len(f.decisions(DECISION_STALE_RESET)) == n1, "节流状态必须持久化"


# ---------- G15-CARD-EXPIRED：批2 卡过期后不能永久 continue ----------
def test_expired_card_reissues_review(tmp_path):
    """卡过期 = 再没人能批；必须重走 G1.5 发新卡，而不是每 tick continue。"""
    dead = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    f = _Fake(tmp_path, token="cafebabe", expires=dead)
    f.gate._execute_approved()
    # 重发失败（无真实仓/ssh）也要留痕且不再停在原地
    assert len(f.decisions(DECISION_CARD_REISSUED)) == 1
    assert f.mr()["g15_status"] != "blocked" or \
        len(f.decisions(DECISION_CARD_REISSUED_EXHAUSTED)) == 1


def test_expired_card_reissue_is_bounded(tmp_path):
    dead = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    f = _Fake(tmp_path, token="cafebabe", expires=dead)
    for _ in range(G15_STALE_RESET_MAX):
        f.gate._execute_approved()
        # 模拟下一轮：回到 approved+blocked，卡依旧过期
        f.L.conn.execute(
            "UPDATE merge_requests SET status='approved', g15_status='blocked',"
            " g15_expires_at=? WHERE merge_request_id=?", (dead, MR))
    assert len(f.decisions(DECISION_CARD_REISSUED)) == G15_STALE_RESET_MAX
    f.gate._execute_approved()
    assert f.mr()["g15_status"] == "blocked", "达上限后必须停下等人工"
    assert len(f.decisions(DECISION_CARD_REISSUED_EXHAUSTED)) >= 1
