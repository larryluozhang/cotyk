"""dir_drift R2/R3 返工测试（本任务 R1 基线 + R2 mtime 过滤 + R3 预算豁免）。

覆盖（任务 R2/R3）：
1. porcelain `" M bridge/a.py\n"` → 解析出 `bridge/a.py`（首字符不丢）；
2. `"?? model_pool_cache.py\n"` → `model_pool_cache.py`；
3. 多行混合（` M` / `??` / `R`）逐行正确；
4. mtime 早于 started_at-60s 的文件被排除（tmp 文件 + 旧 mtime）；
5. mtime 晚于 started_at 的文件被计入；
6. dir_drift attempt 不计入 max_attempts 但计入 reworks（direct 调用 _maybe_rework）；
   stat 拿不到 mtime 时保守计入并标 unknown。

运行：cd disp-drift && TMPDIR=/mnt/存储/tmp/pytest \
      python3 -m pytest tests/test_dir_drift_r23.py -q
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys_path = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(sys_path))

from ledger.core import Ledger
from ledger.dispatch import Dispatcher, _parse_porcelain_z


class TestParsePorcelainR23(unittest.TestCase):
    """R1/R2 验收 1/2/3：porcelain 解析不丢首字符、覆盖未跟踪与 rename。"""

    def test_leading_space_newline_first_line_full_path(self):
        out = (" M bridge/a.py\n"
               "?? model_pool_cache.py\n")
        paths = _parse_porcelain_z(out.replace("\n", "\0"))
        self.assertIn("bridge/a.py", paths)
        self.assertIn("model_pool_cache.py", paths)
        self.assertNotIn("ridge/a.py", paths)

    def test_untracked_newline_full_path(self):
        out = "?? model_pool_cache.py\n"
        paths = _parse_porcelain_z(out.replace("\n", "\0"))
        self.assertIn("model_pool_cache.py", paths)
        self.assertNotIn("odel_pool_cache.py", paths)

    def test_mixed_lines_modified_untracked_rename(self):
        out = (" M tracked.py\0"
               "?? untracked.py\0"
               "R  old.py\0new.py\0")
        paths = _parse_porcelain_z(out)
        self.assertIn("tracked.py", paths)
        self.assertIn("untracked.py", paths)
        self.assertIn("old.py", paths)
        self.assertIn("new.py", paths)


def _mk_ledger(tmp_path):
    return Ledger(str(tmp_path / "ledger.db"))


class TestMtimeFilterR23(unittest.TestCase):
    """R2 验收 4/5 + stat 失败保守计入。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._repo_dir = Path(tempfile.mkdtemp(prefix="repodir-"))
        self.ledger = _mk_ledger(Path(self._tmp))
        self.contract = {"repo": "/r", "prompt": "p"}
        self.task_id = self.ledger.create_task("m", json.dumps(self.contract),
                                               force_dup=True)
        self.attempt_id = self.ledger.create_attempt(
            self.task_id, backend="claude", dispatch_id="m1")
        self.disp = Dispatcher(self.ledger, bridges={}, notify=lambda *_: None,
                               ssh=self._fake_ssh)
        self._ssh_out = ""
        self.old = self._repo_dir / "old.py"
        self.new = self._repo_dir / "new.py"
        self.old.write_text("old")
        past = datetime.now().timestamp() - 3600
        os.utime(self.old, (past, past))
        self.new.write_text("new")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)
        shutil.rmtree(self._repo_dir, ignore_errors=True)

    def _fake_ssh(self, host, cmd):
        if "stat -c '%Y'" in cmd:
            return 0, self._ssh_out
        return 1, "unsupported"

    def _set_attempt_time(self, iso):
        self.ledger.conn.execute(
            "UPDATE attempts SET started_at=? WHERE attempt_id=?",
            (iso, self.attempt_id))
        self.att = self.ledger.get_attempt(self.attempt_id)

    def test_old_mtime_excluded(self):
        """验收 4：mtime 早于 started_at-60s 的文件被排除。"""
        self._set_attempt_time(datetime.now(timezone.utc).isoformat())
        self._ssh_out = str(int(self.old.stat().st_mtime))  # 3600s 前
        hits, unknown = self.disp._filter_new_files_by_mtime(
            self.att, str(self._repo_dir), "mac", ["old.py"])
        self.assertEqual(hits, set())
        self.assertFalse(unknown)

    def test_recent_mtime_included(self):
        """验收 5：mtime 晚于 started_at 的文件被计入。"""
        self._set_attempt_time(datetime.now(timezone.utc).isoformat())
        self._ssh_out = str(int(self.new.stat().st_mtime))
        hits, unknown = self.disp._filter_new_files_by_mtime(
            self.att, str(self._repo_dir), "mac", ["new.py"])
        self.assertEqual(hits, {"new.py"})
        self.assertFalse(unknown)

    def test_mtime_unknown_conservative_include(self):
        """stat 失败（MISSING 哨兵）→ 保守计入并标 unknown。"""
        self._set_attempt_time(datetime.now(timezone.utc).isoformat())
        self._ssh_out = "MISSING"
        hits, unknown = self.disp._filter_new_files_by_mtime(
            self.att, str(self._repo_dir), "mac", ["gone.py"])
        self.assertEqual(hits, {"gone.py"})
        self.assertTrue(unknown)


