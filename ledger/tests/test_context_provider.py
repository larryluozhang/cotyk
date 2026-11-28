"""ContextProvider 单测：memos 检索抽象 + 降级语义（任务链不断）。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.context_provider import (
    ContextProviderError, ExplicitContextProvider, MemosProvider,
    NullContextProvider, safe_resolve, safe_retrieve)


class TestMemosProvider(unittest.TestCase):
    def test_missing_api_url_rejected(self):
        with mock.patch.dict(os.environ, {"MEMOS_API_URL": ""}):
            with self.assertRaises(ContextProviderError):
                MemosProvider()

    def test_retrieve_parses_results(self):
        p = MemosProvider(api_url="http://memos")
        body = {"results": [{"id": "m1", "text": "结论"}]}
        with mock.patch.object(p, "_post", return_value=body):
            self.assertEqual(p.retrieve("q"), [{"id": "m1", "text": "结论"}])

    def test_unreachable_raises_provider_error(self):
        p = MemosProvider(api_url="http://memos")
        with mock.patch.object(p, "_post",
                               side_effect=OSError("conn refused")):
            with self.assertRaises(ContextProviderError):
                p.retrieve("q")


class TestSafeRetrieveDegradation(unittest.TestCase):
    """核心验收：memos 挂了不抛异常，显式上下文可跑，任务链不断。"""

    def test_degrade_to_explicit(self):
        with mock.patch("ledger.context_provider.MemosProvider",
                        side_effect=ContextProviderError("down")):
            r = safe_retrieve("q", explicit=["显式上下文片段"])
        self.assertTrue(r.degraded)
        self.assertEqual(r.provider, "explicit")
        self.assertEqual(r.items, ["显式上下文片段"])

    def test_degrade_to_null_when_no_explicit(self):
        with mock.patch("ledger.context_provider.MemosProvider",
                        side_effect=ContextProviderError("down")):
            r = safe_retrieve("q")
        self.assertTrue(r.degraded)
        self.assertEqual(r.items, [])
        self.assertIn("memos", r.reason)

    def test_unexpected_exception_still_degrades(self):
        broken = mock.Mock()
        broken.name = "memos"
        broken.retrieve.side_effect = RuntimeError("boom")
        r = safe_retrieve("q", explicit=["x"], provider=broken)
        self.assertTrue(r.degraded)
        self.assertEqual(r.items, ["x"])

    def test_memos_success_not_degraded(self):
        p = mock.Mock()
        p.name = "memos"
        p.retrieve.return_value = [{"id": "m1"}]
        r = safe_retrieve("q", provider=p)
        self.assertFalse(r.degraded)
        self.assertEqual(r.items, [{"id": "m1"}])


class TestExplicitProvider(unittest.TestCase):
    def test_keyword_filter(self):
        p = ExplicitContextProvider([
            {"text": "部署走 deck 主机"}, {"text": "无关条目"}])
        self.assertEqual(len(p.retrieve("deck")), 1)
        self.assertEqual(len(p.retrieve("")), 2)

    def test_resolve_reference(self):
        p = ExplicitContextProvider([{"ref": "doc-1", "text": "t"}])
        self.assertEqual(p.resolve_reference("doc-1")["text"], "t")
        self.assertIsNone(p.resolve_reference("nope"))


class TestNullProvider(unittest.TestCase):
    def test_null_returns_empty(self):
        p = NullContextProvider()
        self.assertEqual(p.retrieve("q"), [])
        self.assertIsNone(p.resolve_reference("r"))


class TestSafeResolve(unittest.TestCase):
    def test_resolve_degrades_on_error(self):
        p = mock.Mock()
        p.name = "memos"
        p.resolve_reference.side_effect = ContextProviderError("x")
        r = safe_resolve("ref", provider=p)
        self.assertTrue(r.degraded)
        self.assertEqual(r.items, [])


if __name__ == "__main__":
    unittest.main()
