"""ModelProvider 抽象单测：路由解析、provider 选择、验收 meta 留痕。

不调真网关：curl 层用 monkeypatch 替换 _parse_curl。
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger import model_provider as mp
from ledger.model_provider import (
    ModelRequest, ModelProviderError,
    complete_for_purpose, get_provider, load_routes)


def _fake_response(provider="unwalled", model="claude-sonnet-4-5"):
    return mp.ModelResponse(
        text="ok", provider=provider, resolved_model=model,
        request_id="req-1", raw={"id": "req-1", "model": model})


class TestLoadRoutes(unittest.TestCase):
    def test_default_routes_without_config(self):
        routes = load_routes(config_path="/nonexistent/models.json")
        self.assertEqual(routes["plan_review"]["provider"], "unwalled")
        self.assertEqual(routes["fallback"]["provider"], "openai_compatible")

    def test_config_override(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as f:
            json.dump({"models": {
                "plan_review": {"provider": "openai_compatible",
                                "model": "user-model"},
                "fallback": {"provider": "openai_compatible",
                             "model": "fallback-model"},
            }}, f)
            path = f.name
        try:
            routes = load_routes(config_path=path)
            self.assertEqual(routes["plan_review"],
                             {"provider": "openai_compatible",
                              "model": "user-model"})
        finally:
            os.unlink(path)

    def test_invalid_provider_entry_ignored(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as f:
            json.dump({"models": {"plan_review": "garbage"}}, f)
            path = f.name
        try:
            routes = load_routes(config_path=path)
            self.assertEqual(routes["plan_review"]["provider"], "unwalled")
        finally:
            os.unlink(path)


class TestCompleteForPurpose(unittest.TestCase):
    def setUp(self):
        mp._PROVIDERS.clear()

    def test_unknown_purpose_rejected(self):
        with self.assertRaises(ModelProviderError):
            complete_for_purpose("bogus", "hi")

    def test_route_provider_used_and_fallback_on_failure(self):
        with mock.patch.dict(os.environ,
                             {"OPENAI_COMPAT_BASE_URL": "http://ep",
                              "FREELLMAPI_API_KEY": "test-key"},
                             clear=False):
            with mock.patch.object(mp, "load_routes", return_value={
                "plan_review": {"provider": "unwalled", "model": "m1"},
                "delivery_review": {"provider": "unwalled", "model": "m1"},
                "fallback": {"provider": "openai_compatible", "model": "m2"},
            }), mock.patch.object(mp, "_parse_curl") as parse:
                parse.side_effect = [
                    ModelProviderError("unwalled down"),
                    _fake_response(provider="openai_compatible", model="m2"),
                ]
                resp = complete_for_purpose("plan_review", "hi")
                self.assertEqual(resp.provider, "openai_compatible")
                self.assertEqual(resp.resolved_model, "m2")
                self.assertEqual(parse.call_count, 2)

    def test_meta_fields_complete(self):
        resp = _fake_response()
        meta = resp.meta()
        for k in ("provider", "resolved_model", "model_request_id",
                  "policy_version"):
            self.assertIn(k, meta)

    def test_all_routes_fail_raises(self):
        with mock.patch.dict(os.environ, {"FREELLMAPI_API_KEY": "test-key"}), \
             mock.patch.object(mp, "load_routes", return_value={
                "plan_review": {"provider": "unwalled", "model": "m1"},
                "delivery_review": {"provider": "unwalled", "model": "m1"},
                "fallback": {"provider": "openai_compatible", "model": "m2"},
             }), mock.patch.object(mp, "_parse_curl",
                                   side_effect=ModelProviderError("down")):
            with self.assertRaises(ModelProviderError):
                complete_for_purpose("plan_review", "hi")


class TestOpenAICompatibleProvider(unittest.TestCase):
    def test_missing_base_url_rejected(self):
        with mock.patch.dict(os.environ, {"OPENAI_COMPAT_BASE_URL": ""},
                             clear=False):
            with self.assertRaises(ModelProviderError):
                mp.OpenAICompatibleProvider(api_key="k")

    def test_chat_completions_request_shape(self):
        p = mp.OpenAICompatibleProvider(base_url="http://ep", model="m",
                                        api_key="k")
        captured = {}

        def fake_parse(cmd, name, requested_model, timeout, extract):
            captured["url"] = cmd[4]
            captured["body"] = json.loads(cmd[cmd.index("-d") + 1])
            return _fake_response(provider=name, model=requested_model)

        with mock.patch.object(mp, "_parse_curl", side_effect=fake_parse):
            resp = p.complete(ModelRequest(purpose="fallback", prompt="hi",
                                           system="sys"))
        self.assertIn("/v1/chat/completions", captured["url"])
        self.assertEqual(captured["body"]["model"], "m")
        self.assertEqual(captured["body"]["messages"][0]["role"], "system")
        self.assertEqual(resp.provider, "openai_compatible")

    def test_resolved_model_from_response(self):
        p = mp.OpenAICompatibleProvider(base_url="http://ep", model="asked")
        with mock.patch.object(mp, "_parse_curl", return_value=mp.ModelResponse(
                text="ok", provider="openai_compatible", resolved_model="asked",
                request_id="r", raw={"model": "actual-model"})):
            resp = p.complete(ModelRequest(purpose="fallback", prompt="hi"))
        self.assertEqual(resp.resolved_model, "actual-model")


class TestPlanReviewerMeta(unittest.TestCase):
    def test_review_plan_carries_model_meta(self):
        from ledger.plan_reviewer import review_plan
        with mock.patch("ledger.plan_reviewer.complete_for_purpose") as cp, \
             mock.patch("ledger.plan_gate.load_registry",
                        return_value={}):
            cp.return_value = mp.ModelResponse(
                text=json.dumps({"verdict": "pass", "summary": "s",
                                 "findings": [], "recommendation": "proceed"}),
                provider="unwalled", resolved_model="x", request_id="r")
            review = review_plan({"plan_id": "p1", "stages": []},
                                 objective="目标")
        self.assertEqual(review["model_meta"]["provider"], "unwalled")
        self.assertEqual(review["verdict"], "pass")

    def test_write_validations_records_meta(self):
        import sqlite3
        from ledger.plan_reviewer import review_plan, write_plan_validations
        def _review_text():
            return json.dumps({
                "verdict": "pass", "summary": "s",
                "findings": [{"code": "X", "gate": "P0",
                              "severity": "low", "stage": "",
                              "description": "d", "evidence": "e"}],
                "recommendation": "proceed"})

        with mock.patch("ledger.plan_reviewer.complete_for_purpose") as cp, \
             mock.patch("ledger.plan_gate.load_registry", return_value={}):
            cp.return_value = mp.ModelResponse(
                text=_review_text(),
                provider="unwalled", resolved_model="claude-x",
                request_id="req-9")
            review = review_plan({"plan_id": "p1", "stages": []},
                                 objective="目标")
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        write_plan_validations(conn, {"plan_id": "p1", "stages": []}, review)
        row = conn.execute(
            "SELECT validator_id, result_json FROM plan_validations "
            "LIMIT 1").fetchone()
        self.assertEqual(row["validator_id"], "claude-x")
        result = json.loads(row["result_json"])
        self.assertEqual(result["model"]["model_request_id"], "req-9")
        self.assertIn("policy_version", result["model"])


if __name__ == "__main__":
    unittest.main()
