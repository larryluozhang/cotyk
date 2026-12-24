"""推送选项降级 + 基线死锁自愈的回归测试（2026-12-22 实证）。

事故：合并门禁用 `git push -o cotyk-merge-gate` 证明推送出自门禁，但 146
上 `~/git-repos/unwalled-api.git` 没开 `receive.advertisePushOptions`，服务端
直接拒绝（fatal: 接收端不支持推送选项 / remote rejected）。后果两层：

1. 合并已在本地完成却推不出去 → MR 卡 push_failed + 任务 blocked；
2. 本地目标分支领先 origin，之后每条 MR 的 `_sync_baseline` 都以「本地有
   origin 没有的提交、非快进」必败 → 同一克隆上的合并管道永久死锁。

验收：
- 服务端不吃 push option → 自动降级普通推送并留痕（返回 degraded=True）；
- 正常推送（rc=0）不得降级；
- 非 push-option 原因的推送失败不得降级；
- 本地第一父链全是门禁 merge 且终点=origin → 补推自愈；
- 第一父链有人手提交 / 终点不是 origin → 拒绝代推，显式转人工。

运行：cd task-ledger && python3 -m pytest \
      ledger/tests/test_push_option_degrade_20261222.py -q
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import Ledger  # noqa: E402
from ledger.merge_gate import MergeGate  # noqa: E402

NO_OPT_ERR = ("fatal: 接收端不支持推送选项\nfatal: 远端意外挂断了\n")


class _Stub:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, host, cmd):
        self.calls.append(cmd)
        return self.handler(cmd)


class _TmpLedgerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pushopt-test-"))
        self.L = Ledger(self.tmp / "ledger.db")

    def tearDown(self):
        self.L.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _gate(self, ssh):
        return MergeGate(self.L, notify=lambda _m: None, ssh=ssh)


class TestPushOptionUnsupported(unittest.TestCase):
    def test_detects_server_without_push_options(self):
        self.assertTrue(MergeGate._push_option_unsupported(NO_OPT_ERR))
        self.assertTrue(MergeGate._push_option_unsupported(
            "remote rejected\nfatal: the receiving end does not support "
            "push options"))

    def test_plain_failure_not_flagged(self):
        self.assertFalse(MergeGate._push_option_unsupported(
            "! [rejected] main -> main (non-fast-forward)"))
        self.assertFalse(MergeGate._push_option_unsupported(
            "fatal: Could not read from remote repository."))


class TestPushTargetDegrade(_TmpLedgerCase):
    def test_degrade_to_plain_push(self):
        def handler(cmd):
            if "push -o cotyk-merge-gate" in cmd:
                return 1, NO_OPT_ERR
            if "push origin che" in cmd:
                return 0, "ok"
            return 1, "unexpected"

        stub = _Stub(handler)
        rc, out, degraded = self._gate(stub)._push_target("h", "/r", "che")
        self.assertEqual(rc, 0)
        self.assertTrue(degraded)
        self.assertIn("degraded", out)

    def test_success_not_degraded(self):
        stub = _Stub(lambda cmd: (0, "ok"))
        rc, _, degraded = self._gate(stub)._push_target("h", "/r", "che")
        self.assertEqual(rc, 0)
        self.assertFalse(degraded)
        self.assertEqual(len(stub.calls), 1, "成功路径不得二次推送")

    def test_other_failure_not_degraded(self):
        stub = _Stub(lambda cmd: (1, "fatal: Could not read from remote"))
        rc, _, degraded = self._gate(stub)._push_target("h", "/r", "che")
        self.assertEqual(rc, 1)
        self.assertFalse(degraded)
        self.assertEqual(len(stub.calls), 1, "非 push-option 失败不得降级重推")


def _merge_chain_handler(ahead_lines, origin_tip):
    def handler(cmd):
        if "log --first-parent" in cmd:
            return 0, "".join(line + "\n" for line in ahead_lines)
        if "rev-parse origin/che" in cmd:
            return 0, origin_tip + "\n"
        if "git push origin che" in cmd:
            return 0, "ok"
        return 1, "unexpected: " + cmd

    return handler


class TestRescueAheadBaseline(_TmpLedgerCase):
    def test_rescues_gate_merge_chain(self):
        origin = "a" * 40
        lines = [
            "m2 " + "b" * 40 + " " + origin,
            "m1 " + origin + " " + "c" * 40,
        ]
        stub = _Stub(_merge_chain_handler(lines, origin))
        rc, out = self._gate(stub)._rescue_ahead_baseline("h", "/r", "che")
        self.assertEqual(rc, 0, out)
        self.assertTrue(any("git push origin che" in c for c in stub.calls))

    def test_refuses_non_merge_commit(self):
        origin = "a" * 40
        lines = ["h1 " + origin]  # 单父 = 人手普通提交
        stub = _Stub(_merge_chain_handler(lines, origin))
        rc, out = self._gate(stub)._rescue_ahead_baseline("h", "/r", "che")
        self.assertNotEqual(rc, 0)
        self.assertIn("非 merge", out)
        self.assertFalse(any("git push" in c for c in stub.calls),
                         "拒绝时必须不推送")

    def test_refuses_when_chain_root_is_not_origin(self):
        origin = "a" * 40
        lines = ["m1 " + "d" * 40 + " " + "e" * 40]  # 第一父不是 origin
        stub = _Stub(_merge_chain_handler(lines, origin))
        rc, out = self._gate(stub)._rescue_ahead_baseline("h", "/r", "che")
        self.assertNotEqual(rc, 0)
        self.assertIn("终点", out)
        self.assertFalse(any("git push" in c for c in stub.calls))

    def test_not_ahead_is_explicit(self):
        stub = _Stub(_merge_chain_handler([], "a" * 40))
        rc, out = self._gate(stub)._rescue_ahead_baseline("h", "/r", "che")
        self.assertNotEqual(rc, 0)
        self.assertIn("未领先", out)


if __name__ == "__main__":
    unittest.main()
