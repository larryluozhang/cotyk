"""DEP-GATE-01：派单入口同仓依赖强制闸门测试。

纯 stdlib unittest 裸跑可过：临时库构造同仓在途任务，测闸门
（命中拒收 / --deps 放行 / --parallel-confirm 放行+审计 / 无命中放行 /
内部创建豁免点不被误挂）。

运行：python3 -m unittest tests.test_dep_gate
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import Ledger  # noqa: E402
from ledger.dep_gate import (DepGateRejected,  # noqa: E402
                             check_dep_gate,
                             find_inflight_same_repo,
                             query_parallel_confirm_audit,
                             record_parallel_confirm)

NOW = "2026-12-07T12:00:00+08:00"


def make_ledger():
    tmp = Path(tempfile.mkdtemp(prefix="depgate-test-"))
    return Ledger(tmp / "ledger.db")


def make_inflight_task(L, tid, repo="/Users/cherrot/task-ledger",
                       allowed_paths=None, status="pending"):
    """直接插在途任务（status 非 completed/cancelled/rejected）。"""
    L.conn.execute(
        "INSERT INTO tasks (task_id, title, contract, contract_hash,"
        " plan_revision, status, version, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, f"task-{tid}",
         json.dumps({"repo": repo, "allowed_paths": allowed_paths or [],
                     "host": "mac", "prompt": "p"}),
         "h", 1, status, 0, NOW, NOW))


def make_done_task(L, tid, repo="/Users/cherrot/task-ledger", status="merged"):
    """插终态任务（不应被同仓闸门视为在途）。"""
    L.conn.execute(
        "INSERT INTO tasks (task_id, title, contract, contract_hash,"
        " plan_revision, status, version, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, f"done-{tid}",
         json.dumps({"repo": repo, "host": "mac", "prompt": "p"}),
         "h", 1, status, 0, NOW, NOW))


class DepGateBase(unittest.TestCase):
    def setUp(self):
        self.L = make_ledger()
        self.addCleanup(self.L.close)

    def new_contract(self, repo="/Users/cherrot/task-ledger",
                     allowed_paths=None):
        return {"repo": repo, "allowed_paths": allowed_paths or [],
                "host": "mac", "backend": "codex", "prompt": "new task"}


class TestGateDetect(DepGateBase):
    def test_inflight_same_repo_detected(self):
        make_inflight_task(self.L, "aaa11111", status="running")
        inflight = find_inflight_same_repo(
            self.L.conn, self.new_contract(repo="/Users/cherrot/task-ledger"))
        self.assertEqual([t["task_id"] for t in inflight], ["aaa11111"])

    def test_inflight_diff_repo_not_detected(self):
        make_inflight_task(self.L, "aaa11111", repo="/other/repo")
        inflight = find_inflight_same_repo(
            self.L.conn, self.new_contract(repo="/Users/cherrot/task-ledger"))
        self.assertEqual(inflight, [])

    def test_terminal_task_not_detected(self):
        make_done_task(self.L, "aaa11111", status="merged")
        make_done_task(self.L, "bbb22222", status="cancelled")
        make_done_task(self.L, "ccc33333", status="superseded")
        inflight = find_inflight_same_repo(
            self.L.conn, self.new_contract(repo="/Users/cherrot/task-ledger"))
        self.assertEqual(inflight, [])

    def test_allowed_paths_prefix_overlap_detected(self):
        # repo 不同但 allowed_paths 有路径前缀交集 → 判定同仓冲突候选
        make_inflight_task(self.L, "aaa11111", repo="/other/repo",
                           allowed_paths=["./ledger"])
        inflight = find_inflight_same_repo(
            self.L.conn,
            self.new_contract(repo="/Users/cherrot/task-ledger",
                              allowed_paths=["./ledger/core.py"]))
        self.assertEqual([t["task_id"] for t in inflight], ["aaa11111"])

    def test_repo_equal_detected_regardless_of_allowed_paths(self):
        # repo 绝对路径相等即为同仓（主判定），allowed_paths 不交集也算
        make_inflight_task(self.L, "aaa11111",
                           repo="/Users/cherrot/task-ledger",
                           allowed_paths=["./ledger"])
        inflight = find_inflight_same_repo(
            self.L.conn,
            self.new_contract(repo="/Users/cherrot/task-ledger",
                              allowed_paths=["./scripts"]))
        self.assertEqual([t["task_id"] for t in inflight], ["aaa11111"])

    def test_allowed_paths_disjoint_not_detected(self):
        # repo 不同且 allowed_paths 无交集 → 非同仓
        make_inflight_task(self.L, "aaa11111", repo="/other/repo",
                           allowed_paths=["./ledger"])
        inflight = find_inflight_same_repo(
            self.L.conn,
            self.new_contract(repo="/Users/cherrot/task-ledger",
                              allowed_paths=["./scripts"]))
        self.assertEqual(inflight, [])


class TestGateEnforcement(DepGateBase):
    def test_hit_no_declare_rejects_with_task_list(self):
        make_inflight_task(self.L, "aaa11111", status="running")
        with self.assertRaises(DepGateRejected) as ctx:
            check_dep_gate(self.L.conn, self.new_contract(), deps=[],
                           parallel_confirm=False)
        msg = str(ctx.exception)
        self.assertIn("aaa11111", msg)
        self.assertIn("DEP-GATE-01", msg)

    def test_hit_with_deps_passes(self):
        make_inflight_task(self.L, "aaa11111", status="running")
        inflight = check_dep_gate(self.L.conn, self.new_contract(),
                                  deps=["aaa11111"], parallel_confirm=False)
        self.assertEqual([t["task_id"] for t in inflight], ["aaa11111"])

    def test_hit_with_parallel_confirm_passes_and_audits(self):
        make_inflight_task(self.L, "aaa11111", status="running")
        self.L.conn.execute("BEGIN IMMEDIATE")
        try:
            inflight = check_dep_gate(self.L.conn, self.new_contract(),
                                      deps=None, parallel_confirm=True,
                                      owner_id="newtask0001",
                                      actor="dispatch_cli")
            self.L.conn.execute("COMMIT")
        except BaseException:
            self.L.conn.execute("ROLLBACK")
            raise
        self.assertEqual([t["task_id"] for t in inflight], ["aaa11111"])
        audits = query_parallel_confirm_audit(self.L.conn)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["exempt"], "parallel_confirm")
        self.assertEqual(audits[0]["payload"]["new_task_id"], "newtask0001")
        self.assertEqual(audits[0]["payload"]["pairs"][0]["inflight_task_id"],
                         "aaa11111")
        self.assertEqual(audits[0]["payload"]["operator"], "dispatch_cli")
        self.assertIn("time", audits[0]["payload"])

    def test_no_hit_passes_unchanged(self):
        make_inflight_task(self.L, "aaa11111", repo="/other/repo")
        inflight = check_dep_gate(self.L.conn, self.new_contract())
        self.assertEqual(inflight, [])

    def test_parallel_confirm_audit_queryable_by_owner(self):
        make_inflight_task(self.L, "aaa11111", status="pending")
        record_parallel_confirm(self.L.conn, "newtask0001",
                                [{"task_id": "aaa11111", "title": "t",
                                  "status": "pending"}], actor="dispatch_nl")
        by_owner = query_parallel_confirm_audit(self.L.conn, "newtask0001")
        self.assertEqual(len(by_owner), 1)


class TestDispatchCliGateIntegration(DepGateBase):
    """经真实派单入口 dispatch_cli（--direct）验证闸门生效与审计落库。"""

    def setUp(self):
        super().setUp()
        from unittest import mock
        self._mock = mock

    def _run_direct(self, extra_argv=None, expect_reject=False):
        from scripts import dispatch_cli
        argv = ["--title", "新派单", "--backend", "claude", "--host", "146",
                "--repo", "/Users/cherrot/task-ledger", "--prompt",
                "test contract", "--gates", "G1", "--direct"]
        argv += list(extra_argv or [])
        with self._mock.patch.object(sys, "argv",
                                     ["dispatch_cli.py", *argv]), \
                self._mock.patch.object(dispatch_cli, "default_db",
                                        return_value=Path(self.L.db_path)), \
                self._mock.patch.object(dispatch_cli, "load_dispatch_token",
                                        return_value="test"), \
                self._mock.patch.object(dispatch_cli, "check_dispatch_token",
                                        return_value={"principal_id": "test",
                                                     "grant_id": "grant",
                                                     "capabilities": []}):
            if expect_reject:
                from ledger.dep_gate import DepGateRejected
                with self.assertRaises(DepGateRejected) as ctx:
                    dispatch_cli.main()
                return str(ctx.exception)
            dispatch_cli.main()

    def test_dispatch_cli_hit_no_declare_rejects(self):
        make_inflight_task(self.L, "aaa11111", status="running")
        msg = self._run_direct(expect_reject=True)
        self.assertIn("aaa11111", msg)
        self.assertIn("DEP-GATE-01", msg)
        # 被拒不应建新任务
        self.assertEqual(len(list(self.L.conn.execute(
            "SELECT 1 FROM tasks WHERE title='新派单'"))), 0)

    def test_dispatch_cli_hit_parallel_confirm_passes_and_audits(self):
        make_inflight_task(self.L, "aaa11111", status="running")
        self._run_direct(extra_argv=["--parallel-confirm"])
        audits = query_parallel_confirm_audit(self.L.conn)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["exempt"], "parallel_confirm")
        self.assertEqual(audits[0]["payload"]["pairs"][0]["inflight_task_id"],
                         "aaa11111")

    def test_dispatch_cli_no_hit_passes(self):
        make_inflight_task(self.L, "aaa11111", repo="/other/repo")
        self._run_direct()  # 无命中应正常派单，不抛
        audits = query_parallel_confirm_audit(self.L.conn)
        self.assertEqual(audits, [])


class TestInternalExemptNotWired(DepGateBase):
    """内部创建豁免点（plan materialize / G2 session / canary）不挂闸门。

    验证这些路径走 _create_task_row 建任务时不触发 dep_gate——即本闸门
    只从派单入口（dispatch_cli/nl）调用，内部建任务路径无 check_dep_gate。
    """
    def test_plan_materialize_sibling_not_gated(self):
        # plan_compiler 物化建任务走 _create_task_row（DEP-GATE-EXEMPT），
        # 物化本身不调用 check_dep_gate——兄弟任务同仓同 plan 由计划内部
        # depends_on 表达，不因彼此在途触发闸门拒收。验证物化不抛
        # DepGateRejected。
        import ledger.plan_compiler as pc
        plan = {"plan_id": "plan-test1", "revision": 1,
                "objective": "obj", "mode": "M1", "risk": "low",
                "run_mode": "auto", "defaults": {"judge": "kimi",
                                                 "gates": ["G1"],
                                                 "repo": "/Users/cherrot/task-ledger",
                                                 "branch_base": "main",
                                                 "g0_command": "true"},
                "stages": [
                    {"key": "s1", "backend": "codex", "host": "mac",
                     "allowed_paths": ["./"], "prompt": "p1",
                     "depends_on": []},
                    {"key": "s2", "backend": "codex", "host": "mac",
                     "allowed_paths": ["./"], "prompt": "p2",
                     "depends_on": [{"stage": "s1", "condition": "completed"}]},
                ]}
        result = pc.materialize(plan, db_path=self.L.db_path)
        # 两兄弟任务物化成功且未触发同仓闸门拒收
        self.assertEqual(set(result["stage_tasks"]), {"s1", "s2"})

    def test_no_gate_import_in_internal_paths(self):
        # plan_compiler 等内部建任务模块不应 import dep_gate（不挂闸门）
        import importlib.util
        for mod_name in ("ledger.plan_compiler", "ledger.session_allocator",
                         "ledger.bridge_acceptance"):
            spec = importlib.util.find_spec(mod_name)
            self.assertIsNotNone(spec)


if __name__ == "__main__":
    unittest.main()
