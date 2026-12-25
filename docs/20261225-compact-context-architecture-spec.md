# COTYK `/compact` 与上下文用量（Context Usage）修复及桥运行时收敛规格书

> 日期：2026-12-25（北京时间）
> 形成方式：基于本机源码核验与真机实测提出初稿 → 与 ChatGPT 进行 **3 轮对抗讨论**（期间用本机二进制、原生 OpenAPI、Claude 2.1.301 真机进程输出、账本 `bridge-proxy` 源码逐条纠偏）→ 最终收敛规格。
> 对照源码：146 `/mnt/存储/research-repos/t3code` 已从 12-01 旧版快进到 12-24 最新 `2f4fc5491`（快进 7900 commits）。
> ChatGPT 原始会话：https://chatgpt.com/c/6b2e0fe3-4568-83e8-8c03-49fba243ea90

---

## 1. 一句话结论与架构定位

- **不推倒 COTYK 骨架**：保留「中心账本（`task-ledger` 管派工/Attempt/Gate/Approval）+ 每机桥（管本机 Session Runtime / Harness 协调）+ 三端客户端」，不引入 Effect-TS、不建完整事件溯源 EventStore、不重写三端 UI 数据模型。
- **Kimi 收敛到单一主通道：原生服务（`:58627`）HTTP + 新协议 WS `subscribe`**。
  - 不再把进程内嵌 `kimi-agent-sdk` 1.45 的 `bridge_owned` 会话作为主路径；P0 对这类存量会话的 `:compact` **显式返回不支持（业务码 40911）**，不再维护其假成功压缩。
  - P0 **不走 `kimi acp` 作为默认执行路径**（2.9.0 实测 ACP 无 `_session/steering`、busy 时 `session/prompt` 直接抛 `turn.agent_busy`、`compaction_update` 能力未证实，且 ACP 与原生服务共享底层 `session.occupied` 会话锁，双驱动并行有锁冲突与双写风险）。ACP Driver 留作未来接长尾 CLI 的可选扩展，绝不用它去 resume 已被别处持有的原生会话。
- **Claude 压缩必须在原长驻进程执行**：桥为每个活跃 Claude 会话养着长驻 `claude -p --input-format stream-json --output-format stream-json` 进程；现在另起一次性 `claude -p /compact` 是「压了磁盘、没压长驻进程内存」，属于运行时上下文分叉 bug，必须改为向原长驻进程 stdin 发 `/compact` 并在同一进程内做串行排队和 stdout 栅栏收集。
- **账本与桥职责边界**：Task 是否通过门禁由 `task-ledger` 裁决；Harness turn / compact 是否成功由桥 OperationManager + ProviderDriver 裁决。P0 不改账本派工、Attempt、G0/G1 核心。

---

## 2. 经源码与真机核实的关键事实（讨论中推翻的旧认知）

### 2.1 Kimi
1. **本机原生服务版本为 `2.9.0`**（2.7+ 新 WS 协议）。其 WS `/api/v1/ws` 的 `COMMAND_TYPES` 只有 `subscribe / unsubscribe / task.watch / task.unwatch / task.stop / task.background`，**已移除 `client_hello` / `subscribe_v2`**（收到旧握手不回复也不关闭）。
2. **原生 `subscribe` 能力**（实测发送 `{type:"subscribe", request_id, session_id, agent_ids:["main"]}`）：立即依次下发 `response(code:0)` → `task.list` → `agent`（含 `compacting` 布尔值）→ `context`（含 `context_tokens`、`max_context_tokens`）→ `goal` → `todo` → `turns`（当前页历史 turns + `has_more`）。**schema 无 `last_sequence` 游标参数**，断线恢复只能重新 subscribe 拿新快照。
3. **原生 HTTP 在 2.9.0 已具备 steer / cancel / 幂等 / profile 能力**（`/openapi.json` 共 129 路径实测）：
   - `POST /sessions/{id}/prompts` body 支持 **`prompt_id`（幂等键）**；另有 `POST /sessions/{id}/steer`（回合中直接插入消息）与 `POST /sessions/{id}/prompts:steer`（注入已排队 prompt_ids）、`:cancel`、`:wait`、`:takeover`、`:reload`。
   - `POST /sessions` 与 `POST /sessions/{id}/profile` 的 `agent_config`（`model`、`thinking`、`permission_mode`、`plan_mode` 等）是**严格 session 级**（路径绑 `{session_id}`，OpenAPI 描述 `Update session profile`），不是 server 全局配置。派工任务可用「专属新 session + 独立 worktree + 创建/profile 指定 `agent_config`」实现隔离，**无需为此引入 ACP**。
