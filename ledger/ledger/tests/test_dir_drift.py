"""目录漂移（DIRFT）诊断链根治测试。

覆盖（任务 35e594bb）：
1. porcelain 首行前导空格 `" M bridge/api_sessions.py"` → 解析出完整路径
   （旧实现 `.strip()` 剥掉前导空格后 `line[3:]` 多切一字符，解成
   `ridge/api_sessions.py`）；
2. rename 条目（-z 双段）解析；
3. 基线内已存在的文件不判漂移；
4. 真新增文件仍判漂移；
5. 无基线时退 mtime > attempt 开始时间 兜底；
6. 取不到环境（rc!=0 / host 空）跳过检测不误判。

运行：cd disp-drift && TMPDIR=/mnt/存储/tmp/pytest \
      python3 -m pytest ledger/tests/test_dir_drift.py -q
"""
import json
import unittest
import tempfile
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

sys_path = Path(__file__).resolve().parent.parent.parent
import sys
sys.path.insert(0, str(sys_path))

from ledger.core import Ledger
from ledger.dispatch import Dispatcher, _parse_porcelain_z


class TestParsePorcelainZ(unittest.TestCase):
    """验收 1/2：-z 输出解析（前导空格 / rename 双段）。"""

    def test_leading_space_first_line_full_path(self):
        # 首行带前导空格（worktree 改动 ` M path`）；旧实现会解成 `ridge/...`
        out = (" M bridge/api_sessions.py\0"
               "?? bridge/codex_backend.py\0"
               " M src/app/main.kt\0")
        paths = _parse_porcelain_z(out)
        self.assertIn("bridge/api_sessions.py", paths)
        self.assertIn("bridge/codex_backend.py", paths)
        self.assertIn("src/app/main.kt", paths)

    def test_no_strip_eats_char(self):
        # 回归：首行前导空格不得被整体 strip 吞掉导致多切一字符
        out = " M bridge/api_sessions.py\0"
        paths = _parse_porcelain_z(out)
        self.assertNotIn("ridge/api_sessions.py", paths)
        self.assertIn("bridge/api_sessions.py", paths)

    def test_rename_two_segments(self):
        # rename/copy：-z 下两段 `R  old\0new\0`，第二段无状态前缀
        out = "R  old_path.py\0new_path.py\0"
        paths = _parse_porcelain_z(out)
        self.assertIn("old_path.py", paths)
        self.assertIn("new_path.py", paths)

    def test_index_modified_and_untracked_dir(self):
        out = ("M  tracked.py\0"
               "MM both.py\0"
               "?? new_dir/\0")
        paths = _parse_porcelain_z(out)
        self.assertIn("tracked.py", paths)
        self.assertIn("both.py", paths)
        self.assertIn("new_dir/", paths)

    def test_empty_and_whitespace_safe(self):
        self.assertEqual(_parse_porcelain_z(""), set())
        self.assertEqual(_parse_porcelain_z("  "), set())


def _mk_ledger(tmp_path):
    return Ledger(str(tmp_path / "ledger.db"))


