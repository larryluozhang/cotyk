"""FIX-23c 回归测试：merge_gate 合并前基线同步 + push 非快进显式上报。

根因（2026-11-23 MR f188a732 实证，backlog/fix-23c-fetch-silent-fail.md）：
合并管道本地克隆的 main 停在旧基线（`git fetch origin main:main` 在
checkout 分支上静默失败被 `>/dev/null 2>&1` 吞掉）→ 合完 push 非快进
被拒 → MR 假卡 merge_conflict，人工 merge origin/main 后才恢复。

修复验收：
1. fetch 失败 → `_sync_baseline` rc!=0 + 显式诊断，绝不静默继续；
2. 基线漂移（rev-parse 本地 target != origin/{target}）→ 自动
   `git merge origin/{target}` 快进重试一次；重试后仍漂移 → rc!=0 上抛；
3. push 非快进被拒 → `_is_non_fast_forward` 识别，落 push_non_fast_forward
   待人工，绝不静默。

运行：cd task-ledger && python3 -m unittest ledger.tests.test_fix_23c_fetch_sync
"""
import sys
import unittest
from pathlib import Path

sys_path = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(sys_path))

from ledger.merge_gate import MergeGate  # noqa: E402


def _make_gate(ssh):
    g = object.__new__(MergeGate)
    g.ssh = ssh
    return g


