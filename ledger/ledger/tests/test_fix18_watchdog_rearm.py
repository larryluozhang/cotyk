"""FIX-18 缺口1 ledger 侧验收：session_turns 未完结 turn → watchdog_rearm 任务书。

回归背景（2026-11-18 FIX-14/15 空转 6h）：桥进程重启后内存 watchdog 任务
蒸发，静默丢的 turn 永不再发。ledger 侧把权威未完结 turn（session_turns
state != COMPLETED）组装成可重发任务书经 /api/v1/session-turns/pending
暴露给桥启动扫描；桥侧补丁见 ledger/bridge/FIX-18-bridge-watchdog-rearm.patch。

断言：
1. 陈旧的未完结 turn（活跃 attempt + 活跃任务）→ 任务书含完整 prompt
   （worktree 铁律 guard + 合同 prompt + 返工意见）与 session_id；
2. 新鲜 turn / 终态 attempt / blocked 任务不产生重挂；
3. 时间展示为北京时间（UTC+8 后缀）。

运行：python3 -m unittest ledger.tests.test_fix18_watchdog_rearm -q
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.watchdog import pending_watchdog_turns
from ledger.session_policy import turn_key


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


def seed_pending_turn(L: Ledger, *, minutes_stale=30, attempt_status="running",
                      task_status="running", turn_state="SUBMITTED",
                      session_id="sess-1", binding_id="binding-1") -> str:
    contract = json.dumps({"repo": "/r", "prompt": "干活", "backend": "codex",
                           "host": "mac", "session_worktree": True})
    tid = L.create_task("watchdog-task", contract, force_dup=True)
    L.transition_task(tid, "pending", actor_type="human")
    L.transition_task(tid, "dispatched", actor_type="dispatcher")
    L.transition_task(tid, "running", actor_type="dispatcher")
    aid = L.create_attempt(tid, backend="codex", dispatch_id=f"{tid}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    if attempt_status not in ("launching", "completed"):
        L.transition_attempt(aid, attempt_status, actor_type="dispatcher")
    elif attempt_status == "completed":
        L.transition_attempt(aid, "running", actor_type="dispatcher")
        L.transition_attempt(aid, "completed", actor_type="dispatcher")
    if task_status != "running":
        L.transition_task(tid, task_status, actor_type="dispatcher")
    now = datetime.now(timezone.utc) - timedelta(minutes=minutes_stale)
    stale = now.isoformat()
    bid = binding_id
    L.conn.execute(
        "INSERT INTO task_sessions (id, task_id, session_id, generation, state,"
        " backend, host_id, idempotency_key, create_reason_code,"
        " create_evidence_json, resolved_target_json, target_fingerprint,"
        " request_hash, workspace_path, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (bid, tid, session_id, 1, "ACTIVE", "codex", "mac", f"{tid}:1",
         "FIRST_SESSION", "{}", '{"route_key":"mac:codex"}', "fp", "rh",
         "/wt/fix18", stale, stale))
    L.conn.execute(
        "INSERT INTO session_turns (idempotency_key, binding_id, attempt_id,"
        " turn_sequence, request_hash, state, fencing_token, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (turn_key(bid, aid), bid, aid, 1, "rh", turn_state, 1, stale, stale))
    return tid


class WatchdogRearmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)

    def tearDown(self):
        self.L.close()

    def test_stale_pending_turn_produces_rearm_payload(self):
        seed_pending_turn(self.L)
        items = pending_watchdog_turns(self.L.conn)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["kind"], "watchdog_rearm")
        self.assertEqual(it["session_id"], "sess-1")
        self.assertIn("工作目录铁律", it["prompt"])
        self.assertIn("/wt/fix18", it["prompt"])
        self.assertIn("干活", it["prompt"])
        self.assertTrue(it["stale_since"].endswith("+08:00"),
                        "时间必须换算成北京时间展示")

    def test_fresh_or_terminal_or_blocked_not_rearmed(self):
        seed_pending_turn(self.L, minutes_stale=1)
        self.assertEqual(pending_watchdog_turns(self.L.conn), [])
        seed_pending_turn(self.L, session_id="sess-2", binding_id="binding-2",
                          attempt_status="completed")
        seed_pending_turn(self.L, session_id="sess-3", binding_id="binding-3",
                          task_status="blocked")
        items = pending_watchdog_turns(self.L.conn)
        self.assertEqual(items, [])

    def test_completed_turn_not_rearmed(self):
        seed_pending_turn(self.L, turn_state="COMPLETED")
        self.assertEqual(pending_watchdog_turns(self.L.conn), [])


if __name__ == "__main__":
    unittest.main()
