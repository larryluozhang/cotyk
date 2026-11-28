"""allocator-harden-02 R1：终态 attempt 的孤儿 turn 根治（任务书 T1-T4）。

事故链（backlog/allocator-silent-hang.md R1 + X-ALIGN ios 卡 16h 实证）：
attempt a4 attempt_timeout 落终态后，其 session_turn 留 SUBMITTED 孤儿；
ensure_session 每 tick probe RESUMABLE → REUSE → pending_turn 查到孤儿 →
探针无法确认 → RECONCILE(TURN_RESULT_UNCONFIRMED) → _defer_session 静默等待
→ 任务永搁。本测试组钉死根治语义：

- T1：stale + SUBMITTED → 不再阻塞 REUSE（终态清扫 ABANDONED，pending_turn
      排除终态 owner 兜底）；
- T2：running + SUBMITTED → 在途 turn 绝不被清理（零误杀红线）；
- T3：turn 提交与 attempt 终态并发 → 合法串行结果（BEGIN IMMEDIATE 资格
      UPDATE 与终态转换互斥，要么提交被拒、要么 turn 被清扫，无撕裂）；
- T4：UNKNOWN turn 不伪造 COMPLETED（UNKNOWN 保留对账能力；ABANDONED 终态
      拒绝被 complete_turn 复活）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from datetime import datetime, timezone

from ledger.core import Ledger
from ledger.session_policy import Decision
from ledger.session_repository import SessionConflict, immediate_transaction
from ledger.tests.test_session_control_plane import SessionControlPlaneFixture

STALE = (datetime.now(timezone.utc).isoformat())


class TerminalTurnFixture(SessionControlPlaneFixture):
    """生产路径建出 ACTIVE 绑定 + running attempt + SUBMITTED turn。"""

    def _running_with_turn(self) -> tuple[str, str, dict]:
        allocation = self.allocator.ensure_session(self.task_id, self.attempt_id)
        self.assertTrue(allocation.ready, allocation)
        self.allocator.bind_attempt(allocation, self.ledger.get_attempt(self.attempt_id),
                                    self.contract)
        self.assertEqual(self.ledger.get_attempt(self.attempt_id)["status"], "running")
        allocation = self.allocator.ensure_session(self.task_id, self.attempt_id,
                                                   operation="inspect")
        turn = self.allocator.submit_turn(allocation, self.attempt_id,
                                          "do the work", sequence=1)
        self.assertEqual(turn["state"], "SUBMITTED")
        return allocation.binding["id"], self.attempt_id, turn

    def _turn_state(self, key: str) -> str:
        row = self.ledger.conn.execute(
            "SELECT state FROM session_turns WHERE idempotency_key=?", (key,)).fetchone()
        return row["state"] if row else ""

    def _terminal_events(self, attempt_id: str) -> list[str]:
        return [r["event_type"] for r in self.ledger.conn.execute(
            "SELECT event_type FROM events WHERE aggregate_type='session'"
            " AND json_extract(payload_json,'$.attempt_id')=?", (attempt_id,))]


class T1StaleSubmittedDoesNotBlockReuseTests(TerminalTurnFixture):
    def test_terminal_sweep_abandons_submitted_turn(self):
        """T1 核心：attempt 落 stale 的同事务内，SUBMITTED turn → ABANDONED。"""
        bid, aid, turn = self._running_with_turn()
        self.ledger.transition_attempt(aid, "stale", actor_type="test",
                                       event_type="attempt.session_terminated")
        self.assertEqual(self._turn_state(turn["idempotency_key"]), "ABANDONED")
        self.assertIn("session.turn_abandoned", self._terminal_events(aid))

    def _ensure_new_attempt(self, supersedes_aid: str):
        aid2 = self.ledger.create_attempt(self.task_id,
                                          dispatch_id=f"{self.task_id}:a2",
                                          supersedes_attempt_id=supersedes_aid)
        return self.allocator.ensure_session(self.task_id, aid2)

    def test_abandoned_turn_does_not_block_reuse(self):
        """T1 验收：孤儿 turn 清掉后，ensure_session 评估绝不出现
        TURN_RESULT_UNCONFIRMED（事故元凶）。FakeBridge 会话 busy 时走既有
        IN_PROGRESS 分流（合法，等空闲后 REUSE 即就绪），不再静默挂起。"""
        bid, aid, turn = self._running_with_turn()
        self.ledger.transition_attempt(aid, "stale", actor_type="test")
        self.assertNotEqual(self._ensure_new_attempt(aid).reason_code,
                            "TURN_RESULT_UNCONFIRMED")
        # 会话空闲后（busy 翻 false），REUSE 必须就绪
        for record in self.bridge.records.values():
            record["busy"] = False
        result = self._ensure_new_attempt(aid)
        self.assertEqual(result.decision, Decision.REUSE)

    def test_pending_turn_excludes_terminal_owner_as_backstop(self):
        """T1 兜底：即便历史残留（终态 attempt + 未清 turn），pending_turn
        查询也排除失格 owner——双保险防再卡。"""
        bid, aid, turn = self._running_with_turn()
        # 绕过统一落点直接置终态（模拟迁移前残留），不清 turn
        self.ledger.conn.execute(
            "UPDATE attempts SET status='stale' WHERE attempt_id=?", (aid,))
        self.assertEqual(self._turn_state(turn["idempotency_key"]), "SUBMITTED")  # 残留
        # pending_turn 排除终态 owner：REUSE 路径看不到这颗孤儿
        self.assertEqual(self.allocator.repository.pending_turn(bid), {})
        self.assertNotEqual(self._ensure_new_attempt(aid).reason_code,
                            "TURN_RESULT_UNCONFIRMED")


class T2RunningTurnNeverCleanedTests(TerminalTurnFixture):
    def test_running_attempt_turn_survives_tick_and_ensure(self):
        """T2：running attempt 的 SUBMITTED turn 是在途交付——任何清扫/复用
        路径都不得触碰（误杀在途 = 重复执行风险）。"""
        bid, aid, turn = self._running_with_turn()
        # 反复 ensure/REUSE 决策不清在途 turn
        for _ in range(3):
            result = self.allocator.ensure_session(self.task_id, aid, operation="inspect")
            self.assertEqual(self._turn_state(turn["idempotency_key"]), "SUBMITTED")
        # pending_turn 仍能查到（在途 turn 占执行槽，防重复提交）
        self.assertEqual(
            self.allocator.repository.pending_turn(bid)["idempotency_key"],
            turn["idempotency_key"])

    def test_abandon_helper_skips_non_terminal_attempt(self):
        """T2 防线：清扫只命中 REQUESTED/SUBMITTED 且仅在调用方确认终态后
        才执行——对 running attempt 手工调用也不该发生（此处验证 SQL 谓词
        不误伤：running 的 turn 不在终态 owner 过滤集内）。"""
        bid, aid, turn = self._running_with_turn()
        # pending_turn 对 running owner 正常返回（未被排除）
        self.assertTrue(self.allocator.repository.pending_turn(bid))


class T3ConcurrentSubmitVsTerminalTests(TerminalTurnFixture):
    def test_reserve_turn_rejects_terminal_attempt(self):
        """T3 串行点一：attempt 已终态 → BEGIN IMMEDIATE 资格 UPDATE 影响
        行数=0 → 拒绝提交（SessionConflict），不留 REQUESTED 残留。"""
        bid, aid, turn = self._running_with_turn()
        self.allocator.repository.complete_turn(turn["idempotency_key"], "COMPLETED")
        self.ledger.transition_attempt(aid, "stale", actor_type="test")
        allocation = self.allocator.ensure_session(self.task_id, aid, operation="inspect")
        with self.assertRaises(SessionConflict):
            self.allocator.repository.reserve_turn(
                bid, aid, 2, "late submit", scheduler_id=self.allocator.scheduler_id,
                epoch=self.allocator.fencing_token)
        # 无新 turn 残留
        rows = self.ledger.conn.execute(
            "SELECT COUNT(*) c FROM session_turns WHERE attempt_id=? AND turn_sequence=2",
            (aid,)).fetchone()
        self.assertEqual(rows["c"], 0)

    def test_concurrent_submit_and_terminal_serialize(self):
        """T3 串行点二：真并发——提交与终态转换必须落到合法串行结果之一：
        (a) 提交先赢：turn 有效，终态转换随后把它 ABANDONED（同事务）；
        (b) 终态先赢：提交被拒（SessionConflict）。
        绝不允许"attempt 终态 + turn 非 COMPLETED/ABANDONED 残留"的撕裂。"""
        bid, aid, turn = self._running_with_turn()
        self.allocator.repository.complete_turn(turn["idempotency_key"], "COMPLETED")
        barrier = threading.Barrier(2, timeout=15)
        outcome = {}
        db_path = self.ledger.db_path

        # 不在线程内新开 Ledger（__init__ 并发迁移会撞 trigger）——主线先
        # 开好两个实例（各自完成一次迁移），线程内复用已迁移的连接。
        from ledger.tests.test_session_control_plane import FakeBridge
        from ledger.session_allocator import SessionAllocator
        submit_ledger = Ledger(db_path)
        submit_allocator = SessionAllocator(submit_ledger, {"146": FakeBridge()})
        term_ledger = Ledger(db_path)
        # 子线程串行复用主线已迁移连接（并发串行化语义测试），显式关守卫。
        submit_ledger.conn.allow_cross_thread()
        term_ledger.conn.allow_cross_thread()

        def submit():
            try:
                barrier.wait()
                try:
                    submit_allocator.repository.reserve_turn(
                        bid, aid, 2, "concurrent",
                        scheduler_id=submit_allocator.scheduler_id,
                        epoch=submit_allocator.fencing_token)
                    outcome["submit"] = "accepted"
                except SessionConflict:
                    outcome["submit"] = "rejected"
            finally:
                submit_ledger.close()

        def terminate():
            try:
                barrier.wait()
                term_ledger.transition_attempt(aid, "stale", actor_type="system",
                                               actor_id="t3-terminate")
                outcome["terminate"] = "done"
            finally:
                term_ledger.close()

        threads = [threading.Thread(target=submit), threading.Thread(target=terminate)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 合法串行结果校验：终态必然完成；提交要么被拒，要么被终态清扫
        self.assertEqual(outcome.get("terminate"), "done")
        self.assertEqual(self.ledger.get_attempt(aid)["status"], "stale")
        turn2 = self.ledger.conn.execute(
            "SELECT state FROM session_turns WHERE attempt_id=? AND turn_sequence=2",
            (aid,)).fetchone()
        if outcome.get("submit") == "accepted":
            # 提交先落 → 终态同事务清扫必须已把它 ABANDONED（无撕裂）
            self.assertIsNotNone(turn2)
            self.assertEqual(turn2["state"], "ABANDONED")
        else:
            self.assertEqual(outcome.get("submit"), "rejected")
            self.assertIsNone(turn2)


class T4UnknownNeverForgedCompletedTests(TerminalTurnFixture):
    def test_unknown_turn_not_auto_abandoned_on_terminal(self):
        """T4：UNKNOWN turn 保留对账能力——attempt 终态清扫不无条件清它
        （先对账，reconciler 定性后再处置）。"""
        bid, aid, turn = self._running_with_turn()
        self.allocator.repository.complete_turn(turn["idempotency_key"], "UNKNOWN",
                                                evidence={"reason": "bridge timeout"})
        self.ledger.transition_attempt(aid, "stale", actor_type="test")
        # UNKNOWN 不被终态清扫动（对账未完成，绝不伪造 COMPLETED/ABANDONED）
        self.assertEqual(self._turn_state(turn["idempotency_key"]), "UNKNOWN")

    def test_abandoned_is_terminal_never_completed(self):
        """T4 红线：ABANDONED 终态拒绝被 complete_turn 复活成 COMPLETED。"""
        bid, aid, turn = self._running_with_turn()
        self.ledger.transition_attempt(aid, "stale", actor_type="test")
        self.assertEqual(self._turn_state(turn["idempotency_key"]), "ABANDONED")
        # 迟到的"完成证据"不得改写废弃定性
        result = self.allocator.repository.complete_turn(
            turn["idempotency_key"], "COMPLETED", evidence={"late": True})
        self.assertEqual(result["state"], "ABANDONED")
        self.assertEqual(self._turn_state(turn["idempotency_key"]), "ABANDONED")

    def test_check_constraint_includes_abandoned(self):
        """T4 迁移：新库 CHECK 允许 ABANDONED；老库重建后语义一致。"""
        sql = self.ledger.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='session_turns'").fetchone()["sql"]
        self.assertIn("ABANDONED", sql)


if __name__ == "__main__":
    unittest.main()