4. **原生跨进程会话锁**：二进制源码有 `session.occupied`（"Session is in use by another client", retryable）与 `session.stale`（"Session was updated by another client", action 要求 reload）以及 `withStaleReload()`。`takeOverLock()` 注释明确警告：**踢锁不会杀死旧进程，旧进程仍在跑时两个进程都会写同一 session 直到 idle**。因此桥**严禁自动 takeover**，遇到 `session.occupied` 直接作为冲突返回。
5. **原生 `:compact` 只 `begin()` 不 await**：`compactSessionAction` 启动后台 `compactionWorker` 后立即 `reply.send(okEnvelope({}, req.id))`。真正的终态在后续异步产生：
   - 原生 WS 推 `compaction.started` / `compaction.completed`（`result` 含 `tokensBefore/tokensAfter/compactedCount`）/ `compaction.cancelled`。
   - **注意：`compaction.cancelled` 的 payload 只有 `{type}`，没有 `error` 字段**（AsyncAPI 契约核实）。失败详情只在 `type:"error"` 帧或 `wire.jsonl` 的 `full_compaction.cancel.error.{code,message}` 里（本机实测多条 `compaction.failed`：`APIProviderQuotaExhaustedError` 周额度耗尽、`APIProviderRateLimitError` 429）。桥收到 cancelled 必须到**本次 wire 区间**读取匹配 `full_compaction.cancel` 提取 `error.message`（最多等 ~1s 写盘窗口，间隔 100~200ms）。
   - 原生 `:compact` 启动前已有压缩在跑时会同步返回 `code:40910`（`"A compaction is already running..."`）——必须**直接判本次失败**，绝不去关联或抢前一个压缩的结果。
   - 压缩耗时实测有 **24.1s、31.1s** 样本（因此 30s 超时不够用）。
   - **压缩不减少历史 turns 条数**：压缩后 `GET /agents/main/turns` 依然原样返回 ordinal 17/18/19 全部历史 turn（压缩只改模型上下文 context，不删历史记录）。所以桌面 `Api.compactSession` 里「超时后重拉历史看条数是否变少」的逻辑**100% 失效**，P0 必须删除。

### 2.2 Claude（2.1.301 真机长驻 `stream-json` 进程实测）
向同一长驻进程先跑完普通 turn、再发 `/compact`，实测两种失败形态：

- **形态 1（历史不足）**：
  ```
  system/status {} → system/status {compact_error:"Not enough messages to compact."}
  → system/init（CLI 重发 init）→ assistant text "Not enough messages to compact."
  → result {subtype:"success", is_error:false, result:"Not enough messages to compact.", num_turns:0}
  ```
- **形态 2（LLM 400 压缩失败）**：
  ```
  system/status {status:"compacting"}
  → system/status {status:null, compact_result:"failed", compact_error:"Error during compaction: API Error: 400 ..."}
  → system/init → assistant text "Error during compaction: ..."
  → result {is_error:false, num_turns:0, ...}     // is_error 仍是 false！
  ```
- **核心铁律**：
  - **`result` 只是「本次指令 stdout 消费完毕」的栅栏（barrier），不是成功证据**。`is_error:false` 在压缩失败时照样出现。
  - **禁止用 `num_turns >= 1` 兜底判成功**。
  - 成功证据（OR 关系，但**失败证据优先级高于成功证据**）：`compact_result in {"success","succeeded"}` **或** 收到 `compact_boundary`（`system` 消息 `subtype:"compact_boundary"`，或字段布局兼容）。（注：ChatGPT 外部检索到 2.1.295 成功样本含 `compact_result:"success"` + `compact_boundary`；2.1.301 本机因测试网关 `cc-main` profile 无启用模型只拿到失败样本，**Wave 2 必须补录一份 2.1.301 成功压缩的真实 stdout fixture**）。

### 2.3 旧客户端 HTTP 兼容的硬约束（为什么放弃「150s 心跳」）
- **桌面 `MiniHttp`**：支持 chunked 解码，但超时是 `watchdog.schedule({ch.close()}, timeoutMs)` **绝对墙钟**（180s），收到字节不重置。
- **Android**：OkHttp `readTimeout = 30s`、未设 `callTimeout`；**iOS**：`URLSession.shared`，`timeoutInterval = 30s`（`timeoutIntervalForRequest`）。
- **账本 `bridge-proxy`**（`ledger/bridge_tokens_api.py`，手机 `proxy://` 档案必经）：
  - 上游 `_http_client = httpx.AsyncClient(timeout=30.0)`；
  - **非流式代理**：`await client.request(...)` 一次性收完上游 body 再包成 `{"ok":True,"bridge":route,"status":status,"data":...}` 返回——**上游发来的任何空白心跳全部在中间层被缓冲吞掉，手机在 30s 内收不到任何字节**；
  - **上游 HTTP status >= 400 一律改写为代理 HTTP 502**；
  - **路径白名单** `_PROXY_ALLOWED_PREFIXES` 只含 `/api/v1/sessions`、`/api/v1/heartbeat`、`/api/v1/healthz`、`/api/v1/devices`、`/api/v1/artifacts`、`/api/v1/workspaces`、`/api/v1/models`、`/api/v1/meta`（且只放行 GET/POST）——**`/api/v1/operations/{id}` 不在白名单会被 403**，所以 Operation 查询必须放在 **`GET /api/v1/sessions/{sessionId}/operations/{operationId}`** 下（无需改账本）。