class _SshStub:
    """记录每次 (host, cmd) 调用，按脚本返回预设结果。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, host, cmd):
        self.calls.append((host, cmd))
        return self.handler(cmd)


def _fetch_baseline_cmd(target):
    return (f"+refs/heads/{target}:"
            f"refs/remotes/origin/{target}")


def _revparse_cmd(target):
    return f"git rev-parse {target} origin/{target}"


def _merge_cmd(target):
    # 精确匹配 ff-only merge 命令本身（不得误匹配 rev-parse … origin/{target}）
    return f"git merge --ff-only origin/{target}"


class TestSyncBaseline(unittest.TestCase):
    def test_fetch_failure_is_explicit(self):
        """fetch 失败 → rc!=0，返回显式诊断，绝不静默当作成功。"""
        stub = _SshStub(lambda cmd: (1, "fatal: couldn't find remote ref main")
                        if _fetch_baseline_cmd("main") in cmd else (0, ""))
        g = _make_gate(stub)
        rc, out = g._sync_baseline("h", "/repo", "main")
        self.assertNotEqual(rc, 0)
        self.assertIn("fetch origin +refs/heads/main:"
                      "refs/remotes/origin/main 失败", out)
        # 失败路径：只应有一次 fetch 调用，不得级联执行 rev-parse / merge
        self.assertEqual(len(stub.calls), 1)

    def test_baseline_drift_auto_merge_then_align(self):
        """rev-parse 校验漂移 → 自动 merge origin/{target}（快进）→ 对齐后 rc=0。"""
        shas = iter(["oldlocal"])  # 仅第一次 rev-parse 漂移；重试后应对齐

        def handler(cmd):
            if _fetch_baseline_cmd("main") in cmd:
                return 0, ""
            if _revparse_cmd("main") in cmd:
                try:
                    return 0, f"{next(shas)}\noriginsha\n"  # 本地 != origin → 漂移
                except StopIteration:
                    return 0, "originsha\noriginsha\n"       # 重试后对齐
            if _merge_cmd("main") in cmd:
                return 0, "Updating oldlocal..originsha\nFast-forward"
            return 0, ""

        stub = _SshStub(handler)
        g = _make_gate(stub)
        rc, _ = g._sync_baseline("h", "/repo", "main")
        self.assertEqual(rc, 0, "自动 merge 重试后应成功对齐")
        # 调用序列：fetch → rev-parse（漂移）→ merge → rev-parse（对齐）
        merged = [c for _, c in stub.calls if _merge_cmd("main") in c]
        self.assertEqual(len(merged), 1, "应自动 merge origin/main 重试一次")

    def test_baseline_drift_two_rounds_then_align(self):
        """一次 ff-only 追不完（origin 竞态连续推送）→ 第二轮 fetch+ff-only
        对齐（BASELINE_FASTFORWARD_RETRIES=1 有界重试，真实增量路径）。"""
        revparse_calls = {"n": 0}

        def handler(cmd):
            if _fetch_baseline_cmd("main") in cmd:
                return 0, ""
            if _merge_cmd("main") in cmd:
                return 0, "Fast-forward"
            if _revparse_cmd("main") in cmd:
                revparse_calls["n"] += 1
                if revparse_calls["n"] == 1:
                    return 0, "local\noriginsha\n"   # 第 1 次校验：漂移 → ff-only
                return 0, "originsha\noriginsha\n"   # 第 2 次（第 2 轮内）：已对齐
            return 0, ""

        stub = _SshStub(handler)
        g = _make_gate(stub)
        rc, _ = g._sync_baseline("h", "/repo", "main")
        self.assertEqual(rc, 0, "两轮 fetch+ff-only 后应成功对齐")
        # fetch 每轮一次（共 2 轮）+ ff-only merge 每轮一次（共 2 次）
        fetches = [c for _, c in stub.calls if _fetch_baseline_cmd("main") in c]
        merges = [c for _, c in stub.calls if _merge_cmd("main") in c]
        self.assertEqual(len(fetches), 2, "应 fetch 2 轮（每轮重新拉最新 origin）")
        self.assertEqual(len(merges), 1, "第 1 轮 ff-only 后第 2 轮即对齐，只 merge 1 次")

    def test_baseline_drift_retry_exhausted_is_explicit(self):
        """自动 merge 重试后 rev-parse 校验仍漂移 → rc!=0，绝不静默。"""
        def handler(cmd):
            if _fetch_baseline_cmd("main") in cmd:
                return 0, ""
            if _revparse_cmd("main") in cmd:
                return 0, "stilllocal\noriginsha\n"  # 始终漂移
            if _merge_cmd("main") in cmd:
                return 0, "Already up to date."        # merge 无进展（本地非 ff 基线）
            return 0, ""

        stub = _SshStub(handler)
        g = _make_gate(stub)
        rc, out = g._sync_baseline("h", "/repo", "main")
        self.assertNotEqual(rc, 0)
        self.assertIn("仍漂移", out)

    def test_merge_retry_failure_is_explicit(self):
        """自动 merge origin/{target} 本身失败 → rc!=0，绝不静默。"""
        def handler(cmd):
            if _fetch_baseline_cmd("main") in cmd:
                return 0, ""
            if _revparse_cmd("main") in cmd:
                return 0, "local\norigin\n"               # 漂移
            if _merge_cmd("main") in cmd:
                return 1, "Auto-merging x\nCONFLICT (content): Merge conflict"
            return 0, ""

        stub = _SshStub(handler)
        g = _make_gate(stub)
        rc, out = g._sync_baseline("h", "/repo", "main")
        self.assertNotEqual(rc, 0)
        self.assertIn("ff-only origin/main 失败", out)

    def test_already_aligned_no_merge(self):
        """rev-parse 校验已对齐（本地 target == origin/{target}）→ 零 merge 调用。"""
        def handler(cmd):
            if _fetch_baseline_cmd("main") in cmd:
                return 0, ""
            if _revparse_cmd("main") in cmd:
                return 0, "originsha\noriginsha\n"
            if _merge_cmd("main") in cmd:
                raise AssertionError("基线已对齐不得自动 merge")
            return 0, ""

        stub = _SshStub(handler)
        g = _make_gate(stub)
        rc, _ = g._sync_baseline("h", "/repo", "main")
        self.assertEqual(rc, 0)
        merged = [c for _, c in stub.calls if _merge_cmd("main") in c]
        self.assertEqual(merged, [])


class TestPushNonFastForward(unittest.TestCase):
    def test_detects_non_fast_forward(self):
        out = ("To /home/larry/git-repos/task-ledger.git\n"
               " ! [rejected]        main -> main (non-fast-forward)\n"
               "error: failed to push some refs to ...\n"
               "hint: Updates were rejected because the tip of your current"
               " branch is behind its remote counterpart. Integrate the remote"
               " changes (e.g. 'git pull ...') before pushing again.\n"
               "hint: See the 'Note about fast-forwards' in 'git push --help'")
        self.assertTrue(MergeGate._is_non_fast_forward(out))

    def test_detects_fetch_first(self):
        out = ("! [rejected]  main -> main (fetch first)\n"
               "error: failed to push some refs")
        self.assertTrue(MergeGate._is_non_fast_forward(out))

    def test_plain_push_failure_not_flagged_non_ff(self):
        out = ("git@host: Permission denied (publickey).\n"
               "fatal: Could not read from remote repository.")
        self.assertFalse(MergeGate._is_non_fast_forward(out))

    def test_unrelated_error_not_flagged_non_ff(self):
        out = ("error: src refspec main does not match any\n"
               "error: failed to push some refs to ...")
        self.assertFalse(MergeGate._is_non_fast_forward(out))


if __name__ == "__main__":
    unittest.main()
