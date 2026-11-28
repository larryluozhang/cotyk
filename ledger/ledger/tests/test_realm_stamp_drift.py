"""REALM-P0 收尾验收：写入侧 realm 漂移两道缝隙封堵。

- 缝隙①列默认值残留：FENCED_TABLES 旧库 realm_id 列默认 'default'，
  靠戳触发器 + migrate_up 存量清扫兜底（SQLite 不支持 ALTER COLUMN DEFAULT）；
- 缝隙②戳触发器：trg_*_realm_stamp 必须随 migrate_up 安装，且 WHEN 为
  「与 realm_state 真源不符即改写」（覆盖 'default'/NULL/任意漂移值），
  显式提供正确真源值的 INSERT 不受影响；
- verify_realm/get_realm_state/acquire_control_plane_lease 对外语义不变。
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger import Ledger
from ledger.realm import FENCED_TABLES, migrate_up, get_realm_state

TRUTH_REALM_ID = "realm-6b1f2a5e-8c4d-4f9e-9a7b-2d3c4e5f6a7b"

# 各 FENCED 表不显式给 realm_id 的最小合法 INSERT（键列 + NOT NULL 列）
PROBE_INSERTS = {
    "tasks": (
        "INSERT INTO tasks(task_id, title, contract, contract_hash,"
        " created_at, updated_at)"
        " VALUES ('probe-task', 't', 'c', 'h', '2026-11-22', '2026-11-22')",
        "task_id='probe-task'"),
    "attempts": (
        "INSERT INTO attempts(attempt_id, task_id, attempt_no,"
        " contract_hash, dependency_snapshot, created_at, updated_at)"
        " VALUES ('probe-att', 'probe-task', 1, 'h', '{}',"
        " '2026-11-22', '2026-11-22')",
        "attempt_id='probe-att'"),
    "events": (
        "INSERT INTO events(event_id, aggregate_type, aggregate_id,"
        " aggregate_version, event_type, actor_type, occurred_at,"
        " recorded_at) VALUES ('probe-ev', 'task', 'probe-task', 1,"
        " 'probe.event', 'system', '2026-11-22', '2026-11-22')",
        "event_id='probe-ev'"),
    "artifacts": (
        "INSERT INTO artifacts(artifact_id, kind, uri, created_at)"
        " VALUES ('probe-art', 'log', 'file:///tmp/x', '2026-11-22')",
        "artifact_id='probe-art'"),
    "validations": (
        "INSERT INTO validations(validation_id, validation_run_id,"
        " attempt_id, gate, status, subject_sha, evaluator_type,"
        " idempotency_key, created_at)"
        " VALUES ('probe-val', 'probe-run', 'probe-att', 'G1', 'passed',"
        " 'sha', 'script', 'probe-idem', '2026-11-22')",
        "validation_id='probe-val'"),
    "capability_grants": (
        "INSERT INTO capability_grants(grant_id, principal_id,"
        " principal_type, issuer_principal_id, capability, valid_from,"
        " created_at) VALUES ('probe-grant', 'p1', 'dispatcher', 'p0',"
        " 'cap', '2026-11-22', '2026-11-22')",
        "grant_id='probe-grant'"),
}


class RealmStampDriftBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "ledger.db")
        self._old_env = os.environ.get("LEDGER_REALM_ID")
        os.environ["LEDGER_REALM_ID"] = TRUTH_REALM_ID
        self.ledger = Ledger(self.db_path)
        self.conn = self.ledger.conn

    def tearDown(self):
        self.ledger.close()
        if self._old_env is None:
            os.environ.pop("LEDGER_REALM_ID", None)
        else:
            os.environ["LEDGER_REALM_ID"] = self._old_env
        self.tmp.cleanup()

    def assert_stamp(self, table):
        cond = PROBE_INSERTS[table][1]
        row = self.conn.execute(
            f"SELECT realm_id, realm_epoch FROM {table} WHERE {cond}").fetchone()
        self.assertEqual(row["realm_id"], TRUTH_REALM_ID, table)
        self.assertEqual(row["realm_epoch"], 1, table)

    def probe(self, table):
        self.conn.execute(PROBE_INSERTS[table][0])


class TriggerInstalledTests(RealmStampDriftBase):
    """验收①：sqlite_master 中 6 张 FENCED_TABLES 都有戳触发器。"""

    def test_all_fenced_tables_have_trigger(self):
        for table in FENCED_TABLES:
            row = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
                f" AND name='trg_{table}_realm_stamp'").fetchone()
            self.assertIsNotNone(row, table)

    def test_trigger_when_is_truth_compare(self):
        sql = self.conn.execute(
            "SELECT sql FROM sqlite_master"
            " WHERE name='trg_events_realm_stamp'").fetchone()["sql"]
        self.assertIn("realm_state", sql)
        self.assertNotIn("AND NEW.realm_epoch = 1", sql)


class ImplicitInsertStampTests(RealmStampDriftBase):
    """验收②③：不显式给 realm_id 的 INSERT，落库即真源值。"""

    def test_implicit_insert_stamped_on_every_fenced_table(self):
        for table in FENCED_TABLES:
            self.probe(table)
            self.assert_stamp(table)


class ExplicitTruthInsertTests(RealmStampDriftBase):
    """显式提供正确真源值的 INSERT（迁移工具语义）不受触发器改写。"""

    def test_explicit_truth_respected(self):
        self.conn.execute(
            "INSERT INTO artifacts(artifact_id, kind, uri, created_at,"
            " realm_id, realm_epoch)"
            " VALUES ('probe-exp', 'log', 'file:///tmp/y', '2026-11-22',"
            f" '{TRUTH_REALM_ID}', 1)")
        row = self.conn.execute(
            "SELECT realm_id FROM artifacts"
            " WHERE artifact_id='probe-exp'").fetchone()
        self.assertEqual(row["realm_id"], TRUTH_REALM_ID)


class DriftedInsertRewriteTests(RealmStampDriftBase):
    """漂移值（旧常量/default/NULL）一律改写为真源。"""

    def test_legacy_default_literal_rewritten(self):
        self.conn.execute(
            "INSERT INTO artifacts(artifact_id, kind, uri, created_at,"
            " realm_id) VALUES ('probe-drift', 'log', 'file:///tmp/z',"
            " '2026-11-22', 'default')")
        row = self.conn.execute(
            "SELECT realm_id FROM artifacts"
            " WHERE artifact_id='probe-drift'").fetchone()
        self.assertEqual(row["realm_id"], TRUTH_REALM_ID)


class BackfillMigrationTests(RealmStampDriftBase):
    """存量 'default' 残留清扫：幂等、可重跑。"""

    def test_backfill_on_repeated_migrate_up(self):
        # 模拟触发器安装前落下的历史残留行
        self.conn.execute(
            "INSERT INTO artifacts(artifact_id, kind, uri, created_at,"
            " realm_id) VALUES ('probe-legacy', 'log', 'file:///tmp/l',"
            " '2026-11-22', 'default')")
        migrate_up(self.conn)
        row = self.conn.execute(
            "SELECT realm_id FROM artifacts"
            " WHERE artifact_id='probe-legacy'").fetchone()
        self.assertEqual(row["realm_id"], TRUTH_REALM_ID)
        migrate_up(self.conn)  # 幂等：重复执行不报错不漂移
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM artifacts"
                " WHERE realm_id='default'").fetchone()[0], 0)

    def test_no_default_residue_anywhere_fenced(self):
        for table in FENCED_TABLES:
            self.probe(table)
        self.assertEqual(
            sum(self.conn.execute(
                f"SELECT count(*) FROM {t}"
                " WHERE realm_id='default'").fetchone()[0]
                for t in FENCED_TABLES), 0)


class ExternalSemanticsUnchangedTests(RealmStampDriftBase):
    """验收⑥：verify_realm/get_realm_state 对外语义不变。"""

    def test_get_realm_state_returns_truth(self):
        realm_id, epoch = get_realm_state(self.conn)
        self.assertEqual((realm_id, epoch), (TRUTH_REALM_ID, 1))

    def test_verify_realm_rejects_wrong_realm(self):
        from ledger.realm import RealmFenceError, verify_realm
        with self.assertRaises(RealmFenceError):
            verify_realm(self.conn, "realm-other", 1)
        self.assertEqual(verify_realm(self.conn, TRUTH_REALM_ID, 1),
                         (TRUTH_REALM_ID, 1))
        self.assertEqual(verify_realm(self.conn, None, None),
                         (TRUTH_REALM_ID, 1))


if __name__ == "__main__":
    unittest.main()