- 结论：所有业务失败（含 pending、unknown）**统一用 HTTP 200 + 数字型非零 `code` 信封**（不能用字符串 `code`，桌面 `optInt` 会把非数字字符串读成 0 误判成功！）。三端旧客户端的 `checkAuth`/`unwrap` 对「HTTP 200 + 非零数字 code」都会抛业务异常并展示 `msg`，且能原样穿过账本代理。

### 2.4 Token 用量（`context.usage`）兼容红利
- 三端旧版客户端**已经认识现有 `meta.merge` 里的 `agent.contextTokens` / `maxContextTokens`**（桌面 `WsClient.kt`、Android `ConnectionManager.kt:700` 与 `WsClient.kt:281` 均已实现）。
- 因此桥 Driver 在发出新 `context.usage` op 的同时，**同步发一条现有 `meta.merge`（`meta.agent.contextTokens` = 真实当前上下文占用，`maxContextTokens` = 已知真实上限）**：**旧版 App 不升级也能立即恢复显示 Kimi 会话 token 用量**；新版 App 优先用带 `isEstimate`/`source`/null 语义的 `context.usage`。
- 未知用量用 `null`（不要用 `0`），`maxTokens` 未知也用 `null`（不要用 `1048576` 1M 假上限冒充确定值）。

---

## 3. 协议契约（WS 与 HTTP）

### 3.1 WS 包装方式与字段风格
- **三个新事件全部作为 `op` 放进现有 `transcript.ops` 帧里下发**（不发独立顶层 `type`）。
  - 理由：三端旧客户端的 `handleOld` / `ConnectionManager` 外层只分发 `transcript.ops`，收到不认识的新顶层 `type` 直接丢弃；放进 `transcript.ops` 后，旧客户端 `when(op)` 落到 else 分支安全忽略，新客户端只需在 `dispatchOps` 里加 3 个分支。**三端外层 WS 握手 P0 保持不变**（不急着把 Android/iOS 改成新协议 `subscribe`，那放到 P1 做能力清理时再评估）。
  - 注意桥 `ws.py` 现有旧协议 `transcript.ops` 的外层结构是 `{"type":"transcript.ops", "payload":{"ops":[...]}}`（见 `ws.py:_send_legacy`），下发时保持桥现有 envelope 形状，**只往 `ops` 数组里加新 `op` 对象**。下面 schema 里的 `op` 对象字段全部用 **camelCase**（与 `turn.upsert`、`meta.merge` 一致）。

### 3.2 三个新 op 的 JSON 结构（camelCase）

每个 op 对象带可选 `sequence`（桥按 Session 分配的递增序号，仅对这 3 类新事件保证序号，用于去重/顺序判断/诊断；P0 不做 cursor resume）：

**① `operation.updated`**（Compact 生命周期；后续可复用到 fork/undo）
```json
{
  "op": "operation.updated",
  "sequence": 1827,
  "operationId": "op_123",
  "sessionId": "sess_123",
  "kind": "compact",
  "state": "running",
  "createdAt": "2026-12-25T10:00:00Z",
  "updatedAt": "2026-12-25T10:00:05Z",
  "error": null,
  "result": null
}
```
- `state` 枚举：`accepted | queued | running | succeeded | failed | cancelled | unknown`。
- 合法迁移：`accepted → queued|running|failed`；`queued → running|failed|cancelled|unknown`；`running → succeeded|failed|cancelled|unknown`；`unknown → succeeded|failed|cancelled`（只能凭可靠取证改判，不能跳回 running）。重试必须新建 `operationId`。
- `error`：`{"code":"provider.compaction_failed", "message":"...", "providerCode":null}`（`providerCode` 为 harness 原生错误码如 `provider.rate_limit`，可空）。
- `result`（compact 成功时）：`{"tokensBefore":160000, "tokensAfter":42000, "compactedCount":19}`（各字段可 `null`，不猜数）。

**② `context.usage`**（当前上下文占用）
```json
{
  "op": "context.usage",
  "sequence": 1828,
  "payload": {
    "usedTokens": 72000,
    "maxTokens": 1048576,
    "isEstimate": false,
    "source": "kimi_native_ws",
    "observedAt": "2026-12-25T10:00:05Z"
  }
}
```
（为统一风格，也可将 `usedTokens` 等平铺进 op 顶层与 `operation.updated` 对齐；实施时桥与三端选一种固定即可，建议三 op 统一平铺在 op 顶层、不嵌 `payload`，跟现有 `turn.upsert` 的 `op.turn` 风格相比更直白，但须在代码评审时锁定一种。）
- 规则：`usedTokens` 是当前上下文占用（**不是**单轮或累计 input tokens），未知为 `null`；`maxTokens` 未知为 `null`；`isEstimate` 标识是否估算；`source` 取 `kimi_native_ws | kimi_wire | claude_stream_json | codex_app_server | rest_snapshot | unknown`；按 `observedAt` / `sequence` 防旧数据覆盖新数据。压缩完成后若原生 WS 未立即推新 `context`，可主动拉一次原生快照补发，不能拿 `tokensAfter` 猜当前值。
- **同时发送现有 `meta.merge`**（`{"op":"meta.merge","meta":{"agent":{"contextTokens":72000,"maxContextTokens":1048576}}}`）让未升级旧 App 立即受益。

