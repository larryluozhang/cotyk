"""G0 基线对照：既有失败不算交付失败，只对新增失败判红（2026-12-06）。

背景：146/cotyk-bridge 长期有 16 个红用例，G0 跑全量必红，每个工人都被判
交付失败白烧 attempt（07af196b 75 次、09e2a576/8686a5f4 各 37 次实证）。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.gates import GateRunner  # noqa: E402


class _Fake:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, host, cmd):
        self.calls.append(cmd)
        return self.outputs.pop(0)


def _runner(ssh):
    # _g0 只用 self.ssh，绕过 __init__ 避免构造真实 Ledger/SessionAllocator
    r = GateRunner.__new__(GateRunner)
    r.ssh = ssh
    return r


CONTRACT = {"host": "h", "repo": "/repo", "g0_command": "pytest tests/ -q"}
ATT = {"attempt_id": "a1"}

BASE_OUT = """FAILED tests/test_a.py::test_x - Assertion
FAILED tests/test_b.py::test_y - Assertion
2 failed, 100 passed in 1s
"""

SAME_OUT = """FAILED tests/test_a.py::test_x - Assertion
FAILED tests/test_b.py::test_y - Assertion
2 failed, 101 passed in 1s
"""

NEW_OUT = """FAILED tests/test_a.py::test_x - Assertion
FAILED tests/test_b.py::test_y - Assertion
FAILED tests/test_new.py::test_mine - Assertion
3 failed, 101 passed in 1s
"""


class G0BaselineTest(unittest.TestCase):
    def setUp(self):
        GateRunner._baseline_failures = {}

    def test_same_failures_as_baseline_pass(self):
        """与基线完全相同的失败 → G0 通过（不误判交付失败）。"""
        ssh = _Fake([(1, SAME_OUT), (1, BASE_OUT)])
        rc, out = _runner(ssh)._g0(ATT, "/wt", CONTRACT)
        self.assertEqual(rc, 0, out)
        self.assertIn("baseline-matched", out)

    def test_new_failure_blocks(self):
        """引入新失败 → G0 判红，且文案列出新增用例。"""
        ssh = _Fake([(1, NEW_OUT), (1, BASE_OUT)])
        rc, out = _runner(ssh)._g0(ATT, "/wt", CONTRACT)
        self.assertEqual(rc, 1)
        self.assertIn("test_new.py::test_mine", out)
        self.assertIn("新增失败 1 条", out)

    def test_baseline_cached(self):
        """基线只采集一次（同仓库复用缓存）。"""
        ssh = _Fake([(1, SAME_OUT), (1, BASE_OUT), (1, SAME_OUT)])
        r = _runner(ssh)
        r._g0(ATT, "/wt", CONTRACT)
        r._g0(ATT, "/wt", CONTRACT)
        self.assertEqual(len(ssh.calls), 3)  # 1 次基线 + 2 次交付

    def test_baseline_collect_fail_falls_back(self):
        """基线采集失败 → 用本次失败当基线（宁可宽松，不误杀）。"""
        ssh = _Fake([(1, SAME_OUT), (1, "boom: no tests")])
        rc, out = _runner(ssh)._g0(ATT, "/wt", CONTRACT)
        self.assertEqual(rc, 0)

    def test_timeout_still_reported(self):
        """无法解析失败用例（如 rc=120 无输出）→ 按原样报错，不误判通过。"""
        ssh = _Fake([(120, "G0 命令失败且无输出")])
        rc, out = _runner(ssh)._g0(ATT, "/wt", CONTRACT)
        self.assertEqual(rc, 120)


if __name__ == "__main__":
    unittest.main()
