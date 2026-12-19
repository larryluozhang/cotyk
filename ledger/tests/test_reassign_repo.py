"""FIX-REASSIGN-REPO-TOLERANCE（2026-12-19）验收：跨机改派路由容错。

事故：计划 disp-8a8050ae Stage1 由 mac:claude 改派 146:codex 时只传
assigned_route，服务端静默取 repos["146"][0] 把仓库改成 Android 仓，工人在
错误仓库写代码且界面无提示。本测试固化"同仓匹配 / 无同仓明确拒绝"容错语义。

场景：
- 同主机换 backend：保留原 repo（same_host_kept）；
- 跨主机未显式 repo 且目标机无同仓 → 409，plan_nodes/tasks.contract/
  contract_hash 零改动（原子回滚）；
- 跨主机目标机有同 basename 仓库（含 kimi-mobile-app/bridge 子目录）→
  自动映射（matched_basename）；
- 显式不同项目 repo → 默认 409；allow_repo_change=true → 放行（explicit_forced）
  且审计事件留 old_repo/new_repo；
- plan_read 改派后返回实际生效的 repo；
- /schedule 传 assigned_route → 400 引导用节点改派。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import plan_ops, plan_read
from ledger.plan_compiler import materialize


def make_plan(plan_id, repo="/Users/cherrot/task-ledger", host="mac",
              backend="claude"):
    return {
        "plan_id": plan_id, "revision": 1, "objective": "t", "mode": "M1",
        "risk": "low",
        "stages": [{
            "key": "stage-a", "backend": backend, "host": host,
            "allowed_paths": ["ledger/"], "prompt": "do a",
            "contract_overrides": {"judge": "g0+g1", "gates": ["G0", "G1"],
                                   "repo": repo, "branch_base": "main",
                                   "g0_command": "true"},
        }],
    }


def write_registry(repos_by_host):
    tmp = tempfile.mkdtemp()
    path = Path(tmp) / "resource_registry.json"
    path.write_text(json.dumps({"repos": repos_by_host}), encoding="utf-8")
    return str(path)


def task_contract(db, task_id):
    conn = plan_ops._connect(db)
    try:
        row = conn.execute("SELECT contract FROM tasks WHERE task_id=?",
                           (task_id,)).fetchone()
        return json.loads(row["contract"]) if row else {}
    finally:
        conn.close()


def last_reassign_event(db, plan_id):
    conn = plan_ops._connect(db)
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? AND"
            " event_type='plan_node_reassigned' ORDER BY recorded_at DESC"
            " LIMIT 1", (plan_id,)).fetchone()
        return json.loads(row["payload_json"]) if row else {}
    finally:
        conn.close()


class ResolveRepoForRouteTest(unittest.TestCase):
    """纯函数 resolve_repo_for_route：同仓匹配 / 无同仓拒绝。"""

    REGISTRY = {
        "repos": {
            "146": ["/home/larry/task-ledger"],
            "other": ["/home/larry/kimi-mobile-app"],
        },
    }

    def test_same_host_keeps_repo(self):
        res = plan_ops.resolve_repo_for_route(
            {"host": "mac", "backend": "claude",
             "repo": "/Users/cherrot/task-ledger"},
            "mac:codex", self.REGISTRY)
        self.assertEqual(res["repo"], "/Users/cherrot/task-ledger")
        self.assertEqual(res["repo_resolution"], "same_host_kept")

    def test_cross_host_no_match_raises(self):
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.resolve_repo_for_route(
                {"host": "mac", "backend": "claude",
                 "repo": "/Users/cherrot/task-ledger"},
                "other:codex", self.REGISTRY)
        self.assertEqual(ctx.exception.code, 409)
        self.assertIn("未登记", ctx.exception.detail)

    def test_cross_host_basename_match(self):
        res = plan_ops.resolve_repo_for_route(
            {"host": "mac", "backend": "claude",
             "repo": "/Users/cherrot/task-ledger"},
            "146:codex", self.REGISTRY)
        self.assertEqual(res["repo"], "/home/larry/task-ledger")
        self.assertEqual(res["repo_resolution"], "matched_basename")
        self.assertEqual(res["repo_mapped_from"], "/Users/cherrot/task-ledger")
        self.assertEqual(res["repo_mapped_to"], "/home/larry/task-ledger")

    def test_cross_host_bridge_subdir_match(self):
        """kimi-mobile-app/bridge 子目录：目标机注册 whole repo → 拼回 bridge。"""
        reg = {"repos": {"146": ["/home/larry/kimi-mobile-app"]}}
        res = plan_ops.resolve_repo_for_route(
            {"host": "mac", "backend": "claude",
             "repo": "/Users/cherrot/kimi-mobile-app/bridge"},
            "146:codex", reg)
        self.assertEqual(res["repo"], "/home/larry/kimi-mobile-app/bridge")
        self.assertEqual(res["repo_resolution"], "matched_basename")

    def test_cross_host_bridge_subdir_direct_match(self):
        reg = {"repos": {"146": ["/home/larry/kimi-mobile-app/bridge"]}}
        res = plan_ops.resolve_repo_for_route(
            {"host": "mac", "backend": "claude",
             "repo": "/Users/cherrot/kimi-mobile-app/bridge"},
            "146:codex", reg)
        self.assertEqual(res["repo"], "/home/larry/kimi-mobile-app/bridge")

    def test_explicit_same_project_ok(self):
        res = plan_ops.resolve_repo_for_route(
            {"host": "146", "backend": "codex",
             "repo": "/home/larry/task-ledger"},
            "mac:codex", self.REGISTRY, repo="/Users/cherrot/task-ledger")
        self.assertEqual(res["repo"], "/Users/cherrot/task-ledger")
        self.assertEqual(res["repo_resolution"], "explicit")

    def test_explicit_cross_project_raises_unless_forced(self):
        c = {"host": "146", "backend": "codex",
             "repo": "/home/larry/task-ledger"}
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.resolve_repo_for_route(
                c, "mac:codex", self.REGISTRY, repo="/Users/x/kimi-mobile-app")
        self.assertEqual(ctx.exception.code, 409)
        self.assertIn("身份不一致", ctx.exception.detail)
        # allow_repo_change=true → 放行（explicit_forced）
        res = plan_ops.resolve_repo_for_route(
            c, "mac:codex", self.REGISTRY,
            repo="/Users/x/kimi-mobile-app", allow_repo_change=True)
        self.assertEqual(res["repo"], "/Users/x/kimi-mobile-app")
        self.assertEqual(res["repo_resolution"], "explicit_forced")

    def test_validate_repo(self):
        plan_ops._validate_repo(None)
        plan_ops._validate_repo("/Users/x/task-ledger")
        for bad in ("relative/path", "/a/b/", "/a b", ""):
            with self.subTest(bad=bad), self.assertRaises(plan_ops.PlanOpsError):
                plan_ops._validate_repo(bad)


class ReassignNodeAtomicTest(unittest.TestCase):
    """reassign_node：仓库校验失败必须原子回滚（plan_nodes/tasks 零改动）。"""

    def test_cross_host_no_match_rolls_back(self):
        tmp = tempfile.mkdtemp()
        db = str(Path(tmp) / "ledger.db")
        result = materialize(make_plan("PATC", host="mac", backend="claude"),
                             db)
        task_id = result["stage_tasks"]["stage-a"]
        orig_contract = task_contract(db, task_id)
        conn = plan_ops._connect(db)
        try:
            orig_hash = conn.execute(
                "SELECT contract_hash FROM tasks WHERE task_id=?",
                (task_id,)).fetchone()["contract_hash"]
        finally:
            conn.close()

        registry_path = write_registry({"deck": ["/home/x/kimi-mobile-app"]})
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.reassign_node("PATC", "stage-a", "deck:codex", db=db,
                                   registry_path=registry_path, repo=None,
                                   actor="test")
        self.assertEqual(ctx.exception.code, 409)
        # plan_nodes.assigned_route / tasks.contract / contract_hash 全未变。
        self.assertEqual(task_contract(db, task_id), orig_contract)
        conn = plan_ops._connect(db)
        try:
            row = conn.execute(
                "SELECT assigned_route, contract_hash FROM plan_nodes pn"
                " JOIN tasks t ON t.task_id=pn.task_id WHERE t.task_id=?",
                (task_id,)).fetchone()
            self.assertEqual(row["assigned_route"], "mac:claude")
            self.assertEqual(row["contract_hash"], orig_hash)
        finally:
            conn.close()

    def test_cross_host_match_writes_and_audits(self):
        tmp = tempfile.mkdtemp()
        db = str(Path(tmp) / "ledger.db")
        result = materialize(make_plan("PMAP", host="mac", backend="claude"),
                             db)
        task_id = result["stage_tasks"]["stage-a"]
        registry_path = write_registry({"146": ["/home/larry/task-ledger"]})
        plan_ops.reassign_node("PMAP", "stage-a", "146:codex", db=db,
                               registry_path=registry_path, repo=None,
                               actor="test")
        c = task_contract(db, task_id)
        self.assertEqual((c["host"], c["backend"], c["repo"]),
                         ("146", "codex", "/home/larry/task-ledger"))
        payload = last_reassign_event(db, "PMAP")
        self.assertEqual(payload["repo_resolution"], "matched_basename")
        self.assertEqual(payload["old_repo"], "/Users/cherrot/task-ledger")
        self.assertEqual(payload["new_repo"], "/home/larry/task-ledger")

    def test_explicit_cross_project_forced_audits(self):
        tmp = tempfile.mkdtemp()
        db = str(Path(tmp) / "ledger.db")
        result = materialize(make_plan("PFORCE", host="mac", backend="claude"),
                             db)
        task_id = result["stage_tasks"]["stage-a"]
        plan_ops.reassign_node("PFORCE", "stage-a", "146:codex", db=db,
                               repo="/home/x/other-repo",
                               allow_repo_change=True, actor="test")
        c = task_contract(db, task_id)
        self.assertEqual(c["repo"], "/home/x/other-repo")
        payload = last_reassign_event(db, "PFORCE")
        self.assertEqual(payload["repo_resolution"], "explicit_forced")
        self.assertEqual(payload["old_repo"], "/Users/cherrot/task-ledger")
        self.assertEqual(payload["new_repo"], "/home/x/other-repo")


class PlanReadRepoTest(unittest.TestCase):
    """plan_read：改派后返回 tasks.contract 实际生效的 repo。"""

    def test_plan_read_returns_contract_repo_after_reassign(self):
        tmp = tempfile.mkdtemp()
        db = str(Path(tmp) / "ledger.db")
        materialize(make_plan("PRD", host="mac", backend="claude"), db)
        conn = plan_ops._connect(db)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE plans SET status='materialized'"
                         " WHERE plan_id='PRD' AND revision=1")
            conn.execute("COMMIT")
        finally:
            conn.close()
        registry_path = write_registry({"146": ["/home/larry/task-ledger"]})
        plan_ops.reassign_node("PRD", "stage-a", "146:codex", db=db,
                               registry_path=registry_path, repo=None,
                               actor="test")
        detail = plan_read.plan_detail("PRD", db=db)
        self.assertEqual(detail["stages"][0]["repo"],
                         "/home/larry/task-ledger")
        self.assertEqual(detail["stages"][0]["host"], "146")
        self.assertEqual(detail["stages"][0]["backend"], "codex")


class ScheduleRouteMisleadingTest(unittest.TestCase):
    """/schedule 传 assigned_route 属误导死配置 → 400 引导节点改派。"""

    def test_schedule_rejects_assigned_route(self):
        tmp = tempfile.mkdtemp()
        db = str(Path(tmp) / "ledger.db")
        materialize(make_plan("PSCH", host="mac", backend="claude"), db)
        with self.assertRaises(plan_ops.PlanOpsError) as ctx:
            plan_ops.configure_run("PSCH", run_mode="manual",
                                   assigned_route="146:codex", db=db)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("节点改派", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()