**③ `session.status`**（会话运行与能力快照）
```json
{
  "op": "session.status",
  "sequence": 1829,
  "sessionId": "sess_123",
  "status": "running",
  "busy": true,
  "externalActive": false,
  "driver": "kimi-native",
  "capabilities": {
    "compact": "supported",
    "steer": "supported",
    "cancel": "supported",
    "fork": "supported",
    "undo": "unknown",
    "contextUsage": "supported"
  }
}
```
- `status`：`idle | running | externally_active | unknown`；`busy` 对应 `false / true / true / null`；`driver` 取 `kimi-native | kimi-sdk-legacy | claude-stream-json | codex-app-server`；能力值取 `supported | unsupported | unknown | degraded`。

### 3.3 原事件保留与 busy 维护
- `turn.upsert`、`frame.upsert`、`frame.append`、`meta.merge`、`transcript.reset` 全部保留不动。
- Compact 期间：**不伪造普通 `turn.upsert`、不往聊天正文流写 `frame.upsert`**（拦截 Claude `/compact` 区间冒出的 assistant 提示文本和 `init`，避免跟 `operation.updated` 双重报错或污染历史），但**必须正常维护 `busy` 并发送旧 `work.changed`（busy=true → false）**，让旧版三端忙碌指示器正常工作。
- `claude_proc.py` 内部区分 `turnBusy`（普通 turn）与 `operationBusy`（compact 等操作），`busy = turnBusy || operationBusy`；compact 不污染 `turn_open` 计数。

### 3.4 HTTP `:compact` 与 Operation 查询

路径保持：`POST /api/v1/sessions/{session_id}:compact`

- **异步请求判定**（两者任一满足即为异步）：
  - Header `Prefer: respond-async`（或 `Idempotency-Key` 头做幂等键）
  - Body `{"async": true}`（**Android/iOS 新版优先发 body `{"async":true}`**，因为账本 `bridge-proxy` 转发 POST 时只透传了 `Authorization`/`Content-Type`/`Host` 头，**不透传 `Prefer` 和 `Idempotency-Key` 自定义头**！实测核实 `bridge_tokens_api.py` 转发 headers 写死了这三个键——这是一个极其关键的细节，Android/iOS 走代理时必须靠 body `async:true` 触发异步）。
- **异步响应**（立即返回，不等压缩完成）：
  - `HTTP 200`：`{"code":0,"msg":"","data":{"operationId":"op_123","kind":"compact","state":"queued"|"running","sessionId":"..."}}`
- **旧客户端（不带 async）**：桥内 `get_or_create_compact` 幂等关联同一个活跃 operation，用 `asyncio.shield(op.terminal_future)` 等待最多 **25 秒**（`shield` 保证 HTTP 超时断开绝不取消后台 compact）：
  | 25s 内结果 | HTTP | 信封 `code` | `msg` / `data` |
  |---|---|---|---|
  | 成功 | 200 | `0` | 正常 `data`（旧客户端弹「已压缩」，真成功） |
  | 空历史/无事可压 | 200 | `40912` | `msg` = 具体原因（如 `"Not enough messages to compact."` / `"No messages to compact..."`） |
  | 已有压缩冲突（原生已在压/桥内占用冲突不可复用） | 200 | `40910` | `msg` = 原生 msg |
  | Driver 不支持（如 bridge_owned SDK 存量） | 200 | `40911` | `msg` = `"旧版桥内嵌 Kimi 会话不支持可靠压缩，请新建会话"`（或通用不支持说明） |
  | 会话被其他进程占用（`session.occupied`） | 200 | `40913` | `msg` = 占用提示 |
  | 明确压缩失败 | 200 | `40991` | `msg` = 真实错误详情（如 `APIProviderRateLimitError: ...`、`compact_error`） |
  | 无法确认终态（unknown） | 200 | `40992` | `msg` = `"压缩结果暂无法确认，请检查会话状态"` |
  | 25s 仍在 queued/running | 200 | `40990` | `msg` = `"压缩已受理，正在后台执行，完成后请留意会话状态（操作ID: op_xxx）"`，`data:{operationId, kind:"compact", state:"running", sessionId}` |

- **Operation 查询接口**：`GET /api/v1/sessions/{session_id}/operations/{operation_id}` → 返回 `{code:0, data:{operationId, kind, state, error, result, ...}}`（路径在 `/api/v1/sessions` 白名单内，账本代理可达）。

---

## 4. Compact 统一状态机与各 Driver 终态判据

### 4.1 通用幂等与单飞约束
- 同一 Session 同一时间最多一个未终结的 compact operation：
  - 同 `Idempotency-Key` 永远映射同一 `operationId`；
  - 无 Key 但已有桥内活跃 compact 时，**关联复用同一个 operation**（幂等，不重复启动原生压缩）；
  - 存在 `unknown` 未解决的 compact 时，拒绝新建 compact（返回 `40992`），直到恢复检查有结论；
  - 已成功/失败的旧 operation 不阻塞新请求（创建新 `operationId`）；
  - 若原生侧返回「已有压缩在跑」（非桥内发起的，例如 TUI 里手动 `/compact`），返回 `40910` 冲突失败，**不把它关联为本次请求的成功结果**。
