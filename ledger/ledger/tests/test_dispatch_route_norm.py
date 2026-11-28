"""FIX-ROUTE 回归：route 无冒号（裸 host 键）不再崩 tick。

病灶：_dispatch 对 route 做 split(":", 1)，runner.json bridges 键 "146"
（裸 host，指向 claude 桥）时只有一段 → ValueError → tick 每轮崩 →
merge_gate 永远执行不到。

验收：route="146"、"146:claude"、"mac:codex" 三种形态 _dispatch 不崩，
contract host/backend 规范化正确。
"""
from __future__ import annotations

import json
import unittest

from ledger import targets
from ledger.dispatch import Dispatcher
from ledger.tests.test_session_control_plane import (
    FakeBridge,
    SessionControlPlaneFixture,
)


class RouteNormPureTest(unittest.TestCase):
    def test_colon_route_passthrough(self):
        self.assertEqual(targets.route_host_backend("146:claude"),
                         ("146", "claude"))
        self.assertEqual(targets.route_host_backend("mac:codex"),
                         ("mac", "codex"))

    def test_bare_host_contract_backend_wins(self):
        self.assertEqual(targets.route_host_backend("146", {}, {"backend": "codex"}),
                         ("146", "codex"))

    def test_bare_host_bridge_backend_fallback(self):
        class B:
            backend = "kimi"
        self.assertEqual(targets.route_host_backend("146", {"146": B()}),
                         ("146", "kimi"))

    def test_bare_host_default_claude(self):
        self.assertEqual(targets.route_host_backend("146"), ("146", "claude"))

    def test_empty_route_safe(self):
        self.assertEqual(targets.route_host_backend(""), ("", ""))


class DispatchRouteFormsTest(SessionControlPlaneFixture):
    """三种 route 形态走完整 _dispatch，均不崩且正常出 prompt。"""

    def _run_dispatch(self, contract, bridges, expected_bridge=None):
        self.ledger.conn.execute("UPDATE tasks SET contract=? WHERE task_id=?",
                                 (json.dumps(contract), self.task_id))
        dispatcher = Dispatcher(self.ledger, bridges, notify=lambda m: None)
        self.allocator.bridges = dict(bridges)
        dispatcher.session_allocator = self.allocator
        dispatcher.retry.session_allocator = self.allocator
        self.ledger.transition_task(self.task_id, "pending", actor_type="test")
        for _ in range(3):
            dispatcher._dispatch(self.task_id)
        latest = self.ledger.latest_attempt(self.task_id)
        self.assertEqual(latest["status"], "running")
        self.assertGreaterEqual(len((expected_bridge or self.bridge).prompts), 1)
        return latest

    def test_bare_host_route_146(self):
        self.bridge.host_id = "146"
        self.contract = {"repo": "/repo", "prompt": "implement", "host": "146"}
        self._run_dispatch(self.contract, {"146": self.bridge})

    def test_colon_route_146_claude(self):
        self.contract = {"repo": "/repo", "prompt": "implement",
                         "host": "146", "backend": "claude"}
        self._run_dispatch(self.contract, {"146": self.bridge})

    def test_colon_route_mac_codex(self):
        codex = FakeBridge()
        codex.backend = "codex"
        codex.base = "fake://mac/codex"
        codex.host_id = "mac:codex"
        self.contract = {"repo": "/repo", "prompt": "implement",
                         "host": "mac", "backend": "codex"}
        self._run_dispatch(self.contract,
                           {"146": self.bridge, "mac:codex": codex},
                           expected_bridge=codex)


if __name__ == "__main__":
    unittest.main()
