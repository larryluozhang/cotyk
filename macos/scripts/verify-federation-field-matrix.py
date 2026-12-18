#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
E2-B3 双后端实测核对脚本（task 748f2943）

对 mac 上两个桥实际调用 /models、/cli-config，并把结果代入桌面端配置中心的
字段裁剪 / 渲染决策逻辑，输出「字段 x 后端 -> 渲染决策」对照表。

桥：
  9100  claude（token: ~/.claude-bridge/token）
  9102  kimi （token: ~/.kimi-bridge/token）
账本  /api/v1/model-pool（inbox 基址 + registryToken，取自 ~/.cotyk/config.properties）

本脚本复刻 FederationApi.kt / FederationSettings.kt 的决策函数，使其输出与
桌面 UI 实际渲染一致。不可达端点 / 不支持字段一律标 N/A，不抛错。

用法：python3 scripts/verify-federation-field-matrix.py
"""
import json
import os
import sys
import urllib.request

HOME = os.path.expanduser("~")

# ---- 客户端决策逻辑复刻（与 FederationApi.kt 保持一致）----
FIELDS_CODEX = ["model", "model_provider", "sandbox_mode", "approval_policy", "model_context_window"]
FIELDS_KIMI = ["model", "model_provider"]
FIELDS_CLAUDE = ["model", "model_provider"]


def editable_fields_for(backend: str):
    return {"kimi": FIELDS_KIMI, "claude": FIELDS_CLAUDE}.get(backend, FIELDS_CODEX)


def read_only_fields_for(backend: str):
    return ["model_provider"] if backend == "claude" else []


def visible_fields_for(backend: str):
    return list(dict.fromkeys(editable_fields_for(backend) + read_only_fields_for(backend)))


def model_options(available, current):
    """(options, custom)；清单空时不标 custom，避免 codex 当前值被当自定义项。"""
    if not available:
        return ([current] if current else [], None)
    listed = list(dict.fromkeys(m["model"] for m in available))
    if current and current not in listed:
        return ([current] + listed, current)
    return (listed, None)


def provider_options(backend, available, current):
    known = {"codex": ["openai"], "claude": ["anthropic"], "kimi": ["kimi"]}.get(backend, [])
    base = list(dict.fromkeys([m["provider"] for m in available if m.get("provider")] + known))
    return ([current] + base) if (current and current not in base) else base


def model_warning(available, current):
    if current and available and current not in [m["model"] for m in available]:
        return "该值不在可用清单，保存后 CLI 可能无法识别"
    return None


def provider_mismatch_warning(available, model, provider):
    if not model or not provider:
        return None
    owners = list(dict.fromkeys(m["provider"] for m in available
                                if m.get("model") == model and m.get("provider")))
    if owners and provider not in owners:
        return f"模型 {model} 不属于 provider {provider}（可用：{'、'.join(owners)}）"
    return None


CONFIG_LABELS = {
    "codex": {
        "model": "模型 model",
        "model_provider": "模型提供方 model_provider",
        "sandbox_mode": "沙箱模式 sandbox_mode",
        "approval_policy": "审批策略 approval_policy",
        "model_context_window": "上下文窗口 model_context_window",
    },
    "kimi": {
        "model": "模型 model",
        "model_provider": "模型提供方 model_provider",
    },
    "claude": {
        "model": "模型 model",
        "model_provider": "模型提供方 model_provider（只读）",
    },
}


def http_json(url, token=None, timeout=6):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
            return r.status, body, None
    except Exception as e:  # noqa: BLE001 —— 实测脚本容错：端点不可达标 N/A
        return -1, "", f"HTTP 不可达: {e}"


def get_models(url, token):
    """解析 /models data.items[]，与 Api.parseModelItems 同口径。"""
    code, body, err = http_json(f"{url}/api/v1/models", token)
    if code == -1:
        return None, None, err
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None, None, f"非 JSON: {body[:120]}"
    items = data.get("data", {}).get("items", []) if isinstance(data, dict) else []
    out = [{"provider": m.get("provider", ""), "model": m.get("model", ""),
             "display_name": m.get("display_name", ""), "max_context_size": m.get("max_context_size", -1)}
           for m in items if m.get("model")]
    return out, data, None


def get_cli_config(url, backend, token):
    """解析 /cli-config data.config，返回平铺 dict（含 backend）。"""
    code, body, err = http_json(f"{url}/api/v1/cli-config?backend={backend}", token)
    if code == -1:
        return None, None, None, err
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None, None, None, f"非 JSON: {body[:120]}"
    if data.get("code") != 0:
        return None, None, None, f"业务码 {data.get('code')}: {data.get('msg')}"

    def flatten(obj, prefix="", out=None):
        out = {} if out is None else out
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                flatten(v, path, out)
            elif isinstance(v, list):
                out[path] = json.dumps(v, ensure_ascii=False)
            else:
                out[path] = str(v)
        return out

    cfg = flatten(data.get("data", {}).get("config", {}))
    return cfg, data.get("data", {}).get("backend", backend), data, None


def get_model_pool(ledger_base, token):
    """账本 /model-pool；不可达/无令牌标 N/A。令牌可经环境变量 COTYK_LEDGER_TOKEN 或
     ~/.cotyk/ledger.token 提供（桌面 Keychain 令牌 Python 无法直读，缺省标 N/A 不报错）。"""
    if not ledger_base:
        return None, None, "N/A（账本基址缺省，请设 prefs_inbox_url）"
    if not token:
        return None, None, "N/A（缺 Bearer 令牌；设 COTYK_LEDGER_TOKEN 或 ~/.cotyk/ledger.token）"
    code, body, err = http_json(f"{ledger_base}/api/v1/model-pool", token)
    if code == -1:
        return None, None, err
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None, None, f"非 JSON: {body[:120]}"
    d = data.get("data", data)
    models = d.get("models", [])
    return models, d, None


def read_prefs():
    """读 ~/.cotyk/config.properties，取 inbox 基址与 registryToken（兜底值）。"""
    out = {}
    try:
        with open(os.path.join(HOME, ".cotyk/config.properties"), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    inbox = out.get("prefs_inbox_url", "")
    if inbox:
        inbox = inbox.replace("\\:", ":").replace("\\=", "=")
    tok = out.get("prefs_registry_token", "")
    if tok:
        tok = tok.replace("\\:", ":").replace("\\=", "=")
    # 账本令牌补充来源：env > ~/.cotyk/ledger.token > registry_token 兜底
    tok = (os.environ.get("COTYK_LEDGER_TOKEN") or read_token("~/.cotyk/ledger.token") or tok)
    return inbox, tok


def main():
    claude_token = read_token("~/.claude-bridge/token")
    kimi_token = read_token("~/.kimi-bridge/token")
    ledger_base, ledger_token = read_prefs()

    bridges = [
        ("claude", "127.0.0.1:9100", claude_token),
        ("kimi", "127.0.0.1:9102", kimi_token),
    ]

    print("=" * 78)
    print("E2-B3 桌面配置中心 双后端字段 x 渲染决策核对")
    print("=" * 78)

    for backend, host, token in bridges:
        base = f"http://{host}"
        print("\n" + "#" * 78)
        print(f"# 后端 {backend}  桥 {base}")
        print("#" * 78)

        # ---- /models ----
        models, models_data, models_err = get_models(base, token)
        if models is None:
            print(f"[models] 拉取失败 -> {models_err}")
            available = []
            models_label = f"N/A（{models_err}）"
        else:
            available = models
            pool_models = [m["model"] for m in models]
            models_label = f"{len(models)} 项" + ("（清单空）" if not models else "")
            print(f"[models] {models_label}: {', '.join(pool_models) if pool_models else '(空)'}")

        # ---- /cli-config ----
        cfg_flat, cfg_backend, cfg_data, cfg_err = get_cli_config(base, backend, token)
        if cfg_flat is None:
            print(f"[cli-config] 拉取失败 -> {cfg_err}")
            current = {}
            cfg_backend = backend
        else:
            current = cfg_flat
            print(f"[cli-config] 服务端 data.backend={cfg_backend!r}（请求 {backend!r}）")

        # ---- 渲染决策表 ----
        print(f"\n字段表（editableFieldsFor）   : {editable_fields_for(backend)}")
        print(f"字段表（visibleFieldsFor）    : {visible_fields_for(backend)}")
        print(f"字段表（readOnlyFieldsFor）   : {read_only_fields_for(backend)}")
        print(f"\n{'字段':<24}{'当前值':<20}{'渲染类型':<14}{'可用选项/备注'}")
        print("-" * 78)
        for key in visible_fields_for(backend):
            value = current.get(key, "") or ""
            ro = key in read_only_fields_for(backend)
            label = CONFIG_LABELS.get(backend, CONFIG_LABELS["codex"]).get(key, key)
            if key == "model":
                opts, custom = model_options(available, value)
                warn = model_warning(available, value)
                prov = current.get("model_provider", "")
                pmw = provider_mismatch_warning(available, value, prov)
                render = "只读文本" if ro else "下拉(ChoiceField)"
                note = f"选项={opts}"
                if custom:
                    note += "（自定义项）"
                if warn:
                    note += f" | 警告:{warn}"
                if pmw:
                    note += f" | 警告:{pmw}"
                if not available:
                    note += " | 清单空->中性提示，不假警告"
                print(f"{label:<24}{value:<20}{render:<14}{note}")
            elif key == "model_provider":
                render = "只读文本" if ro else "下拉(ChoiceField)"
                opts = provider_options(backend, available, value) if not ro else []
                print(f"{label:<24}{value:<20}{render:<14}{'选项=' + str(opts) if not ro else 'claude 后端只读展示'}")
            else:
                render = "下拉(ChoiceField)" if key in ("sandbox_mode", "approval_policy") else "文本框"
                print(f"{label:<24}{value:<20}{render:<14}")

        # 越界字段检查：cli-config 返回但不在该后端可见集的字段 -> 进「脱敏只读」而非编辑
        extra = sorted(set(current.keys()) - set(visible_fields_for(backend)))
        if extra:
            print(f"\n[脱敏只读 nested] {backend} 配置中不属于本后端可见集的键: {', '.join(extra)}（只读展示，不编辑）")
        else:
            print("\n[脱敏只读 nested] 无越界字段")

    # ---- 账本 /model-pool ----
    print("\n" + "#" * 78)
    print("# 账本 /model-pool（模型选择器数据源）")
    print("#" * 78)
    pool_models, pool_data, pool_err = get_model_pool(ledger_base, ledger_token)
    if pool_models is None:
        print(f"[model-pool] -> N/A（{pool_err}）")
    else:
        rev = pool_data.get("revision", "N/A")
        default = pool_data.get("default_model", "N/A")
        print(f"[model-pool] revision={rev} default_model={default} 共 {len(pool_models)} 条")
        print(f"{'backend':<12}{'model':<32}{'routable_scope':<14}{'pool':<10}decision")
        for m in pool_models:
            print(f"{(m.get('backend') or 'N/A'):<12}{(m.get('model') or 'N/A'):<32}"
                  f"{(m.get('routable_scope') or 'N/A'):<14}{(m.get('pool') or 'N/A'):<10}"
                  f"{m.get('decision') or 'N/A'}")
        # 无 backend 字段的旧条目保留判定
        no_bk = [m.get("model") for m in pool_models if not m.get("backend")]
        print(f"[model-pool] 无 backend 字段的旧条目: {no_bk if no_bk else '（无，全部带 backend）'}")

    print("\n" + "=" * 78)
    print("done")


def read_token(path):
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


if __name__ == "__main__":
    sys.exit(main())