- 桥重启恢复顺序：重连原生 WS 重新 `subscribe` 拿 `agent`/`context` 新快照 → 从 SQLite 读未终结 operation（含保存的 `wire_path`、`wire_inode`、`offset0`、`startedAt`）→ 按保存的 offset 增量读 `wire.jsonl` 重建终态。

### 4.2 各 Driver 终态判据表

| Driver | 触发方式 | 进行中证据 | 成功（`succeeded`） | 失败（`failed`）/ 取消 | 超时 / 桥重启判据 |
|---|---|---|---|---|---|
| **Kimi Native**（`:58627`） | 先记 `wire.jsonl` 当前 `inode` 和字节偏移 `offset0` → 调原生 `POST :compact`（原生 HTTP 超时需调大，建议 30s 并处理超时后查对账） | 原生 WS `compaction.started` / `agent.compacting=true` / wire `full_compaction.begin` | `offset0` 后第一个配对的 `full_compaction.begin` 之后出现配对的 `full_compaction.complete`（或 WS 对应 `compaction.completed` 且 wire 区间一致），`result` 取 `tokensBefore/tokensAfter/compactedCount` | ① HTTP 返回 `code!=0`（如 40910/占用）直接 failed；② 配对的 `full_compaction.cancel`：若 `error.message` 非空 → `failed`（`error` 填 message/providerCode），若 cancel 无 error → `cancelled`；WS `compaction.cancelled` 作为触发信号去读**本次 begin offset 之后**的 wire cancel 记录，最多等 1s 写盘窗口；③ 配对歧义（未完结又出现第二个 `begin`、WS 与 wire 终态矛盾、inode 变化无法续读）→ **`unknown`**，绝不盲选最近一个 completed | 原生 WS 无游标，重订阅拿快照后结合 `offset0`+inode 重放 wire 判终态；`agent.compacting=false` **不等于成功**（可能只是失败/事件丢失） |
| **Kimi SDK 1.45**（`bridge_owned`） | **P0 不执行** | 无 | 无 | 显式 `failed`（HTTP 映射 `40911`），提示迁移原生会话；历史读取保留 | 不再恢复旧 SDK compact |
| **Claude**（长驻 `stream-json`） | 放入 Session 级 FIFO 命令队列（排在当前 Turn 之后、后提交的 Prompt B 之前，不插队也不并发写 stdin）；空闲时向**当前长驻进程 stdin** 写 `{"type":"user","message":{...,"text":"/compact"}}` | `system/status {status:"compacting"}` | **在收到 `result` 栅栏时**：`compact_result in {"success","succeeded"}` **或** 见到 `compact_boundary`（且期间无失败证据） | 在收到 `result` 栅栏时（失败证据优先）：① `compact_failed_reason` 非空（`compact_result=="failed"` 或 `compact_error` 非空，含 `"Not enough messages to compact."`）；② `result.is_error==true` 或 `result.subtype` 为 error 类；③ **无任何明确成功证据**（含 `result.subtype=success, num_turns=0`）→ 一律 `failed`（空历史映射 `40912`，其余映射 `40991`，`compact_unconfirmed`） | 单操作超时 **180s**（或进程在收到 `result` 前异常退出）→ 状态判 **`unknown`**，终止并回收长驻进程（标记 `requires_resume`，只有旧 reader 彻底退出、进程结束后才允许后续 Prompt 重新 `--resume` 拉起），恢复后凭可靠取证可改判 `succeeded`/`failed` |
| **Codex**（`app-server`） | 调 `thread/compact/start`（**删除 `except RuntimeError: pass`**） | 对应 compact item 开始通知 | 对应 `contextCompaction` item 完成（本机 Codex `0.167.0` 二进制已确认 `contextCompaction` item 类型存在；具体 `item/started`/`item/completed` 通知字段须在 Wave 2 用本机 `codex app-server` 跑契约测试录 fixture 确认，不套 Kimi 模型） | RPC `RuntimeError`/错误响应、对应 compact item failed/cancelled → `failed` | 重查 thread 状态；无终态证据 → `unknown` |

