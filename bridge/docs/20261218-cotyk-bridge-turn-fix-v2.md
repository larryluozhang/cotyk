## 背景（2026-12-18 北京时间，owner 会话 9557653c 实证）

**现象**：桥 9102（kimi SDK 后端）会话 9557653c 最后正常输出 00:47:59。08:54 / 08:55 / 08:59 三次 `POST .../prompts` 返回 200，`~/.kimi-bridge/data/audit.jsonl` 只有 write、**无 turn_end_audit**，`wire_activity.jsonl` 只有 size=0 running、context.jsonl 只追加 user 行（checkpoint 连续），零 assistant/tool 输出、零日志。客户端表现为"发了消息没反应"。

**已定位根因（`bridge/kimi_sdk_backend.py`，HEAD 0c87a5f / 1.7.8）**：
1. `_turn()`（约 750-819 行）`except Exception` 只 `hub.broadcast_ops(turn.upsert failed)`——不写 log、不落 audit、不落 jsonl。SDK 抛任何异常（`SessionStateError`、`LLMNotSet`、provider 报错等）客户端看不到、运维查不到。
2. `_SdkHandle.ensure()`（450-526 行）仅内存单个 `Session`，没有对"SDK 会话已 closed / still running / 状态失同步"的自愈；`send()` 只看内存 `self.busy`。`busy=True` 但 `_task` 已 done 时新 prompt 进 queue 永远没人消费。
3. `turn_end_audit` 只在无异常路径执行。

## 本次范围（owner 追加，完整版）

### A. 可观测性（必需）
1. **turn 失败可见**：`_turn()` 异常路径补 `log.exception(...)`；`audit.log_event(event="kimi_turn_failed", endpoint="kimi_sdk_backend", summary="kimi turn failed sid=…: <ExcType>: <msg>"[:300], session_id=…, error_type=…, error=…[:300])`（参考 `_on_turn_timeout` 的 `kimi_turn_timeout` 写法，全部 try/except 包裹）；异常路径也走 `turn_end_audit` 收尾（不重复）。
2. **SDK 状态自愈**：`Session.resume()` 返回已 closed / 不可用的会话，或 `Session.prompt()` 抛 `SessionStateError`（"already running" / "closed"）→ `await handle.close()` 后重新 resume 并**重试一次**；仍失败走 a 的失败可观测路径。`send()` 中 `self.busy` 为 True 但 `self._task is None or self._task.done()` → 修正 busy=False 直接起新轮，不排队。
3. **进行中标志**：确保每轮从开始到结束都有明确的 `turn.upsert` 状态（`running` → `completed` / `failed` / `cancelled`），包括失败与取消路径；`GET /api/v1/sessions/{id}` 的 `busy` 与真实 task 状态一致（`busy` 只在 `_turn` 真正结束时才复位）。
4. **LLM 调用失败/重试可见**：kimi agent-sdk / kimi_cli 在 step 内的 LLM 重试或失败，要让桥能感知并广播给客户端——桥侧在 `_MessageAggregator.feed()` 对 SDK 的 status/错误类 wire 消息（如 `StatusUpdate` 里的 retry/retrying 信息、或 `StepInterrupted` 后的重试）产出 `op` 事件（建议 `{"op":"llm.retry","attempt":n,"max":m,"reason":…}` / `{"op":"llm.failed",…}`，或复用现有 `status` op 的结构化字段）；具体 wire 类型名以 `~/.venvs/kimi-sdk/lib/python3.12/site-packages/kimi_cli/wire/` 和 `kimi_agent_sdk` 实际定义为准（去读源码确认，不要猜）。若是 SDK 未暴露重试信号，则至少把 LLM 级异常（provider error / 429 / 超时）在 `_turn` 异常路径里以 `llm.failed` op + audit 体现，并在 ws 断线重连后可从 transcript/状态接口查到。
5. **子代理可见**：`SubagentEvent` wire 消息当前只 `{"op":"subagent","event":_dump(msg)}` 原样转发（约 1046-1047 行）。补齐：子代理启动/结束/中间事件的结构化 op（`subagent.started`/`subagent.event`/`subagent.finished`，带子代理 id 或名称、状态），且**子代理自身的 token 窗口（context window）用量**——子代理的 `_usage`/token_count 若在 SDK wire 里可见则一起带上，客户端可据此显示每个子代理的"分窗口"。若 SDK wire 里拿不到子代理 token 用量，明确写明并在交付报告注明数据源限制。
6. HTTP 契约保持兼容：仍 `200 {"status": "running"|"queued"}`，新增 op 仅是 WS/transcript 追加；不引入新依赖。

### B. 验收（写入交付报告）
- 新增 `tests/` 单测（mock 假 handle，参考 `tests/test_kimi_sdk_backend.py` 风格）：
  a) fake handle.run 抛 `RuntimeError("boom")` → audit 出现 `kimi_turn_failed`、`busy=False`、queue 不残留、broadcast 过 `turn.upsert failed`；
  b) fake handle.run 第一次抛 `SessionStateError("Session is already running")`、第二次成功 → 成功且 busy 回 False；
  c) `busy=True` 且 `_task` done 时 `send()` 直接起新轮不排队；
  d) 正常轮次仍产生 `turn_end_audit`（不回归）；
  e) SubagentEvent 产生 `subagent.*` 结构化 op（带 id/状态），LLM 重试信号产生对应 op（按实际 SDK 信号能造多少测多少）。
- 跑 `python3 -m pytest tests -q`（项目约定命令）全绿。
- `pyproject.toml` version 升 `1.7.9`，`CHANGELOG.md` 顶部新增 `## [1.7.9] - 2026-12-18` 条目（含上述修复点与实证会话 9557653c）。

## 约束
- 仓库 `/Users/cherrot/cotyk-bridge`，分支基线 `main`，只在本仓库内改动。
- 不要提交/推送、不要重启 9102、不要动 146。
- 只读实证文件：`~/.kimi-bridge/data/audit.jsonl`（08:54/08:55/08:59 只有 write 无 turn_end_audit）、`~/.kimi-bridge/data/wire_activity.jsonl`、`~/.kimi-code/sessions/68348572c9685d0f96e13d488dddcb3f/9557653c-61e7-46e5-89dc-542999120a96/context.jsonl`（不得修改）。
