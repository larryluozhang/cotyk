"""FIX-20a：消费端 head_sha 规范化 + S0 失败即报。

根因（FIX-13b 实证，2026-11-19）：gates._head_sha 产出
"commit_sha|工作区指纹" 管道格式，消费端裸用 → S0 `git worktree add
--detach` 必败 → 旧包装串 `;` 级联使 gradlew 在无 export 状态下空跑 →
报 "Unable to locate Java" 烟幕弹。

验收：管道 sha 的 S0/G1.5 用例不再误报 JAVA_HOME；worktree add 失败
立即返回明确错误（candidate add failed）且绝不级联执行 G0 命令。

运行：cd task-ledger && python3 -m unittest ledger.tests.test_fix20a_sha_norm
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from ledger import merge_gate
from ledger.change_risk import collect_diff_via_ssh
from ledger.sha_norm import norm_sha


def _write_fake_git(path, mode):
    """伪 git：worktree add 按 mode 决定成败，其余子命令成功。"""
    script = (
        # worktree add 调用形如：git worktree add --detach <tmp> <cand>
        "#!/bin/sh\n"
        "case \"$1 $2\" in\n"
        f"  \"worktree add\") [ {mode} = 0 ] && mkdir -p \"$4\"; exit {mode} ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n")
    p = path / "git"
    p.write_text(script)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


class TestNormSha(unittest.TestCase):
    def test_pipe_fingerprint(self):
        self.assertEqual(norm_sha("abc123|e69de29"), "abc123")

    def test_plain_sha(self):
        self.assertEqual(norm_sha("  abc123  "), "abc123")

    def test_empty(self):
        self.assertEqual(norm_sha(""), "")
        self.assertIsNone(norm_sha(None))


class TestS0FailFast(unittest.TestCase):
    """S0：worktree add 失败 → 立即 rc!=0 + 明确错误，G0 命令不级联。"""

    def _run_wrapped(self, cand, g0_marker_dir):
        """真实 shell 执行 _run_s0 生成的包装串（伪 git + 伪 G0 命令）。"""
        gate = type("G", (), {})()

        def run_ssh(host, cmd):
            p = subprocess.run(
                ["/bin/sh", "-c", cmd], capture_output=True, text=True,
                env={**os.environ,
                     "PATH": f"{g0_marker_dir}:{os.environ['PATH']}"})
            return p.returncode, p.stdout + p.stderr
        gate.ssh = run_ssh
        contract = {"g0_command": f"cd repo && touch {g0_marker_dir}/g0_ran"}
        return merge_gate.MergeGate._run_s0(
            gate, "host", str(g0_marker_dir / "repo"), cand, contract, "short1")

    def test_add_failure_fails_fast_no_cascade(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _write_fake_git(d, mode=1)          # worktree add 失败
            rc, out = self._run_wrapped("abc123", d)
            self.assertNotEqual(rc, 0)
            self.assertIn("candidate worktree add failed: abc123", out)
            self.assertFalse((d / "g0_ran").exists(),
                             "worktree add 失败后 G0 命令被级联执行了")

    def test_add_success_runs_g0(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "repo").mkdir()
            _write_fake_git(d, mode=0)          # worktree add 成功
            rc, _ = self._run_wrapped("abc123", d)
            self.assertEqual(rc, 0)
            self.assertTrue((d / "g0_ran").exists())

    def test_pipe_cand_normalized(self):
        """管道格式 candidate 不会以管道串进 worktree add。"""
        captured = {}

        def fake_ssh(host, cmd):
            captured["cmd"] = cmd
            return 1, "candidate worktree add failed: abc123"

        gate = type("G", (), {})()
        gate.ssh = fake_ssh
        contract = {"g0_command": "gradlew build"}
        rc, out = merge_gate.MergeGate._run_s0(
            gate, "host", "/repo", "abc123|e69de29", contract, "short1")
        add_segment = captured["cmd"].split("worktree add --detach")[1]
        self.assertNotIn("|", add_segment.split(">/dev/null")[0])


class TestG15ShaNorm(unittest.TestCase):
    """G1.5 collect_diff 收到规范化后的 base/head。"""

    def _fake_gate(self):
        gate = type("G", (), {})()
        gate.ssh = lambda host, cmd: (0, "")
        gate.notify = lambda t: None
        gate._wt_path = lambda att: ""
        gate._record_decision = lambda mr, *a, **k: None
        gate._save_risk_artifact = lambda mr, report: None
        gate._send_g15_card = lambda mr, summary: None
        # APPROVAL-ANOMALY 批2：_run_g15 新增异常标志落库步骤；
        # 本测试聚焦 sha 规范化，用真实方法（走假 conn.execute 即可）。
        gate._save_anomaly_flags = lambda mr, flags: None
        gate._branch_of = merge_gate.MergeGate._branch_of.__get__(gate)

        class L:
            def get_task(self, _):
                return {"contract": '{"host":"h","repo":"/r"}'}

            def get_attempt(self, aid):
                return {"attempt_id": aid}

            class conn:
                @staticmethod
                def execute(*a, **k):
                    pass
        gate.L = L()
        return gate

    def test_pipe_sha_normalized_before_collect(self):
        captured = {}
        orig = merge_gate.collect_diff_via_ssh

        def fake_collect(ssh, host, repo, base, head, cwd=""):
            captured.update(base=base, head=head)
            return {"files": [], "diff_text": "", "binary_sizes": {}}
        merge_gate.collect_diff_via_ssh = fake_collect
        try:
            gate = self._fake_gate()
            mr = {"task_id": "t1", "attempt_id": "a1", "merge_request_id": "m",
                  "target_base_sha": "base|fp", "head_sha": "head|e69de29"}
            self.assertTrue(merge_gate.MergeGate._run_g15(gate, mr))
        finally:
            merge_gate.collect_diff_via_ssh = orig
        self.assertEqual(captured["base"], "base")
        self.assertEqual(captured["head"], "head")


class TestCollectDiffNorm(unittest.TestCase):
    """collect_diff_via_ssh 内部再兜底规范化（防其他调用方漏过）。"""

    def test_internal_normalization(self):
        captured = {}

        def ssh(host, cmd):
            if "diff --name-status" in cmd:
                captured["rng"] = cmd.split("--name-status")[1].split("\n")[0]
            return 0, ""
        data = collect_diff_via_ssh(ssh, "h", "/r", "base|fp", "head|e69de29")
        self.assertIsNotNone(data)
        self.assertNotIn("|", captured["rng"])
        self.assertIn("base...head", captured["rng"])


class TestDecisionRecordNorm(unittest.TestCase):
    """决策记录/manifest/漂移比对消费端规范化。"""

    def _gate_with_conn(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE merge_decisions (decision_id TEXT,"
            " merge_request_id TEXT, task_id TEXT, decision TEXT,"
            " tier TEXT, policy_version TEXT, head_sha TEXT, base_sha TEXT,"
            " evidence TEXT, created_at TEXT)")
        gate = type("G", (), {})()
        gate.L = type("L", (), {"conn": conn})()
        return gate, conn

    def test_record_decision_stores_norm_and_raw(self):
        gate, conn = self._gate_with_conn()
        mr = {"merge_request_id": "mr1", "task_id": "t1",
              "head_sha": "head|e69de29", "target_base_sha": "base|fp"}
        merge_gate.MergeGate._record_decision(
            gate, mr, "s0_failed", "critical", {"output_tail": "x"})
        row = conn.execute("SELECT * FROM merge_decisions").fetchone()
        self.assertEqual(row["head_sha"], "head")
        self.assertEqual(row["base_sha"], "base")
        ev = __import__("json").loads(row["evidence"])
        self.assertEqual(ev["head_sha_raw"], "head|e69de29")
        self.assertEqual(ev["base_sha_raw"], "base|fp")

    def test_decision_record_normalized(self):
        gate, _ = self._gate_with_conn()
        mr = {"merge_request_id": "mr1",
              "head_sha": "head|e69de29", "target_branch": "main",
              "target_base_sha": "base|fp",
              "attempt_id": "a1"}
        gate._gate_statuses = lambda mr: {}
        rec = merge_gate.MergeGate._decision_record(gate, mr, "tok8", "u", "t")
        self.assertEqual(rec["head_sha"], "head")
        self.assertEqual(rec["head_sha_raw"], "head|e69de29")

    def test_head_current_norm(self):
        gate = type("G", (), {})()
        gate.L = type("L", (), {"get_attempt": lambda self, aid: {
            "attempt_id": aid, "session_key": ""}})()
        mr = {"attempt_id": "a1"}
        gate.get_attempt = lambda aid: {"attempt_id": aid, "session_key": ""}
        gate._contract_host = lambda mr: ""
        gate._live_head = lambda att, host: "head|e69de29"
        mr2 = dict(mr, head_sha="head|e69de29")
        self.assertTrue(merge_gate.MergeGate._head_current(gate, mr2))
        # 一侧缺指纹段（纯 sha）不误判漂移
        mr3 = dict(mr, head_sha="head")
        self.assertTrue(merge_gate.MergeGate._head_current(gate, mr3))
        # commit 真变了 → 判漂移
        gate._live_head = lambda att, host: "other|e69de29"
        self.assertFalse(merge_gate.MergeGate._head_current(gate, mr2))
        # 同 commit、工作区指纹变了 → 也判漂移（全串比对）
        gate._live_head = lambda att, host: "head|CHANGED"
        self.assertFalse(merge_gate.MergeGate._head_current(gate, mr2))

    def test_manifest_norm(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE deploy_manifests (manifest_id TEXT, repo TEXT,"
            " release_id TEXT, commit_sha TEXT, target TEXT,"
            " health_status TEXT, previous_sha TEXT, created_at TEXT)")
        gate = type("G", (), {})()
        gate.L = type("L", (), {"conn": conn})()
        merge_gate.MergeGate._record_manifest(
            gate, "/r", "rel1", "head|e69de29", "main", "prev")
        row = conn.execute("SELECT * FROM deploy_manifests").fetchone()
        self.assertEqual(row["commit_sha"], "head")


if __name__ == "__main__":
    unittest.main()