### 4.3 Claude 实现的关键工程约束
- **单 reader 路由**：`claude_proc.py` 的 stdout **只能有一个实际读取协程**（现有的 `_reader`）。绝不能由新 compact 逻辑另起协程去读 `proc.stdout` 跟旧 reader 抢字节！正确做法：现有 `_reader` 每收到一帧，先判断 `session.active_compact_collector is not None`——是则交给 `ClaudeCompactCollector.feed(ev)` 消费（隔离，不进普通 translator / frame 流，不广播普通 `turn.upsert`），`feed` 遇到 `result` 帧完成裁决并清空 `active_compact_collector`、放行 FIFO 队列下一个命令；否则走原有 `translator.feed(ev)` 逻辑。
- 伪代码核心（在单 reader 回调/Collector 内）：
  ```python
  # ClaudeCompactCollector 状态
  compact_failed_reason = None
  saw_success_evidence = False
  # feed(ev):
  if ev.type == "system" and ev.subtype == "status":
      if ev.get("compact_result") == "failed" or ev.get("compact_error"):
          compact_failed_reason = ev.get("compact_error") or "compaction failed"
      elif ev.get("compact_result") in ("success", "succeeded"):
          saw_success_evidence = True
  elif ev.type == "system" and ev.subtype == "compact_boundary":
      saw_success_evidence = True
  elif ev.type == "result":
      if compact_failed_reason:
          return failed(COMPACT_NO_WORK if "Not enough" in compact_failed_reason else COMPACT_FAILED, compact_failed_reason)
      if ev.get("is_error") or str(ev.get("subtype", "")).startswith("error"):
          return failed(COMPACT_FAILED, ev.get("result") or ev.get("subtype") or "claude error")
      if saw_success_evidence:
          return succeeded()
      return failed(COMPACT_NO_WORK, "未确认上下文发生压缩")
  # 其余 ev（assistant 文本、init 等）全部隔离，不进聊天流、不广播 turn.upsert
  ```

---

## 5. 最小 Driver 接口（P0 够用，不过度抽象）

在桥内新增轻量接口（`bridge/driver_compact.py` 或并入现有 `provider` 体系），把 compact 逻辑从 `api_sessions.py` 的 `if is_kimi()` 分支里搬出去：

```python
@dataclass
class CompactRequest:
    session_id: str
    operation_id: str

@dataclass
class CompactOutcome:
    state: str                  # succeeded / failed / cancelled / unknown
    error: dict | None = None   # {"code", "message", "providerCode"}
    result: dict | None = None  # {"tokensBefore", "tokensAfter", "compactedCount"}

class CompactDriver(Protocol):
    async def get_compact_capability(self, session_id: str) -> str: ...
        # "supported" | "unsupported" | "unknown" | "degraded"
    async def run_compact(self, req: CompactRequest,
                          emit: Callable[[str, dict], Awaitable[None]]) -> CompactOutcome: ...
        # 阻塞跑完本次 compact 直到终态；emit("progress"/"usage", {...}) 上报中间态
    async def recover_compact(self, record: dict) -> CompactOutcome: ...
        # 桥重启后根据持久化的 wire_path/inode/offset0 等恢复判断
```

职责划分：
- `OperationManager`（新增 `bridge/operation_manager.py`）：负责生成 `operationId`、状态合法性校验、SQLite 持久化（含 `idempotency_key`、活跃唯一约束、恢复元数据 JSON）、维护 `terminal_future`、通过 `ws.py` 广播 `operation.updated` / `session.status`（并维护每 session 递增 `sequence`）、重启时调用 Driver 的 `recover_compact`。
- `ProviderDriver`（各后端实现）：只负责理解 harness 的真实事件与文件格式并返回 `CompactOutcome`。**Driver 不自己生成 `operationId`**。

---

## 6. 分波次实施计划（P0 总估 18~29.5 人日；Wave 之间挂依赖 `--deps`）

> 纪律：桥基础设施先行（Wave 1）→ 桥各 Driver 修复（Wave 2）→ 三端消费与账本代理验收（Wave 3）。P0 **不改 `task-ledger` 派工/门禁/Attempt 代码**。同仓并行上限 2；涉及改 UI 文案/样式需先读 `ui-design-system`。

### Wave 1：桥 Operation 基础设施（仅 `cotyk-bridge` 仓，约 5.5~9.5 人日）
| 文件 | 改动内容 | 估时 |
|---|---|---|
| `bridge/operation_manager.py`（新增） | SQLite 表 `operations`（`operation_id, session_id, kind, state, idempotency_key, meta_json, error_json, result_json, created_at, updated_at`）+ 状态机校验 + `get_or_create_compact`（活跃复用/unknown 拦截）+ `asyncio.shield` future + 启动恢复钩子 | 2~3d |
| `bridge/api_sessions.py` | 重写 `compact_session`：删 Claude `DEVNULL` 子进程、删 Kimi native 直接假成功、删 SDK 假成功；接入 `CompactDriver` + `OperationManager`；支持 `Prefer: respond-async` 与 body `async:true`；25s 同步窗口 + 数字业务码映射（`0/40910/40911/40912/40913/40990/40991/40992`）；新增 `GET /sessions/{session_id}/operations/{operation_id}` | 1~2d |
| `bridge/ws.py` | 支持广播带 `sequence` 的 `operation.updated` / `session.status` / `context.usage`（放在现有 `transcript.ops` 批帧里；连接重订阅/reset 时下发当前未完成 operation 与最新 status/usage 快照） | 1~2d |
| `tests/` | 状态机、幂等复用、25s pending 不取消后台（`asyncio.shield`）、HTTP 200 信封数字 code 契约测试 | 1~2d |

**Wave 1 验收**：旧客户端原样调 `:compact` 不崩；mock 一个 30s 的 compact，25s 收到 `code:40990` 且后台仍在跑并最终 `succeeded`；同一 session 并发两个请求只启动一次底层操作；未知 op 对旧三端无影响（可用 WS 客户端脚本验证帧形）。

