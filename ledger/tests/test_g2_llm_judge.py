"""G2 judge_mode=llm 直连评判路径单测（隐藏耦合 A：delivery_review 路由）。

不跑真门禁编排：用 GateRunner.__new__ 绕过 __init__，只测 llm 分支与
meta 留痕；agent 会话路径保持原逻辑不动。
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.model_provider import ModelResponse
from ledger.gates import GateRunner


def _runner():
    r = GateRunner.__new__(GateRunner)
    r.bridges = {}
    return r


class TestG2LlmJudge(unittest.TestCase):
    def test_parse_verdict_text(self):
        r = _runner()
        self.assertEqual(r._parse_verdict_text("VERDICT: PASS\n理由")[0], "PASS")
        self.assertEqual(r._parse_verdict_text("VERDICT: FAIL\n理由")[0], "FAIL")
        # 无 VERDICT 行：保守 FAIL
        self.assertEqual(r._parse_verdict_text("看不懂")[0], "FAIL")

    def test_g2_llm_mode_routes_delivery_review(self):
        r = _runner()
        contract = {"judge_mode": "llm", "host": "mac", "repo": "/r",
                    "prompt": "p", "allowed_paths": ["./"]}
        att = {"task_id": "t1"}
        resp = ModelResponse(text="VERDICT: PASS\n满足合同",
                             provider="openai_compatible",
                             resolved_model="auto", request_id="req-g2")
        with mock.patch.object(r, "_g2_prompt", return_value="prompt"), \
             mock.patch("ledger.model_provider.complete_for_purpose",
                        return_value=resp) as cp:
            rc, out = r._g2(att, "/wt", contract)
        self.assertEqual(rc, 0)
        self.assertIn("VERDICT: PASS", out)
        cp.assert_called_once_with("delivery_review", "prompt")
        self.assertEqual(r._last_g2_model_meta["model_request_id"], "req-g2")
        self.assertEqual(r._last_g2_model_meta["provider"],
                         "openai_compatible")

    def test_g2_agent_mode_unchanged(self):
        """默认（无 judge_mode）仍走异源会话路径，不触 provider。"""
        r = _runner()
        contract = {"judge_backend": "codex", "judge_host": "mac",
                    "host": "mac", "repo": "/r", "prompt": "p"}
        with mock.patch.object(r, "_g2_prompt", return_value="prompt"), \
             mock.patch("ledger.model_provider.complete_for_purpose") as cp:
            with self.assertRaises(RuntimeError):
                r._g2({"task_id": "t1"}, "/wt", contract)
        cp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
