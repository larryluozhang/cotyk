"""_bridge_default_model 按 host:backend 完整路由查桥（2026-12-06）。

背景：dispatch 用 `bridges.get(contract["host"])` 取 default_model，但
bridges 的键是 `host:backend` 完整路由（runner.json 同构）→ 永远 None →
ALLOWLIST 下每个任务抛 ModelNotAllowed，整个 tick 崩掉（4 张单卡 pending
十几小时实证）。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.dispatch import Dispatcher  # noqa: E402


class _Bridge:
    def __init__(self, dm):
        self.default_model = dm


def _disp(bridges):
    d = Dispatcher.__new__(Dispatcher)
    d.bridges = bridges
    return d


class BridgeDefaultModelTest(unittest.TestCase):
    def test_host_backend_key(self):
        d = _disp({"146:codex": _Bridge("auto:146codex")})
        self.assertEqual(
            d._bridge_default_model({"host": "146", "backend": "codex"}),
            "auto:146codex")

    def test_picks_correct_backend_on_same_host(self):
        d = _disp({"146:codex": _Bridge("auto:146codex"),
                   "146:claude": _Bridge("")})
        self.assertEqual(
            d._bridge_default_model({"host": "146", "backend": "codex"}),
            "auto:146codex")
        self.assertEqual(
            d._bridge_default_model({"host": "146", "backend": "claude"}), "")

    def test_host_only_fallback(self):
        d = _disp({"146": _Bridge("legacy-model")})
        self.assertEqual(
            d._bridge_default_model({"host": "146", "backend": "codex"}),
            "legacy-model")

    def test_missing_bridge_returns_empty(self):
        d = _disp({})
        self.assertEqual(
            d._bridge_default_model({"host": "x9", "backend": "codex"}), "")


if __name__ == "__main__":
    unittest.main()
