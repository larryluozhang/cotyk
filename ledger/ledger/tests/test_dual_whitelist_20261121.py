"""FIX-DUAL-WHITELIST 验收：会话终止码双白名单收敛为单一来源。

回归背景（2026-11-21 剥洋葱实锤）：session_allocator.ensure_session 与
session_repository.reserve 各持一份终止码→创建理由映射，两份不一致导致
巡逻/运维合理终止码（patrol_break_loop/patrol_gc_stale/STALE_RECALL_20261120）
清绑定后新会话被 NO_AUTHORIZED_CREATE_REASON / SESSION_CONFLICT 连环拦截。

修复：单一来源收敛到 session_policy.TERMINAL_REASON_TO_CREATE_REASON；
allocator 未知终止码放行+审计事件（不再 BLOCK）。

运行：python3 -m unittest ledger.tests.test_dual_whitelist_20261121 -q
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger
from ledger.session_allocator import SessionAllocator
from ledger.session_policy import (TERMINAL_REASON_TO_CREATE_REASON,
                                   OPERATOR_TERMINAL_REASONS, CreateReason)
from ledger.session_repository import SessionRepository

OPERATOR_CODES = ["patrol_break_loop", "patrol_gc_stale", "STALE_RECALL_20261120"]


class FakeBridge:
    """stub bridge：_create_session 返回固定会话 id，绕过真实桥。"""

    def _create_session(self, request):
        return "sess-fake-1"


def make_ledger(tmp: str) -> Ledger:
    return Ledger(str(Path(tmp) / "ledger.db"))


class DualWhitelistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.L = make_ledger(self.tmp)
        self.repo = SessionRepository(self.L)
        self.contract = json.dumps({"repo": "/tmp/repo", "prompt": "p",
                                    "backend": "codex", "host": "mac",
                                    "session_worktree": False})
        self.tid = self.L.create_task("dual-whitelist-task", self.contract)
        self.L.transition_task(self.tid, "pending", actor_type="human")

    def _attempt(self, tag: str):
        aid = self.L.create_attempt(self.tid, backend="codex",
                                    dispatch_id=f"{self.tid}:{tag}")
        return self.L.get_attempt(aid)

    def _released_previous(self, terminal_reason_code: str) -> dict:
        """直接插入一条 RELEASED 且带指定终止码的历史绑定。"""
        target = {"cli_adapter": "codex", "cli_major_version": "", "host_id": "mac",
                  "bridge_id": "", "session_store_namespace": "",
                  "workspace_identity": "/tmp/repo", "adapter_protocol_version": ""}
        from ledger.session_policy import canonical_json, target_fingerprint
        import hashlib
        import uuid
        from ledger.core import _now
        binding_id = uuid.uuid4().hex
        generation = 1
        request_hash = hashlib.sha256(canonical_json({
            "task_id": self.tid, "generation": generation,
            "resolved_target": target, "contract_hash": "",
        }).encode()).hexdigest()
        self.L.conn.execute(
            "INSERT INTO task_sessions (id,task_id,session_id,generation,state,backend,"
            "host_id,idempotency_key,create_reason_code,create_evidence_json,"
            "resolved_target_json,target_fingerprint,request_hash,created_for_attempt_id,"
            "create_dispatch_id,created_at,updated_at,terminal_reason_code,released_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (binding_id, self.tid, "sess-old", generation, "RELEASED", "codex", "mac",
             f"{self.tid}:{generation}", "FIRST_SESSION", "{}",
             canonical_json(target), target_fingerprint(target), request_hash,
             None, None, _now(), _now(), terminal_reason_code, _now()))
        return self.repo.get(binding_id)

    def _allocator(self) -> SessionAllocator:
        return SessionAllocator(self.L, {"mac:codex": FakeBridge()},
                                scheduler_id="s1")

    def test_operator_codes_do_not_block_ensure_session(self):
        for code in OPERATOR_CODES:
            with self.subTest(code=code):
                self.setUp()
                self._released_previous(code)
                alloc = self._allocator()
                result = alloc.ensure_session(self.tid, self._attempt("a1"))
                self.assertEqual(result.decision.value, "CREATE", result.reason_code)
                self.assertNotEqual(result.reason_code, "NO_AUTHORIZED_CREATE_REASON")
                self.assertNotEqual(result.decision.value, "BLOCK")

    def test_unknown_terminal_code_passes_with_audit_event(self):
        previous = self._released_previous("SOME_FUTURE_UNMAPPED_CODE")
        alloc = self._allocator()
        result = alloc.ensure_session(self.tid, self._attempt("a1"))
        self.assertEqual(result.decision.value, "CREATE")
        events = self.L.conn.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=?"
            " AND event_type='session.create_reason_audited'",
            (previous["id"],)).fetchall()
        self.assertEqual(len(events), 1)
        payload = json.loads(events[0]["payload_json"])
        self.assertEqual(payload["previous_terminal_reason"], "SOME_FUTURE_UNMAPPED_CODE")
        self.assertEqual(payload["granted_create_reason"], "ROUTE_ROTATION")

    def test_allocator_and_repository_reference_single_source(self):
        import ledger.session_allocator as allocator_mod
        import ledger.session_repository as repository_mod
        import ledger.session_policy as policy_mod
        self.assertIs(getattr(allocator_mod, "TERMINAL_REASON_TO_CREATE_REASON", None),
                      policy_mod.TERMINAL_REASON_TO_CREATE_REASON)
        self.assertIs(getattr(repository_mod, "TERMINAL_REASON_TO_CREATE_REASON", None),
                      policy_mod.TERMINAL_REASON_TO_CREATE_REASON)
        # repository.reserve 对运维码接受 ROUTE_ROTATION（走同一份映射）
        self.assertEqual(TERMINAL_REASON_TO_CREATE_REASON["patrol_break_loop"],
                         CreateReason.ROUTE_ROTATION)

    def test_repository_accepts_operator_codes_with_route_rotation(self):
        for code in OPERATOR_CODES:
            with self.subTest(code=code):
                self.setUp()
                self._released_previous(code)
                task = self.L.get_task(self.tid)
                attempt = self._attempt("a2")
                target = {"cli_adapter": "codex", "cli_major_version": "",
                          "host_id": "mac", "bridge_id": "",
                          "session_store_namespace": "",
                          "workspace_identity": "/tmp/repo",
                          "adapter_protocol_version": ""}
                binding, reserved = self.repo.reserve(
                    task, attempt, target, CreateReason.ROUTE_ROTATION,
                    {"previous_binding_id": "x"})
                self.assertTrue(reserved)
                self.assertEqual(binding["create_reason_code"],
                                 CreateReason.ROUTE_ROTATION.value)


if __name__ == "__main__":
    unittest.main()
