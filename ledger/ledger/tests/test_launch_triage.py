"""R4 三态分流测试（任务书 T11/T12/T13）：launching 超时无人收尸 →
僵尸永久占 uq_task_active_attempt 活跃位（2026-11-24 ac2d0474 实证）。

T11 未发出 → 安全转 failed/stale，释放活跃位，允许重派；
T12 已发但结果未知 → 转对账流（先查 worker/session 是否存在），禁止盲目重派；
T13 已确认创建成功（确认丢失）→ 恢复 session 绑定继续状态转换。
另覆盖：判定依据禁用 updated_at（新时间戳列存在且驱动分流）、
R1 联动（不得留 failed attempt + SUBMITTED turn 组合）、
交付幂等（重试复用同一 delivery_id）。

注：快速 FakeBridge 环境下 _dispatch 一步到 running，launching 中间态
在真实桥延迟下才停留——故三态场景直接合成 launching 行（正是 ac2d0474
事故里 scheduler 重启/确认丢失遗留的真实形态），幂等/时间戳行为仍走
bind_attempt/submit_turn 生产路径验证。
"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from ledger.launch_triage import LaunchTriage
from ledger.session_policy import ACTIVE_ATTEMPT_STATES, SessionState
from ledger.tests.test_session_control_plane import SessionControlPlaneFixture

STALE = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()


class LaunchTriageFixture(SessionControlPlaneFixture):
    def setUp(self):
        super().setUp()
        self.notes = []
        self.triage = LaunchTriage(
            self.ledger, {"146": self.bridge}, self.allocator,
            notify=self.notes.append, timeout_minutes=15)

    # ---------- 构造辅助 ----------
    def _allocate_active_binding(self, session_id: str = "session-1") -> tuple[str, str]:
        """生产路径建出 ACTIVE 绑定并回填 attempt 的会话归属（session_key/
        session_binding_id/host_id，与 bind_attempt 相同字段，但不推进状态机——
        快速 FakeBridge 下 bind_attempt 会一步到 running，而 launching 中间态
        在真实桥延迟下才停留，故三态场景手工置 launching）。"""
        result = self.allocator.ensure_session(self.task_id, self.attempt_id)
        self.assertTrue(result.ready, result)
        bid = result.binding["id"]
        # 先置 launching（bind_attempt 对 created 会一步推到 running，绕开
        # 我们要合成的中间态），再走生产路径 bind_attempt 补全会话归属
        self.ledger.transition_attempt(
            self.attempt_id, "launching", actor_type="test")
        binding = self.allocator.repository.get(bid)
        allocation = type("A", (), {"binding": binding, "decision": "REUSE",
                                    "session_id": session_id, "ready": True})()
        self.allocator.bind_attempt(
            allocation, self.ledger.get_attempt(self.attempt_id),
            json.loads(self.ledger.get_task(self.task_id)["contract"]))
        return bid, self.attempt_id

    def _make_launching(self, *, session_key: str = "session-1",
                        delivery_submitted_at: str | None = None,
                        stale_turn: bool = False) -> tuple[str, str]:
        """合成 launching 超时 attempt（含真实 ACTIVE 绑定），返回 (bid, aid)。"""
        bid, aid = self._allocate_active_binding()
        now = datetime.now(timezone.utc).isoformat()
        self.ledger.conn.execute(
            "UPDATE attempts SET status='launching', session_key=?,"
            " launch_started_at=?, delivery_submitted_at=?, created_at=?"
            " WHERE attempt_id=?",
            (session_key, now, delivery_submitted_at, STALE, aid))
        if stale_turn:
            key = f"{bid}:{aid}:turn:1"
            self.ledger.conn.execute(
                "INSERT INTO session_turns (idempotency_key, binding_id, attempt_id,"
                " delivery_id, turn_sequence, request_hash, state, fencing_token,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, bid, aid, f"{aid}:d1", 1, "rh", "SUBMITTED", 1, now, now))
        return bid, aid

    def _active_slot_holders(self) -> list[str]:
        placeholders = ",".join("?" for _ in ACTIVE_ATTEMPT_STATES)
        return [r["attempt_id"] for r in self.ledger.conn.execute(
            f"SELECT attempt_id FROM attempts WHERE task_id=? AND status IN ({placeholders})",
            (self.task_id, *ACTIVE_ATTEMPT_STATES))]


class TriageSchemaTests(LaunchTriageFixture):
    def test_attempt_timestamp_columns_exist_and_drive_triage(self):
        cols = {row[1] for row in self.ledger.conn.execute("PRAGMA table_info(attempts)")}
        self.assertIn("launch_started_at", cols)
        self.assertIn("delivery_submitted_at", cols)
        self.assertIn("delivery_id", cols)
        # 判定依据不是 updated_at：制造"updated_at 很新但交付未发"的 attempt，
        # 清扫仍按未发态处理（updated_at 被任何触碰刷新，不能当语义依据）
        _, aid = self._make_launching()
        self.ledger.conn.execute(
            "UPDATE attempts SET updated_at=? WHERE attempt_id=?",
            (datetime.now(timezone.utc).isoformat(), aid))
        actions = self.triage.sweep()
        self.assertEqual(actions["released"], 1)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "failed")

    def test_delivery_id_stable_across_turns(self):
        """交付幂等：一次逻辑派发固定 delivery_id，重试/续跑复用同一 id。"""
        # _allocate_active_binding 走完生产路径 bind_attempt：launching →
        # running（会话已确认创建，attempt 可直接 submit_turn）
        bid, aid = self._allocate_active_binding()
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "running")
        allocation = self.allocator.ensure_session(self.task_id, aid, operation="inspect")
        self.allocator.submit_turn(allocation, aid, "do the work", sequence=1)
        self.assertEqual(self.ledger.get_attempt(aid)["delivery_id"], f"{aid}:d1")
        turn = self.allocator.repository.pending_turn(bid)
        self.assertEqual(turn["delivery_id"], f"{aid}:d1")
        # 第二次 submit_turn（续跑/nudge 场景）：复用同一 delivery_id
        self.allocator.repository.complete_turn(turn["idempotency_key"], "COMPLETED")
        self.allocator.submit_turn(allocation, aid, "continue", sequence=2)
        turns = self.ledger.conn.execute(
            "SELECT delivery_id FROM session_turns WHERE attempt_id=? ORDER BY turn_sequence",
            (aid,)).fetchall()
        self.assertEqual([t["delivery_id"] for t in turns], [f"{aid}:d1"] * 2)
        self.assertEqual(self.ledger.get_attempt(aid)["delivery_id"], f"{aid}:d1")

    def test_submit_turn_records_delivery_submitted_at(self):
        """时间戳语义：send_prompt 无异常返回才记 delivery_submitted_at。"""
        bid, aid = self._allocate_active_binding()
        self.assertIsNone(self.ledger.get_attempt(aid)["delivery_submitted_at"])
        allocation = self.allocator.ensure_session(self.task_id, aid, operation="inspect")
        self.allocator.submit_turn(allocation, aid, "do the work", sequence=1)
        self.assertIsNotNone(self.ledger.get_attempt(aid)["delivery_submitted_at"])


class T11UnsentReleaseTests(LaunchTriageFixture):
    def test_unsent_launching_fails_and_releases_active_slot(self):
        """T11：交付请求确定未发 → 安全转 failed，释放活跃位，允许重派。"""
        _, aid = self._make_launching()
        att = self.ledger.get_attempt(aid)
        self.assertEqual(att["status"], "launching")
        self.assertIsNone(att["delivery_submitted_at"])
        self.assertIsNotNone(att["launch_started_at"])  # 会话已确认创建
        actions = self.triage.sweep()
        self.assertEqual(actions["released"], 1)
        att = self.ledger.get_attempt(aid)
        self.assertEqual(att["status"], "failed")
        self.assertIn("launch_timeout_unsent", att["exit_reason"])
        # 活跃位释放：可以再建 attempt（uq_task_active_attempt 不再撞）
        aid2 = self.ledger.create_attempt(self.task_id, dispatch_id=f"{self.task_id}:a2",
                                          supersedes_attempt_id=aid)
        self.assertTrue(aid2)

    def test_unsent_dispatched_task_lands_failed_for_retry_lane(self):
        """T11 重派通道：dispatched 任务（状态机无 →pending 直边）落 failed，
        由 retry.tick 的 failed(retryable) 分支回 pending 正常重派。"""
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        self.ledger.transition_task(self.task_id, "dispatched", actor_type="test")
        _, aid = self._make_launching()
        actions = self.triage.sweep()
        self.assertEqual(actions["released"], 1)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "failed")
        self.assertEqual(self.ledger.get_task(self.task_id)["status"], "failed")

    def test_unsent_with_stale_turn_leaves_no_orphan(self):
        """R1 联动：终态 attempt 的 SUBMITTED turn 由同事务清扫转 ABANDONED
        （绝不伪造 COMPLETED——UNKNOWN 保留对账，废弃只清执行槽占用）。"""
        bid, aid = self._make_launching(stale_turn=True)
        self.triage.sweep()
        turn = self.ledger.conn.execute(
            "SELECT state FROM session_turns WHERE binding_id=? AND attempt_id=?",
            (bid, aid)).fetchone()
        self.assertEqual(turn["state"], "ABANDONED")
        # 再扫一次幂等：无新动作
        self.assertEqual(self.triage.sweep()["released"], 0)

    def test_created_without_launch_still_released(self):
        """态一边界：连 launch_started_at 都没有（纯残留）同样安全释放。"""
        self.ledger.transition_attempt(self.attempt_id, "launching", actor_type="test")
        self.ledger.conn.execute(
            "UPDATE attempts SET created_at=? WHERE attempt_id=?", (STALE, self.attempt_id))
        actions = self.triage.sweep()
        self.assertEqual(actions["released"], 1)
        self.assertEqual(self.ledger.get_attempt(self.attempt_id)["status"], "failed")


class T12UnknownResultTests(LaunchTriageFixture):
    def test_submitted_binding_active_no_session_key_no_redispatch(self):
        """T12：已发但 session_key 未回填（worker 是否存在未知）→
        保持 launching 占位，禁止盲目重派（attempt 不变、活跃位不被抢占）。"""
        _, aid = self._make_launching(
            session_key="", delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        actions = self.triage.sweep()
        # 不转 failed/running（两种都是盲目动作），等对账流定性
        self.assertEqual(actions.get("released", 0), 0)
        self.assertEqual(actions.get("rebound", 0), 0)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "launching")
        # 活跃位仍占：未盲目重派，由对账流/探针定性后再落点
        self.assertEqual(self._active_slot_holders(), [aid])
        # 下轮探针定性（UNKNOWN）后交 reconciler 扫描集
        bid = self.ledger.get_attempt(aid)["session_binding_id"]
        self.ledger.conn.execute(
            "UPDATE task_sessions SET state='UNKNOWN' WHERE id=?", (bid,))
        actions = self.triage.sweep()
        self.assertEqual(actions["reconciled"], 1)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "launching")

    def test_submitted_binding_suspect_stays_in_reconcile_lane(self):
        """T12：已发、绑定 SUSPECT（探针已存疑）→ 留在 reconciler 扫描集，
        禁止盲目重派。"""
        bid, aid = self._make_launching(
            delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        binding = self.allocator.repository.get(bid)
        self.allocator.repository.transition(
            bid, SessionState.SUSPECT, expected_state=binding["state"],
            expected_version=binding["version"], event_type="session.suspected",
            payload={"reason": "test"})
        actions = self.triage.sweep()
        self.assertEqual(actions["reconciled"], 1)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "launching")
        self.assertEqual(self._active_slot_holders(), [aid])

    def test_submitted_binding_active_with_session_key_recovers(self):
        """T12/T13 边界：已发 + ACTIVE + session_key 齐（确认丢失）不由
        T12 收编——三态分流的 T13 会恢复绑定（见 T13 组）。"""
        _, aid = self._make_launching(
            delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        actions = self.triage.sweep()
        self.assertEqual(actions.get("reconciled", 0), 0)
        self.assertEqual(actions["rebound"], 1)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "running")

    def test_submitted_allocating_binding_pushed_to_unknown(self):
        """T12：已发、绑定卡 ALLOCATING（创建租约已过期）→ 推进 UNKNOWN
        交 reconciler 先查 worker/session 是否存在。"""
        bid, aid = self._make_launching(
            delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        expired = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.ledger.conn.execute(
            "UPDATE task_sessions SET state='ALLOCATING', create_started_at=?,"
            " create_lease_until=? WHERE id=?", (STALE, expired, bid))
        actions = self.triage.sweep()
        self.assertEqual(actions["reconciled"], 1)
        self.assertEqual(self.allocator.repository.get(bid)["state"],
                         SessionState.UNKNOWN.value)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "launching")

    def test_submitted_allocating_valid_lease_left_pending(self):
        """T12 边界：创建租约仍有效（可能正在建）→ 保持 launching 等下轮。"""
        bid, aid = self._make_launching(
            delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.ledger.conn.execute(
            "UPDATE task_sessions SET state='ALLOCATING', create_started_at=?,"
            " create_lease_until=? WHERE id=?", (STALE, future, bid))
        actions = self.triage.sweep()
        self.assertEqual(actions.get("reconciled", 0), 0)
        self.assertEqual(self.allocator.repository.get(bid)["state"],
                         SessionState.ALLOCATING.value)
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "launching")


class T13ConfirmedRebindTests(LaunchTriageFixture):
    def test_confirmed_session_rebinds_and_transitions(self):
        """T13：已发 + 绑定 ACTIVE + session_key 齐（确认丢失）→
        恢复 session 绑定继续状态转换（launching→running）。"""
        _, aid = self._make_launching(
            delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        actions = self.triage.sweep()
        self.assertEqual(actions["rebound"], 1)
        att = self.ledger.get_attempt(aid)
        self.assertEqual(att["status"], "running")
        self.assertEqual(att["session_key"], "session-1")
        # 再扫幂等：已非 launching，无动作
        self.assertEqual(self.triage.sweep()["rebound"], 0)

    def test_tick_survives_triage_error(self):
        """单 attempt 落点异常绝不冒泡杀 tick（R5 同源纪律）。"""
        _, aid = self._make_launching(
            delivery_submitted_at=datetime.now(timezone.utc).isoformat())
        original = self.allocator.repository.bind_attempt
        self.allocator.repository.bind_attempt = (
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        actions = self.triage.sweep()
        self.allocator.repository.bind_attempt = original
        self.assertEqual(actions["rebound"], 0)
        self.assertTrue(any("boom" in note for note in self.notes))
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "launching")


if __name__ == "__main__":
    unittest.main()
