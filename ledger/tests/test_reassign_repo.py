"""改派显式 repo（2026-12-05）：跨主机改派不得把多仓库任务改到注册表默认仓库。

事故：三单（task-ledger / kimi-mobile-app/bridge）从 146 改派 mac 后，
repo 被一律改写成 mac 注册表首个仓库 kimi-mobile-app。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import plan_ops

REGISTRY = {"repos": {"mac": ["/Users/x/kimi-mobile-app"]}}


class ReassignRepoTest(unittest.TestCase):
    def test_explicit_repo_wins_over_registry_default(self):
        c = plan_ops._sync_contract_to_route(
            {"host": "146", "backend": "codex", "repo": "/home/larry/task-ledger"},
            "mac:codex", REGISTRY, "/Users/x/task-ledger")
        self.assertEqual(c["host"], "mac")
        self.assertEqual(c["backend"], "codex")
        self.assertEqual(c["repo"], "/Users/x/task-ledger")

    def test_no_repo_keeps_registry_default(self):
        c = plan_ops._sync_contract_to_route(
            {"host": "146", "backend": "codex", "repo": "/home/larry/task-ledger"},
            "mac:codex", REGISTRY, None)
        self.assertEqual(c["repo"], "/Users/x/kimi-mobile-app")

    def test_no_repo_no_registry_keeps_original(self):
        c = plan_ops._sync_contract_to_route(
            {"host": "146", "backend": "codex", "repo": "/home/larry/task-ledger"},
            "deck:codex", None, None)
        self.assertEqual(c["repo"], "/home/larry/task-ledger")

    def test_validate_repo(self):
        plan_ops._validate_repo(None)
        plan_ops._validate_repo("/Users/x/task-ledger")
        for bad in ("relative/path", "/a/b/", "/a b", ""):
            with self.subTest(bad=bad), self.assertRaises(plan_ops.PlanOpsError):
                plan_ops._validate_repo(bad)


if __name__ == "__main__":
    unittest.main()
