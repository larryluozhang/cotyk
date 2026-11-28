"""T14：旧 scheduler 租约失效后恢复（T6 卡顿复活）→ 旧 epoch 写入全被拒。

背景（ChatGPT 评审追加的深层风险）：控制面租约到期换主时，旧调度器若
仅卡顿未死（T6 恢复），会与新主双写。SQLite 写锁只串行化物理写入，不
判断租约合法性——旧主凭过期 fencing token 仍能完成状态转换。

防线：调度器所有状态转换写入必须在校验 lease owner+epoch 与业务写入
同一 BEGIN IMMEDIATE 事务内（guard_scheduler 只在 tick 开头查一次，
挡不住同 tick 内的写入窗口）。

真实双进程验证：主进程持租约时 fork 子进程模拟"旧调度器"持旧 epoch 写
入——全部被 SchedulerFenced 拒绝；主进程（新主）写入正常。
"""
from __future__ import annotations

import json
import multiprocessing as mp
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ledger import Ledger
from ledger.session_allocator import SessionAllocator
from ledger.session_repository import SchedulerFenced
from ledger.tests.test_session_control_plane import FakeBridge, SessionControlPlaneFixture


def _repair_event_heads(ledger) -> None:
    """对齐 aggregate_heads 与 events 现状。

    既有缺口：create_task 走旧 MAX+1 路径写 task.created 但不推进
    aggregate_heads，后续事件版本从 1 重新分配撞
    (aggregate_type, aggregate_id, aggregate_version) UNIQUE——本测试聚焦
    T14 租约栅栏，不为既有事件版本 bug 所阻（其修复属另一任务）。
    """
    ledger.conn.execute(
        "INSERT INTO aggregate_heads (aggregate_type, aggregate_id, version)"
        " SELECT aggregate_type, aggregate_id, MAX(aggregate_version) FROM events"
        " WHERE NOT EXISTS (SELECT 1 FROM aggregate_heads h"
        "  WHERE h.aggregate_type=events.aggregate_type"
        "  AND h.aggregate_id=events.aggregate_id)"
        " GROUP BY aggregate_type, aggregate_id")


def _stale_writer(db_path: str, scheduler_id: str, epoch: int, task_id: str,
                  result_q) -> None:
    """模拟旧调度器进程：持旧 epoch 尝试状态转换写入，结果放入队列。"""
    ledger = Ledger(db_path)
    try:
        allocator = SessionAllocator(ledger, {}, scheduler_id=scheduler_id,
                                     fencing_token=epoch)
        outcomes = {}
        try:
            allocator.transition_task_guarded(task_id, "dispatched",
                                              actor_type="dispatcher")
            outcomes["task_write"] = "OK"
        except SchedulerFenced as exc:
            outcomes["task_write"] = f"fenced: {exc}"
        except Exception as exc:  # IllegalTransition 等也算未被栅栏
            outcomes["task_write"] = f"other: {type(exc).__name__}: {exc}"
        result_q.put(outcomes)
    finally:
        ledger.close()


