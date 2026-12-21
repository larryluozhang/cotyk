## 背景（2026-12-18 北京时间，owner 会话 9557653c-61e7-46e5-89dc-542999120a96 实证）

**现象**：桥 9102（kimi SDK 后端，in-process kimi-agent-sdk）上，会话 9557653c 最后一轮正常输出在 00:47:59（profile model=unwalled/auto:kimi，permission_mode=yolo）。之后用户 08:54:11 / 08:55:50 / 08:59:48 三次 `POST /api/v1/sessions/9557653c.../prompts`（"？"、"你完成了吗？"、"？"）全部返回 HTTP 200，`~/.kimi-bridge/data/audit.jsonl` 只有 `write` 事件、**没有任何 `turn_end_audit`**，`wire_activity.jsonl` 只有 size=0 的 running（无任何帧），`~/.kimi-code/sessions/68348572c9685d0f96e13d488dddcb3f/9557653c.../context.jsonl` 只追加了 user 行（checkpoint 编号 0→256 连续），**零 assistant / 零 tool 输出、零日志**。客户端表现为"发消息没反应"。

**已定位的根因（代码层，均在 `bridge/kimi_sdk_backend.py`，HEAD 0c87a5f / v1.7.8）**：
1. `_turn()`（约 750-819 行）`except Exception as e:` 只做 `hub.broadcast_ops(turn.upsert failed)`——**不写日志（无 logging.exception）、不落 audit（无 kimi_turn_failed 等事件）、不落 jsonl**。SDK 抛任何异常（`SessionStateError("Session is already running"/"Session is closed")`、`LLMNotSet`、`Session.resume` 失败回落 `Session.create`、provider 报错、SDK 层抛出的其它异常）客户端都看不到、运维也查不到 → "发了消息没反应".
2. `_SdkHandle.ensure()`（约 450-526 行）只有一个内存 `Session` 对象，`cfg=(model, permission_mode)` 变化时 `await self.close()` 再 resume；`KimiSdkSession.send()` 只看内存 `self.busy` 决定 running/queued。没有对"SDK 实际不可用/已关闭/仍认为 running"的自愈：resume 得到的 Session 若已 closed 或 `_cancel_event` 未清，下一次 prompt 会立刻 `SessionStateError` 然后被 1 吞掉。
3. `_turn()` 结束（正常/异常/取消）后 `turn_end_audit.audit_turn_end` 只在无异常路径执行；异常路径无任何收尾审计。
4. 以上任一失败时 prompt API 早已返回 200 `running`，客户端 reconcile 也查不到失败状态。

## 需要做的修复（最小改动，保持现有契约与测试风格）

1. **失败可观测**：`kimi_sdk_backend.py` 的 `_turn()` 异常路径（非取消）补：
   - `log = logging.getLogger(__name__)`（或模块现有 logger）`log.exception("kimi turn failed sid=%s", self.session_id)` 写入 uvicorn 日志；
   - `from . import audit; audit.log_event(event="kimi_turn_failed", endpoint="kimi_sdk_backend", summary=f"kimi turn failed sid={self.session_id[:8]}: {type(e).__name__}: {e}"[:300], session_id=self.session_id, error=..., error_type=type(e).__name__)`（参考 `_on_turn_timeout` 里 `kimi_turn_timeout` 的写法，异常全部 try/except 包裹不得阻断收尾）；
   - 异常路径同样走到 `turn_end_audit` 收尾（放 finally 或异常分支末尾，确保不重复）。
2. **SDK 状态自愈**：新增小块逻辑（写成一个私有方法，便于单测）：
   - `_SdkHandle.ensure()` / `Session.resume()` 返回的 session 若已 `_closed` 或不可用，或 `Session.prompt()` 抛出 `SessionStateError`（class name == "SessionStateError"，msg 含 "already running" 或 "closed"），关闭旧 Session（`await handle.close()`），重新 resume/新建一个 Session 并重试 prompt **一次**；
   - 重试仍失败则走第 1 条的可观测失败路径（记录 + audit + failed op）。
   - `KimiSdkSession.send()` 中 `self.busy` 为 True 但 `self._task is None or self._task.done()`（进程内状态失同步）时，修正 busy=False 直接起新轮，而不是把 prompt 排进永远没人消费的 queue。
3. 不改变 HTTP 契约（仍 `200 {"status": "running"|"queued"}`）；不引入新依赖。

## 验收（写入交付报告）

- 新增/更新 `tests/` 单测（可 mock 假 handle，参考 tests 里已有的 kimi sdk backend 测试风格）：
  - a) fake handle.run 抛 `RuntimeError("boom")` → audit.jsonl 出现 `kimi_turn_failed` 事件且 busy 回到 False、queue 不残留；
  - b) fake handle.run 第一次抛 `SessionStateError("Session is already running")`、第二次成功 → prompt 成功，busy 回 False；
  - c) `busy=True` 且 `_task` 已 done 时 `send()` 直接起新轮不排队；
  - d) 正常轮次仍产生 `turn_end_audit`（不回归）。
- 跑 `python3 -m pytest tests -q`（或项目约定的测试命令）全绿，在交付报告写出命令与结果。
- `pyproject.toml` version 升 `1.7.9`，`CHANGELOG.md` 顶部新增 `## [1.7.9] - 2026-12-18` 条目（含上述修复点与实证会话 9557653c）。

## 约束

- 仓库 `/Users/cherrot/cotyk-bridge`，分支基线 `main`，只在本仓库内改动。
- 不要提交/推送（门禁与合并由账本调度器做，G1 自动圈定）；不要重启 9102 或动 146。
- 相关实证文件：`~/.kimi-bridge/data/audit.jsonl`（08:54/08:55/08:59 只有 write 无 turn_end_audit）、`~/.kimi-bridge/data/wire_activity.jsonl`、`~/.kimi-code/sessions/68348572c9685d0f96e13d488dddcb3f/9557653c-61e7-46e5-89dc-542999120a96/context.jsonl`（可只读查看，不得修改）。
