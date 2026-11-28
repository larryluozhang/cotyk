"""ContextProvider 接口抽象（隐藏耦合 D 整改，2026-11-20）。

Memos 对 Ledger 是上下文增强层，不是控制平面数据库：任务状态以 Ledger
为准，Memos 只提供知识和背景。本模块把记忆检索抽象为接口
（retrieve / resolve_reference），并保证降级语义——memos 不可用时
任务链不断：显式上下文（用户输入/合同自带）仍可跑，retrieve 返回
degraded 结果而非抛异常。

实现：
- MemosProvider：HTTP 调 memos 服务（env MEMOS_API_URL）。
- ExplicitContextProvider：显式上下文（无外部依赖，降级兜底）。
- NullContextProvider：空上下文。

任务链集成入口：safe_retrieve / safe_resolve——任何异常都降级，不阻断。
"""

import json
import os
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional


class ContextProviderError(RuntimeError):
    """ContextProvider 实现自身失败——由 safe_* 捕获降级，不向上抛。"""


@dataclass
class ContextResult:
    items: list = field(default_factory=list)
    provider: str = ""
    degraded: bool = False
    reason: str = ""          # 降级原因（provider=空时说明为何为空）

    def to_dict(self) -> dict:
        return {
            "items": self.items, "provider": self.provider,
            "degraded": self.degraded, "reason": self.reason,
        }


class ContextProvider:
    """检索协议：retrieve(query, scope) / resolve_reference(ref)。"""

    name = "base"

    def retrieve(self, query: str, scope: Optional[dict] = None) -> list:
        raise NotImplementedError

    def resolve_reference(self, ref: str) -> Any:
        raise NotImplementedError


class MemosProvider(ContextProvider):
    """memos HTTP 服务。失败抛 ContextProviderError（上层降级）。"""

    name = "memos"

    def __init__(self, api_url: Optional[str] = None, timeout_s: int = 5):
        self.api_url = (api_url or os.environ.get("MEMOS_API_URL") or "") \
            .rstrip("/")
        self.timeout_s = timeout_s
        if not self.api_url:
            raise ContextProviderError(
                "memos 未配置（MEMOS_API_URL 为空）")

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{self.api_url}{path}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode())

    def retrieve(self, query: str, scope: Optional[dict] = None) -> list:
        try:
            data = self._post("/search",
                              {"query": query, "scope": scope or {}})
        except Exception as exc:
            raise ContextProviderError(f"memos /search 失败: {exc}") from exc
        items = data.get("results") or data.get("items") or []
        # ADR-REALM-v1 §3：过滤在检索层（scope 随 /search 下发，服务端在语义
        # 检索之前裁剪）；此处对返回结果做账本侧防御性二次过滤（T5 兜底）。
        if scope and scope.get("realm_id"):
            from ledger.realm import filter_memo_results
            items = filter_memo_results(
                items, scope["realm_id"],
                project_id=scope.get("project_id"),
                include_legacy=bool(scope.get("include_legacy")))
        return items

    def resolve_reference(self, ref: str) -> Any:
        try:
            return self._post("/resolve", {"ref": ref})
        except Exception as exc:
            raise ContextProviderError(f"memos /resolve 失败: {exc}") from exc


class ExplicitContextProvider(ContextProvider):
    """显式上下文：用户输入/合同自带的知识片段，无外部依赖。"""

    name = "explicit"

    def __init__(self, items: Optional[list] = None):
        self._items = list(items or [])

    def retrieve(self, query: str, scope: Optional[dict] = None) -> list:
        if not query:
            return list(self._items)
        q = query.lower()
        return [it for it in self._items
                if q in json.dumps(it, ensure_ascii=False).lower()]

    def resolve_reference(self, ref: str) -> Any:
        for it in self._items:
            if isinstance(it, dict) and it.get("ref") == ref:
                return it
        return None


class NullContextProvider(ContextProvider):
    """空实现：无任何记忆源时的最终兜底。"""

    name = "null"

    def retrieve(self, query: str, scope: Optional[dict] = None) -> list:
        return []

    def resolve_reference(self, ref: str) -> Any:
        return None


def safe_retrieve(query: str, scope: Optional[dict] = None,
                  explicit: Optional[list] = None,
                  provider: Optional[ContextProvider] = None) -> ContextResult:
    """任务链安全入口：memos 优先，失败降级 explicit → null，永不抛。

    返回 ContextResult（degraded=True 标明降级路径，供验收/审计留痕）。
    """
    p = provider
    if p is None:
        try:
            p = MemosProvider()
        except ContextProviderError:
            p = None
    if p is not None:
        try:
            return ContextResult(items=p.retrieve(query, scope),
                                 provider=p.name)
        except ContextProviderError as exc:
            reason = f"memos 降级: {exc}"
        except Exception as exc:  # 任何意外都不得阻断任务链
            reason = f"memos 降级（未预期异常）: {exc}"
    else:
        reason = "memos 未配置"
    if explicit:
        # 显式上下文是任务自带的（用户输入/合同知识），降级时全量返回不过滤
        return ContextResult(items=list(explicit),
                             provider=ExplicitContextProvider.name,
                             degraded=True, reason=reason)
    return ContextResult(provider=NullContextProvider.name,
                         degraded=True, reason=reason)


def safe_resolve(ref: str,
                 provider: Optional[ContextProvider] = None) -> ContextResult:
    """resolve_reference 的降级版：失败返回空结果，不抛。"""
    p = provider
    if p is None:
        try:
            p = MemosProvider()
        except ContextProviderError:
            p = None
    if p is not None:
        try:
            return ContextResult(items=[p.resolve_reference(ref)],
                                 provider=p.name)
        except Exception as exc:
            return ContextResult(degraded=True,
                                 reason=f"resolve 降级: {exc}")
    return ContextResult(degraded=True, reason="memos 未配置")