class FakeBridge:
    """最小桥存根：满足 RetryManager 构造所需接口。"""
    def __init__(self):
        self.prompts = []

    def create_worktree_session(self, repo, dispatch_id):
        return "s1"

    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "b"}

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append(text)

    def sessions(self):
        return []

    def find_by_dispatch_id(self, did):
        return None

    def session_info(self, sid):
        return {"busy": False, "updated_at": ""}

    def busy(self, sid):
        return False

    def abort(self, sid):
        pass

    def delete_session(self, sid):
        pass

    def last_text(self, sid, n=30):
        return ""


class TestDirDriftReworksR23(unittest.TestCase):
    """R3 验收 6：dir_drift 不计入 max_attempts 但计入 reworks 并封顶。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.ledger = Ledger(str(Path(self._tmp) / "ledger.db"))
        from ledger.retry import RetryManager
        fb = FakeBridge()
        notes = []
        self.notes = notes
        self.r = RetryManager(self.ledger, {"h": fb},
                              notify=lambda t: notes.append(t),
                              ssh=lambda h, c: (0, ""))
        self.r.session_allocator.guard_scheduler()

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _mk_task(self, extra=None):
        c = {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}
        c.update(extra or {})
        return self.ledger.create_task("R3", json.dumps(c), force_dup=True)

    def _mk_dir_drift_attempt(self, tid, prev_aid=None):
        aid = self.ledger.create_attempt(
            tid, backend="claude", dispatch_id=f"{tid}:{prev_aid or 'a0'}",
            supersedes_attempt_id=prev_aid)
        for st in ("launching", "running", "failed"):
            self.ledger.transition_attempt(aid, st, actor_type="dispatcher",
                                           payload={"reason": "dir_drift"})
        st = self.ledger.get_task(tid)["status"]
        if st == "draft":
            self.ledger.transition_task(tid, "pending", actor_type="planner")
            self.ledger.transition_task(tid, "dispatched", actor_type="dispatcher")
            self.ledger.transition_task(tid, "running", actor_type="dispatcher")
        elif st == "pending":
            self.ledger.transition_task(tid, "dispatched", actor_type="dispatcher")
            self.ledger.transition_task(tid, "running", actor_type="dispatcher")
        # 归因写入 failure_records
        self.ledger.conn.execute(
            "INSERT INTO failure_records (failure_id, event_id, attempt_id,"
            " task_id, failure_class, plane, confidence, classifier_version,"
            " status, detected_at) VALUES (?,?,?,?,?,?,?,?,?, datetime('now'))",
            (f"f-{aid}", f"e-{aid}", aid, tid, "dir_drift", "execution", 0.9,
             "test", "shadow"))
        self.ledger.conn.commit()
        return aid

    def test_dir_drift_not_counted_in_max_attempts_but_in_reworks(self):
        """3 次 dir_drift（max_attempts=1）不 blocked attempts_exhausted；
        2 次返工后（max_reworks=2）转 blocked reworks_exhausted。"""
        tid = self._mk_task({"max_attempts": 1, "max_reworks": 2})
        a1 = self._mk_dir_drift_attempt(tid)
        self.ledger.transition_task(tid, "failed", actor_type="dispatcher",
                                    payload={"reason": "dir_drift"})
        self.r._maybe_rework(tid, self.ledger.get_task(tid)["contract"])
        self.assertEqual(self.ledger.get_task(tid)["status"], "pending",
                         "第 1 次 dir_drift 不计入 max_attempts，应返工而非 blocked")
        a2 = self._mk_dir_drift_attempt(tid, prev_aid=a1)
        self.ledger.transition_task(tid, "failed", actor_type="dispatcher",
                                    payload={"reason": "dir_drift"})
        self.r._maybe_rework(tid, self.ledger.get_task(tid)["contract"])
        self.assertEqual(self.ledger.get_task(tid)["status"], "pending")
        a3 = self._mk_dir_drift_attempt(tid, prev_aid=a2)
        self.ledger.transition_task(tid, "failed", actor_type="dispatcher",
                                    payload={"reason": "dir_drift"})
        self.r._maybe_rework(tid, self.ledger.get_task(tid)["contract"])
        t = self.ledger.get_task(tid)
        self.assertEqual(t["status"], "blocked", "返工次数达上限应封顶转 blocked")
        self.assertEqual(t.get("blocked_reason"), "reworks_exhausted",
                         "封顶原因应为 reworks_exhausted 而非 attempts_exhausted")

    def test_dir_drift_excluded_from_n_attempts_ceiling(self):
        """max_attempts=1 时 3 次 dir_drift 后 n_attempts 仍 < 上限（未 blocked）。"""
        tid = self._mk_task({"max_attempts": 1, "max_reworks": 10})
        a = None
        for i in range(3):
            a = self._mk_dir_drift_attempt(tid, prev_aid=a)
            self.ledger.transition_task(tid, "failed", actor_type="dispatcher",
                                        payload={"reason": "dir_drift"})
            self.r._maybe_rework(tid, self.ledger.get_task(tid)["contract"])
            self.assertEqual(self.ledger.get_task(tid)["status"], "pending",
                             f"第 {i+1} 次 dir_drift 不得因 attempt 达上限 blocked")


if __name__ == "__main__":
    unittest.main(verbosity=2)