class StaleSchedulerFenceT14Test(SessionControlPlaneFixture):
    def test_stale_epoch_writes_rejected_same_transaction(self):
        """单进程语义：校验与业务写入同一事务；旧 epoch 写被拒、新主可写。"""
        _repair_event_heads(self.ledger)
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        self.allocator._claim_scheduler()
        old_epoch = self.allocator.fencing_token
        # 租约过期 → 新调度器接管，epoch 递增
        self.ledger.conn.execute(
            "UPDATE session_scheduler_leases SET lease_until=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        new_allocator = SessionAllocator(self.ledger, {"146": self.bridge},
                                         scheduler_id="new-scheduler")
        new_allocator._claim_scheduler()
        self.assertGreater(new_allocator.fencing_token, old_epoch)
        # 旧主（本进程 allocator 仍持旧 token）写入必须被拒
        with self.assertRaises(SchedulerFenced):
            self.allocator.transition_task_guarded(
                self.task_id, "dispatched", actor_type="dispatcher")
        # 新主写入正常
        new_allocator.transition_task_guarded(
            self.task_id, "dispatched", actor_type="dispatcher")
        self.assertEqual(self.ledger.get_task(self.task_id)["status"], "dispatched")

    def test_dispatch_paths_guarded(self):
        """Dispatcher 各写入路径统一走 _st/_sa：旧 fenced 即抛 SchedulerFenced。"""
        from ledger.dispatch import Dispatcher
        self.allocator._claim_scheduler()
        old_epoch = self.allocator.fencing_token
        self.ledger.conn.execute(
            "UPDATE session_scheduler_leases SET lease_until=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        new_allocator = SessionAllocator(self.ledger, {"146": self.bridge},
                                         scheduler_id="new-scheduler")
        new_allocator._claim_scheduler()
        _repair_event_heads(self.ledger)
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        dispatcher = Dispatcher(self.ledger, {"146": self.bridge},
                                notify=lambda *_: None)
        # 旧 fencing token 的 guarded 写入抛 SchedulerFenced（冒泡后 tick 隔离）
        with self.assertRaises(SchedulerFenced):
            dispatcher._st(self.task_id, "dispatched", actor_type="dispatcher")
        with self.assertRaises(SchedulerFenced):
            dispatcher._sa(self.attempt_id, "launching", actor_type="dispatcher")
        # 新主正常写
        dispatcher.session_allocator = new_allocator
        dispatcher._st(self.task_id, "dispatched", actor_type="dispatcher")
        self.assertEqual(self.ledger.get_task(self.task_id)["status"], "dispatched")

    def test_dual_process_stale_writer_all_rejected(self):
        """真实双进程：旧 scheduler 进程持旧 epoch 并发写入 → 全被拒。

        新主（本进程）持新 epoch 并发写入成功；无人工干预自愈——旧主
        下次 renew/guard_scheduler 失败即自我栅栏退出 tick。
        """
        db_path = str(Path(self.temp.name) / "t14_dual.db")
        ledger = Ledger(db_path)
        self.addCleanup(ledger.close)
        bridge = FakeBridge()
        allocator = SessionAllocator(ledger, {"146": bridge}, scheduler_id="old-scheduler")
        allocator._claim_scheduler()
        old_epoch = allocator.fencing_token
        task_id = ledger.create_task("t14", json.dumps(
            {"repo": "/repo", "prompt": "p", "host": "146", "backend": "codex"}))
        ledger.conn.execute(
            "UPDATE session_scheduler_leases SET lease_until=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        new_allocator = SessionAllocator(ledger, {"146": bridge},
                                         scheduler_id="new-scheduler")
        new_allocator._claim_scheduler()
        self.assertGreater(new_allocator.fencing_token, old_epoch)
        _repair_event_heads(ledger)
        ledger.transition_task(task_id, "pending", actor_type="test")

        q = mp.Queue()
        proc = mp.Process(target=_stale_writer,
                          args=(db_path, "old-scheduler", old_epoch, task_id, q))
        proc.start()
        # 新主并发写入（与旧主竞争同一 SQLite 写锁）
        new_allocator.transition_task_guarded(task_id, "dispatched",
                                              actor_type="dispatcher")
        proc.join(timeout=30)
        self.assertFalse(proc.is_alive(), "stale writer process hung")
        outcomes = q.get(timeout=5)
        self.assertIn("fenced", outcomes["task_write"],
                      f"旧主写入未被栅栏: {outcomes}")
        # 新主写入生效且只有一条 dispatched 事件（无双写痕迹）
        self.assertEqual(ledger.get_task(task_id)["status"], "dispatched")
        events = ledger.conn.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type='task.dispatched'",
            (task_id,)).fetchone()[0]
        self.assertEqual(events, 1)

    def test_old_scheduler_self_fences_on_next_guard(self):
        """自愈：旧主下一次 guard_scheduler 失败即不再写（tick 被跳过）。"""
        self.allocator._claim_scheduler()
        old_epoch = self.allocator.fencing_token
        self.ledger.conn.execute(
            "UPDATE session_scheduler_leases SET lease_until=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        new_allocator = SessionAllocator(self.ledger, {"146": self.bridge},
                                         scheduler_id="new-scheduler")
        new_allocator._claim_scheduler()
        _repair_event_heads(self.ledger)
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        # 旧主 renew 旧 epoch → fenced；fencing_token 被清空，后续写入必抛
        self.assertFalse(self.allocator.guard_scheduler())
        with self.assertRaises(SchedulerFenced):
            self.allocator.transition_task_guarded(
                self.task_id, "dispatched", actor_type="dispatcher")


if __name__ == "__main__":
    unittest.main()
