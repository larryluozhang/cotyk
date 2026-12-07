"""E2.1 故障注入测试：A 状态迁移 / B 事件原子性 / C DAG 冻结 / D Attempt 幂等 / F 启动对账。

运行：cd task-ledger && python3 tests/test_ledger_e2_1.py
（B 组用子进程在事务内 SIGKILL，验证无半状态。）
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import (Ledger, LedgerError, IllegalTransition, VersionConflict, CycleError)  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="ledger-test-"))
    return tmp, Ledger(tmp / "ledger.db")


def test_transitions():
    tmp, L = fresh()
    try:
        t = L.create_task("T", "合同A")
        v1 = L.transition_task(t, "pending", actor_type="dispatcher")
        assert v1 == 2 and L.get_task(t)["status"] == "pending"
        # 非法迁移：pending → merged 必须拒绝且无副作用
        try:
            L.transition_task(t, "merged", actor_type="dispatcher")
            raise SystemExit("FATAL: 非法迁移成功")
        except IllegalTransition:
            pass
        assert L.get_task(t)["status"] == "pending"
        # 完整合法路径
        L.transition_task(t, "dispatched", actor_type="dispatcher")
        L.transition_task(t, "running", actor_type="dispatcher")
        L.transition_task(t, "reviewing", actor_type="dispatcher")
        L.transition_task(t, "awaiting_merge", actor_type="dispatcher")
        v = L.transition_task(t, "merged", actor_type="human", actor_id="cherrot")
        assert L.get_task(t)["status"] == "merged" and v == 7
        # 终态不可再动
        try:
            L.transition_task(t, "pending", actor_type="dispatcher")
            raise SystemExit("FATAL: 终态可迁移")
        except IllegalTransition:
            pass
        ok("A1 合法迁移 version 递增 / 非法迁移零副作用 / 终态封闭")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)

    # 并发 CAS：两个线程同时 pending→dispatched，只一个成功
    tmp, L = fresh()
    try:
        t = L.create_task("T", "c")
        L.transition_task(t, "pending", actor_type="dispatcher")
        results = []
        db = str(tmp / "ledger.db")

        def worker():
            # SQLite 连接不可跨线程：每线程独立连接，CAS 在库层面仲裁
            try:
                Lw = Ledger(db)
                Lw.transition_task(t, "dispatched", actor_type="dispatcher")
                results.append("ok")
            except LedgerError:
                results.append("rejected")
            finally:
                try:
                    Lw.close()
                except Exception:
                    pass
        ths = [threading.Thread(target=worker) for _ in range(2)]
        [x.start() for x in ths]
        [x.join() for x in ths]
        assert results.count("ok") == 1 and len(results) == 2, results
        assert L.get_task(t)["version"] == 3
        ok(f"A2 并发竞争只一成功，另一被拒（{results}）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)

    # 幂等：同一 idempotency_key 重放返回首次版本，不再生效
    tmp, L = fresh()
    try:
        t = L.create_task("T", "c")
        k = "idem-1"
        va = L.transition_task(t, "pending", actor_type="dispatcher",
                               idempotency_key=k)
        vb = L.transition_task(t, "pending", actor_type="dispatcher",
                               idempotency_key=k)
        assert va == vb and L.get_task(t)["version"] == 2
        ok("A3 idempotency_key 重放返回首次结果")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def _kill_sub(tmp, point):
    """子进程在事务内被 SIGKILL，父进程验证无半状态。"""
    script = f"""
