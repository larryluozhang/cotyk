"""FIX-18 缺口4 验收：G-test 可选测试门禁（合同声明 test_command 时执行）。

回归背景：recovery.py 方法错位"编译过但运行炸"事故（2026-11-18 实证毒化
4 小时）——G0 静态检查过，运行时一跑就炸。G-test 让合同显式声明
unittest 全量 + scheduler tick 冒烟命令，门禁真执行。

运行：python3 -m unittest ledger.tests.test_fix18_gtest_gate -q
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.gates import GateRunner

BASE = {"repo": "/r", "prompt": "干活", "host": "h", "target_branch": "main"}


class FakeWtBridge:
    """仅提供 get_worktree 解析（gate runner 经它拿到 worktree 路径）。"""

    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "fix18"}


def mk_reviewing(L: Ledger, contract: dict) -> tuple[str, str]:
    t = L.create_task("T", json.dumps(contract), force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed', version=3, workspace_id='ws1'"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="dispatcher")
    return t, aid


class _PlainAllocator:
    """测试假 allocator：guarded 转换退化为裸 transition_task。"""
    def __init__(self, ledger):
        self.L = ledger
    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)
    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, to, **kw)


class GTestGateTest(unittest.TestCase):
    def _runner(self, ssh):
        self.tmp = tempfile.mkdtemp()
        self.L = Ledger(Path(self.tmp) / "ledger.db")
        # reject-feedback-01：GateRunner 裸构造会建真 SessionAllocator，
        # guarded 转换断言 scheduler 租约（测试无租约必炸）；测试适配——
        # 注入直通假 allocator（merge_gate 7a63fc2 同款回退语义）。
        g = GateRunner(self.L, {'h': FakeWtBridge()},
                       notify=lambda *_: None, ssh_runner=ssh)
        g.session_allocator = _PlainAllocator(self.L)
        return g

    def tearDown(self):
        import shutil
        if hasattr(self, "L"):
            self.L.close()
        if hasattr(self, "tmp"):
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gtest_runs_test_command_and_passes(self):
        ran = []

        def ssh(host, cmd):
            ran.append(cmd)
            if "rev-parse" in cmd:
                return 0, "shaHEAD\n"
            return 0, "OK\nRan 42 tests"

        g = self._runner(ssh)
        c = dict(BASE, gates=["G0", "G-test"],
                 g0_command="python3 -m py_compile app.py",
                 test_command="python3 -m unittest discover -s tests -q")
        t, _ = mk_reviewing(self.L, c)
        g.tick()
        self.assertEqual(self.L.get_task(t)["status"], "awaiting_merge")
        self.assertTrue(any("unittest discover" in x for x in ran),
                        "test_command 必须真执行")
        row = self.L.conn.execute(
            "SELECT status FROM validations WHERE gate='G-test'").fetchone()
        self.assertEqual(row["status"], "passed")

    def test_gtest_failure_blocks_merge(self):
        def ssh(host, cmd):
            if "rev-parse" in cmd:
                return 0, "shaHEAD\n"
            if "unittest" in cmd:
                return 1, "FAILED (failures=1)"
            return 0, "ok"

        g = self._runner(ssh)
        c = dict(BASE, gates=["G-test"],
                 test_command="python3 -m unittest discover -s tests -q")
        t, _ = mk_reviewing(self.L, c)
        # FIX-EVIDENCE-CHAIN：打回需三源，worker_source 读 delivery_reports/
        dr = Path(self.tmp) / "delivery_reports"
        dr.mkdir(exist_ok=True)
        (dr / "s1.1.json").write_text('{"report": "完成 G-test 修复"}')
        g.tick()
        self.assertEqual(self.L.get_task(t)["status"], "changes_requested")
        row = self.L.conn.execute(
            "SELECT status FROM validations WHERE gate='G-test'").fetchone()
        self.assertEqual(row["status"], "failed")

    def test_gtest_without_command_autopass(self):
        def ssh(host, cmd):
            if "rev-parse" in cmd:
                return 0, "shaHEAD\n"
            return 0, "ok"

        g = self._runner(ssh)
        c = dict(BASE, gates=["G-test"])
        t, _ = mk_reviewing(self.L, c)
        g.tick()
        self.assertEqual(self.L.get_task(t)["status"], "awaiting_merge")

    def test_old_db_check_constraint_migrated(self):
        """老库 gate CHECK 只有 G0/G1/G2 → Ledger 初始化幂等重建后可写 G-test。"""
        import shutil
        import sqlite3
        tmp = tempfile.mkdtemp(prefix="gtest-migrate-")
        db = Path(tmp) / "old.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE validations ("
                     " validation_id TEXT PRIMARY KEY,"
                     " validation_run_id TEXT NOT NULL,"
                     " attempt_id TEXT NOT NULL,"
                     " workspace_id TEXT,"
                     " gate TEXT NOT NULL CHECK (gate IN ('G0','G1','G2')),"
                     " status TEXT NOT NULL,"
                     " subject_sha TEXT NOT NULL,"
                     " evaluator_type TEXT NOT NULL,"
                     " evaluator_id TEXT,"
                     " idempotency_key TEXT NOT NULL UNIQUE,"
                     " evidence_json TEXT NOT NULL DEFAULT '{}',"
                     " stale INTEGER NOT NULL DEFAULT 0,"
                     " started_at TEXT, completed_at TEXT,"
                     " created_at TEXT NOT NULL)")
        conn.execute("INSERT INTO validations VALUES"
                     " ('v1','r1','a1',NULL,'G0','passed','s1','script','g',"
                     "  'k1','{}',0,NULL,NULL,'2026-01-01')")
        conn.commit(); conn.close()
        from ledger.gates import migrate_up
        conn = sqlite3.connect(db)
        migrate_up(conn)
        try:
            conn.execute("INSERT INTO validations (validation_id, validation_run_id,"
                         " attempt_id, gate, status, subject_sha, evaluator_type,"
                         " idempotency_key, created_at)"
                         " VALUES ('v2','r2','a1','G-test','passed','s1','script',"
                         " 'k2','2026-01-01')")
            conn.commit()
        finally:
            conn.close()
        conn = sqlite3.connect(db)
        n = conn.execute("SELECT COUNT(*) FROM validations").fetchone()[0]
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(n, 2)

    def test_gtest_wraps_g0_sanitize(self):
        """test_command 里硬编码 cd 主克隆会被剥掉（与 G0 同一防线）。"""
        captured = []

        def ssh(host, cmd):
            captured.append(cmd)
            if "rev-parse" in cmd:
                return 0, "shaHEAD\n"
            return 0, "ok"

        g = self._runner(ssh)
        c = dict(BASE, gates=["G-test"],
                 test_command="cd /main-clone && python3 -m unittest discover -q")
        t, _ = mk_reviewing(self.L, c)
        g.tick()
        self.assertFalse(any("/main-clone" in x and "cd /main-clone &&" in x
                             for x in captured if "unittest" in x),
                         "test_command 的 cd 主克隆前缀必须被剥离")


if __name__ == "__main__":
    unittest.main()
