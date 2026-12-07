"""realm 调度器实例生命周期门禁（ADR-REALM §7-6 自动化段，2026-11-30）。

覆盖：
- runner 配置入口正规化：resolve_cfg_path 优先级（--config > env > 默认）、
  load_runner_cfg 自定义路径；
- runner.json 骨架 bridges 子集过滤（归属 ∪ 共享 grant，同派单路由口径）；
- 无 systemd 环境降级（warn + 手工指引 README，不 start）；
- provision 报告含 scheduler 状态；
- 幂等纳管：legacy 旧形态在跑 → adopted_legacy，绝不 start 第二实例
  （mock systemctl）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import bridge_registry as _br  # noqa: E402
from ledger import event_writer  # noqa: E402
from ledger import realm_provision as rp  # noqa: E402
from ledger import realm_scheduler as rs  # noqa: E402
from ledger import runner as runner_mod  # noqa: E402
from ledger.core import Ledger  # noqa: E402
from ledger.realm_db import RealmDatabaseRouter  # noqa: E402


def make_fake_runner(results: dict, calls: list | None = None):
    """mock systemctl：results 按 cmd 子串匹配返回 (rc, out)；未命中 rc=127。"""
    def run(cmd, timeout=10):
        if calls is not None:
            calls.append(list(cmd))
        joined = " ".join(cmd)
        for needle, (rc, out) in results.items():
            if needle in joined:
                return rc, out
        return 127, ""
    return run


class RealmSchedulerGateTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_root = Path(self.tmp.name)
        self.router = RealmDatabaseRouter(self.data_root)
        self.router.ensure_default_migration()
        self._env = {k: os.environ.get(k) for k in
                     ("LEDGER_RUNNER_CONFIG", "LEDGER_RUNNER_CFG")}

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    # ---------- runner 配置入口正规化 ----------
    def test_resolve_cfg_path_precedence(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LEDGER_RUNNER_CONFIG", None)
            os.environ.pop("LEDGER_RUNNER_CFG", None)
            self.assertEqual(runner_mod.resolve_cfg_path(),
                             runner_mod.RUNNER_CFG)
            os.environ["LEDGER_RUNNER_CONFIG"] = "/tmp/a.json"
            self.assertEqual(runner_mod.resolve_cfg_path(), Path("/tmp/a.json"))
            os.environ["LEDGER_RUNNER_CONFIG"] = ""
            os.environ["LEDGER_RUNNER_CFG"] = "/tmp/b.json"
            self.assertEqual(runner_mod.resolve_cfg_path(), Path("/tmp/b.json"))
            self.assertEqual(runner_mod.resolve_cfg_path("/tmp/c.json"),
                             Path("/tmp/c.json"))

    def test_load_runner_cfg_custom_path(self):
        p = self.data_root / "custom" / "runner.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"ledger_db": "data/realms/r1/task-ledger.db",
                                 "bridges": {}}))
        cfg = runner_mod.load_runner_cfg(p)
        self.assertEqual(cfg["ledger_db"], "data/realms/r1/task-ledger.db")

    # ---------- runner.json 骨架 bridges 子集过滤 ----------
    def _seed_bridges(self):
        conn = sqlite3.connect(self.router.realm_db_path("default"))
        conn.row_factory = sqlite3.Row
        _br.ensure_schema(conn)
        with mock.patch.dict(os.environ,
                             {"LEDGER_BRIDGE_URL_HOSTS":
                              "mac.invalid,x1.invalid,146.invalid,old.invalid"}):
            for bridge_id, realm_id in (("mac:mine", "r1"),
                                        ("146:shared", "other"),
                                        ("x1:granted", "other"),
                                        ("old:retired", "r1")):
                base = (f"http://{bridge_id.split(':')[0]}.invalid:9100")
                _br.upsert_bridge(conn, bridge_id, base_url=base,
                                  token_file=f"data/bridge-{bridge_id}.token")
                if realm_id != "default":
                    conn.execute("UPDATE bridge_registry SET realm_id=?"
                                 " WHERE bridge_id=?", (realm_id, bridge_id))
            conn.execute("UPDATE bridge_registry SET status='retired'"
                         " WHERE bridge_id='old:retired'")
            _br.grant_bridge_share(conn, "146:shared", "r1", actor="t")
        conn.commit()
        conn.close()

    def test_skeleton_bridge_subset_filter(self):
        self._seed_bridges()
        sk = rs.write_realm_runner_skeleton(self.router, "r1")
        self.assertTrue(sk["created"])
        cfg = json.loads(Path(sk["cfg_path"]).read_text())
        self.assertEqual(cfg["ledger_db"], "data/realms/r1/task-ledger.db")
        self.assertEqual(sorted(cfg["bridges"]),
                         ["146:shared", "mac:mine"])
        self.assertEqual(cfg["bridges"]["mac:mine"]["token_file"],
                         "data/bridge-mac:mine.token")
        self.assertNotIn("feishu", cfg)
        # 幂等：已存在不覆盖
        Path(sk["cfg_path"]).write_text('{"bridges": {}}')
        sk2 = rs.write_realm_runner_skeleton(self.router, "r1")
        self.assertFalse(sk2["created"])

    # ---------- 无 systemd 环境降级 ----------
    def test_degraded_no_systemd_writes_manual_guide(self):
        fake = make_fake_runner({})  # 一切 systemctl 调用 rc=127
        with mock.patch.object(rs.sys, "platform", "linux"):
            report = rs.ensure_realm_scheduler(self.router, "r1", runner=fake)
        self.assertEqual(report["action"], "degraded_no_systemd")
        self.assertEqual(report["health"], "skipped")
        readme = Path(report["manual_guide"])
        self.assertIn("python3 -m ledger.runner --config "
                      "data/realms/r1/runner.json",
                      readme.read_text())

    # ---------- 幂等纳管（mock systemctl）----------
    def test_adopt_legacy_instance_no_double_start(self):
        calls: list = []
        fake = make_fake_runner({
            "is-system-running": (0, "running"),
            "list-units": (0, "task-ledger-scheduler-family.service loaded "
                               "active running\n"),
        }, calls)
        with mock.patch.object(rs.sys, "platform", "linux"):
            report = rs.ensure_realm_scheduler(self.router, "family",
                                               runner=fake)
        self.assertEqual(report["action"], "adopted_legacy")
        self.assertEqual(report["unit"], "task-ledger-scheduler-family.service")
        self.assertTrue(any("migrate-realm-scheduler.sh" in w
                            for w in report["warnings"]))
        self.assertNotIn("enable", calls)  # 绝不 start 第二实例

    def test_already_running_template_instance(self):
        fake = make_fake_runner({
            "is-system-running": (0, "running"),
            "list-units": (0, "task-ledger-scheduler@r1.service loaded "
                               "active running\n"),
        })
        with mock.patch.object(rs.sys, "platform", "linux"):
            report = rs.ensure_realm_scheduler(self.router, "r1", runner=fake)
        self.assertEqual(report["action"], "already_running")
        self.assertEqual(report["health"], "skipped")

    # ---------- started + 健康验证 ----------
    def test_started_health_ok_and_event(self):
        db_path = self.router.realm_db_path("r1")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        Ledger(db_path)  # 建 realm 库（schema + events 全套）
        conn = sqlite3.connect(db_path)
        event_writer.migrate_up(conn)
        conn.execute("INSERT INTO realm_control_plane_lease (realm_id, holder,"
                     " leader_epoch, lease_until, heartbeat_at)"
                     " VALUES ('r1', 'runner:1', 1, "
                     "'2099-01-01T00:00:00+00:00', "
                     "'2099-01-01T00:00:00+00:00')")
        conn.commit()
        conn.close()
        calls: list = []
        fake = make_fake_runner({
            "is-system-running": (0, "running"),
            "list-units": (0, ""),
            "enable": (0, ""),
        }, calls)
        with mock.patch.object(rs.sys, "platform", "linux"):
            report = rs.ensure_realm_scheduler(self.router, "r1", runner=fake)
        self.assertEqual(report["action"], "started")
        self.assertEqual(report["health"], "ok")
        self.assertIn("task-ledger-scheduler@r1.service",
                      report["unit"])
        self.assertTrue(any("enable" in " ".join(c) for c in calls))
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT event_type, payload_json FROM events "
                           "WHERE event_type='realm.scheduler_provisioned'"
                           ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertIn("runner_cfg", json.loads(row["payload_json"]))

    def test_started_health_timeout_warns(self):
        db_path = self.router.realm_db_path("r1")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        Ledger(db_path)
        fake = make_fake_runner({
            "is-system-running": (0, "running"),
            "list-units": (0, ""),
            "enable": (0, ""),
        })
        with mock.patch.object(rs.sys, "platform", "linux"), \
                mock.patch.object(rs, "poll_lease_holder",
                                  return_value=False):
            report = rs.ensure_realm_scheduler(self.router, "r1", runner=fake)
        self.assertEqual(report["action"], "started")
        self.assertEqual(report["health"], "timeout")
        self.assertTrue(any("holder" in w for w in report["warnings"]))

    # ---------- provision 报告集成 ----------
    def test_provision_report_contains_scheduler_status(self):
        with mock.patch.object(rs.sys, "platform", "darwin"):
            result = rp.provision_realm(self.router, "r1")
        self.assertIn("scheduler", result)
        self.assertEqual(result["scheduler"]["action"], "degraded_no_systemd")
        self.assertTrue(Path(result["scheduler"]["runner_cfg"]).exists())

    def test_provision_idempotent_reopen_scheduler_report(self):
        with mock.patch.object(rs.sys, "platform", "darwin"):
            rp.provision_realm(self.router, "r1")
            result = rp.provision_realm(self.router, "r1")
        self.assertIn("scheduler", result)
        self.assertEqual(result["scheduler"]["action"], "degraded_no_systemd")
        self.assertFalse(result["scheduler"]["skeleton_created"])

    def test_poll_lease_holder_detects_row(self):
        db_path = self.router.realm_db_path("r1")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        Ledger(db_path)
        self.assertFalse(rs.poll_lease_holder(
            db_path, deadline_s=0, interval_s=0, sleep=lambda s: None))
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO realm_control_plane_lease (realm_id, holder,"
                     " leader_epoch, lease_until, heartbeat_at)"
                     " VALUES ('r1', 'runner:9', 1, "
                     "'2099-01-01T00:00:00+00:00', "
                     "'2099-01-01T00:00:00+00:00')")
        conn.commit()
        conn.close()
        self.assertTrue(rs.poll_lease_holder(
            db_path, deadline_s=1, interval_s=0, sleep=lambda s: None))


if __name__ == "__main__":
    unittest.main()
