"""ModelProvider 接口抽象（隐藏耦合 A 整改，2026-11-20）。

Ledger 的 LLM 调用点（plan_reviewer / gates G2 llm 评判 / feishu_dispatch）
统一走本模块：模型路由从代码移入 ledger/config/model_routes.json，实现可替换
（UnwalledProvider = 私有网关 Responses API；OpenAICompatibleProvider =
通用 OpenAI 兼容 chat/completions，第三方用户 BYO 端点）。

每次调用返回 provider / resolved_model / request_id，调用方必须随验收
落库（plan_validations.result_json 或 validations.evidence_json），
否则模型路由变化后无法解释两次验收结果的差异。

传输约定：一律 curl 子进程——unwalled 网关对 urllib 稳定 502
（同 body 同头 curl 全过），禁止 urllib/requests。
"""

import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Optional

DEFAULT_UNWALLED_BASE_URL = "http://100.111.255.71:3001"
DEFAULT_UNWALLED_MODEL = "claude-sonnet-4-5"
DEFAULT_OPENAI_COMPAT_MODEL = "auto"
GATEWAY_ENV_PATH = os.path.expanduser("~/.openclaw/gateway.systemd.env")
DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "config", "model_routes.json")

PURPOSES = ("plan_review", "delivery_review", "fallback")
POLICY_VERSION = "model-route-v1"


class ModelProviderError(RuntimeError):
    """端点不可达 / 响应非法——明确报错，不静默降级。"""


@dataclass
class ModelRequest:
    purpose: str
    prompt: str
    system: Optional[str] = None
    policy_version: str = POLICY_VERSION
    timeout_s: int = 170


@dataclass
class ModelResponse:
    text: str
    provider: str
    resolved_model: str
    request_id: str
    usage: dict = field(default_factory=dict)
    policy_version: str = POLICY_VERSION
    raw: dict = field(default_factory=dict)

    def meta(self) -> dict:
        """验收留痕字段：调用方原样写进 result_json / evidence_json。"""
        return {
            "provider": self.provider,
            "resolved_model": self.resolved_model,
            "model_request_id": self.request_id,
            "policy_version": self.policy_version,
        }


class UnwalledProvider:
    """私有 unwalled 网关（OpenAI Responses API /v1/responses）。"""

    name = "unwalled"

    def __init__(self, base_url: Optional[str] = None,
                 model: Optional[str] = None, api_key: Optional[str] = None):
        self.base_url = (base_url or os.environ.get("UNWALLED_GATEWAY_URL")
                         or DEFAULT_UNWALLED_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("UNWALLED_MODEL") \
            or DEFAULT_UNWALLED_MODEL
        self.api_key = api_key

    def _key(self) -> str:
        if self.api_key:
            return self.api_key
        key = os.environ.get("FREELLMAPI_API_KEY")
        if key:
            return key
        try:
            with open(GATEWAY_ENV_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("FREELLMAPI_API_KEY="):
                        return line.strip().split("=", 1)[1].strip() \
                            .strip('"').strip("'")
        except OSError:
            pass
        raise ModelProviderError(
            f"unwalled 未找到 API key（env 与 {GATEWAY_ENV_PATH} 均无）")

    def complete(self, request: ModelRequest) -> ModelResponse:
        body = {"model": self.model, "input": request.prompt}
        if request.system:
            body["instructions"] = request.system
        cmd = [
            "curl", "-sS", "-X", "POST", f"{self.base_url}/v1/responses",
            "-H", "Content-Type: application/json",
            "-H", f"Authorization: Bearer {self._key()}",
            "-d", json.dumps(body),
            "--retry", "2", "--retry-all-errors",
            "-m", str(request.timeout_s),
        ]
        return _parse_curl(cmd, self.name, self.model,
                           request.timeout_s + 10,
                           extract=lambda d: d.get("output_text") or "")


class OpenAICompatibleProvider:
    """通用 OpenAI 兼容端点（POST {base_url}/v1/chat/completions）。"""

    name = "openai_compatible"

    def __init__(self, base_url: Optional[str] = None,
                 model: Optional[str] = None, api_key: Optional[str] = None):
        self.base_url = (base_url or os.environ.get("OPENAI_COMPAT_BASE_URL")
                         or "").rstrip("/")
        self.model = model or os.environ.get("OPENAI_COMPAT_MODEL") \
            or DEFAULT_OPENAI_COMPAT_MODEL
        self.api_key = api_key or os.environ.get("OPENAI_COMPAT_API_KEY")
        if not self.base_url:
            raise ModelProviderError(
                "openai_compatible 未配置 base_url（config 或 OPENAI_COMPAT_BASE_URL）")

    def complete(self, request: ModelRequest) -> ModelResponse:
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.prompt})
        headers = ["-H", "Content-Type: application/json"]
        if self.api_key:
            headers += ["-H", f"Authorization: Bearer {self.api_key}"]
        cmd = [
            "curl", "-sS", "-X", "POST", f"{self.base_url}/v1/chat/completions",
            *headers,
            "-d", json.dumps({"model": self.model, "messages": messages}),
            "-m", str(request.timeout_s),
        ]

        def extract(d):
            choices = d.get("choices") or []
            if not choices:
                return ""
            return (choices[0].get("message") or {}).get("content") or ""

        resp = _parse_curl(cmd, self.name, self.model,
                           request.timeout_s + 10, extract=extract)
        resp.resolved_model = resp.raw.get("model") or self.model
        return resp


