# FIX-SUBAGENT-TURNS：kimi 子代理事件解析修复 + 只读子代理 turns 端点（cotyk-bridge v1.7.11）

开工先 `git pull --rebase`（本机 ~/cotyk-bridge 当前 origin/main HEAD `908a30f`，pyproject 已为 `1.7.10`——1.7.10 已被 `0304975 merge workspaces` 占用，本次版本号用 **1.7.11**）。
仅改后端桥；不改客户端、不 push、不重启 9102。

## 背景（已实证，勿重复排查）
- 1.7.9（`87965a1`）在 `bridge/kimi_sdk_backend.py` `_MessageAggregator._subagent_ops`（约 1175-1240 行）新增了 `subagent.started/event/finished` op，但实测用真实 `kimi_cli.wire.types.SubagentEvent`（`~/.venvs/kimi-sdk` 内 `kimi-agent-sdk 0.0.6`）喂 `StatusUpdate` 时发现：
  - `_dump(msg)` 对 `SubagentEvent.event` 使用 `field_serializer` 输出的是**无 `type` 字段的裸 payload dict**（如 `{"context_usage":..., "context_tokens":...}`），导致 `inner_type = inner.get("type")` 为空 → `subagent.event` 的 `event_type` 恒 `""`，`StatusUpdate` 的 `usage` 累积也进不去（`usage` 恒 `{}`）。
  - 嵌套 `TurnEnd` 同理丢失类型，无法即时触发 `subagent.finished`。
- 原生 kimi-web 的子代理交互是：主对话显示子代理卡片 → 点开调用 `GET /api/v1/sessions/{sid}/agents/{agent_id}/turns` 只读查看子代理完整对话。
- 桥现状：`bridge/api_interactions.py:253` 只有硬编码 `@router.get("/{session_id}/agents/main/turns")`，内部直接调 `get_turns`（读主会话历史），**没有 `/{agent_id}/turns`**。
- 子代理真源转录实证（SDK 会话 9557653c 实测子代理 `ab6a79f00`）：
  - SDK 会话目录定位函数：`bridge/kimi_sdk_backend.py:271 find_sdk_context(session_id)`（返回 `~/.kimi-code/sessions/<cwd哈希>/<sid>/context.jsonl`）与 `wire_canonical.locate_main_wire`。
  - 子代理文件位于同一会话目录下：`<session_dir>/subagents/<agent_id>/{wire.jsonl,prompt.txt,context.jsonl,meta.json}`。
  - `<session_dir>/subagents/<agent_id>/wire.jsonl` 是 **native wire 格式**（`{"timestamp":..., "message":{"type":"StepBegin"|"StatusUpdate"|"TurnEnd"|"ToolCall"|...,"payload":...}}`），`bridge/wire_canonical.py` 已有 `looks_native(path)`（约 610 行）与 `parse_native_wire(path)`（约 597 行，返回 canonical 消息记录，与 `wire_to_records` 同结构），可直接复用。

## 改动要求

### 1. 修复 `_subagent_ops` 内层事件类型解析（`bridge/kimi_sdk_backend.py`）
- 在 `_subagent_ops` 中优先用 `getattr(msg, "event", None)` 的原生对象类型名（`type(raw_ev).__name__`）作为 `inner_type` 首选；仅当 `raw_ev` 是 dict 或类型名为空时，再从 dump 的 `inner.get("type")` 取。
- 保证真实 `SubagentEvent(StatusUpdate(...))`：
  - 首条事件 → 发 `subagent.started` + `subagent` + `subagent.event`（注意：当前代码 `if not st.get("started"): return ops` 会把首条事件的 `subagent.event` 吞掉，连首条 StatusUpdate 的 usage 也丢了；修复为 `started` 不提前 return，继续追加 `subagent.event`）。
  - `subagent.event` 的 `event_type` 为 `"StatusUpdate"`，且 `usage` 带 `context_tokens`、`max_context_tokens`、`context_usage`、`token_usage`。
  - `SubagentEvent(TurnEnd())` → `inner_type == "TurnEnd"` → 发 `subagent.finished`，且之后 `flush_subagents()` 不重复发。

