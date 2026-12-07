"""REL-CHECK-CRASH 根治验收（2026-12-07 3feb4e6a 事故）。

事故：合同 gates 含 REL-release-assets/REL-endpoint-wiring（plan
contract_overrides 产物），_run_gate 有对应 runner 且能跑完，但
record_validation 落库时撞 validations.gate 的 CHECK
（'G0','G1','G2','G-test'）→ IntegrityError → gates.tick 崩 → systemd
拉起再崩（15:47/16:18 两轮实证）。修复两手：
① schema CHECK 加 REL 两门 + migrate_up 判据改「CHECK 集合不等即重建」
  （旧判据见 G-test 即返回，漏掉含 G-test 缺 REL 的存量表）；
② 真正无 runner 的未知 gate：_process 前置白名单，转 blocked（不执行、
  不崩、可见可解除），不再走 ValueError→落库→CHECK 崩的老路。

运行：python3 -m unittest tests.test_rel_gate_check -q
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger
from ledger.gates import GateRunner, gate_check_set, known_gates, migrate_up

BASE = {"repo": "/r", "prompt": "干活", "host": "h", "target_branch": "main"}
REL_GATES = ["G0", "G1", "REL-release-assets", "REL-endpoint-wiring"]
ARTIFACT_SHA = "ab" * 32


class FakeWtBridge:
    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "rel-fix"}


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


def rel_passing_ssh(host, cmd):
    """REL 双门禁全过的假 ssh（其余命令沿用 gtest 测试的约定）。"""
    if "rev-parse" in cmd:
        return 0, "shaHEAD\n"
    if "shasum" in cmd:
        return 0, ARTIFACT_SHA + "\n"
    if "latest.json" in cmd and "cat" in cmd:
        return 0, json.dumps({"version": "1.2.3", "sha256": ARTIFACT_SHA,
                              "file": "app.zip"})
    if "test -d" in cmd:
        return 0, "app.zip\nlatest.json\n"
    return 0, "ok\n"


class _PlainAllocator:
    def __init__(self, ledger):
        self.L = ledger

    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)

    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, **kw)


class RelGateCheckTest(unittest.TestCase):
    def _runner(self, ssh):
        self.tmp = tempfile.mkdtemp()
        self.L = Ledger(Path(self.tmp) / "ledger.db")
        g = GateRunner(self.L, {'h': FakeWtBridge()},
                       notify=lambda *_: None, ssh_runner=ssh)
        g.session_allocator = _PlainAllocator(self.L)
        return g

    def tearDown(self):
        if hasattr(self, "L"):
            self.L.close()
        if hasattr(self, "tmp"):
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rel_gates_recorded_under_real_names_and_advance(self):
        """3feb4e6a 形态合同：tick 不崩、REL 结果以真名落库、状态推进。"""
        g = self._runner(rel_passing_ssh)
        t, aid = mk_reviewing(self.L, dict(BASE, gates=list(REL_GATES)))
        g.tick()  # 事故点：此处曾 IntegrityError 崩掉整个 tick
        self.assertEqual(self.L.get_task(t)["status"], "awaiting_merge")
        for gate in REL_GATES:
            row = self.L.conn.execute(
                "SELECT status FROM validations WHERE attempt_id=? AND gate=?"
                " AND subject_sha='shaHEAD' AND stale=0", (aid, gate)).fetchone()
            self.assertIsNotNone(row, f"{gate} 必须以真名落库")
            self.assertEqual(row["status"], "passed")

    def test_rel_gate_failure_rejected_not_crashed(self):
        """REL 门禁真判失败：failed 落库（真名）→ changes_requested。"""
        def ssh(host, cmd):
            if "rev-parse" in cmd:
                return 0, "shaHEAD\n"
            if "test -d" in cmd:
                return 1, "no dist dir"
            return 0, "ok\n"
        g = self._runner(ssh)
        t, _ = mk_reviewing(self.L, dict(BASE, gates=list(REL_GATES)))
        dr = Path(self.tmp) / "delivery_reports"
        dr.mkdir(exist_ok=True)
        (dr / "s1.1.json").write_text('{"report": "REL 产物交付"}')
        g.tick()
        self.assertEqual(self.L.get_task(t)["status"], "changes_requested")
        row = self.L.conn.execute(
            "SELECT status, evidence_json FROM validations"
            " WHERE gate='REL-release-assets'").fetchone()
        self.assertEqual(row["status"], "failed")
        ev = json.loads(row["evidence_json"])
        self.assertEqual(ev.get("failure_class"), "release_requirement_missing")

    def test_unknown_gate_blocks_without_crash(self):
        """白名单外且无 runner 的 gate：不执行不崩，任务转 blocked 可解除。"""
        notified = []
        g = self._runner(rel_passing_ssh)
        g.notify = notified.append
        t, aid = mk_reviewing(self.L, dict(BASE, gates=["G0", "GHOST-gate"]))
        g.tick()
        task = self.L.get_task(t)
        self.assertEqual(task["status"], "blocked")
        self.assertIn("unknown_gate", task["blocked_reason"])
        # 未跑任何门禁：G0 也无结果（前置白名单拦截，非逐门执行到崩）
        n = self.L.conn.execute(
            "SELECT COUNT(*) c FROM validations WHERE attempt_id=?",
            (aid,)).fetchone()["c"]
        self.assertEqual(n, 0)
        self.assertTrue(any("GHOST-gate" in m for m in notified))

    def test_migrate_rebuilds_table_missing_rel_checks(self):
        """含 G-test 但缺 REL 的存量表（事故中的 live 形态）→ 重建后 REL 可写。"""
        tmp = tempfile.mkdtemp(prefix="rel-migrate-")
        db = Path(tmp) / "mid.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE validations ("
                     " validation_id TEXT PRIMARY KEY,"
                     " validation_run_id TEXT NOT NULL,"
                     " attempt_id TEXT NOT NULL,"
                     " workspace_id TEXT,"
                     " gate TEXT NOT NULL CHECK (gate IN ('G0','G1','G2','G-test')),"
                     " status TEXT NOT NULL,"
                     " subject_sha TEXT NOT NULL,"
                     " evaluator_type TEXT NOT NULL,"
                     " evaluator_id TEXT,"
                     " idempotency_key TEXT NOT NULL UNIQUE,"
                     " evidence_json TEXT NOT NULL DEFAULT '{}',"
                     " stale INTEGER NOT NULL DEFAULT 0,"
                     " started_at TEXT, completed_at TEXT,"
                     " created_at TEXT NOT NULL,"
                     " realm_id TEXT NOT NULL DEFAULT 'default',"
                     " realm_epoch INTEGER NOT NULL DEFAULT 1)")
        conn.execute("INSERT INTO validations (validation_id, validation_run_id,"
                     " attempt_id, gate, status, subject_sha, evaluator_type,"
                     " idempotency_key, created_at, realm_id, realm_epoch)"
                     " VALUES ('v1','r1','a1','G0','passed','s1','script',"
                     " 'k1','2026-01-01','default',1)")
        conn.commit(); conn.close()
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        migrate_up(conn)
        # 真实管线顺序：gates 重建（14 公共列）后 realm.migrate_up 立即
        # 重新补盖 realm 戳（真源 realm_state，非存量值硬拷）。
        from ledger.realm import migrate_up as realm_migrate_up
        realm_migrate_up(conn)
        conn.execute("INSERT INTO validations (validation_id, validation_run_id,"
                     " attempt_id, gate, status, subject_sha, evaluator_type,"
                     " idempotency_key, created_at)"
                     " VALUES ('v2','r2','a1','REL-release-assets','passed',"
                     " 's1','script','k2','2026-01-01')")
        conn.commit()
        rows = conn.execute("SELECT gate, realm_id FROM validations"
                            " ORDER BY validation_id").fetchall()
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual([(r[0], r[1]) for r in rows],
                         [("G0", "default"), ("REL-release-assets", "default")],
                         "存量数据原样保留，realm 戳由 realm 迁移按真源重盖，"
                         "新表 REL 可写")

    def test_migrate_idempotent_and_matches_schema(self):
        """新库（schema CHECK 已含 REL）migrate 为 no-op；集合解析正确。"""
        self.assertEqual(gate_check_set("gate TEXT CHECK (gate IN ('G0','G1'))"),
                         {"G0", "G1"})
        self.assertIn("REL-endpoint-wiring", known_gates())
        tmp = tempfile.mkdtemp(prefix="rel-idem-")
        db = Path(tmp) / "fresh.db"
        conn = sqlite3.connect(db)
        from ledger.core import SCHEMA
        conn.executescript(SCHEMA)
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table'"
                           " AND name='validations'").fetchone()[0]
        migrate_up(conn)  # 不得抛、不得重建
        ddl2 = conn.execute("SELECT sql FROM sqlite_master WHERE type='table'"
                            " AND name='validations'").fetchone()[0]
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(ddl, ddl2)


if __name__ == "__main__":
    unittest.main()
