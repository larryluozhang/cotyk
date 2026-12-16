"""DISP-OBS-20261208-1：派单静默悬挂零可观测的根治。

cc11327e 实证：attempt 已创建、binding 停在 UNKNOWN，此后 6.5 小时
无事件、无日志、无告警——app 上既看不到"有单在跑"，也看不到"卡住了"。

根因：`Dispatcher._defer_session` 只处理 `Decision.BLOCK`，`Decision.RECONCILE`
（binding UNKNOWN / CREATION_PENDING / CREATE_RESPONSE_UNKNOWN /
BACKEND_LOOKUP_FAILED / BRIDGE_UNAVAILABLE / ATTEMPT_UNCONFIRMED）静默返回。

本测试锁死两条链：
1. 派单侧：每次延后都落 `attempt.binding_deferred` 事件 + WARNING + notify；
2. 监控侧：binding 长期停 UNKNOWN/ALLOCATING 超期，落
   `attempt.binding_stalled` 事件 + 告警（覆盖调度器没再走到派单那一支的情况）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import Ledger
from ledger.dispatch import Dispatcher
from ledger.monitor import BINDING_STALL_GRACE, Monitor
from ledger.session_policy import AllocationResult, Decision


def _ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


def _task(L: Ledger) -> str:
    contract = json.dumps({"repo": "/tmp/repo", "prompt": "p",
                           "backend": "claude", "host": "mac"})
    tid = L.create_task("t", contract, force_dup=True)
    L.transition_task(tid, "pending", actor_type="human")
    L.transition_task(tid, "dispatched", actor_type="dispatcher")
    return tid


def _attempt(L: Ledger, tid: str) -> str:
    aid = L.create_attempt(tid, backend="claude", dispatch_id=f"{tid}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    return aid


def _events(L: Ledger, event_type: str) -> list[dict]:
    rows = L.conn.execute(
        "SELECT * FROM events WHERE event_type=? ORDER BY rowid",
        (event_type,)).fetchall()
    return [dict(r) for r in rows]


class _Dispatcher(Dispatcher):
    """跳过真实桥/门禁装配，只测 _defer_session 的可观测行为。"""

    def __init__(self, ledger):
        self.L = ledger
        self.notified: list[str] = []
        self.notify = self.notified.append
        self._defer_reported: set[tuple[str, str]] = set()


class DeferSessionObservabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = _ledger(self.tmp)
        self.tid = _task(self.L)
        self.aid = _attempt(self.L, self.tid)
        self.d = _Dispatcher(self.L)

    def tearDown(self):
        self.L.close()

    def _reconcile(self, reason: str, state: str = "UNKNOWN"):
        return AllocationResult(Decision.RECONCILE,
                                {"state": state,
                                 "resolved_target_json": json.dumps(
                                     {"route_key": "mac:claude"})},
                                reason)

    def test_reconcile_emits_event_log_and_alert(self):
        self.d._defer_session(self.tid, self._reconcile("CREATE_RESPONSE_UNKNOWN"))

        evs = _events(self.L, "attempt.binding_deferred")
        self.assertEqual(len(evs), 1, "延后必须落事件，否则又是静默悬挂")
        payload = json.loads(evs[0]["payload_json"])
        self.assertEqual(payload["task_id"], self.tid)
        self.assertEqual(payload["attempt_id"], self.aid)
        self.assertEqual(payload["reason_code"], "CREATE_RESPONSE_UNKNOWN")
        self.assertEqual(payload["binding_state"], "UNKNOWN")
        self.assertEqual(payload["route"], "mac:claude")

        self.assertTrue(self.d.notified, "延后必须告警，不能只写库")
        self.assertIn(self.tid[:8], self.d.notified[0])

    def test_same_reason_not_spammed(self):
        alloc = self._reconcile("BRIDGE_UNAVAILABLE")
        for _ in range(5):
            self.d._defer_session(self.tid, alloc)
        self.assertEqual(len(_events(self.L, "attempt.binding_deferred")), 1,
                         "同一 attempt 同一原因只报一次")

    def test_reason_change_reports_again(self):
        self.d._defer_session(self.tid, self._reconcile("CREATION_PENDING"))
        self.d._defer_session(self.tid, self._reconcile("BRIDGE_UNAVAILABLE"))
        self.assertEqual(len(_events(self.L, "attempt.binding_deferred")), 2)
        self.assertEqual(len(self.d.notified), 2)

    def test_block_path_unchanged(self):
        """BLOCK 仍走原语义（task → blocked），不触发延后告警。"""
        calls = []
        self.d._st = lambda tid, to, **kw: calls.append((tid, to, kw))
        self.d._defer_session(
            self.tid, AllocationResult(Decision.BLOCK, {}, "SESSION_CONFLICT"))
        self.assertEqual(len(calls), 1, "BLOCK 必须转 blocked")
        self.assertEqual(calls[0][1], "blocked")
        self.assertEqual(_events(self.L, "attempt.binding_deferred"), [])
        self.assertEqual(self.d.notified, [])


class StalledBindingMonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = _ledger(self.tmp)
        self.tid = _task(self.L)
        self.aid = _attempt(self.L, self.tid)
        self.m = Monitor(self.L, {}, notify=lambda t: None,
                         session_allocator=None)
        self.notified: list[str] = []
        self.m.notify = self.notified.append

    def tearDown(self):
        self.L.close()

    def _bind(self, state: str):
        sid = f"bind-{self.aid}"
        # 必填列按建库 schema 补齐（generation/backend/idempotency_key/
        # create_reason_code/create_evidence_json/target_fingerprint/request_hash/
        # create_fencing_token/version 均为 NOT NULL）
        self.L.conn.execute(
            "INSERT INTO task_sessions (id, task_id, session_id, generation,"
            " state, backend, host_id, idempotency_key, create_reason_code,"
            " create_evidence_json, resolved_target_json, target_fingerprint,"
            " request_hash, create_fencing_token, version, workspace_path,"
            " created_at, updated_at)"
            " VALUES (?,?,?,1,?,'claude','mac',?,?,?,?,?,?,1,1,'/tmp/ws',"
            " datetime('now'), datetime('now'))",
            (sid, self.tid, "sess-1", state, self.tid + ":1", "FIRST_SESSION", "{}",
             json.dumps({"route_key": "mac:claude"}), "fp", "rh"))
        self.L.conn.execute(
            "UPDATE attempts SET session_binding_id=? WHERE attempt_id=?",
            (sid, self.aid))
        self.L.conn.commit()
        return sid

    def test_long_unknown_binding_flags(self):
        self._bind("UNKNOWN")
        now = time.time()
        stale = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.gmtime(now - BINDING_STALL_GRACE - 60))
        self.L.conn.execute(
            "UPDATE attempts SET updated_at=? WHERE attempt_id=?",
            (stale, self.aid))
        self.L.conn.commit()

        n = self.m._flag_stalled_bindings(now)
        self.assertEqual(n, 1)
        evs = _events(self.L, "attempt.binding_stalled")
        self.assertEqual(len(evs), 1)
        payload = json.loads(evs[0]["payload_json"])
        self.assertEqual(payload["attempt_id"], self.aid)
        self.assertEqual(payload["binding_state"], "UNKNOWN")
        self.assertGreaterEqual(payload["stalled_seconds"], BINDING_STALL_GRACE)
        self.assertTrue(self.notified)

    def test_fresh_binding_not_flagged(self):
        self._bind("UNKNOWN")
        self.assertEqual(self.m._flag_stalled_bindings(time.time()), 0)
        self.assertEqual(_events(self.L, "attempt.binding_stalled"), [])

    def test_active_binding_not_flagged(self):
        self._bind("ACTIVE")
        now = time.time()
        stale = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.gmtime(now - BINDING_STALL_GRACE - 60))
        self.L.conn.execute(
            "UPDATE attempts SET updated_at=? WHERE attempt_id=?",
            (stale, self.aid))
        self.L.conn.commit()
        self.assertEqual(self.m._flag_stalled_bindings(now), 0)

    def test_only_reported_once(self):
        self._bind("ALLOCATING")
        now = time.time()
        stale = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.gmtime(now - BINDING_STALL_GRACE - 60))
        self.L.conn.execute(
            "UPDATE attempts SET updated_at=? WHERE attempt_id=?",
            (stale, self.aid))
        self.L.conn.commit()

        self.m._flag_stalled_bindings(now)
        self.m._flag_stalled_bindings(now + 30)
        self.assertEqual(len(_events(self.L, "attempt.binding_stalled")), 1)


if __name__ == "__main__":
    unittest.main()