def _parse_curl(cmd, provider_name, requested_model, timeout, extract):
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise ModelProviderError(
            f"{provider_name} curl 失败 rc={proc.returncode}: "
            f"{proc.stderr[-500:]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ModelProviderError(
            f"{provider_name} 响应不是合法 JSON: {exc}; "
            f"片段: {proc.stdout[:200]}") from exc
    if isinstance(data, dict) and data.get("error"):
        raise ModelProviderError(
            f"{provider_name} 端点报错: {json.dumps(data['error'], ensure_ascii=False)[:300]}")
    text = extract(data).strip()
    if not text:
        raise ModelProviderError(f"{provider_name} 响应无文本内容")
    return ModelResponse(
        text=text, provider=provider_name,
        resolved_model=data.get("model") or requested_model,
        request_id=str(data.get("id") or data.get("execution_id") or ""),
        usage=data.get("usage") or {},
        raw=data)


def load_routes(config_path: Optional[str] = None) -> dict:
    """读模型路由 config：{models: {purpose: {provider, model}}}。

    文件缺失/字段缺失时回落 env 与内置默认（unwalled 优先）。
    """
    path = config_path or os.environ.get("LEDGER_MODEL_CONFIG") \
        or DEFAULT_CONFIG_PATH
    routes = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            routes = (json.load(f) or {}).get("models") or {}
    except (OSError, json.JSONDecodeError):
        pass
    merged = {
        "plan_review": {"provider": "unwalled", "model": DEFAULT_UNWALLED_MODEL},
        "delivery_review": {"provider": "unwalled", "model": DEFAULT_UNWALLED_MODEL},
        "fallback": {"provider": "openai_compatible", "model": DEFAULT_OPENAI_COMPAT_MODEL},
    }
    for purpose in PURPOSES:
        override = routes.get(purpose)
        if isinstance(override, dict) and override.get("provider"):
            merged[purpose] = {"provider": override["provider"],
                               "model": override.get("model") or ""}
    return merged


_PROVIDERS: dict = {}


def get_provider(name: str, model: str = ""):
    """按名称构建/复用 provider 实例（model 级缓存，路由可能按 purpose 指定模型）。"""
    cache_key = (name, model)
    if cache_key in _PROVIDERS:
        return _PROVIDERS[cache_key]
    if name == "unwalled":
        p = UnwalledProvider(model=model or None)
    elif name == "openai_compatible":
        p = OpenAICompatibleProvider(model=model or None)
    else:
        raise ModelProviderError(f"未知 provider: {name}")
    _PROVIDERS[cache_key] = p
    return p


def complete_for_purpose(purpose: str, prompt: str,
                         system: Optional[str] = None,
                         config_path: Optional[str] = None) -> ModelResponse:
    """按 purpose 路由调 LLM：purpose 专属路由优先，provider 失败回落 fallback 路由。

    两级都失败才抛 ModelProviderError（调用方决定 error/待审语义，绝不误判交付失败）。
    """
    if purpose not in PURPOSES:
        raise ModelProviderError(f"未知 model purpose: {purpose}")
    routes = load_routes(config_path)
    attempts = [routes[purpose]]
    if routes[purpose] is not routes["fallback"]:
        attempts.append(routes["fallback"])
    last_err: Exception | None = None
    for route in attempts:
        try:
            provider = get_provider(route["provider"], route.get("model") or "")
            return provider.complete(ModelRequest(
                purpose=purpose, prompt=prompt, system=system))
        except Exception as exc:  # 网络失败/配置缺失都回落 fallback
            last_err = exc
    raise ModelProviderError(
        f"purpose={purpose} 全部路由失败: {last_err}") from last_err
