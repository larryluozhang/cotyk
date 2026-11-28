"""AUTO-4 Shadow Mode + canary 自动合并测试。

覆盖（任务红线四项）：
1. 影子决策记录（would_auto_merge + 只记账不动状态）；
2. canary 计数上限（每 repo 每日 5）+ 并发上限（每 repo 1 在途）；
3. post-merge 检查失败 → 自动 revert + 关闸 + 审计；
4. 放量门禁判定（<20 单 / 有证明错 → 拒绝开 canary）。
另覆盖红线：canary_tiers 外的 tier（默认 standard 及以上）永远不被
canary/shadow 视为可自动合并。

STD-CANARY 增量（tier 扩到 standard）：
5. blocking=false 且无 hits 的 standard → 自动合并（含影子样本记账）；
6. standard 有 hits / blocking=true → 不自动，转人工，影子口径一致；
7. critical 永不自动 + canary_tiers 显式拒绝 critical/high + 配置被
   手改时 fail-closed 解析；
8. canary_tiers 变更审计 + 回滚 low 全路径；
9. post-merge 失败熔断（revert + 关闸）对 standard 同样生效。

运行：cd task-ledger && PYTHONPATH=. python3 -m unittest ledger.tests.test_auto_merge -v
"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.auto_merge import (AutoMergeController, ensure_auto_merge_schema,  # noqa
                               get_canary_tiers, get_config,
                               inbox_auto_merge_cards,
                               record_audit, set_canary, set_canary_tiers,
                               shadow_gate_status)
from ledger.merge_gate import MergeGate  # noqa


class FakeBridge:
    def get_worktree(self, sid):
        return {"path": "/wt", "branch": "bridge/test", "ws_id": "w1",
                "base": "shaBASE"}


class AutoMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="automerge-test-"))
        self.L = Ledger(self.tmp / "ledger.db")
        self.notes = []
        self.cmds = []
        self._name_status = ""
        self.gate = MergeGate(
            self.L, None, notify=lambda x: self.notes.append(x),
            ssh=self._ssh, bridges={"h": FakeBridge()},
            now=lambda: time.time())
        self.ctrl = AutoMergeController(self.gate)

    def tearDown(self):
        self.L.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 基建 ----------
    def _ssh(self, host, cmd):
        self.cmds.append(cmd)
        if "diff --name-status" in cmd and self._name_status:
            return 0, self._name_status + "\n"
        if "merge-base --is-ancestor" in cmd:
            return 0, ""
        # FIX-23c：合并前基线校验（rev-parse {target} origin/{target}）
        # 与自动 merge origin/{target} 重试——视为已对齐，不引入漂移
        if "git rev-parse main origin/main" in cmd:
            return 0, "shaBASE\nshaBASE\n"
        if "git merge --ff-only origin/main" in cmd:
            return 0, "Already up to date."
        return 0, ""

    def _mr(self, repo="/r", tier_ssh=None, prefix="mr", status="open",
            g0="passed", g1="passed", blocked=False, g0_command=None):
        """造一个 open MR + G0/G1 验收记录；tier 由 ssh fake 的
        --name-status 输出决定（默认空 diff → low）。"""
        contract = {"repo": repo, "prompt": "p", "host": "h",
                    "target_branch": "main"}
        if g0_command:
            contract["g0_command"] = g0_command
        t = self.L.create_task("T", json.dumps(contract), force_dup=True)
        self.L.transition_task(t, "pending", actor_type="planner")
        aid = self.L.create_attempt(t, dispatch_id=f"{t}:a1")
        for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
            self.L.transition_task(t, st, actor_type="d")
        self.L.conn.execute(
            "UPDATE attempts SET session_key='s1', host_id='h',"
            " workspace_id='w1', status='completed', version=3"
            " WHERE attempt_id=?", (aid,))
        for gate, st in (("G0", g0), ("G1", g1)):
            self.L.record_validation(
                attempt_id=aid, gate=gate, status=st,
                subject_sha="shaHEAD", evaluator_type="script",
                idempotency_key=f"{aid}:{gate}:1")
        if blocked:
            self.L.record_validation(
                attempt_id=aid, gate="G2", status="failed",
                subject_sha="shaHEAD", evaluator_type="agent",
                idempotency_key=f"{aid}:G2:1")
        self._name_status = tier_ssh or ""
        mr_id = f"{prefix}" + "0" * (30 - len(prefix))
        self.L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr_id, t, aid, "shaHEAD", "main", "shaBASE", "sha256:x",
             status, "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"))
        return mr_id, t

    def _decisions(self, mr_id):
        return [r["decision"] for r in self.L.conn.execute(
            "SELECT decision FROM merge_decisions WHERE merge_request_id=?",
            (mr_id,))]

    def _evidence(self, mr_id, decision):
        r = self.L.conn.execute(
            "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=? ORDER BY created_at DESC LIMIT 1",
            (mr_id, decision)).fetchone()
        return json.loads(r["evidence"])

    # ---------- 1) 影子决策 ----------
    def test_shadow_decision_recorded_and_no_merge(self):
        mr_id, t = self._mr()
        self.ctrl.tick()
        self.assertIn("shadow_decision", self._decisions(mr_id))
        ev = self._evidence(mr_id, "shadow_decision")
        self.assertTrue(ev["would_auto_merge"])
        self.assertEqual(ev["tier"], "low")
        self.assertEqual(ev["repo"], "/r")
        # 只记账：MR 仍 open，任务仍 awaiting_merge，无合并命令
        row = self.L.conn.execute("SELECT status FROM merge_requests WHERE"
                                  " merge_request_id=?", (mr_id,)).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertEqual(self.L.get_task(t)["status"], "awaiting_merge")
        self.assertFalse([c for c in self.cmds if "merge --no-ff" in c])
        # 幂等：同 head 不重复记
        self.ctrl.tick()
        shadow_rows = self.L.conn.execute(
            "SELECT COUNT(*) c FROM merge_decisions WHERE"
            " merge_request_id=? AND decision='shadow_decision'",
            (mr_id,)).fetchone()["c"]
        self.assertEqual(shadow_rows, 1)

    def test_shadow_low_but_gates_blocked(self):
        mr_id, _ = self._mr(g0="failed")
        self.ctrl.tick()
        ev = self._evidence(mr_id, "shadow_decision")
        self.assertFalse(ev["would_auto_merge"])
        self.assertIn("G0 未过", ev["reasons"])

    def test_standard_tier_no_shadow_no_canary(self):
        # 非 doc 文件 → standard tier；standard 永远人工（红线）
        mr_id, _ = self._mr(tier_ssh="M\tapp/main.py")
        self.ctrl.tick()
        self.assertNotIn("shadow_decision", self._decisions(mr_id))
        row = self.L.conn.execute("SELECT status FROM merge_requests WHERE"
                                  " merge_request_id=?", (mr_id,)).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertFalse([c for c in self.cmds if "merge --no-ff" in c])

    # ---------- 2) canary 计数上限 / 并发 ----------
    def _enable_canary(self):
        # 直改 runtime config 强制开启（放量门禁自身行为由第 4 组用例覆盖）
        from ledger.auto_merge import set_config
        set_config(self.L.conn, "canary_enabled", "1", "test-owner")

    def test_canary_auto_merges_low(self):
        mr_id, t = self._mr()
        self._enable_canary()
        self.ctrl.tick()
        self.assertIn("canary_auto_merge", self._decisions(mr_id))
        self.assertIn("post_merge_check", self._decisions(mr_id))
        row = self.L.conn.execute("SELECT status FROM merge_requests WHERE"
                                  " merge_request_id=?", (mr_id,)).fetchone()
        self.assertEqual(row["status"], "merged")
        self.assertEqual(self.L.get_task(t)["status"], "merged")
        self.assertTrue(any("push origin main" in c for c in self.cmds))
        ev = self._evidence(mr_id, "post_merge_check")
        self.assertEqual(ev["result"], "pass")

    def test_canary_daily_cap(self):
        self._enable_canary()
        # 预填当日计数到上限 5
        self.L.conn.execute(
            "INSERT INTO canary_daily_counters (repo, day, merged_count)"
            " VALUES ('/r', date('now', '+8 hours'), 5)")
        mr_id, _ = self._mr()
        self.ctrl.tick()
        self.assertNotIn("canary_auto_merge", self._decisions(mr_id))
        row = self.L.conn.execute("SELECT status FROM merge_requests WHERE"
                                  " merge_request_id=?", (mr_id,)).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertTrue(any("今日 canary 上限" in n for n in self.notes))

    def test_canary_concurrent_limit(self):
        self._enable_canary()
        # 造两个同 repo 的 MR；第一个直接放 approved 在途（模拟管道中）
        mr1, _ = self._mr(prefix="mra")
        self.L.conn.execute(
            "UPDATE merge_requests SET status='approved',"
            " approved_by='canary:auto' WHERE merge_request_id=?", (mr1,))
        self.L.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES ('md-x',?,?,"
            "'canary_auto_merge','low','g1.5-v1.0','shaHEAD','shaBASE','{}',"
            "'2026-01-01T00:00:00+00:00')", (mr1,
             self.L.conn.execute("SELECT task_id FROM merge_requests WHERE"
                                 " merge_request_id=?",
                                 (mr1,)).fetchone()["task_id"]))
        mr2, _ = self._mr(prefix="mrb")
        self.ctrl.tick()
        row = self.L.conn.execute("SELECT status FROM merge_requests WHERE"
                                  " merge_request_id=?", (mr2,)).fetchone()
        self.assertEqual(row["status"], "open")   # 在途 1 个 → 第二个不动

    # ---------- 3) post-merge 失败 → revert + 关闸 ----------
    def test_post_merge_failure_reverts_and_closes_gate(self):
        contract = {"repo": "/r", "prompt": "p", "host": "h",
                    "target_branch": "main", "g0_command": "py_compile x"}
        t = self.L.create_task("T", json.dumps(contract), force_dup=True)
        self.L.transition_task(t, "pending", actor_type="planner")
        aid = self.L.create_attempt(t, dispatch_id=f"{t}:a1")
        for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
            self.L.transition_task(t, st, actor_type="d")
        self.L.conn.execute(
            "UPDATE attempts SET session_key='s1', host_id='h',"
            " workspace_id='w1', status='completed', version=3"
            " WHERE attempt_id=?", (aid,))
        for gate in ("G0", "G1"):
            self.L.record_validation(
                attempt_id=aid, gate=gate, status="passed",
                subject_sha="shaHEAD", evaluator_type="script",
                idempotency_key=f"{aid}:{gate}:1")
        mr_id = "mr" + "0" * 28
        self.L.conn.execute(
            "INSERT INTO merge_requests (merge_request_id, task_id,"
            " attempt_id, head_sha, target_branch, target_base_sha,"
            " contract_hash, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mr_id, t, aid, "shaHEAD", "main", "shaBASE", "sha256:x",
             "open", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"))
        self._enable_canary()

        calls = []
        def ssh(host, cmd):
            calls.append(cmd)
            # post-merge 阶段 worktree 挂在 target=main 上 → g0 失败；
            # S0 阶段挂在 candidate 分支上 → 通过
            if "worktree add --detach /tmp/cand-" in cmd and \
                    " main " in cmd.replace(" main;", " main "):
                return 1, "SyntaxError: main broken"
            if "merge-base --is-ancestor" in cmd:
                return 0, ""
            # FIX-23c：基线校验视为已对齐，不引入漂移
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        self.gate.ssh = ssh
        self.ctrl.tick()
        self.assertIn("post_merge_check", self._decisions(mr_id))
        self.assertEqual(self._evidence(mr_id, "post_merge_check")["result"],
                         "fail")
        self.assertIn("canary_revert", self._decisions(mr_id))
        ev = self._evidence(mr_id, "canary_revert")
        self.assertTrue(ev["reverted"] and ev["pushed"])
        self.assertTrue(any("git revert --no-edit -m 1" in c for c in calls))
        # 关闸：开关归零 + 审计
        self.assertEqual(get_config(self.L.conn, "canary_enabled"), "0")
        actions = [r["action"] for r in self.L.conn.execute(
            "SELECT action FROM auto_merge_audit")]
        self.assertIn("canary_disabled", actions)
        self.assertTrue(any("自动 revert" in n and "关闸" in n
                            for n in self.notes))

    # ---------- 4) 放量门禁 ----------
    def test_shadow_gate_blocks_canary_enable(self):
        ok, msg = set_canary(self.L.conn, True, "owner")
        self.assertFalse(ok)
        self.assertIn("未达标", msg)
        self.assertEqual(get_config(self.L.conn, "canary_enabled"), "0")
        actions = [r["action"] for r in self.L.conn.execute(
            "SELECT action FROM auto_merge_audit")]
        self.assertIn("canary_enable_rejected", actions)

    def test_shadow_gate_opens_after_20_clean(self):
        # 造 20 个 would_auto_merge=true 的影子决策（直接落库模拟历史）
        for i in range(20):
            self.L.conn.execute(
                "INSERT INTO merge_decisions (decision_id, merge_request_id,"
                " task_id, decision, tier, policy_version, head_sha,"
                " base_sha, evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"md-s{i}", f"mr{i:030d}", f"t{i}", "shadow_decision",
                 "low", "g1.5-v1.0", "h", "b",
                 json.dumps({"would_auto_merge": True,
                             "head_sha": f"h{i}", "repo": "/r"}),
                 "2026-01-01T00:00:00+00:00"))
        st = shadow_gate_status(self.L.conn)
        self.assertEqual(st["shadow_true_count"], 20)
        self.assertTrue(st["eligible"])
        ok, _ = set_canary(self.L.conn, True, "owner")
        self.assertTrue(ok)
        self.assertEqual(get_config(self.L.conn, "canary_enabled"), "1")

    def test_shadow_gate_blocked_by_proven_wrong(self):
        # 20 单但其中 1 单事后 s0_failed（影子决策被证明错）
        for i in range(20):
            self.L.conn.execute(
                "INSERT INTO merge_decisions (decision_id, merge_request_id,"
                " task_id, decision, tier, policy_version, head_sha,"
                " base_sha, evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"md-s{i}", f"mr{i:030d}", f"t{i}", "shadow_decision",
                 "low", "g1.5-v1.0", "h", "b",
                 json.dumps({"would_auto_merge": True,
                             "head_sha": f"h{i}", "repo": "/r"}),
                 "2026-01-01T00:00:00+00:00"))
        self.L.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES ('md-bad','mr000000000000000000"
            "000000000000','t0','s0_failed','low','g1.5-v1.0','h','b','{}',"
            "'2026-01-01T00:00:00+00:00')")
        st = shadow_gate_status(self.L.conn)
        self.assertFalse(st["eligible"])
        self.assertEqual(st["wrong_count"], 1)
        ok, _ = set_canary(self.L.conn, True, "owner")
        self.assertFalse(ok)

    # ---------- inbox 卡 ----------
    def test_inbox_cards(self):
        mr_id, _ = self._mr()
        self.ctrl.tick()          # 记一笔 shadow
        cards = inbox_auto_merge_cards(self.L.conn)
        kinds = [c["kind"] for c in cards]
        self.assertIn("shadow_progress", kinds)
        prog = next(c for c in cards if c["kind"] == "shadow_progress")
        self.assertEqual(prog["shadow_true_count"], 1)
        self.assertFalse(prog["eligible"])
        record_audit(self.L.conn, "canary_disabled", "test", {})
        cards = inbox_auto_merge_cards(self.L.conn)
        self.assertIn("auto_merge_audit",
                      [c["kind"] for c in cards])

    # ---------- 5) STD-CANARY：tier 扩到 standard ----------
    def _expand_tiers(self, tiers="low,standard"):
        ok, msg = set_canary_tiers(self.L.conn, tiers, "test-owner")
        self.assertTrue(ok, msg)

    def _audit_actions(self):
        return [r["action"] for r in self.L.conn.execute(
            "SELECT action FROM auto_merge_audit")]

    def _mr_status(self, mr_id):
        return self.L.conn.execute(
            "SELECT status FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()["status"]

    def _decision_tier(self, mr_id, decision):
        return self.L.conn.execute(
            "SELECT tier FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=? ORDER BY created_at DESC LIMIT 1",
            (mr_id, decision)).fetchone()["tier"]

    def test_standard_blocking_false_auto_merges_when_tiers_expanded(self):
        # 端到端（临时库）：G1.5 blocking=false 且无 hits 的 standard MR
        # → tick 后自动 merged；影子样本同步记账（回填样本饥饿）
        mr_id, t = self._mr(tier_ssh="M\tapp/main.py")
        self._expand_tiers()
        self._enable_canary()
        self.ctrl.tick()
        self.assertIn("canary_auto_merge", self._decisions(mr_id))
        self.assertIn("post_merge_check", self._decisions(mr_id))
        self.assertEqual(self._mr_status(mr_id), "merged")
        self.assertEqual(self.L.get_task(t)["status"], "merged")
        self.assertTrue(any("push origin main" in c for c in self.cmds))
        # 决策记录带真实 tier，standard 口径可查可统计
        self.assertEqual(self._decision_tier(mr_id, "canary_auto_merge"),
                         "standard")
        self.assertEqual(self._decision_tier(mr_id, "post_merge_check"),
                         "standard")
        # 影子样本：standard 也记账，且口径与 canary 一致（无 hits → 会批）
        self.assertIn("shadow_decision", self._decisions(mr_id))
        ev = self._evidence(mr_id, "shadow_decision")
        self.assertEqual(ev["tier"], "standard")
        self.assertTrue(ev["would_auto_merge"])

    def test_standard_with_hits_stays_manual(self):
        # 有 hits 的 standard（未来分析器可能出现 medium 级 hit）→ 不自动，
        # 转人工；影子 would_auto_merge 口径同步记 false（样本诚实）
        mr_id, _ = self._mr(tier_ssh="M\tapp/main.py")
        self._expand_tiers()
        self._enable_canary()
        crafted = {"tier": "standard", "blocking": False,
                   "hits": [{"check": "network_egress",
                             "severity": "medium",
                             "detail": "future-severity-hit"}],
                   "passed": ["path_scope"]}
        with mock.patch.object(self.ctrl, "_report_of",
                               return_value=crafted):
            self.ctrl.tick()
        self.assertNotIn("canary_auto_merge", self._decisions(mr_id))
        self.assertEqual(self._mr_status(mr_id), "open")
        self.assertTrue(any("转人工" in n for n in self.notes))
        self.assertFalse(any("merge --no-ff" in c for c in self.cmds))
        ev = self._evidence(mr_id, "shadow_decision")
        self.assertFalse(ev["would_auto_merge"])
        self.assertIn("G1.5 未净（blocking/hits）", ev["reasons"])

    def test_standard_blocking_true_stays_manual(self):
        # blocking=true 的 standard → 不自动（g15 二次审批链路不被旁路）
        mr_id, _ = self._mr(tier_ssh="M\tapp/main.py")
        self._expand_tiers()
        self._enable_canary()
        crafted = {"tier": "standard", "blocking": True,
                   "hits": [{"check": "x", "severity": "high",
                             "detail": "d"}],
                   "passed": []}
        with mock.patch.object(self.ctrl, "_report_of",
                               return_value=crafted):
            self.ctrl.tick()
        self.assertNotIn("canary_auto_merge", self._decisions(mr_id))
        self.assertEqual(self._mr_status(mr_id), "open")
        # MR 保持 open 等人工审批，未产生 g15 二次批准卡链路副作用
        self.assertNotIn("g15_manual_override", self._decisions(mr_id))
        row = self.L.conn.execute(
            "SELECT g15_status FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        self.assertIsNone(row["g15_status"])

    def test_critical_never_auto_even_when_tiers_expanded(self):
        # 红线：critical 永远人工，扩 tiers 也不自动、不合影
        mr_id, _ = self._mr(tier_ssh="M\tledger/core.py")
        self._expand_tiers()
        self._enable_canary()
        self.ctrl.tick()
        self.assertNotIn("canary_auto_merge", self._decisions(mr_id))
        self.assertNotIn("shadow_decision", self._decisions(mr_id))
        self.assertEqual(self._mr_status(mr_id), "open")
        self.assertTrue(any("永远人工" in n for n in self.notes))
        self.assertFalse(any("merge --no-ff" in c for c in self.cmds))

    def test_canary_tiers_rejects_critical_high_and_tamper_fail_closed(self):
        # 配置层红线：critical/high 显式拒绝写入 canary_tiers
        self._expand_tiers()
        ok, msg = set_canary_tiers(self.L.conn, "low,critical", "test-owner")
        self.assertFalse(ok)
        self.assertIn("永远人工", msg)
        self.assertIn("canary_tiers_rejected", self._audit_actions())
        self.assertEqual(get_canary_tiers(self.L.conn), ["low", "standard"])
        ok, _ = set_canary_tiers(self.L.conn, "standard,high", "test-owner")
        self.assertFalse(ok)
        self.assertEqual(get_canary_tiers(self.L.conn), ["low", "standard"])
        # 手改写库（绕过 setter）也 fail-closed：解析层剔除非法 tier
        from ledger.auto_merge import set_config
        set_config(self.L.conn, "canary_tiers", "low,critical", "tamper")
        self.assertEqual(get_canary_tiers(self.L.conn), ["low"])

    def test_canary_tiers_audit_trail_and_rollback_full_path(self):
        # 变更审计：old/new 落审计表
        ok, msg = set_canary_tiers(self.L.conn, "low,standard", "test-owner")
        self.assertTrue(ok)
        self.assertEqual(get_canary_tiers(self.L.conn), ["low", "standard"])
        audit = [json.loads(r["detail"]) for r in self.L.conn.execute(
            "SELECT detail FROM auto_merge_audit WHERE"
            " action='canary_tiers_changed'")]
        self.assertEqual(audit[-1], {"old": "low", "new": "low,standard"})
        # 生效：standard 自动合并
        mr_id, t = self._mr(tier_ssh="M\tapp/main.py")
        self._enable_canary()
        self.ctrl.tick()
        self.assertEqual(self._mr_status(mr_id), "merged")
        # 回滚 low：审计 + standard 立即不再自动/不合影，low 不受影响
        ok, _ = set_canary_tiers(self.L.conn, "low", "test-owner")
        self.assertTrue(ok)
        audit = [json.loads(r["detail"]) for r in self.L.conn.execute(
            "SELECT detail FROM auto_merge_audit WHERE"
            " action='canary_tiers_changed'")]
        self.assertEqual(audit[-1], {"old": "low,standard", "new": "low"})
        baseline = len(self.cmds)     # 只看回滚后的新命令（cmds 跨阶段累计）
        mr2, _ = self._mr(tier_ssh="M\tapp/main.py", prefix="mrs")
        self.ctrl.tick()
        self.assertEqual(self._mr_status(mr2), "open")
        self.assertNotIn("shadow_decision", self._decisions(mr2))
        self.assertNotIn("canary_auto_merge", self._decisions(mr2))
        self.assertFalse(any("merge --no-ff" in c for c in self.cmds[baseline:]))
        # low 回归：仍自动
        mr3, _ = self._mr(prefix="mrl")
        self.ctrl.tick()
        self.assertEqual(self._mr_status(mr3), "merged")

    def test_standard_post_merge_failure_reverts_and_closes_gate(self):
        # 熔断器口径：post-merge 检查失败 → revert + 自动关闸，
        # 对 standard 自动合并与 low 完全一致
        mr_id, _ = self._mr(tier_ssh="M\tapp/main.py",
                            g0_command="py_compile x")
        self._expand_tiers()
        self._enable_canary()

        calls = []
        def ssh(host, cmd):
            calls.append(cmd)
            if "worktree add --detach /tmp/cand-" in cmd and \
                    " main " in cmd.replace(" main;", " main "):
                return 1, "SyntaxError: main broken"
            if "merge-base --is-ancestor" in cmd:
                return 0, ""
            # FIX-23c：基线校验视为已对齐，不引入漂移
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        self.gate.ssh = ssh
        self.ctrl.tick()
        self.assertIn("post_merge_check", self._decisions(mr_id))
        self.assertEqual(self._evidence(mr_id, "post_merge_check")["result"],
                         "fail")
        self.assertIn("canary_revert", self._decisions(mr_id))
        self.assertTrue(any("git revert --no-edit -m 1" in c for c in calls))
        self.assertEqual(get_config(self.L.conn, "canary_enabled"), "0")
        self.assertIn("canary_disabled", self._audit_actions())
        self.assertTrue(any("自动 revert" in n and "关闸" in n
                            for n in self.notes))


if __name__ == "__main__":
    unittest.main()