import os, sys
sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
from ledger import Ledger
os.environ["LEDGER_KILL_POINT"] = {point!r}
L = Ledger({str(tmp / "ledger.db")!r})
t = L.create_task("T", "c")
L.transition_task(t, "pending", actor_type="dispatcher")
"""
    env = dict(os.environ)
    p = subprocess.run([sys.executable, "-c", script], capture_output=True)
    assert p.returncode < 0 or p.returncode != 0, f"子进程未被杀死 rc={p.returncode}"


def test_atomicity():
    for point in ("after_update", "after_event"):
        tmp = Path(tempfile.mkdtemp(prefix="ledger-kill-"))
        try:
            _kill_sub(tmp, point)
            L = Ledger(tmp / "ledger.db")
            n_task = L.conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"]
            n_ev = L.conn.execute(
                "SELECT COUNT(*) c FROM events WHERE aggregate_type='task'"
                " AND event_type='task.pending'").fetchone()["c"]
            t = L.conn.execute("SELECT status, version FROM tasks").fetchone()
            # 迁移要么完整生效要么完全回滚：不允许"状态变而事件缺"
            if t and t["status"] == "pending":
                assert n_ev == 1, f"{point}: 状态变而事件缺"
            else:
                assert n_ev == 0, f"{point}: 事件存在而状态未生效"
            L.close()
            ok(f"B 原子性 kill@{point}：无半状态")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_dag():
    tmp, L = fresh()
    try:
        a = L.create_task("A", "c"); b = L.create_task("B", "c")
        c = L.create_task("C", "c")
        r = L.set_dependencies(c, [a, b])
        assert r == 2 and sorted(L.current_deps(c)) == sorted([a, b])
        try:
            L.set_dependencies(a, [c])  # A→? C 依赖 A，再加 A 依赖 C = 环
            raise SystemExit("FATAL: 环未被发现")
        except CycleError:
            pass
        try:
            L.set_dependencies(a, [a])
            raise SystemExit("FATAL: 自依赖未拒绝")
        except (CycleError, LedgerError):
            pass
        ok("C1 依赖写入/成环检测/自依赖拒绝")
        # ready_tasks：依赖全 merged 才 ready（a/b/c 都先置 pending）
        L.transition_task(a, "pending", actor_type="d")
        L.transition_task(b, "pending", actor_type="d")
        L.transition_task(c, "pending", actor_type="d")
        assert sorted(L.ready_tasks()) == sorted([a, b])  # 无依赖的先就绪，C 等 A+B
        L.transition_task(a, "dispatched", actor_type="d")
        L.transition_task(a, "running", actor_type="d")
        L.transition_task(a, "reviewing", actor_type="d")
        L.transition_task(a, "awaiting_merge", actor_type="d")
        L.transition_task(a, "merged", actor_type="human")
        assert sorted(L.ready_tasks()) == [b]   # A 已 merged，B 就绪，C 仍等 B
        L.transition_task(b, "dispatched", actor_type="d")
        L.transition_task(b, "running", actor_type="d")
        L.transition_task(b, "reviewing", actor_type="d")
        L.transition_task(b, "awaiting_merge", actor_type="d")
        L.transition_task(b, "merged", actor_type="human")
        assert L.ready_tasks() == [c]
        ok("C2 ready_tasks 门禁：依赖全 merged 才可派")
        # attempt 创建冻结快照
        at = L.create_attempt(c, backend="claude", dispatch_id="disp-1")
        att = L.get_attempt(at)
        assert att["contract_hash"].startswith("sha256:")
        snap = json.loads(att["dependency_snapshot"])
        assert sorted(snap["deps"]) == sorted([a, b]) and snap["plan_revision"] == 2
        ok("C3 attempt 创建时冻结合同哈希+依赖快照")
        # 新 attempt 替代链（core 活跃 attempt 唯一：先把 at 置 stale 再建替代）
        L.transition_attempt(at, "stale", actor_type="dispatcher")
        at2 = L.create_attempt(c, supersedes_attempt_id=at, dispatch_id="disp-2")
        assert L.get_attempt(at2)["attempt_no"] == 2
        assert L.get_attempt(at2)["supersedes_attempt_id"] == at
        ok("C4 supersedes 替代链完整")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_attempts():
    tmp, L = fresh()
    try:
        t = L.create_task("T", "c")
        a1 = L.create_attempt(t, dispatch_id="d1")
        a1b = L.create_attempt(t, dispatch_id="d1")  # 幂等重放
        assert a1 == a1b
        assert L.get_attempt(a1)["attempt_no"] == 1
        # core 活跃 attempt 唯一：a1 仍 active 时建 a2 会被拒——先置 stale
        L.transition_attempt(a1, "stale", actor_type="dispatcher")
        a2 = L.create_attempt(t, dispatch_id="d2")
        assert L.get_attempt(a2)["attempt_no"] == 2
        ok("D1 dispatch_id 幂等 / attempt_no 递增")
        # attempt 状态机
        L.transition_attempt(a2, "launching", actor_type="dispatcher")
        L.transition_attempt(a2, "running", actor_type="dispatcher")
        L.touch_lease(a2, ttl_seconds=0)  # 立即过期
        L.transition_attempt(a2, "suspected",
                             actor_type="system", actor_id="reconcile",
                             payload={"reason": "lease_expired"})
        L.transition_attempt(a2, "lost", actor_type="system", actor_id="reconcile")
        L.transition_attempt(a2, "stale", actor_type="dispatcher")
        ok("D2 attempt 状态机 launching→running→suspected→lost→stale")
        # 验收：幂等 + 旧 attempt 自动 stale
        v1 = L.record_validation(attempt_id=a2, gate="G0", status="passed",
                                 subject_sha="sha1", evaluator_type="script",
                                 idempotency_key="g0-1")
        assert L.record_validation(attempt_id=a2, gate="G0", status="passed",
                                   subject_sha="sha1", evaluator_type="script",
                                   idempotency_key="g0-1") == v1
        n = L.conn.execute("SELECT COUNT(*) c FROM validations").fetchone()["c"]
        assert n == 1, "重复 idempotency_key 产生了第二条"
        old = L.record_validation(attempt_id=a1, gate="G2", status="passed",
                                  subject_sha="sha0", evaluator_type="agent",
                                  evaluator_id="kimi",
                                  idempotency_key="g2-old")
        row = L.conn.execute("SELECT stale FROM validations WHERE validation_id=?",
                             (old,)).fetchone()
        assert row["stale"] == 1, "旧 attempt 的结果必须标 stale"
        ok("D3 验收幂等去重 + 非当前 attempt 结果自动标 stale")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_concurrency():
    tmp, L = fresh()
    try:
        ids = [L.create_task(f"T{i}", f"c{i}") for i in range(10)]
        db = str(tmp / "ledger.db")

        def work(tid):
            Lw = Ledger(db)
            try:
                Lw.transition_task(tid, "pending", actor_type="d")
                Lw.transition_task(tid, "dispatched", actor_type="d")
            finally:
                Lw.close()
        ths = [threading.Thread(target=work, args=(i,)) for i in ids]
        [x.start() for x in ths]
        [x.join() for x in ths]
        for tid in ids:
            m = L.get_task(tid)
            assert m["status"] == "dispatched" and m["version"] == 3, m
        assert L.rebuild_projection() == []
        ok("E 10 并发写：无损坏，投影一致")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery():
    tmp, L = fresh()
    try:
        t = L.create_task("T", "c")
        L.transition_task(t, "pending", actor_type="d")
        at = L.create_attempt(t, dispatch_id="d1")
        L.transition_task(t, "dispatched", actor_type="d")
        L.transition_attempt(at, "launching", actor_type="d")
        L.transition_attempt(at, "running", actor_type="d")
        L.touch_lease(at, ttl_seconds=-100)  # 租约早已过期（模拟调度器挂了）
        report = L.reconcile()
        assert L.get_attempt(at)["status"] == "suspected"
        assert L.get_task(t)["status"] == "blocked"
        assert L.get_task(t)["blocked_reason"] == "attempt_unconfirmed"
        ok(f"F 启动对账：租约过期→suspected+blocked(attempt_unconfirmed)，不重派: {report}")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_backup_restore():
    import subprocess as sp
    tmp, L = fresh()
    try:
        L.create_task("A", "c")
        L.create_task("B", "c")
        bakdir = tmp / "bak"
        r = sp.run([sys.executable, "scripts/backup.py",
                    str(tmp / "ledger.db"), str(bakdir)],
                   capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
        assert r.returncode == 0, r.stderr
        bak = r.stdout.strip().splitlines()[-1]
        r2 = sp.run([sys.executable, "scripts/restore_check.py", bak,
                     str(tmp / "ledger.db")],
                    capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
        assert r2.returncode == 0, r2.stdout + r2.stderr
        ok("E 备份→恢复演练：一致性副本可还原、行数一致")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_projection():
    tmp, L = fresh()
    try:
        a = L.create_task("A", "c")
        L.transition_task(a, "pending", actor_type="d")
        L.transition_task(a, "dispatched", actor_type="d")
        L.transition_task(a, "running", actor_type="d")
        b = L.create_task("B", "c")
        L.set_dependencies(b, [a])
        assert L.rebuild_projection() == [], "事件投影与状态表不一致"
        ok("数据库级测试1：events 重建投影与 tasks 表逐条一致")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_transitions()
    test_atomicity()
    test_dag()
    test_attempts()
    test_concurrency()
    test_recovery()
    test_backup_restore()
    test_projection()
    print(f"\nE2.1 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
