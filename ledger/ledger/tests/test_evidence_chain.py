"""FIX-EVIDENCE-CHAIN 验收：changes_requested 强制三源证据链。

回归背景（2026-11-21 RC-07a 冤案实证）：巡逻员打回只查 MR 快照+refs，
未拉工人会话/交付报告就下"假返工"结论。现所有打回路径统一过
Ledger.request_changes，evidence 三源（worker/git/gate）缺一拒绝流转。

断言：
1. 三源齐全 → 放行，任务转 changes_requested；
2. 缺 worker_source → 拒绝（EvidenceChainError）；
3. --force 可过且事件 payload 标 forced:true；
4. evidence 快照落 events payload 可查回（含采集时刻）；
5. git_source：敏感路径 ls-tree 对账 + 非 git 目录记 NOT_AVAILABLE。

运行：python3 -m unittest ledger.tests.test_evidence_chain -q
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.evidence_chain import (
    EvidenceChainError,
    collect_evidence,
    collect_git_source,
    validate_evidence,
)


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


def mk_reviewing(L: Ledger) -> str:
    t = L.create_task("证据链验收", json.dumps({"gates": ["G0", "G1"]}))
    for st in ("pending", "dispatched", "running", "reviewing"):
        L.transition_task(t, st, actor_type="dispatcher")
    return t


class TestEvidenceChain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evidence-chain-")
        self.L = make_ledger(self.tmp)
        # 任务停在 running：create_attempt 要求非 reviewing/awaiting_merge，
        # 各测试按需自行转 reviewing
        t = self.L.create_task("证据链验收", json.dumps({"gates": ["G0", "G1"]}))
        for st in ("pending", "dispatched", "running"):
            self.L.transition_task(t, st, actor_type="dispatcher")
        self.task = t

    def to_reviewing(self):
        self.L.transition_task(self.task, "reviewing", actor_type="test")

    def tearDown(self):
        import os
        os.environ.pop("LEDGER_DELIVERY_REPORTS_DIR", None)
        self.L.close()

    # ---------- 源 1：git_source ----------
    def test_git_source_available_with_sensitive_paths(self):
        repo = Path(self.tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / "data").mkdir()
        (repo / "data" / "api.key").write_text("secret")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"],
                       check=True)
        src = collect_git_source(str(repo), ["data/*.key"])
        self.assertEqual(src["status"], "AVAILABLE")
        self.assertTrue(len(src["head_sha"]) == 40)
        self.assertEqual(src["sensitive_paths"][0]["hits"], ["data/api.key"])

    def test_git_source_not_available_outside_repo(self):
        src = collect_git_source(self.tmp)
        self.assertEqual(src["status"], "NOT_AVAILABLE")

    # ---------- 源 3：gate_source ----------
    def test_gate_source_unavailable_without_validations(self):
        src = collect_evidence(self.L, self.task,
                               repo_path=self.tmp)["gate_source"]
        self.assertEqual(src["status"], "NOT_AVAILABLE")

    def test_gate_source_from_validations(self):
        t = self.task
        aid = self.L.create_attempt(t, dispatch_id=f"{t}:a1")
        self.L.transition_attempt(aid, "launching", actor_type="test"); self.L.transition_attempt(aid, "running", actor_type="test"); self.L.transition_attempt(aid, "completed", actor_type="test")
        self.L.conn.execute(
            "INSERT INTO validations (validation_id, validation_run_id,"
            " attempt_id, gate, status, subject_sha, evaluator_type,"
            " idempotency_key, evidence_json, created_at)"
            " VALUES ('v1','r1',?,'G1','failed','abc','script','ik1',?,"
            " '2026-11-21T16:00:00+08:00')",
            (aid, json.dumps({"failure_class": "gate_fail",
                              "output_tail": "boom"})))
        src = collect_evidence(self.L, t, repo_path=self.tmp)["gate_source"]
        self.assertEqual(src["status"], "AVAILABLE")
        self.assertEqual(src["validations"][0]["gate"], "G1")
        self.assertEqual(src["validations"][0]["status"], "failed")

    # ---------- 校验与流转 ----------
    def _full_evidence(self) -> dict:
        return {
            "worker_source": {"status": "AVAILABLE", "collected_at": "t",
                              "delivery_report": {"path": "x", "turn": 1,
                                                  "content": "done"}},
            "git_source": {"status": "AVAILABLE", "head_sha": "a" * 40,
                           "sensitive_paths": [], "collected_at": "t"},
            "gate_source": {"status": "AVAILABLE", "validations": [],
                            "collected_at": "t"},
            "collected_at": "t",
        }

    def test_full_evidence_allows_changes_requested(self):
        self.to_reviewing()
        evidence = self._full_evidence()
        self.L.request_changes(self.task, "评审打回", evidence)
        self.assertEqual(self.L.get_task(self.task)["status"],
                         "changes_requested")

    def test_missing_worker_source_rejected(self):
        self.to_reviewing()
        evidence = self._full_evidence()
        evidence["worker_source"] = {"status": "NOT_AVAILABLE", "note": "无落盘"}
        with self.assertRaises(EvidenceChainError):
            self.L.request_changes(self.task, "评审打回", evidence)
        self.assertEqual(self.L.get_task(self.task)["status"], "reviewing")

    def test_force_bypasses_and_marks_forced(self):
        self.to_reviewing()
        evidence = self._full_evidence()
        evidence["gate_source"] = {"status": "NOT_AVAILABLE", "note": "无记录"}
        self.L.request_changes(self.task, "紧急打回", evidence, forced=True)
        self.assertEqual(self.L.get_task(self.task)["status"],
                         "changes_requested")
        ev = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? AND"
            " event_type='task.changes_requested'", (self.task,)).fetchone()
        payload = json.loads(ev["payload_json"])
        self.assertTrue(payload["forced"])

    def test_evidence_snapshot_queryable_from_events(self):
        self.to_reviewing()
        evidence = self._full_evidence()
        self.L.request_changes(self.task, "评审打回", evidence,
                               actor_type="human", actor_id="app")
        row = self.L.conn.execute(
            "SELECT payload_json, occurred_at, recorded_at FROM events"
            " WHERE aggregate_id=? AND event_type='task.changes_requested'",
            (self.task,)).fetchone()
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["reason"], "评审打回")
        self.assertIn("worker_source", payload["evidence"])
        self.assertIn("collected_at", payload["evidence"])
        self.assertEqual(payload["evidence"]["git_source"]["head_sha"],
                         "a" * 40)
        self.assertFalse(payload["forced"])

    def test_validate_rejects_non_dict(self):
        with self.assertRaises(EvidenceChainError):
            validate_evidence(None)
        with self.assertRaises(EvidenceChainError):
            validate_evidence({"worker_source": {"status": "AVAILABLE"},
                               "git_source": {}, "gate_source": {}})

    def test_collect_worker_source_no_dir(self):
        src = collect_evidence(self.L, self.task,
                               repo_path=self.tmp)["worker_source"]
        self.assertEqual(src["delivery_report"]["status"], "NOT_AVAILABLE")


if __name__ == "__main__":
    unittest.main()
