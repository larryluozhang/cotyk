"""BRIDGE-REG-P1：权威桥注册表 + 派生视图发布 + 热加载 + 验收链单测。

覆盖（合同 §5）：
1. 表迁移：bridge_registry/bridge_config_generations/config_outbox/
   bridge_acceptance 幂等建表（重复 migrate 不炸）；
2. 发布协议：staging 失败可恢复（publication_pending→恢复续发）、
   半发布检测（双文件 generation 不一致/缺 generated_from 头）；
3. reload 语义：在跑任务旧 client 不受影响（旧实例保留至无引用）；
4. validating 门禁：普通派单拒、canary 放；
5. G0 假 token 401（错误 token 非 401/403 拒收；身份比对防误连）；
6. 幂等导入：现有 runner.json+valid_pairs 一次性导入 active，重复导入
   跳过不覆盖。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest tests/test_bridge_registry_p1.py -q
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import bridge_registry as br
from ledger import bridge_acceptance as acc
from ledger import config_reload as cr


def fresh_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    return conn


class TestMigration(unittest.TestCase):
    def test_migrate_up_idempotent(self):
        conn = fresh_db()
        br.migrate_up(conn)
        br.migrate_up(conn)   # 重复跑不炸
        acc.migrate_up(conn)
        acc.migrate_up(conn)
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("bridge_registry", "bridge_config_generations",
                  "config_outbox", "bridge_acceptance"):
            self.assertIn(t, tables)
        # status CHECK 约束生效
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO bridge_registry (bridge_id, host, backend,"
                " base_url, status, created_at, updated_at) VALUES"
                " ('x:y','x','y','http://x','bogus','n','n')")

    def test_status_transition_machine(self):
        conn = fresh_db()
        br.migrate_up(conn)
        br.upsert_bridge(conn, "mac:new1", base_url="http://mac:9103")
        self.assertEqual(br.get_bridge(conn, "mac:new1")["status"],
                         "registered")
        br.transition_status(conn, "mac:new1", "validating")
        br.transition_status(conn, "mac:new1", "active")
        # active→registered 非法
        with self.assertRaises(br.IllegalBridgeTransition):
            br.transition_status(conn, "mac:new1", "registered")
        # 非 retired 的 upsert 不复活状态（只更新连接字段）
        updated = br.upsert_bridge(conn, "mac:new1",
                                   base_url="http://mac:9104",
                                   status="registered")
        self.assertEqual(updated["status"], "active")   # 状态不被 upsert 改写
        self.assertEqual(updated["base_url"], "http://mac:9104")


class TestPublishProtocol(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="br-p1-pub-"))
        self.conn = fresh_db()
        br.migrate_up(self.conn)
        br.upsert_bridge(self.conn, "mac:a", base_url="http://mac:9100",
                         status="active")
        br.upsert_bridge(self.conn, "146:codex", base_url="http://146:9101",
                         status="active")
        br.upsert_bridge(self.conn, "mac:wip", base_url="http://mac:9109",
                         status="registered")   # 未验收不进派生视图

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _register_gen(self) -> int:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        gen = br.bump_generation(conn, actor="test")
        conn.execute("COMMIT")
        return gen

    def test_publish_success_headers_and_generation(self):
        gen = self._register_gen()
        result = br.publish_generation(self.conn, gen, data_root=self.tmp)
        self.assertEqual(result["status"], "published")
        runner = json.loads((self.tmp / "runner.json").read_text())
        registry = json.loads(
            (self.tmp / "resource_registry.json").read_text())
        # 文件头：{generation, generated_from:"bridge_registry"}
        for view in (runner, registry):
            self.assertEqual(view["generated_from"], "bridge_registry")
            self.assertEqual(view["generation"], gen)
        # 派生内容：registered 桥不进视图
        self.assertEqual(sorted(runner["bridges"]), ["146:codex", "mac:a"])
        self.assertEqual(sorted(map(tuple, registry["valid_pairs"])),
                         [("146", "codex"), ("mac", "a")])

    def test_publish_failure_marks_pending_and_recovers(self):
        gen = self._register_gen()
        # staging 失败注入：runner.json 位置是目录 → 原子写失败
        (self.tmp / "runner.json").mkdir()
        with self.assertRaises(br.BridgeRegistryError):
            br.publish_generation(self.conn, gen, data_root=self.tmp)
        row = self.conn.execute(
            "SELECT status FROM bridge_config_generations"
            " WHERE generation=?", (gen,)).fetchone()
        self.assertEqual(row["status"], "publication_pending")
        self.assertEqual(br.pending_publications(self.conn), [gen])
        # 恢复：清障后续发成功
        (self.tmp / "runner.json").rmdir()
        rec = br.publish_pending_generations(self.conn, data_root=self.tmp)
        self.assertEqual(rec["published"], [gen])
        self.assertEqual(br.pending_publications(self.conn), [])
        runner = json.loads((self.tmp / "runner.json").read_text())
        self.assertEqual(runner["generation"], gen)

    def test_half_published_detection(self):
        gen = self._register_gen()
        br.publish_generation(self.conn, gen, data_root=self.tmp)
        # 半发布：手工篡改 runner.json generation
        runner_path = self.tmp / "runner.json"
        data = json.loads(runner_path.read_text())
        data["generation"] = gen - 1
        runner_path.write_text(json.dumps(data))
        drifts = br.diff_derived_views(
            self.conn, runner_path=runner_path,
            registry_path=self.tmp / "resource_registry.json")
        kinds = {d["kind"] for d in drifts}
        self.assertIn("derived_runner_stale", kinds)
        # 缺 generated_from 头 → derived_not_managed
        data.pop("generated_from")
        runner_path.write_text(json.dumps(data))
        drifts = br.diff_derived_views(
            self.conn, runner_path=runner_path,
            registry_path=self.tmp / "resource_registry.json")
        self.assertIn("derived_not_managed", {d["kind"] for d in drifts})


class _FakeClient:
    """BridgeClient 替身（记录 close 调用；reload 语义断言用）。"""
    instances = []

    def __init__(self, base, token, host_id="", backend="",
                 default_model=""):
        self.base = base.rstrip("/")
        self.token = token
        self.host_id = host_id
        self.backend = backend
        self.default_model = default_model
        self.closed = False
        _FakeClient.instances.append(self)

    def close(self):
        self.closed = True


class _FakeDispatcher:
    def __init__(self, bridges):
        self.bridges = bridges
        self._cp_lease_epoch = None


class TestReloadSemantics(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="br-p1-reload-"))
        self.conn = fresh_db()
        br.migrate_up(self.conn)
        cr.reset_state_for_tests()
        _FakeClient.instances = []
        (self.tmp / "tok-a").write_text("token-a")
        (self.tmp / "tok-b").write_text("token-b")
        br.upsert_bridge(self.conn, "mac:a", base_url="http://mac:9100",
                         token_file=str(self.tmp / "tok-a"), status="active")
        br.upsert_bridge(self.conn, "mac:b", base_url="http://mac:9101",
                         token_file=str(self.tmp / "tok-b"), status="active")
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        self.gen = br.bump_generation(conn, actor="test")
        conn.execute("COMMIT")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _apply(self, dispatcher):
        import unittest.mock as mock
        with mock.patch.object(cr, "build_bridges_from_registry",
                               side_effect=lambda conn, root=None:
                               self._build(root)):
            return cr.apply_generation(dispatcher.L.conn
                                       if hasattr(dispatcher, "L")
                                       else self.conn, dispatcher, self.gen,
                                       root=self.tmp)

    def _build(self, root=None):
        out = {}
        for b in br.list_bridges(self.conn, include_retired=False):
            if b["status"] not in ("active", "validating", "draining"):
                continue
            token = Path(b["token_file"]).read_text().strip() \
                if b["token_file"] else ""
            out[b["bridge_id"]] = _FakeClient(
                b["base_url"], token, host_id=b["bridge_id"],
                backend=b["backend"], default_model=b["default_model"])
        return out

    def test_apply_new_config_and_attempt_bookkeeping(self):
        dispatcher = _FakeDispatcher({})
        result = self._apply(dispatcher)
        self.assertTrue(result["applied"])
        self.assertEqual(result["generation"], self.gen)
        self.assertEqual(sorted(dispatcher.bridges), ["mac:a", "mac:b"])
        self.assertEqual(cr.STATE.applied_generation, self.gen)
        # reload 事件已消费
        self.assertEqual(br.pending_reloads(self.conn), [])
        # attempt 入账 dispatch_config_generation + bridge_id
        self._mk_attempt("att-1", "mac:a", "running")
        cr.record_attempt_config(self.conn, "att-1", bridge_id="mac:a",
                                 generation=cr.STATE.applied_generation)
        row = self.conn.execute(
            "SELECT dispatch_config_generation, dispatch_bridge_id"
            " FROM attempts WHERE attempt_id='att-1'").fetchone()
        self.assertEqual(row["dispatch_config_generation"], self.gen)
        self.assertEqual(row["dispatch_bridge_id"], "mac:a")

    def _mk_attempt(self, aid, route, status):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY,"
            " status TEXT, title TEXT, contract TEXT)")
        self.conn.execute(
            "INSERT OR IGNORE INTO tasks VALUES ('t-1','running','t','{}')")
        cols = {r["name"] for r in self.conn.execute(
            "PRAGMA table_info(attempts)")}
        if not cols:
            self.conn.execute(
                "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY,"
                " task_id TEXT, status TEXT, host_id TEXT)")
        self.conn.execute(
            "INSERT INTO attempts (attempt_id, task_id, status, host_id)"
            " VALUES (?,?,?,?)", (aid, "t-1", status, route))
        self.conn.commit()

    def test_running_task_keeps_old_client_until_no_reference(self):
        # 初始应用：mac:a 旧 token
        dispatcher = _FakeDispatcher({})
        self._apply(dispatcher)
        old_a = dispatcher.bridges["mac:a"]
        # 在跑任务引用 mac:a；随后 mac:a 改 token（新 generation）
        self._mk_attempt("att-run", "mac:a", "running")
        (self.tmp / "tok-a").write_text("token-a-rotated")
        self.conn.execute("BEGIN IMMEDIATE")
        gen2 = br.bump_generation(self.conn, actor="test")
        self.conn.execute("COMMIT")
        import unittest.mock as mock
        with mock.patch.object(cr, "build_bridges_from_registry",
                               side_effect=lambda conn, root=None:
                               self._build(root)):
            result = cr.apply_generation(self.conn, dispatcher, gen2,
                                         root=self.tmp)
        self.assertTrue(result["applied"])
        new_a = dispatcher.bridges["mac:a"]
        # 在跑任务持旧引用：live dict 里 mac:a 仍是旧实例（不被强行替换）
        self.assertIs(new_a, old_a)
        self.assertEqual(old_a.token, "token-a")
        self.assertIn("mac:a", cr.STATE.retired_clients)
        self.assertFalse(old_a.closed)   # 无引用前绝不回收
        # 在跑 attempt 完成（无引用）后再 reload：旧 client 释放
        self.conn.execute("UPDATE attempts SET status='completed'"
                          " WHERE attempt_id='att-run'")
        self.conn.execute("BEGIN IMMEDIATE")
        gen3 = br.bump_generation(self.conn, actor="test")
        self.conn.execute("COMMIT")
        with mock.patch.object(cr, "build_bridges_from_registry",
                               side_effect=lambda conn, root=None:
                               self._build(root)):
            cr.apply_generation(self.conn, dispatcher, gen3, root=self.tmp)
        self.assertNotIn("mac:a", cr.STATE.retired_clients)
        self.assertEqual(dispatcher.bridges["mac:a"].token,
                         "token-a-rotated")

    def test_generation_regression_rejected(self):
        dispatcher = _FakeDispatcher({})
        self._apply(dispatcher)
        self.conn.execute("BEGIN IMMEDIATE")
        gen2 = br.bump_generation(self.conn, actor="test")
        self.conn.execute("COMMIT")
        import unittest.mock as mock
        with mock.patch.object(cr, "build_bridges_from_registry",
                               side_effect=lambda conn, root=None:
                               self._build(root)):
            cr.apply_generation(self.conn, dispatcher, gen2, root=self.tmp)
            with self.assertRaises(cr.ConfigReloadError):
                cr.apply_generation(self.conn, dispatcher, self.gen,
                                    root=self.tmp)

    def test_status_snapshot(self):
        dispatcher = _FakeDispatcher({})
        self._apply(dispatcher)
        snap = cr.STATE.snapshot(self.conn)
        self.assertEqual(snap["desired_generation"], self.gen)
        self.assertEqual(snap["applied_generation"], self.gen)
        self.assertIsNone(snap["last_error"])
        self.assertIsNotNone(snap["last_reload_at"])


class TestValidatingGate(unittest.TestCase):
    """validating 门禁：普通派单拒、canary 放（直接测 _registry_gate）。"""

    def setUp(self):
        self.conn = fresh_db()
        br.migrate_up(self.conn)
        br.upsert_bridge(self.conn, "mac:v", base_url="http://mac:9105",
                         status="registered")
        br.transition_status(self.conn, "mac:v", "validating")

    def test_normal_dispatch_rejected_canary_allowed(self):
        from ledger.dispatch import _registry_gate, is_canary_contract
        normal = {"repo": "/r", "prompt": "x", "backend": "claude"}
        canary = {"repo": "/r", "prompt": "x", "backend": "claude",
                  "canary": True}
        self.assertTrue(is_canary_contract(canary))
        self.assertFalse(is_canary_contract(normal))
        reason = _registry_gate(self.conn, "mac:v", normal)
        self.assertEqual(reason, "bridge_validating:mac:v")
        self.assertIsNone(_registry_gate(self.conn, "mac:v", canary))

    def test_active_allowed_unregistered_passthrough(self):
        from ledger.dispatch import _registry_gate
        br.transition_status(self.conn, "mac:v", "active")
        self.assertIsNone(_registry_gate(self.conn, "mac:v", {}))
        # Registry 无记录：存量部署放行（非门禁）
        self.assertIsNone(_registry_gate(self.conn, "other:x", {}))

    def test_registered_pending_disabled_rejected(self):
        from ledger.dispatch import _registry_gate
        br.upsert_bridge(self.conn, "mac:r", base_url="http://mac:9106",
                         status="registered")
        self.assertEqual(_registry_gate(self.conn, "mac:r", {}),
                         "bridge_status_registered:mac:r")


class TestG0Identity(unittest.TestCase):
    """G0 假 token 必须 401/403；身份比对防误连。"""

    def _fetch_ok(self, bad_status=401, identity=None):
        identity = identity or {"bridge_id": "mac:n1", "host": "mac",
                                "backend": "claude", "version": "1.2.3"}

        def fetch(url, token, timeout):
            if token == "definitely-wrong-token-g0":
                return bad_status, {}
            return 200, identity
        return fetch

    def test_g0_pass(self):
        result = acc.check_g0_identity(
            "mac:n1", "http://mac:9103", "good-token",
            fetch=self._fetch_ok())
        self.assertTrue(result["passed"])
        self.assertEqual(result["identity"]["bridge_id"], "mac:n1")

    def test_g0_bad_token_not_rejected_fails(self):
        # 错误 token 返回 200（裸奔桥）→ 拒收
        result = acc.check_g0_identity(
            "mac:n1", "http://mac:9103", "good-token",
            fetch=self._fetch_ok(bad_status=200))
        self.assertFalse(result["passed"])
        self.assertIn("401/403", result["detail"])

    def test_g0_identity_mismatch_fails(self):
        # 向导声明 mac:claude（路由形态），桥自报 codex → 误连拒收
        result = acc.check_g0_identity(
            "mac:claude", "http://mac:9103", "good-token",
            fetch=self._fetch_ok(identity={"bridge_id": "mac:claude",
                                           "host": "mac",
                                           "backend": "codex",
                                           "version": "1.2.3"}))
        self.assertFalse(result["passed"])
        self.assertIn("误连", result["detail"])
        # 声明 host 与桥自报不符同样拒收
        result = acc.check_g0_identity(
            "mac:n1", "http://mac:9103", "good-token",
            declared_host="146",
            fetch=self._fetch_ok())
        self.assertFalse(result["passed"])
        self.assertIn("误连", result["detail"])

    def test_g0_healthz_unreachable(self):
        def fetch(url, token, timeout):
            raise ConnectionError("timeout")
        result = acc.check_g0_identity("mac:n1", "http://mac:9103",
                                       "good-token", fetch=fetch)
        self.assertFalse(result["passed"])
        self.assertIn("不可达", result["detail"])


class TestLegacyImport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="br-p1-import-"))
        self.runner = self.tmp / "runner.json"
        self.registry = self.tmp / "resource_registry.json"
        self.runner.write_text(json.dumps({"bridges": {
            "mac": {"base": "http://mac:9100", "token_file": "mac.token"},
            "146:codex": {"base": "http://146:9101",
                          "token_file": "codex.token",
                          "default_model": "gpt-5"},
        }, "tick_seconds": 20}))
        self.registry.write_text(json.dumps(
            {"valid_pairs": [["mac", "claude"], ["146", "codex"],
                             ["ghost", "kimi"]]}))
        self.conn = fresh_db()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_import_idempotent_active(self):
        result = br.import_legacy_configs(
            self.conn, runner_path=self.runner, registry_path=self.registry)
        self.assertEqual(sorted(result["imported"]),
                         ["146:codex", "mac:claude"])
        # valid_pairs 有但 runner 无 base_url 的 pair 记 missing 不导入
        self.assertEqual(result["missing_base_url"], ["ghost:kimi"])
        rows = {b["bridge_id"]: b for b in br.list_bridges(self.conn)}
        self.assertEqual(rows["mac:claude"]["status"], "active")
        self.assertEqual(rows["146:codex"]["default_model"], "gpt-5")
        self.assertIsNotNone(result["generation"])
        # 幂等：二次导入全跳过，不覆盖手工状态、不新建 generation
        br.transition_status(self.conn, "mac:claude", "disabled")
        result2 = br.import_legacy_configs(
            self.conn, runner_path=self.runner, registry_path=self.registry)
        self.assertEqual(result2["imported"], [])
        self.assertIsNone(result2["generation"])
        self.assertEqual(br.get_bridge(self.conn, "mac:claude")["status"],
                         "disabled")
        # 导入不改写旧文件（导入前旧文件保持可读）
        self.assertEqual(json.loads(self.runner.read_text())["tick_seconds"],
                         20)

    def test_register_and_publish_same_transaction(self):
        # 注册变更与 generation 同事务：upsert 失败则 generation 也回滚
        br.migrate_up(self.conn)
        with self.assertRaises(br.BridgeRegistryError):
            br.register_and_publish(self.conn, "mac:bad", base_url="not-url")
        self.assertIsNone(br.current_generation(self.conn))
        out = br.register_and_publish(self.conn, "mac:ok",
                                      base_url="http://mac:9100")
        self.assertEqual(out["bridge"]["status"], "registered")
        gen = br.current_generation(self.conn)
        self.assertEqual(gen["generation"], out["generation"])
        # outbox 同事务两条：publish + reload
        kinds = {r["kind"] for r in self.conn.execute(
            "SELECT kind FROM config_outbox WHERE generation=?",
            (out["generation"],))}
        self.assertEqual(kinds, {"publish_generation", "reload_scheduler"})


class TestWizardGates(unittest.TestCase):
    """G1/G2 验收 + 每 Gate 状态记录 + G3 通过才「可调度」。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="br-p1-wizard-"))
        self.conn = fresh_db()
        br.migrate_up(self.conn)
        acc.migrate_up(self.conn)
        cr.reset_state_for_tests()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_g1_requires_derived_files_consistent(self):
        br.upsert_bridge(self.conn, "mac:g", base_url="http://mac:9100")
        r = acc.check_g1_registered_published(self.conn, "mac:g",
                                              data_root=self.tmp)
        self.assertFalse(r["passed"])   # 未发布
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        gen = br.bump_generation(conn, actor="test")
        conn.execute("COMMIT")
        br.publish_generation(conn, gen, data_root=self.tmp)
        r = acc.check_g1_registered_published(self.conn, "mac:g",
                                              data_root=self.tmp)
        self.assertTrue(r["passed"])
        self.assertEqual(r["generation"], gen)

    def test_gate_recording_and_overall(self):
        br.upsert_bridge(self.conn, "mac:g", base_url="http://mac:9100")
        acc.record_gate(self.conn, "mac:g", "G0", acc.GATE_PASSED, "ok")
        a = acc.get_acceptance(self.conn, "mac:g")
        self.assertEqual(a["overall"], "in_progress")
        self.assertFalse(acc.is_dispatchable(self.conn, "mac:g"))
        for g in ("G1", "G2", "G3"):
            acc.record_gate(self.conn, "mac:g", g, acc.GATE_PASSED, "ok")
        a = acc.get_acceptance(self.conn, "mac:g")
        self.assertEqual(a["overall"], "passed")
        # overall=passed 但 Registry 仍 registered → 不可调度（双条件）
        self.assertFalse(acc.is_dispatchable(self.conn, "mac:g"))
        br.transition_status(self.conn, "mac:g", "validating")
        br.transition_status(self.conn, "mac:g", "active")
        self.assertTrue(acc.is_dispatchable(self.conn, "mac:g"))
        # 任一 failed → overall=failed
        acc.record_gate(self.conn, "mac:g", "G3", acc.GATE_FAILED, "canary failed")
        self.assertEqual(acc.get_acceptance(self.conn, "mac:g")["overall"],
                         "failed")


if __name__ == "__main__":
    unittest.main()
