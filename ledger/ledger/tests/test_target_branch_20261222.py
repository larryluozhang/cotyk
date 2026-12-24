"""目标分支解析与空交付归责回归测试（2026-12-22）。

背景事故（MR `2c9f9572` / `c519d3be`，任务 e27b4454 / 102ff25e）：
- 派单层 `dispatch_plan_wrap.py` 把缺省 `branch_base` 写死 "main"，而
  `unwalled-api` 默认分支是 `che`、`skill-library` 是 `master`；
- `merge_gate._run_candidate_pipeline` 拿不存在的 ref 跑
  `git rev-list --count main..<branch>`，返回 128（rc≠0），
  `if rc0 != 0 or ahead == "0"` 把它当成「分支无新提交」→
  `blocked: empty_delivery`，两份真交付被误杀；
- `merge_conflict` 重验第一步 `git fetch origin main` 同样失败即
  `continue`，MR 永不自愈，只能人工解封。

本文件锁定修复后的四条纪律：
1. 合同声明优先；
2. 合同声明的分支**确认不存在**才按远端默认分支纠正（`healed`）；
3. 探测不可用时沿用合同声明值，不猜 main、也不因探测失败否定合同；
4. `merge_gate` 把 rev-list 命令失败（`rev_list_failed`）与真空交付
   （`empty_delivery`）分开归责，且目标分支纠正后按纠正值合并。

运行：cd task-ledger && python3 -m pytest ledger/tests/test_target_branch_20261222.py -q
"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

from ledger import Ledger                                        # noqa: E402
from ledger.merge_gate import MergeGate                          # noqa: E402
from ledger.target_branch import (contract_target_branch,        # noqa: E402
                                 resolve_target_branch)
from ledger.target_branch import _parse_symref as parse_symref_for_test  # noqa: E402

# ls-remote --symref 的真实输出形状
SYMREF_CHE = ("ref: refs/heads/che\tHEAD\n"
              "06b8c92af40b56b09a8c7e6cc3ee2c316a43d82c\tHEAD\n")


def _ssh_factory(symref_out, existing_refs):
    """造一个假 ssh：HEAD 符号引用 + 指定分支是否存在。"""
    def ssh(host, cmd):
        if "ls-remote" not in cmd:
            return 0, ""
        out = symref_out if "--symref" in cmd else ""
        for ref in existing_refs:
            if f"refs/heads/{ref}" in cmd:
                out += f"deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\trefs/heads/{ref}\n"
        return 0, out
    return ssh


class TargetBranchResolveTest(unittest.TestCase):
    def test_contract_declared_and_exists_wins(self):
        ssh = _ssh_factory(SYMREF_CHE, {"che", "main"})
        branch, source = resolve_target_branch(ssh, "h", "/r",
                                                {"target_branch": "main"})
        self.assertEqual((branch, source), ("main", "contract"))

    def test_declared_missing_heals_to_default(self):
        """事故形态：合同说 main，仓库只有 che → 纠正为 che。"""
        ssh = _ssh_factory(SYMREF_CHE, {"che"})
        branch, source = resolve_target_branch(ssh, "h", "/r",
                                                {"branch_base": "main"})
        self.assertEqual((branch, source), ("che", "healed"))

    def test_no_declaration_detects_default(self):
        ssh = _ssh_factory(SYMREF_CHE, {"che"})
        branch, source = resolve_target_branch(ssh, "h", "/r", {})
        self.assertEqual((branch, source), ("che", "detected"))

    def test_probe_unavailable_keeps_declared(self):
        """探测不可用（目录不在/ssh 不通）→ 沿用合同声明值，绝不猜 main。"""
        def ssh(host, cmd):
            return 1, "ssh: connect to host h port 22: Connection refused"
        branch, source = resolve_target_branch(ssh, "h", "/r",
                                                {"branch_base": "che"})
        self.assertEqual((branch, source), ("che", "contract"))

    def test_nothing_known_returns_empty(self):
        """既无声明又探测不到 → 空串（调用方必须显式转人工）。"""
        def ssh(host, cmd):
            return 1, ""
        self.assertEqual(resolve_target_branch(ssh, "h", "/r", {}), ("", ""))

    def test_never_falls_back_to_main(self):
        """任何时候都不许凭空出现 main（事故根因）。"""
        def ssh(host, cmd):
            return 1, ""
        for contract in ({}, {"branch_base": ""}, {"target_branch": ""}):
            branch, _ = resolve_target_branch(ssh, "h", "/r", contract)
            self.assertEqual(branch, "", contract)

    def test_contract_target_branch_precedence(self):
        self.assertEqual(contract_target_branch(
            {"target_branch": "che", "branch_base": "main"}), "che")
        self.assertEqual(contract_target_branch({"branch_base": "master"}),
                         "master")
        self.assertEqual(contract_target_branch({}), "")

    def test_parse_symref(self):
        self.assertEqual(parse_symref_for_test(SYMREF_CHE), "che")
        self.assertEqual(parse_symref_for_test(""), "")


class _FakeBridge:
    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "bridge/test", "ws_id": "w1",
                "base": "shaBASE"}


def _make_mr(L, contract, head="shaHEAD"):
    t = L.create_task("T", json.dumps(contract))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="d")
    L.transition_task(t, "running", actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " workspace_id='w1', status='completed', version=3"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="d")
    L.transition_task(t, "awaiting_merge", actor_type="d")
    mr = "mr" + "0" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, head, contract.get("target_branch", "main"), "shaBASE",
         "sha256:x", "approved", "2026-01-01T00:00:00+00:00",
         "2026-01-01T00:00:00+00:00"))
    return t, aid, mr


class MergeGateEmptyDeliveryTest(unittest.TestCase):
    """merge_gate 侧：rev-list 失败不得再判 empty_delivery。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tb-test-"))
        self.L = Ledger(self.tmp / "ledger.db")
        self.notes = []
        self.cmds = []

    def tearDown(self):
        self.L.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _gate(self, ssh):
        return MergeGate(self.L, notify=lambda m: self.notes.append(m),
                         ssh=ssh, bridges={"h": _FakeBridge()},
                         now=lambda: time.time())

    def _contract(self, **kw):
        base = {"repo": "/r", "host": "h", "prompt": "p",
                "branch_base": "main", "allowed_paths": ["./"]}
        base.update(kw)
        return base

    def test_rev_list_failure_is_not_empty_delivery(self):
        """事故复刻：target=main 不存在 → 纠正为 che 后仍失败 → rev_list_failed。"""
        def ssh(host, cmd):
            self.cmds.append(cmd)
            if "ls-remote --symref" in cmd:
                return 0, SYMREF_CHE
            if "git rev-list --count" in cmd:
                return 128, "fatal: bad revision 'che..bridge/test'"
            return 0, ""
        t, aid, mr = _make_mr(self.L, self._contract())
        self._gate(ssh)._run_candidate_pipeline(
            self.L.conn.execute("SELECT * FROM merge_requests").fetchone())
        task = self.L.get_task(t)
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["blocked_reason"], "rev_list_failed",
                         "命令失败必须与空交付分开归责")
        self.assertIn("不是空交付", "".join(self.notes))

    def test_real_empty_delivery_still_blocks(self):
        """真 ahead=0 仍然要拦（原防护不能松）。"""
        def ssh(host, cmd):
            self.cmds.append(cmd)
            if "ls-remote --symref" in cmd:
                return 0, SYMREF_CHE
            if "git rev-list --count" in cmd:
                return 0, "0\n"
            return 0, ""
        t, aid, mr = _make_mr(self.L, self._contract())
        self._gate(ssh)._run_candidate_pipeline(
            self.L.conn.execute("SELECT * FROM merge_requests").fetchone())
        task = self.L.get_task(t)
        self.assertEqual(task["blocked_reason"], "empty_delivery")

    def test_target_branch_healed_and_persisted(self):
        """合同写 main、仓库只有 che → MR 行纠正为 che，并按 che 计数。"""
        seen_rev_list = []

        def ssh(host, cmd):
            self.cmds.append(cmd)
            if "ls-remote --symref" in cmd:
                return 0, SYMREF_CHE
            if "git rev-list --count" in cmd:
                seen_rev_list.append(cmd)
                return 0, "2\n"
            if "git push origin" in cmd:
                return 0, ""
            if "worktree add" in cmd:
                return 0, ""
            return 0, ""
        t, aid, mr = _make_mr(self.L, self._contract())
        self._gate(ssh)._run_candidate_pipeline(
            self.L.conn.execute("SELECT * FROM merge_requests").fetchone())
        row = self.L.conn.execute(
            "SELECT target_branch FROM merge_requests").fetchone()
        self.assertEqual(row["target_branch"], "che")
        self.assertTrue(any("che..bridge/test" in c for c in seen_rev_list),
                        seen_rev_list)
        self.assertIn("目标分支纠偏", "".join(self.notes))
        ev = self.L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='merge_target_branch_healed'"
        ).fetchone()
        self.assertIsNotNone(ev, "纠偏必须留审计事件")
        # 合同必须同步回写：G1 等门禁独立读合同拿 branch_base，只改 MR 行
        # 会让它们继续按 origin/main 取基线并 error（2026-12-22 实证）。
        contract = json.loads(self.L.get_task(t)["contract"])
        self.assertEqual(contract["branch_base"], "che",
                         "纠偏必须同步写回任务合同，否则门禁仍按旧分支取基线")


if __name__ == "__main__":
    unittest.main()
