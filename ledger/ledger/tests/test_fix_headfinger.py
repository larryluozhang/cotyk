"""FIX-HEADFINGER 回归测试：批准-撤销死循环根治。

根因（2026-11-21 RC-01 实证，task 0af5021da134）：merge_gate._live_head
的指纹 = git status --porcelain（含未跟踪）| hash-object。gates.tick 对
awaiting_merge/reviewing 任务每 tick 重验 G0/G1 → pytest 在 worktree 留
tmp* 未跟踪目录 → 指纹每 tick 变 → _revoke_stale_approvals 判 head 漂移
→ 撤销批准 → 回 reviewing → 重验出新 MR → 批准 → 又撤 → 无限循环
（commit SHA 全程未变，纯指纹段在抖）。

修复验收：
1. _live_head 指纹只算已跟踪文件（--untracked-files=no），未跟踪垃圾不触发漂移
2. attempt status=completed 时 _head_current 只比对 commit SHA 段
3. FIX-20a 管道格式解析兼容（单侧缺指纹退纯 SHA 比对）保留
4. 未跟踪文件场景 → _head_current True；已跟踪文件修改场景 → False

运行：cd task-ledger && python3 -m unittest ledger.tests.test_fix_headfinger
"""
import subprocess
import sys
import tempfile
import unittest
import shutil
from pathlib import Path

sys_path = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(sys_path))

from ledger.merge_gate import MergeGate  # noqa: E402


def _make_gate():
    return object.__new__(MergeGate)


def _git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def _init_repo(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"],
                   check=True)
    (repo / "a.txt").write_text("hello\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init")


def _gate_with_repo(repo: Path):
    gate = _make_gate()
    gate.ssh = lambda host, cmd: _run_sh(cmd)
    gate._wt_path = lambda att: str(repo)
    return gate


def _run_sh(cmd):
    p = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


ATT = {"session_key": "s1", "host_id": "h1"}


class TestLiveHeadFingerprint(unittest.TestCase):
    """验收 1：指纹排除未跟踪文件。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.repo = Path(self._tmp) / "repo"
        _init_repo(self.repo)
        self.gate = _gate_with_repo(self.repo)

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_untracked_garbage_does_not_change_fingerprint(self):
        base = MergeGate._live_head(self.gate, ATT)
        (self.repo / "tmp_pytest_junk").mkdir()
        (self.repo / "tmp_pytest_junk" / "x.log").write_text("junk\n")
        (self.repo / "untracked.txt").write_text("junk\n")
        after = MergeGate._live_head(self.gate, ATT)
        self.assertEqual(base, after, "未跟踪文件不应改变 head 指纹")

    def test_tracked_modification_changes_fingerprint(self):
        base = MergeGate._live_head(self.gate, ATT)
        (self.repo / "a.txt").write_text("changed\n")
        after = MergeGate._live_head(self.gate, ATT)
        self.assertNotEqual(base, after, "已跟踪文件修改必须改变指纹")
        sha, fp = base.split("|")
        self.assertEqual(sha, _git(self.repo, "rev-parse", "HEAD"))
        self.assertTrue(fp)


class TestHeadCurrent(unittest.TestCase):
    """验收 2/3/4：completed 跳过指纹段；管道格式兼容保留。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.gate = _make_gate()
        self.att = dict(ATT)

        class FakeL:
            def __init__(self, att):
                self._att = att
            def get_attempt(self, attempt_id):
                return self._att
        self.gate.L = FakeL(self.att)
        self.gate._live_head = lambda att, host="": "01000546fbeb|fp_live"
        self.gate._contract_host = lambda mr: ""
        self.mr = {"attempt_id": "att-1", "head_sha": "01000546fbeb|fp_orig"}

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_untracked_drift_completed_attempt_not_revoked(self):
        # 指纹变了但 commit SHA 未变 + attempt 已 completed → 不判漂移
        self.att["status"] = "completed"
        self.assertTrue(MergeGate._head_current(self.gate, self.mr),
                        "completed 后指纹漂移不应触发撤销")

    def test_fingerprint_drift_incomplete_attempt_revoked(self):
        # 非 completed（reviewing 等）指纹变了仍算漂移（保守）
        self.att["status"] = "reviewing"
        self.assertFalse(MergeGate._head_current(self.gate, self.mr))

    def test_commit_sha_change_always_drift(self):
        self.att["status"] = "completed"
        self.gate._live_head = lambda att, host="": "deadbeef1234|fp_live"
        self.assertFalse(MergeGate._head_current(self.gate, self.mr))

    def test_fix20a_fallback_pure_sha_side(self):
        # FIX-20a 兼容：一侧缺指纹段 → 退纯 SHA 比对
        self.att["status"] = "awaiting_merge"
        self.gate._live_head = lambda att, host="": "01000546fbeb"
        self.assertTrue(MergeGate._head_current(self.gate, self.mr))
        self.gate._live_head = lambda att, host="": "deadbeef1234"
        self.assertFalse(MergeGate._head_current(self.gate, self.mr))

    def test_fix20a_both_fingerprinted_still_compares_full(self):
        # FIX-20a 兼容：两侧均带指纹 → 全串比对（指纹变了即漂移）
        self.att["status"] = "awaiting_merge"
        self.assertFalse(MergeGate._head_current(self.gate, self.mr))


if __name__ == "__main__":
    unittest.main(verbosity=2)