### Wave 2：三后端 Compact Driver 实现（仅 `cotyk-bridge` 仓，约 8~12 人日，依赖 Wave 1）
| 文件 | 改动内容 | 估时 |
|---|---|---|
| `bridge/kimi_native_ws.py`（新增，或扩展 `kimi_native_proxy.py`） | 用 Python `websockets`（带 `additional_headers` 鉴权）连接原生 `:58627` 的 `/api/v1/ws`，发新协议 `subscribe`，断线指数退避重连并重订阅；把 `context` 帧转为 `context.usage` + `meta.merge`，`agent` 帧更新 `compacting`/`busy` 状态，`compaction.*` 事件分发给当前活跃 compact operation | 2~3d |
| `bridge/native_turn_events.py`（或独立 `kimi_wire_observer.py`） | 增加 compact wire 区间读取器：按 `inode + offset0` 读增量，解析 `full_compaction.begin / complete / cancel` 配对与 `context.apply_compaction` 辅助证据、cancel 时提取 `error.{code,message}`（含 1s 写盘等待窗口） | 2d |
| `bridge/claude_proc.py` | 单 reader 路由到 `ClaudeCompactCollector`；实现 Session 级 FIFO 命令队列（当前 Turn → Compact → 后提交 Prompt），维护 `turnBusy`/`operationBusy`/`busy` 与 `work.changed`；180s 超时回收进程并置 `requires_resume`；删除 `api_sessions.py` 里旧的 Claude 一次性子进程分支 | 2~3d |
| `bridge/codex_backend.py` / `codex_translate.py` | `compact()` 去掉 `except RuntimeError: pass`；用本机 Codex `0.167.0` `app-server` 录制 `thread/compact/start` 后的通知 fixture，识别 `contextCompaction` item 终态并回传给 `run_compact` | 1~2d |
| Driver 适配 + 测试 | 实现最小 `CompactDriver` 接口并注册；补 Kimi SDK `bridge_owned` 返回 `40911` 的分支 | 1~2d |

**Wave 2 验收（重点）**：
- Kimi：实测 ~24s 成功压缩（返回 `succeeded` 与 `tokensAfter`）；~31s 压缩（新异步客户端正常跑完，旧客户端 25s 收到 `40990` 后后台继续到 `succeeded`）；429/额度耗尽场景收到 `failed` 且 `error.message` 含真实原因；原生已在压缩时再发请求得 `40910` 不串号；桥中途重启后用 `offset0`+wire 恢复出正确终态或 `unknown`。
- Claude：本机 2.1.301 **必须补录一份真实压缩成功 fixture**（需先用有效模型 profile/账号，避开当前 `cc-main` profile 无启用模型的环境限制）；历史不足得 `40912`；`compact_error` + `result.is_error=false` 必须判 `failed`（`40991`）；无成功证据的 `result` 判 `failed`；`Prompt A → Compact → Prompt B` 严格 FIFO；compact 失败不往聊天区发任何 assistant 帧。
- Codex：RPC `RuntimeError` 不假成功；只有 `contextCompaction` 完成才 `succeeded`。

### Wave 3：三端客户端适配与代理真机验收（`kimi-desktop` / `kimi-mobile-app` / `kimi-ios` + 账本回归，约 4.5~8 人日，依赖 Wave 1+2）
| 仓 / 文件 | 改动内容 | 估时 |
|---|---|---|
| `kimi-desktop`：`WsClient.kt`、`Api.kt`、`MainScreen.kt` | ① `WsClient` 的 `dispatchOps` 与 `handleNew` 的 `transcript.ops` 处理加 `operation.updated` / `context.usage` / `session.status` 三个 op 分支；② `Api.compactSession` 发送 `{"async": true}`（保留原超时复核函数仅作兼容但**删掉按历史条数判成功**的逻辑）；③ `MainScreen.kt:3172` `/compact` 收到 HTTP 受理后进入「压缩中…」状态（沿用现有 `state.compacting` + 顶部状态条），收到 `operation.updated` `succeeded` 才提示「已压缩」并 `refreshHistory`，`failed` 显示 `error.message`，`unknown` 提示「结果待确认」；④ token 显示优先读 `context.usage`（无数据回退现有 `contextTokens`），`maxTokens` 为 null 时不强塞 1M | 1~2d |
| `kimi-mobile-app`：`ConnectionManager.kt`（及 `WsClient.kt` 兜底）、`ChatActivity.kt`、`Api.kt` | ① `ConnectionManager` 的 `transcript.ops` / `meta.merge` 分发处增加三个新 op 分发回调（同时确认旧 `WsClient.kt` 若仍有使用处也同步）；② `Api.sessionAction` 支持传 body（`compact` 传 `{"async": true}`，经 `LedgerProxy` 时 body 本就会透传，无需改代理 header）；③ `ChatActivity.handleSlash` `/compact` 收到受理后 Toast「压缩中…」，终态由回调弹成功/失败原因；④ 重连后调 `GET /sessions/{id}/operations/{opId}` 对齐未完结操作 | 1.5~2.5d |
| `kimi-ios`：`WSService.swift`、`APIClient.swift`、`ChatViewModel.swift` | ① `WSService` 处理 `transcript.ops` 时补 `operation.updated` / `context.usage` / `session.status` 分支（目前只认 `meta.merge`/`turn.upsert` 等，**需同时核对它是否解析 `llm.failed` op**，顺手补齐）；② `sessionAction` 对 `compact` 发 `body:["async": true]`；③ `ChatViewModel.runSessionAction` 不再收到 HTTP 就弹 `"已压缩上下文"`，改为弹「压缩中…」并等 `operation.updated` 终态；成功后刷新历史与 `contextUsed/contextLimit` | 1.5~2.5d |
| `task-ledger`：`ledger/bridge_tokens_api.py` | **不改代码逻辑**，仅做回归验证：`/api/v1/sessions/{id}:compact` 与 `GET /api/v1/sessions/{id}/operations/{opId}` 在代理白名单内可达；代理不超时（桥 25s 内必返回 < 30s 代理超时）；代理返回 HTTP 200 时 `data` 透传后手机端拆信封拿到原始数字 `code` | 0.5~1d |