### 2. 新增只读子代理 turns 端点（`bridge/api_interactions.py` + `bridge/kimi_sdk_backend.py` 辅助函数）
- 路由：`GET /api/v1/sessions/{session_id}/agents/{agent_id}/turns?page_size=50&before_ordinal=0`。
  - **必须放在 `/{session_id}/agents/main/turns` 之后**（或显式在 handler 内特判 `agent_id == "main"` 委托 `get_turns`），确保 `/agents/main/turns` 现有行为完全不变。
- 数据来源分两类：
  1. **native 会话**（`api_sessions.is_native_session(session_id)` 为真，且 `agent_id != "main"`）：若原生服务可达，转发到原生 `GET /api/v1/sessions/{sid}/agents/{agent_id}/turns`（在 `bridge/kimi_native_proxy.py` 加对应只读方法，复用 `_request`；返回原生 `data` 或映射为桥 `{turns, has_more}` envelope，与 `api_interactions.get_turns` 同形）。
  2. **桥/SDK 会话（或本地可读子代理 wire）**：
     - 定位 `<session_dir>`（`find_sdk_context(session_id)` 或 `wire_canonical.locate_main_wire(session_id)` 的父目录；native 布局取 `agents/main` 的上一级）。
     - 读取 `<session_dir>/subagents/<agent_id>/wire.jsonl`。
     - 安全校验：`agent_id` 只允许 `[A-Za-z0-9_-]{1,64}`（拒绝 `..`、`/`、`\`），解析后的路径必须 `resolve()` 仍在 `<session_dir>/subagents/` 内；找不到返回 `envelope(code=40404, msg="子代理转录不存在")`。
     - 用 `wire_canonical.looks_native` + `parse_native_wire` 把子代理 wire 解析为消息记录；子代理若只有 `context.jsonl`（无 `wire.jsonl`），回退读 `context.jsonl`（复用 `_wire_to_records`）。
     - 复用 `aggregate_turns` 把记录聚合成 `{ordinal, items}`，按与 `get_turns` 相同的“最新在前、turn 内时间正序、条数+600KB 字节双上限、before_ordinal 分页”返回 `envelope({"turns": page, "has_more": has_more})`。注意：给每个 turn/item 标记只读来源（如 turn 增加 `"agent_id": agent_id`、`"readonly": True`，不破坏现有字段）。
     - 补充元信息：若 `<session_dir>/subagents/<agent_id>/meta.json` 存在，读取 `subagent_type`/状态等放入 `envelope` 的 `meta` 字段（缺失不报错）。
- 在 `contracts/openapi.yaml` 登记新端点。

### 3. 版本与测试
- `pyproject.toml` version 改为 `1.7.11`；`CHANGELOG.md` 顶部新增 `## [1.7.11] - 2026-12-18` 说明（保留 1.7.10 在下）。
- 新增/扩展单测（`tests/test_kimi_sdk_backend.py` 或新测试文件，建议 `tests/test_subagent_turns.py`）：
  1. 真实 `kimi_cli.wire.types.SubagentEvent` 包装 `StatusUpdate` → `started` + `event(event_type="StatusUpdate", usage 非空)`；包装 `TurnEnd` → `finished` 且 `flush_subagents` 不重复。
  2. `GET /sessions/{sid}/agents/{agent_id}/turns` 读取临时构造的 `subagents/<aid>/wire.jsonl`（native wire 样例行）→ 返回含 user/assistant/tool 的 turns，且主会话历史不被污染。
  3. `agent_id` 路径穿越（`..%2F` 或 `../`）→ 拒绝（400/404），不读目录外文件。
  4. 不存在的 `agent_id` → `code=40404`。
  5. `/agents/main/turns` 回归测试：行为与改动前一致。
  6. native 会话代理分支单测（mock `kimi_native_proxy`）。

## 验收
- G0：`python3 -m pytest tests/test_kimi_sdk_backend.py tests/test_subagent_turns.py tests/test_api27_interactions.py -q`（若新建测试文件需包含在命令内；必须用项目 venv 或可运行的 python 环境实际跑通）。
- 交付报告写清：修改文件清单、G0 通过数、原生 `:58627` 实测 `GET /api/v1/sessions/session_f79228ba-ed78-4fef-9324-a8c71273c1c9/agents/main/turns` 路由存在（此前已验证原生有 `agents/{agent_id}/turns`）。
- 不 push、不重启 9102。
