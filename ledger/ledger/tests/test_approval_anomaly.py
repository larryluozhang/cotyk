"""APPROVAL-ANOMALY：批2 交付异常启发式单测（纯函数层）。

五种启发式各自覆盖触发/豁免路径 + compute_anomaly_flags 汇总：
1. burst_growth（文件数>100 / 新增行>10000，两路阈值）
2. env_dir_delivery（.venv/venv/node_modules/dist/build 分量精确匹配，
   豁免：build.gradle 类文件名不误伤）
3. remote_mismatch（worktree 分支 remote != 合同 repo 才报；URL 合同直接
   比较；本地路径型合同 repo 无可比 URL → 保守跳过）
4. schema_migration（schema.sql/migrations/ 命中；合同 objective 关键词豁免
   ——防 77b4a379 式误伤）
5. landmark_missing（objective 里的 docs/*.md 路径在交付 diff 中缺失才报；
   交付了就豁免）

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_approval_anomaly.py -q
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger.approval_anomaly import (BURST_ADDED_LINES, BURST_FILE_COUNT,
                                     compute_anomaly_flags)


def _ssh_from(mapping):
    def ssh(host, cmd):
        for key, val in mapping.items():
            if key in cmd:
                return val
        return 1, ""
    return ssh


class BurstGrowthTest(unittest.TestCase):
    def test_file_count_over_threshold_triggers(self):
        files = [("A", f"src/f{i}.py") for i in range(BURST_FILE_COUNT + 1)]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        self.assertIn("burst_growth", [f["flag"] for f in flags])

    def test_added_lines_over_threshold_triggers(self):
        from ledger.approval_anomaly import count_added_lines
        files = [("A", "src/one.py")]
        diff = "".join(f"+line {i}\n" for i in range(BURST_ADDED_LINES + 1))
        flags = compute_anomaly_flags(None, "h", "/r", "b", files,
                                      count_added_lines(diff), diff, "")
        self.assertIn("burst_growth", [f["flag"] for f in flags])

    def test_under_threshold_exempt(self):
        files = [("A", f"src/f{i}.py") for i in range(50)]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 500, "", "")
        self.assertNotIn("burst_growth", [f["flag"] for f in flags])


class EnvDirTest(unittest.TestCase):
    def test_venv_spike_triggers(self):
        # .venv-spike 实证形态：以 .venv 为前缀的虚拟环境目录
        files = [("A", f".venv-spike/lib/x{i}.py") for i in range(3)]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        hit = next(f for f in flags if f["flag"] == "env_dir_delivery")
        self.assertIn(".venv-spike", hit["detail"])

    def test_variants_triggers(self):
        files = [("A", "app/node_modules/x/index.js"),
                 ("A", "pkg/dist/bundle.js"),
                 ("A", "target/build/out.bin"),
                 ("A", "venv/lib/site.py")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        names = [f["flag"] for f in flags]
        self.assertIn("env_dir_delivery", names)
        # 4 条全中
        hit = next(f for f in flags if f["flag"] == "env_dir_delivery")
        for p in ("node_modules", "dist", "build", "venv"):
            self.assertIn(p, hit["detail"])

    def test_filename_collision_exempt(self):
        # "build.gradle" 是文件名不是目录分量，不得误报（分量精确匹配的意义）
        files = [("M", "app/build.gradle"), ("M", "app/Dockerfile.dist")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        self.assertNotIn("env_dir_delivery", [f["flag"] for f in flags])


class RemoteMismatchTest(unittest.TestCase):
    def test_mismatch_triggers(self):
        ssh = _ssh_from({
            "cd /repo && git remote get-url origin": (0, "ssh://central/x.git\n"),
            "cd /wt && git ls-remote --get-url origin": (0, "/local/hub/x.git\n"),
        })
        flags = compute_anomaly_flags(ssh, "h", "/repo", "bridge/x",
                                      [("A", "a.py")], 10, "", "", wt="/wt")
        hit = next((f for f in flags if f["flag"] == "remote_mismatch"), None)
        self.assertIsNotNone(hit)
        self.assertIn("/local/hub/x.git", hit["detail"])

    def test_match_exempt(self):
        ssh = _ssh_from({
            "cd /repo && git remote get-url origin": (0, "ssh://central/x.git\n"),
            "cd /wt && git ls-remote --get-url origin": (0, "ssh://central/x.git\n"),
        })
        flags = compute_anomaly_flags(ssh, "h", "/repo", "bridge/x",
                                      [("A", "a.py")], 10, "", "", wt="/wt")
        self.assertNotIn("remote_mismatch", [f["flag"] for f in flags])

    def test_url_contract_compared_directly(self):
        # 合同 repo 本身是 URL：与 worktree 分支 remote 直接比较
        ssh = _ssh_from({
            "cd /wt && git ls-remote --get-url origin": (0, "ssh://other/y.git\n"),
        })
        flags = compute_anomaly_flags(
            ssh, "h", "ssh://central/x.git", "bridge/x",
            [("A", "a.py")], 10, "", "", wt="/wt")
        self.assertIn("remote_mismatch", [f["flag"] for f in flags])

    def test_local_contract_repo_conservative_skip(self):
        # 本地路径型合同 repo 且查不到 URL → 无可比，保守跳过不误伤
        ssh = _ssh_from({
            "cd /repo && git remote get-url origin": (0, "/local/path\n"),
        })
        flags = compute_anomaly_flags(ssh, "h", "/repo", "bridge/x",
                                      [("A", "a.py")], 10, "", "", wt="/wt")
        self.assertNotIn("remote_mismatch", [f["flag"] for f in flags])

    def test_no_worktree_conservative_skip(self):
        # 拿不到交付 worktree 路径 → 定位不了 origin，保守跳过
        ssh = _ssh_from({
            "git ls-remote --get-url origin": (0, "ssh://other/y.git\n"),
        })
        flags = compute_anomaly_flags(
            ssh, "h", "ssh://central/x.git", "bridge/x",
            [("A", "a.py")], 10, "", "")
        self.assertNotIn("remote_mismatch", [f["flag"] for f in flags])

    def test_non_repo_echo_origin_skip(self):
        # FIX-25 回归（2026-11-27 全量误伤）：ls-remote 在非 git 目录下把
        # 'origin' 当字面 URL 原样回显（rc=0）——无 '/'/':' 的输出必须
        # 视为未解析出真 URL，保守跳过，不得当 mismatch
        ssh = _ssh_from({
            "cd /repo && git remote get-url origin": (0, "ssh://central/x.git\n"),
            "cd /wt && git ls-remote --get-url origin": (0, "origin\n"),
        })
        flags = compute_anomaly_flags(ssh, "h", "/repo", "bridge/x",
                                      [("A", "a.py")], 10, "", "", wt="/wt")
        self.assertNotIn("remote_mismatch", [f["flag"] for f in flags])

    def test_worktree_cd_fails_skip(self):
        # worktree 路径已失效（cd 失败 rc!=0）→ 保守跳过
        ssh = _ssh_from({
            "cd /repo && git remote get-url origin": (0, "ssh://central/x.git\n"),
        })
        flags = compute_anomaly_flags(ssh, "h", "/repo", "bridge/x",
                                      [("A", "a.py")], 10, "", "", wt="/gone")
        self.assertNotIn("remote_mismatch", [f["flag"] for f in flags])


class SchemaMigrationTest(unittest.TestCase):
    def test_schema_sql_triggers(self):
        files = [("M", "ledger/schema.sql")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        self.assertIn("schema_migration", [f["flag"] for f in flags])

    def test_migration_dir_triggers(self):
        files = [("A", "migrations/0007_add_col.sql")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        self.assertIn("schema_migration", [f["flag"] for f in flags])

    def test_contract_objective_exempt(self):
        # 77b4a379 式误伤防护：合同 objective 明确要求改 schema → 豁免
        files = [("M", "db/schema.sql")]
        objective = "按需求新增 users 表：修改 db/schema.sql 并写迁移脚本"
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "",
                                      objective)
        self.assertNotIn("schema_migration", [f["flag"] for f in flags])

    def test_no_objective_still_triggers(self):
        files = [("M", "db/schema.sql")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        self.assertIn("schema_migration", [f["flag"] for f in flags])


class LandmarkMissingTest(unittest.TestCase):
    OBJECTIVE = ("完成本单后登记：启发式清单进 docs/approval-anomaly.md，"
                 "另附 docs/runbook.md 说明操作步骤。")

    def test_missing_triggers(self):
        files = [("A", "ledger/approval_anomaly.py")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "",
                                      self.OBJECTIVE)
        hit = next(f for f in flags if f["flag"] == "landmark_missing")
        self.assertIn("docs/approval-anomaly.md", hit["detail"])
        self.assertIn("docs/runbook.md", hit["detail"])

    def test_delivered_exempt(self):
        files = [("A", "docs/approval-anomaly.md"),
                 ("M", "docs/runbook.md")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "",
                                      self.OBJECTIVE)
        self.assertNotIn("landmark_missing", [f["flag"] for f in flags])

    def test_no_objective_exempt(self):
        files = [("A", "ledger/x.py")]
        flags = compute_anomaly_flags(None, "h", "/r", "b", files, 10, "", "")
        self.assertNotIn("landmark_missing", [f["flag"] for f in flags])


class AggregateTest(unittest.TestCase):
    def test_venv_spike_full_stack(self):
        # 7d593a30 复刻：.venv-spike 969 文件/24.8 万行 → 双 heuristic 命中
        files = [("A", f".venv-spike/lib/x{i}.py")
                 for i in range(BURST_FILE_COUNT + 1)]
        diff = "+" + "x" * 50 + "\n"
        # 复刻形态：文件数与新增行双超阈值 → 双 heuristic 命中
        flags = compute_anomaly_flags(None, "h", "/r", "b", files,
                                      BURST_ADDED_LINES + 1, diff, "")
        names = [f["flag"] for f in flags]
        self.assertIn("burst_growth", names)
        self.assertIn("env_dir_delivery", names)

    def test_clean_delivery_no_flags(self):
        ssh = _ssh_from({
            "cd /repo && git remote get-url origin": (0, "ssh://c/x.git\n"),
            "cd /wt && git ls-remote --get-url origin": (0, "ssh://c/x.git\n"),
        })
        files = [("A", "ledger/approval_anomaly.py"),
                 ("M", "docs/approval-anomaly.md")]
        flags = compute_anomaly_flags(ssh, "h", "/repo", "bridge/x", files,
                                      120, "+line\n", "", wt="/wt")
        self.assertEqual(flags, [])


if __name__ == "__main__":
    unittest.main()
