# FIX-SELECT-TOOLS-400：daemon 注入的 select_tools schema 缺顶层 type 致模型 400

## 背景（调查已实锤，直接信下面的结论）

会话 `session_f1e8dadd-60d7-4ef4-ab58-4a9c9b91e8ca`（mac 原生 daemon 2.9.0
会话）反复报：
`tools.function.parameters.type is required and must be "object"`（HTTP 400）。

根因链（已验证）：
- daemon 注入动态工具加载工具 `select_tools`（二进制内 SELECT_TOOLS_TOOL_NAME）
- 请求序列化 `kosong/chat_provider/kimi.py` `_convert_tool`：`tool_to_openai`
  把 `Tool.parameters` 原样塞进 `function.parameters`；`ensure_property_types`
  （`kosong/utils/jsonschema.py`）按设计**只补嵌套 property 的 type、永不碰
  顶层**——select_tools 顶层缺 `type:"object"` 时直接透传给 Kimi → 400
- 证据：失败会话 76 工具 vs 好快照 75 工具 diff 仅多 select_tools；父会话
  同 75 工具零报错；失败后 56s 重试仍挂（排除超时竞态）；兄弟会话全干净
- ⚠️ 随工具数/上下文增长任何会话都可能激活 select_tools（父会话 75 工具
  未激活、fork 后 76 激活），不根治会持续复发

## 修什么（三件事，按序）

### 1. 本机兜底补丁（P1，一行级）
生产 venv：`/Users/cherrot/.venvs/kimi-sdk/lib/python3.12/site-packages/`
- 改 `kosong/utils/jsonschema.py` 的 `ensure_property_types`：外层 schema
  缺 `type` 时补 `"type": "object"`（当前 docstring 明确不碰外层——把
  兜底加上，注释写明 2026-12-08 select_tools 实证）。注意只在外层缺 type
  时补，不破坏既有语义。
- **关键风险：venv 被 pip 升级覆盖会丢补丁**。配套：在
  `/Users/cherrot/cotyk-bridge/scripts/` 放 `patch-kosong-toptype.py`
  （幂等打补丁脚本，桥启动前可跑；并写进桥 README 的运维节）。桥
  （9102）重启后 SDK 路径即免疫。
- 改完跑桥 kimi 相关单测（cotyk-bridge 仓
  `./.venv/bin/python -m pytest tests/test_kimi_sdk_backend.py -q`）确认
  无回归（cotyk-bridge 自己的 venv 若是另一份 kosong 也要打同补丁并记录）。

### 2. 上游 issue（P0 根治，必须做）
用 gh CLI（已登录 larryluozhang，走 https_proxy=http://127.0.0.1:7890）
在 MoonshotAI/kimi-code 开 issue：
- 标题：daemon-injected `select_tools` tool missing top-level `type:"object"` in request serialization → all turns 400
- 正文带：完整错误文本、traceId 05ffb38d55c13af974b5b6a160909043、
  版本 2.9.0、证据链（76 vs 75 工具 diff、父会话对照、kosong
  ensure_property_types 不碰顶层的代码位置）、建议（注入处补顶层 type；
  或 ensure_property_types 兜底）。issue 链接写进交付报告。

### 3. select_tools 关停开关（P2 规避）
在 daemon 二进制/配置里找关闭 tool_select/select_tools 注入的手段：
- `strings ~/.kimi-code/bin/kimi | grep -i "tool_select\|select_tools\|KIMI_.*TOOL"`
  找环境变量/feature flag；
- `~/.kimi-code/config.toml` 有无相关配置项；
- 若找到（如某 env），配置到 daemon 的 launchd plist
  （~/Library/LaunchAgents/com.cherrot.kimi-web.plist）并重启 daemon
  验证（重启会杀在跑 turn——先查 50 个会话 busy 数，全闲再 kickstart，
  脚本参考 /tmp/kimi_daemon_watch_restart.sh 的双确认思路）；
- 找不到就在报告里写明"无开关，等上游"。

## 红线
- 改 venv 前先备份原文件（.bak-原始版本号）；补丁幂等可重入。
- daemon 重启必须全会话闲（busy=0 双确认），否则等下一轮。
- 上游 issue 用英文、事实陈述，不情绪化。

## 交付
- venv 补丁 + 幂等补丁脚本 + 桥 README 运维节
- 上游 issue 链接
- 关停开关结论（有则已配置生效并验证，无则写明）
- 验证证据：补丁后同一模型发一条带工具选择的请求 200（可用
  ~/.venvs/kimi-sdk 的 python 起个最小 SDK 会话冒烟）
