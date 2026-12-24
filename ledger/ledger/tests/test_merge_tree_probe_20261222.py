"""merge-tree 探测的版本兼容与失败归责测试（2026-12-22 实证）。

事故：146 调度器经 `ssh mac` 执行命令，非交互 PATH 先命中
/usr/local/bin/git 2.32.0，`git merge-tree --write-tree` 不认这个语法
（rc=128, unknown rev），而重验代码把 rc!=0 一律当「真冲突」→ 两条 MR
每次重验原地保持 merge_conflict，人工不介入永不自愈。

验收：
- 新版 git 干净合并 → verdict=0；
- 新版 git 冲突（rc=1）→ verdict=1；
- 旧版 git（unknown rev）→ 自动降级三参数，无冲突标记 → 0；
- 旧版降级后输出含 `<<<<<<<` → 1；
- 降级路径 merge-base 失败 → -1（命令不可用，绝不能当冲突）；
- 降级路径老版 merge-tree 本身失败 → -1。

运行：cd task-ledger && python3 -m pytest \
      ledger/tests/test_merge_tree_probe_20261222.py -q
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger.merge_gate import MergeGate  # noqa: E402

OLD_GIT_ERR = "fatal: unknown rev --write-tree\n"
CLEAN_OLD = ("added in remote\n"
             "  their  100644 d4cfbf177bed3ba307d1927ed287d464bd41f31d g.txt\n"
             "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n")
CONFLICT_OLD = ("changed in both\n"
                "  base   100644 de980441c3ab03a8c07dda1ad27b8a11f39deb1e f\n"
                "@@ -1,3 +1,7 @@\n a\n+<<<<<<< .our\n Y\n+=======\n+X\n"
                "+>>>>>>> .their\n c\n")


class _Stub:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, host, cmd):
        self.calls.append(cmd)
        return self.handler(cmd)


def _gate(ssh):
    g = object.__new__(MergeGate)
    g.ssh = ssh
    return g


class MergeTreeProbeTest(unittest.TestCase):
    def test_new_git_clean(self):
        stub = _Stub(lambda cmd: (0, "742e728c\n"))
        verdict, _ = _gate(stub)._merge_tree_probe("h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, 0)
        self.assertEqual(len(stub.calls), 1, "新版可用时不得降级")

    def test_new_git_conflict(self):
        stub = _Stub(lambda cmd: (1, "02c766dd\n100644 aa 1\tf.txt\n"))
        verdict, _ = _gate(stub)._merge_tree_probe("h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, 1)

    def test_old_git_falls_back_clean(self):
        def handler(cmd):
            if "--write-tree" in cmd:
                return 128, OLD_GIT_ERR
            if "git merge-base" in cmd:
                return 0, "base1234\n"
            if "git merge-tree" in cmd:
                return 0, CLEAN_OLD
            return 1, "unexpected"

        stub = _Stub(handler)
        verdict, out = _gate(stub)._merge_tree_probe("h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, 0, out)
        self.assertTrue(any("git merge-tree base1234" in c for c in stub.calls))

    def test_old_git_falls_back_conflict(self):
        def handler(cmd):
            if "--write-tree" in cmd:
                return 128, OLD_GIT_ERR
            if "git merge-base" in cmd:
                return 0, "base1234\n"
            return 0, CONFLICT_OLD

        verdict, _ = _gate(_Stub(handler))._merge_tree_probe(
            "h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, 1)

    def test_fallback_merge_base_failure_is_not_conflict(self):
        def handler(cmd):
            if "--write-tree" in cmd:
                return 128, OLD_GIT_ERR
            return 128, "fatal: bad revision"

        verdict, out = _gate(_Stub(handler))._merge_tree_probe(
            "h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, -1, "命令不可用绝不能报成冲突")

    def test_fallback_merge_tree_failure_is_not_conflict(self):
        def handler(cmd):
            if "--write-tree" in cmd:
                return 128, OLD_GIT_ERR
            if "git merge-base" in cmd:
                return 0, "base1234\n"
            return 1, "fatal: Not a valid object name"

        verdict, _ = _gate(_Stub(handler))._merge_tree_probe(
            "h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, -1)

    def test_ssh_jitter_error_is_not_conflict(self):
        stub = _Stub(lambda cmd: (255, "ssh: connect to host mac port 22: "
                                        "Connection timed out"))
        verdict, _ = _gate(stub)._merge_tree_probe("h", "/r", "origin/main", "abc")
        self.assertEqual(verdict, -1)


if __name__ == "__main__":
    unittest.main()
