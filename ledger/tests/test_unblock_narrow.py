"""_unblock_ready 只复活依赖等待类 blocked（2026-12-06 收窄回归）。

背景：2026-12-05 版按「依赖已满足」复活所有 blocked，把门禁失败
（attempts_exhausted）也一并复活——G0 环境故障时每 30 秒烧一个 attempt
（1831755f 508 个 attempt 实证）。本测试锁定：门禁失败类绝不自动复活。
"""

import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger import Ledger
from ledger.dispatch import Dispatcher


class _FakeBridge:
    def create_worktree_session(self, repo, dispatch_id):
        return "s1"

    def get_worktree(self, sid):
        return {"ws_id": "ws1", "path": "/wt1", "branch": "b1"}

    def send_prompt(self, sid, text, permission_mode="manual"):
        return "running"

    def sessions(self):
        return [{"id": "s1", "busy": False, "dispatch_id": "d1"}]


@pytest.fixture()
def led(tmp_path):
    L = Ledger(str(tmp_path / "ledger.db"))
    yield L
    L.close()


def _task(L, title, blocked_reason):
    c = {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}
    tid = L.create_task(title, json.dumps(c))
    if blocked_reason:
        L.conn.execute(
            "UPDATE tasks SET status='blocked', blocked_reason=? WHERE task_id=?",
            (blocked_reason, tid))
        L.conn.commit()
    return tid


def _dispatch(led):
    d = Dispatcher(led, {"h": _FakeBridge()}, notify=lambda *_: None)
    d._unblock_ready()
    return d


def _status(led, tid):
    return led.conn.execute(
        "SELECT status, blocked_reason FROM tasks WHERE task_id=?",
        (tid,)).fetchone()


def test_attempts_exhausted_not_revived(led):
    """门禁失败（attempts_exhausted）绝不自动复活——否则环境故障时无限烧 attempt。"""
    tid = _task(led, "门禁失败单", "attempts_exhausted")
    _dispatch(led)
    row = _status(led, tid)
    assert row["status"] == "blocked"
    assert row["blocked_reason"] == "attempts_exhausted"


def test_reworks_exhausted_not_revived(led):
    tid = _task(led, "返工耗尽单", "reworks_exhausted")
    _dispatch(led)
    assert _status(led, tid)["status"] == "blocked"


def test_dependency_wait_revived_when_satisfied(led):
    """依赖等待类且依赖已满足 → 复活 pending（保留的兜底语义）。"""
    tid = _task(led, "依赖等待单", "dependency_wait")
    _dispatch(led)
    assert _status(led, tid)["status"] == "pending"


def test_unblocked_reason_none_untouched(led):
    """无 blocked_reason 的 draft 任务不被 _unblock_ready 动到。"""
    tid = _task(led, "新建 draft 单", None)
    _dispatch(led)
    assert _status(led, tid)["status"] == "draft"