---

## 7. 后续阶段（P1 / P2，不在 P0 承诺范围内，仅作方向备案）

- **P1：桥内 Session Runtime 收敛**
  - 落实 `SessionActor`（所有客户端发向同一 session 的写命令串行仲裁）与 `Session Registry`（区分 `owner_kind = user | task`，默认禁止 task-ledger 派工复用人工会话上下文，人工观察任务会话需带 `task_id/attempt_id` 审计；派工走专属 session + 独立 worktree）。
  - 原生跨进程锁纪律接入所有写路径：遇 `session.occupied` 不自动 takeover（红线），遇 `session.stale` 先 reload 再决定重试；Prompt 发送透传 `prompt_id` 幂等键。
  - `api_sessions.py` 中散落的 `is_kimi()`/`is_native_session` 分支迁移进完整 `ProviderDriver`；能力以运行时 Session Profile 的 `capabilities` 为准。
  - 三端 WS 断线恢复用 `sequence` 缺口检测（缺号则重拉快照 + 未完成 operation + `context.usage`），逐步替代盲目 15s 轮询；评估 Android/iOS 是否迁移到原生新 WS 协议 `subscribe`（若迁移需处理原生无 `client_hello` 的兼容）。
- **P2：产品化与长尾接入**
  - `ProviderInstance` 凭证与配置管理（spawn env 注入 + 独立配置目录如 `CLAUDE_CONFIG_DIR` / `CODEX_HOME`，**不改用户全局 `config.toml` 和 `~/.claude`**，不随便改 `HOME` 以免 Keychain 路径失效）；账本模型池裸 `model_id` 与 CLI 真名前缀归一（解决 HANDOFF 1d）。
  - 清理 `kimi-agent-sdk` 1.45 残留执行路径；用通用 ACP Driver 接入新长尾 CLI（接入时逐项实测 `compact` / `steer` / `cancel` 能力，不认广告盲信）。
  - 针对版本升级建立契约 fixture 回归集与指标（操作 `unknown` 比例、外部写入冲突率、事件漏帧率）。

---

## 8. 附：P0 合并前必过的 12 条验收红线

1. 所有 compact 都有 `operationId`，任何客户端不再凭 HTTP 200 判压缩成功。
2. 同一 Session 同一时刻最多一个未终结的桥控 compact；重复请求幂等复用。
3. Kimi `full_compaction.cancel`、Claude `compact_error`（哪怕 `result.is_error=false`）、Codex RPC 错误均判 `failed`，绝不假成功。
4. 缺少可靠终态证据时标 `unknown`，不自动重发压缩请求。
5. Claude compact 区间 stdout 不进入普通聊天正文流、不伪造普通 `turn.upsert`；stdout 只有一个 reader。
6. Compact 期间向旧客户端正常发 `work.changed` busy=true/false。
7. `context.usage` 未知值用 `null`，不用 `0` 或假 1M 上限；同步发 `meta.merge` 让旧版 App 直接看到 Kimi token 用量。
8. 三个新 op 全部走 `transcript.ops`，旧版本客户端忽略不崩。
9. 旧客户端 HTTP 请求 25s 窗口 + `asyncio.shield` + 超时返回 `HTTP 200, code:40990`；不用 HTTP 心跳、不发字符串 `code`。
10. 新客户端（尤其 Android/iOS 走代理）用 **body `{"async":true}`** 触发异步（不能依赖 `Prefer` header，账本代理不透传），Operation GET 路径放在 `/api/v1/sessions/...` 下过代理白名单。
11. 桥重启后未终结操作经原生快照 + `offset0`/`inode` wire 恢复或诚实标 `unknown`；绝不自动 `takeover` 原生 `session.occupied` 锁。
12. 不在 P0 顺手重构账本派工/Attempt/Gate 核心，不引入人工会话与派工会话混用。