class TestDetectDirDrift(unittest.TestCase):
    """验收 3/4/5/6：基线判定 + mtime 兜底 + 环境不可取跳过。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.ledger = _mk_ledger(Path(self._tmp))
        self.contract = {"repo": "/mnt/存储/cotyk-bridge", "prompt": "p"}
        self.task_id = self.ledger.create_task(
            "drift-test", json.dumps(self.contract), force_dup=True)
        self.attempt_id = self.ledger.create_attempt(
            self.task_id, backend="claude", dispatch_id="disp-drift-1")
        # 补 created_at：mtime 兜底以它为参考
        now = datetime.now(timezone.utc).isoformat()
        self.ledger.conn.execute(
            "UPDATE attempts SET created_at=? WHERE attempt_id=?",
            (now, self.attempt_id))
        self.att = self.ledger.get_attempt(self.attempt_id)
        self.disp = Dispatcher(self.ledger, bridges={}, notify=lambda *_: None,
                               ssh=self._fake_ssh)
        self._porcelain_out = ""
        self._ssh_cmds = []

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _fake_ssh(self, host, cmd):
        self._ssh_cmds.append(cmd)
        if "git status --porcelain -z" in cmd:
            return 0, self._porcelain_out
        if "find . -type f" in cmd:
            return 0, self._mtime_out
        return 1, "unsupported"

    def _set_loc(self):
        self.disp._execution_location = (
            lambda att: {"host": "mac", "path": "/mnt/x/wt"})

    def _add_baseline(self, files):
        self.ledger.conn.execute(
            "INSERT INTO artifacts (artifact_id, attempt_id, kind, uri,"
            " meta_json, created_at) VALUES (?,?,?,?,?,?)",
            ("art-" + "-".join(files), self.attempt_id, "dir_drift_baseline", "",
             json.dumps({"repo": self.contract["repo"], "files": sorted(files)},
                        ensure_ascii=False),
             datetime.now(timezone.utc).isoformat()))

    def test_baseline_existing_file_not_drift(self):
        """验收 3：基线内已存在的文件（部署前遗留热修）不判漂移。"""
        self._set_loc()
        self._add_baseline(["bridge/api_sessions.py", "bridge/codex_backend.py"])
        self._porcelain_out = (
            " M bridge/api_sessions.py\0 M bridge/codex_backend.py\0")
        drifted, files, wt = self.disp._detect_dir_drift(self.att,
                                                         self.contract["repo"])
        self.assertFalse(drifted, f"基线内既有文件被误判漂移: {files}")
        self.assertEqual(files, "")

    def test_truly_new_file_is_drift(self):
        """验收 4：真新增文件（本轮写入部署仓）仍判漂移。"""
        self._set_loc()
        self._add_baseline([])
        self._porcelain_out = "?? bridge/deliver_new.py\0 M src/app/main.kt\0"
        drifted, files, wt = self.disp._detect_dir_drift(self.att,
                                                         self.contract["repo"])
        self.assertTrue(drifted)
        self.assertIn("bridge/deliver_new.py", files)
        self.assertIn("src/app/main.kt", files)

    def test_baseline_clean_but_new_deliverable(self):
        """基线空 + 新增交付类文件 → 漂移；非交付类文件不计。"""
        self._set_loc()
        self._add_baseline([])
        self._porcelain_out = "?? bridge/deliver.py\0?? build/notes.log\0"
        drifted, files, _ = self.disp._detect_dir_drift(self.att,
                                                        self.contract["repo"])
        self.assertTrue(drifted)
        self.assertIn("bridge/deliver.py", files)
        self.assertNotIn("build/notes.log", files)

    def test_no_baseline_falls_back_to_mtime(self):
        """验收 5：无基线 → 退 mtime > attempt 开始时间 判定。"""
        self._set_loc()
        self._mtime_out = "bridge/api_sessions.py\nbridge/new.py\n"
        drifted, files, _ = self.disp._detect_dir_drift(self.att,
                                                        self.contract["repo"])
        self.assertTrue(drifted)
        self.assertIn("bridge/new.py", files)
        self.assertIn("bridge/api_sessions.py", files)

    def test_no_baseline_and_no_mtime_hits_no_drift(self):
        """无基线 + mtime 无命中 → 不判漂移（不误扣预算）。"""
        self._set_loc()
        self._mtime_out = ""
        drifted, files, _ = self.disp._detect_dir_drift(self.att,
                                                        self.contract["repo"])
        self.assertFalse(drifted)

    def test_unreachable_env_skips_no_drift(self):
        """验收 6：git status rc!=0（主机不可达/非 git 仓）→ 跳过检测不误判。"""
        self._set_loc()
        self._add_baseline(["bridge/api_sessions.py"])

        def _down_ssh(host, cmd):
            return 1, "fatal: not a git repository"
        self.disp._ssh = _down_ssh
        drifted, files, _ = self.disp._detect_dir_drift(self.att,
                                                        self.contract["repo"])
        self.assertFalse(drifted)

    def test_no_host_repo_skips(self):
        # 无 host 或 repo → 跳过检测（与既有语义一致）
        self.disp._execution_location = lambda att: {"host": "", "path": ""}
        drifted, files, _ = self.disp._detect_dir_drift(self.att, "")
        self.assertFalse(drifted)

    def test_capture_baseline_stores_artifact(self):
        """capture 把 ` M bridge/api_sessions.py` 完整路径存入基线 artifacts。"""
        self._set_loc()
        self._porcelain_out = " M bridge/api_sessions.py\0?? bridge/new.py\0"
        self.disp._capture_dir_drift_baseline(self.att, self.contract["repo"])
        row = self.ledger.conn.execute(
            "SELECT meta_json FROM artifacts WHERE attempt_id=?"
            " AND kind='dir_drift_baseline'", (self.attempt_id,)).fetchone()
        self.assertIsNotNone(row)
        meta = json.loads(row["meta_json"])
        self.assertIn("bridge/api_sessions.py", meta["files"])
        self.assertIn("bridge/new.py", meta["files"])
        self.assertNotIn("ridge/api_sessions.py", meta["files"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
