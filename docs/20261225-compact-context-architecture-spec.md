# COTYK `/compact` 与上下文用量（Context Usage）修复及桥运行时收敛规格书

> 日期：2026-12-25（北京时间）
> 形成方式：基于本机源码核验与真机实测提出初稿 → 与 ChatGPT 进行 **3 轮对抗讨论** → **Rev2（2026-12-25 17:25 北京时间）按 owner 指示将本机 Kimi Code 升级至最新 2.11.0，并在临时实例（:58629）与 2.9.0 对照实例（:58630）完成压缩全生命周期真机实测 + 2.11.0 二进制内嵌原生源码核验后修订**。凡 Rev2 与 Rev1 冲突处以 Rev2 为准。
> 对照源码：146 `/mnt/存储/research-repos/t3code` 已从 12-01 旧版快进到 12-24 最新 `2f4fc5491`（快进 7900 commits）。
> ChatGPT 原始会话：https://chatgpt.com/c/6b2e0fe3-4568-83e8-8c03-49fba243ea90

---

## 1. 一句话结论与架构定位

- **不推倒 COTYK 骨架**：保留「中心账本（`task-ledger` 管派工/Attempt/Gate/Approval）+ 每机桥（管本机 Session Runtime / Harness 协调）+ 三端客户端」，不引入 Effect-TS、不建完整事件溯源 EventStore、不重写三端 UI 数据模型。
- **Kimi 收敛到单一主通道：原生服务（`:58627`）HTTP + 新协议 WS `subscribe`**。
  - 不再把进程内嵌 `kimi-agent-sdk` 1.45 的 `bridge_owned` 会话作为主路径；P0 对这类存量会话的 `:compact` **显式返回不支持（业务码 40911）**，不再维护其假成功压缩。
  - P0 **不走 `kimi acp` 作为默认执行路径**。Rev2 真机实测 Kimi **2.11.0** ACP：`initialize` 返回 `_meta.steering.supported=true`；mid-turn 注入必须调用扩展方法 **`_session/steering`**（实测返回 `{"outcome":"injected"}`，后续回复确实采纳注入内容），而普通 `session/prompt` 在 busy 时仍报 `turn.agent_busy`；ACP 内发 `/compact` 在 busy 时立即返回 `stopReason:"end_turn"` 而不执行压缩，且 ACP 缺少原生 WS 的结构化 `compaction` item、`pending_compaction` 与 `context` 帧推送。故 P0 主通道仍选**原生服务 HTTP + WS `subscribe`**（也是原生 `kap.md` 官方推荐路径）；ACP（含 `_session/steering`）留作 P1 可选扩展，绝不用它去 resume 已被别处持有的原生会话。
- **Claude 压缩必须在原长驻进程执行**：桥为每个活跃 Claude 会话养着长驻 `claude -p --input-format stream-json --output-format stream-json` 进程；现在另起一次性 `claude -p /compact` 是「压了磁盘、没压长驻进程内存」，属于运行时上下文分叉 bug，必须改为向原长驻进程 stdin 发 `/compact` 并在同一进程内做串行排队和 stdout 栅栏收集。
- **账本与桥职责边界**：Task 是否通过门禁由 `task-ledger` 裁决；Harness turn / compact 是否成功由桥 OperationManager + ProviderDriver 裁决。P0 不改账本派工、Attempt、G0/G1 核心。

---

## 2. 经源码与真机核实的关键事实（讨论中推翻的旧认知）

### 2.1 Kimi（Rev2：2.11.0 为主目标，兼容 2.9.0；以下均经真机与二进制内嵌源码核实）
1. **版本基线与升级**：本机 `~/.kimi-code/bin/kimi` 已从 2.9.0 升级到 **2.11.0**（sha256 `770b499a…4971` 与官方 manifest 一致；旧版 2.9.0 备份于 `~/.kimi-code/bin/kimi.bak-toptype-2.9.0`）。生产原生服务 `:58627` 由 launchd `com.cherrot.kimi-web` 托管（`kimi web --host 100.73.220.23 --port 58627 --no-open`，KeepAlive=true），需重启后才加载 2.11.0。**桥代码必须同时兼容 2.9.0 与 2.11.0**，运行时按响应字段做能力探测，不写死版本号。两版 WS `/api/v1/ws` 均使用新协议 `subscribe`（`client_hello`/`subscribe_v2` 已废弃）。
2. **原生 `subscribe` 能力**（两版实测一致）：发送 `{"type":"subscribe","request_id":<uuid>,"session_id":sid,"agent_ids":["main"]}`（支持同一连接多次 `subscribe` 不同 session，每条带唯一 `request_id`）。下发帧：`response(code:0)` → `task.list` → `agent` → `context` → `goal` → `todo` → `turns`（最新一页快照）→ 后续 `turn`/`item`/`item.started`/`item.ended`/`item_updated`/`item_delta`/`queue`（2.11 新增）/`notice` 增量帧。服务端 10s 发 `ping`，客户端须回 `pong`（20s 无消息服务端断连，客户端 25s 无消息应重连）。
   - **重要：AsyncAPI `messages` 里的 `compaction.*` 并不是 WS 顶层帧类型**！原生二进制内部 `CompactionStarted/CompactionCompleted/CompactionCancelled` 是内部 AgentEvent，经 `ConversationFeed` 转换后在 WS 上表现为 **`item`（`item.started`/`item.ended`）里的 `kind:"compaction"` system item** 与 **`notice` 帧**。WS 顶层 `type` 实测取值见 `asyncapi.json`：`response, ping, session_event, interaction, task.list, task, task_output, agent, context, goal, todo, queue(2.11+), turns, turns_removed, turns_failed, turn, turn_updated, item, item_updated, item_delta, item_removed, notice`（部分帧 `type` 字段为 `"item.started"`/`"item.ended"` 或包装为 `"item"`，解析时兼容：`d.get("type") in ("item","item.started","item.ended")` 时读 `d.get("item")`；若为 `"item"` 再看 `d.get("action")` 或 item 本身字段，宽松兼容）。
3. **原生 `:compact` 行为（2.9.0 vs 2.11.0 实测与 `compactSessionAction`/`submitManual` 源码）**：
   - **请求体**：两版均接受 `{"instruction"?: string, "prompt_id"?: string}`（`prompt_id` 若传必须匹配 `^[A-Za-z0-9_-]{1,128}$`，如 `op_<hex>`，否则返回 `code:40001`）。桥调用时**直接传桥 operation 的 `prompt_id = operation_id`（`op_<hex>` 格式天然合规）**，并**以响应 `data.prompt_id` 为准**（2.9 忽略传入 `prompt_id` 并返回 `data:{}`；2.11 返回 `data:{accepted_as, prompt_id}`）。若同 `prompt_id` 撞上普通排队消息会返回 `40001 prompt ... is already queued`（桥用 `op_` 前缀不会撞普通 `msg_`/uuid prompt）。
   - **2.11.0 响应**：`code:0, data:{"accepted_as":"compact"|"queue", "prompt_id":"..."}`。空闲可立即执行时 `accepted_as="compact"`（实测 0.005s 内返回，后台开压）；有活跃 turn 时 `accepted_as="queue"` 排在回合末执行。若已有一个 `pending_manual` 在排队，再次提交会**返回旧的 pending 的 `promptId`**（合并排队项，不新建）。
   - **2.9.0 响应**：`code:0, data:{}`（无 `accepted_as`/`prompt_id`）；不支持按 `prompt_id` 取消压缩（`:abort` 返回 `40402 prompt ... not found`）。能力探测规则：`data` 含非空字符串 `accepted_as` 和 `prompt_id` → 记录 `native_prompt_id = data["prompt_id"]` 且支持 `cancel_compact`；否则 `native_prompt_id = None` 且 `cancel_compact` 能力标 `"unsupported"`（**不要为了取消压缩去调 `:cancel` 杀用户正在跑的普通 turn**）。
   - **同步业务拒绝码（HTTP 200 包信封，`code != 0`）**：
     - `40910`（`COMPACTION_UNABLE`）：两种 msg——① `"No messages to compact in current history."`（空历史，桥 API 映射 **40910**，`error.code="compact.no_work"`）；② `"A compaction is already running. Wait for it to finish, then retry."`（原生已有压缩在跑，桥 API 映射 **40912** 冲突/busy，`error.code="compact.conflict"`——注意：**同一 prompt_id 重复提交在 2.11 若上一单已开始跑也会返回这个 40910，桥自己用 OperationManager 同 session 幂等挡住重复请求即可，收到原生 40910 already running 判本次 `failed`/`compact.conflict`，绝不关联前一个压缩的结果**）。
     - `40901`（`SESSION_BUSY`，如 `"Agent loop is closing"`）：映射 **40912**。
     - `40931`（`SESSION_OCCUPIED`，`session.occupied`）/ `40932`（`session.stale`）：映射 **40913**（会话被其他进程占用/需 reload），**严禁自动 `:takeover`**。
     - 连接超时/无响应（`NativeProxyError.status is None`）：请求可能已到达原生，**不能直接判 failed**，进入终态观察窗口最多 60s 结合 WS/wire 证据裁决，无证据则 `unknown`。
4. **原生 WS 终态帧的真实形状与判据（核心）**：
   - **压缩开始**：`agent` 帧 `compacting:true`（2.11 还带 `compacting_started_at`）；若排队等待则 `agent` 帧 `pending_compaction:{prompt_id, instruction?}` 非空。
   - **成功（`succeeded`）**：WS 收到 `item`（或 `item.ended`）帧，`item.type=="system"` 且 `item.kind=="compaction"` 且 `item.status=="ended"` 且 **`item.outcome=="completed"`**（或者观察窗口内先看到本次 `begin`/`compacting=true`，随后 WS 或 wire 出现配对的 `complete`/`context.apply_compaction` 且无后续失败）。`result` 字段从 item 的 **`tokens_before`/`tokens_after`/`compacted_count`（snake_case！）** 映射为桥的 `tokensBefore/tokensAfter/compactedCount`（缺失给 `null`）。
     - **严禁用 `tokens_after < tokens_before` 判成功**：实测短会话 `tokens_before:17445` → `tokens_after:30019`（摘要开销使 token 反增，但 `outcome:"completed"` 是真成功）！
     - **严禁用历史 turns 条数变少判成功**：压缩后历史 turns 全部保留（原生只压缩模型上下文）。
   - **失败（`failed`）**：`compactionWorker` 源码确认：非 abort 异常时先 `cancelActive(active, payload)`（发 durable `FullCompactionCancel(error=payload)` + 内部 `CompactionCancelled`），再发 `AgentErrorEvent(payload)`。因此在 WS 上你会看到：
     1) `notice` 帧 `level:"warning", code:"compaction.cancelled", title:"Context compaction did not finish"`（**注意：失败也会发这条 warning notice！**）；
     2) 紧跟着（通常同一毫秒~几十毫秒内）`notice` 帧 **`level:"error"`**，其 `code` 为真实错误码（如 `provider.rate_limit`/`compaction.failed` 等），`title` 为真实错误信息，`detail` 为 JSON 字符串（含 name/cause 等）；
     3) durable `kind:"compaction"` 的 `ended` item，**`outcome=="failed"`**，`item.error` 含 `{code, message, ...}`（`error.message` 是最干净的错误原因）；同时 `wire.jsonl` 写入 `full_compaction.cancel`（带 `error` 对象，含 `message`/`code`）。
     - 因此终态裁决**必须带 2.0s 汇聚窗口**：收到 `compaction.cancelled` notice 或 `agent.compacting: true→false` 且未见成功 item 时，等待最多 2.0s 看是否到达 `level=="error"` 的 `notice`（取其 `title` 作 message）或 `outcome=="failed"` 的 compaction item（取其 `error.message`）或 wire 区间 `full_compaction.cancel` 的非空 `error`——**有任一 → `failed`**（`error.code="provider.compaction_failed"`，message 填真实原因，`providerCode` 取 error.code）；2.0s 后仍无 error 证据才判 `cancelled`。
   - **取消（`cancelled`）**：
     - **运行中被取消**（2.11 调 `POST /api/v1/sessions/{sid}/prompts/{native_prompt_id}:abort` 返回 `data.aborted:true`，或用户外部取消）：`agent.compacting` 变 `false`，发 `notice` `code:"compaction.cancelled"`（warning），**不产生任何 compaction item、也不写带 error 的 wire cancel（实测 turns 里无新增 item，重连 subscribe 也补不回来）**。经 2.0s 汇聚窗口确认无 error notice / 无 failed item / wire 无 `error` 后 → **`cancelled`**（`error.code="operation.cancelled"`）。
     - **排队中（`accepted_as:"queue"` 尚未开压）被取消或被跳过（源码 `runScheduled`/`clearScheduled` 实证，易踩坑）**：`clearScheduled` 只把 `pending_compaction` 从 `agent` 帧里清掉（变 `null`/缺失），**不发 `notice`、不发 `FullCompactionCancel`、不写 wire**！发生条件：① 外部调 `:abort` 取消排队项；② 排队等待期间已经自动完成过一次压缩（`lastAutoCompactionCompletedAt >= scheduled.requestedAt`）或历史被清空。因此桥处于 `queued`（`pending_compaction` 阶段）时必须监听 `agent` 帧：`pending_compaction` 消失且从未进入 `compacting:true` → 在 2.0s 内检查是否紧跟着出现了新的 `compacting:true`（若是则转入 `running` 继续观察）；若 2.0s 后确实没有开始压缩 → 判 **`cancelled`**（message 说明「排队中的压缩已取消或被自动压缩合并跳过」），绝不能让 operation 永远挂在 `queued`！
   - **配对规则（防串号）**：compaction item 本身**不带 `prompt_id`**，位于独立的 `kind:"system"` turn 中（实测该 turn 无 `prompt_ids` 字段）。配对依据：同一原生会话同一时刻最多一个原生压缩在跑，桥 OperationManager 又保证同一 session 同一时刻只有一个桥控 compact operation：
     - 在发 `:compact` 前记录基线：已见过的 compaction item `item_id` 集合（从 `turns` 快照/`GET /agents/main/turns` 收集）+ `wire.jsonl` 的 `(inode, offset0)` + 提交时间戳；
     - 提交后只认：**本次提交之后新出现的、不在基线集合里的 compaction item（`item_id` 不在基线集合中）**，且其 `created_at` 不早于提交时刻（容忍 5s 时钟差）；
     - 若 `native_prompt_id` 已知且 `accepted_as=="queue"`，可用 `agent.pending_compaction.prompt_id == native_prompt_id` 确认排队归属（若 `pending_compaction.prompt_id` 返回的是被合并的旧 `promptId` 且与本 op 不同，标记 meta 提示已合并，仍按新 item 配对）；
     - 出现以下任一歧义 → **`unknown`**（绝不盲选）：同一窗口内出现两个不同的新 compaction item 而桥只发起一次且无法区分归属、wire `inode` 变化或文件被截断（`size < offset0`）且 WS 也无确定 item、`unknown` 超时无终态。
5. **原生跨进程会话锁**：`session.occupied`（"Session is in use by another client"）与 `session.stale`。`takeOverLock()` 不会杀旧进程，会导致双进程同写 session。**严禁自动 takeover**，遇 `session.occupied` 返回 `40913`。
6. **压缩耗时**：实测样本有 24.1s、31.1s（短会话摘要模型快时约 4s），后台总超时上限设为 **240s**，旧客户端同步等待窗口 **25s**。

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
**字段布局锁定**：`context.usage` 的 `usedTokens`/`maxTokens`/`isEstimate`/`source`/`observedAt` 与 `sessionId` **统一平铺在 op 顶层**（与 `operation.updated` 一致，不嵌 `payload`）。客户端解析统一写 `val p = op.optJSONObject("payload") ?: op`（JS/Swift 同理）做防御兼容。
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
| 成功（`state=="succeeded"`） | 200 | `0` | 正常 `data`（旧客户端弹「已压缩」，真成功） |
| 空历史/无事可压（`compact.no_work` / msg 含 `No messages to compact` 或 `Not enough messages to compact`） | 200 | `40910` | `msg` = 具体原因（与桥既有 `40910` 空历史语义及原生 40910 一致） |
| 会话忙碌/已有压缩冲突（`compact.conflict` / `session.busy` / `A compaction is already running`） | 200 | `40912` | `msg` = 原生或桥 msg（与桥既有 40912 忙碌约定一致） |
| Driver 不支持（如 bridge_owned SDK 存量） | 200 | `40911` | `msg` = 不支持说明（与桥既有 `40911` 不支持约定一致） |
| 会话被外部进程占用（`session.occupied` / 原生 40931） | 200 | `40913` | `msg` = 占用提示 |
| 明确压缩失败（`failed`，含 `provider.compaction_failed` 等）或用户取消（`state=="cancelled"`） | 200 | `40991` | `msg` = 真实错误详情或取消原因（取消注明「压缩已取消：…」） |
| 无法确认终态（`state=="unknown"`） | 200 | `40992` | `msg` = `"压缩结果暂无法确认，请检查会话状态"` |
| 25s 仍在 queued/running（或 accepted） | 200 | `40990` | `msg` = `"压缩已受理，正在后台执行，完成后请留意会话状态（操作ID: op_xxx）"`，`data:{operationId, kind:"compact", state:<当前state>, sessionId}` |
- **Operation 查询接口**：`GET /api/v1/sessions/{session_id}/operations/{operation_id}` → 返回 `{code:0, data:{operationId, kind, state, error, result, ...}}`（路径在 `/api/v1/sessions` 白名单内，账本代理可达）。

---

## 4. Compact 统一状态机与各 Driver 终态判据

### 4.1 通用幂等与单飞约束
- 同一 Session 同一时间最多一个未终结的 compact operation：
  - 同 `Idempotency-Key` 永远映射同一 `operationId`；
  - 无 Key 但已有桥内活跃 compact 时，**关联复用同一个 operation**（幂等，不重复启动原生压缩）；
  - 存在 `unknown` 未解决的 compact 时，`get_or_create_compact` 直接返回该 `unknown` operation（不启动新后台任务），API 层对其返回 `40992`（同步请求）或 `code:0, state:"unknown"`（异步请求），直到恢复检查有结论；
  - 已成功/失败的旧 operation 不阻塞新请求（创建新 `operationId`）；
  - 若原生侧返回「已有压缩在跑」（非桥内发起的，例如 TUI 里手动 `/compact`），返回 `40912`（`compact.conflict`）冲突失败，**不把它关联为本次请求的成功结果**。
- 桥重启恢复顺序：重连原生 WS 重新 `subscribe` 拿 `agent`/`context`/`turns` 新快照（`turns` 含最近 compaction item 的持久化终态，可直接补判 `completed`/`failed`）→ 从 SQLite 读未终结 operation（含保存的 `wire_path`、`wire_inode`、`offset0`、`native_prompt_id`、`startedAt`）→ 结合 WS 快照 item 与 `offset0`+`inode` 增量读 `wire.jsonl` 重建终态；仍无证据才判 `unknown`（**注意：被用户取消的压缩在 WS 快照和 turns item 中都不留痕，重启前正在 running 的若只看到 `compacting:false` 且无 complete/cancel(error) 证据，优先诚实标 `unknown` 并在 message 说明可能已被取消**）。

### 4.2 各 Driver 终态判据表

| Driver | 触发方式 | 进行中证据 | 成功（`succeeded`） | 失败（`failed`）/ 取消 | 超时 / 桥重启判据 |
|---|---|---|---|---|---|
| **Kimi Native**（`:58627`，兼容 2.9/2.11） | 先记录已见 compaction `item_id` 集合 + `wire.jsonl` `(inode, offset0)` → `await asyncio.to_thread(kimi_native_proxy.run_session_action, sid, "compact", {"prompt_id": operation_id})`（`prompt_id` 须匹配 `^[A-Za-z0-9_-]{1,128}$`，`op_<hex>` 合规；给 `run_session_action` 的 `_request` 传 `timeout=30.0`）。2.11 响应 `data.accepted_as=="queue"` → op 进 `queued` 并记 `native_prompt_id=data["prompt_id"]`；`accepted_as=="compact"` 或 2.9 的 `data:{}` → op 进 `running` | 原生 WS `agent.compacting=true` / `pending_compaction` 非空 / 新 `kind:"compaction"` item `status:"running"` / wire `full_compaction.begin` | **WS 收到新 compaction item（不在提交前基线集合内）`kind=="compaction" && status=="ended" && outcome=="completed"`**（`result` 取 `tokens_before/tokens_after/compacted_count` → `tokensBefore/tokensAfter/compactedCount`，**严禁判 `tokensAfter < tokensBefore` 或历史 turns 变少**）；WS 漏帧但 wire 本次 `offset0` 后配对 `begin`→`complete` 且无第二个 begin 也可判成功 | **三层证据综合（带 2.0s 汇聚窗口，勿见 `compaction.cancelled` warning 就判取消）**：① HTTP 同步 `code!=0`：40910 按 msg 区分空历史(业务码 `40910`)与 already running(业务码 `40912`)、40931→`session.occupied`(`40913`)、40901→`40912`；② **失败 `failed`**：新 compaction item `outcome=="failed"`（取 `item.error.message`）或 `notice` `level=="error"`（取 `title`）或 wire `full_compaction.cancel` 含非空 `error.message`（`code="provider.compaction_failed"`）；③ **取消 `cancelled`**：收到 `notice` `code=="compaction.cancelled"` 且 2s 内无 ② 的任何 error 证据，或 `queued` 阶段 `agent.pending_compaction` 消失且 2s 内未开始 `compacting:true`（被 abort 或被自动压缩合并跳过）→ `cancelled`（`code="operation.cancelled"`）；④ 配对歧义（多新 item 无法归属、inode 变/truncate 且 WS 无定论）→ **`unknown`**。取消接口（若客户端调）：2.11 用 `POST /sessions/{sid}/prompts/{native_prompt_id}:abort`，2.9 不支持取消 compact（标能力 `unsupported`，绝不调 `:cancel` 杀普通 turn） | 原生 WS 无游标，重连重新 `subscribe`：用 `turns` 快照里的 compaction item 终态（completed/failed 均持久化）+ `offset0`+`inode` wire 增量恢复；`agent.compacting=false` **不等于成功**；总后台超时 240s → `unknown` |
| **Kimi SDK 1.45**（`bridge_owned`） | **P0 不执行** | 无 | 无 | 显式 `failed`（HTTP 映射 `40911`），提示迁移原生会话；历史读取保留 | 不再恢复旧 SDK compact |
| **Claude**（长驻 `stream-json`） | 放入 Session 级 FIFO 命令队列（排在当前 Turn 之后、后提交的 Prompt B 之前，不插队也不并发写 stdin）；空闲时向**当前长驻进程 stdin** 写 `{"type":"user","message":{...,"text":"/compact"}}` | `system/status {status:"compacting"}` | **在收到 `result` 栅栏时**：`compact_result in {"success","succeeded"}` **或** 见到 `compact_boundary`（且期间无失败证据） | 在收到 `result` 栅栏时（失败证据优先）：① `compact_failed_reason` 非空（`compact_result=="failed"` 或 `compact_error` 非空，含 `"Not enough messages to compact."`）；② `result.is_error==true` 或 `result.subtype` 为 error 类；③ **无任何明确成功证据**（含 `result.subtype=success, num_turns=0`）→ 一律 `failed`（`Not enough messages to compact` 等明确空历史映射业务码 `40910`（`compact.no_work`），无任何成功证据的 unconfirmed 映射 `40991`（`code="compact.unconfirmed"`），其余失败映射 `40991`） | 单操作超时 **180s**（或进程在收到 `result` 前异常退出）→ 状态判 **`unknown`**，终止并回收长驻进程（标记 `requires_resume`，只有旧 reader 彻底退出、进程结束后才允许后续 Prompt 重新 `--resume` 拉起），恢复后凭可靠取证可改判 `succeeded`/`failed` |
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
      return failed("compact.unconfirmed", "未确认上下文发生压缩")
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
| `bridge/api_sessions.py` | 重写 `compact_session`：删 Claude `DEVNULL` 子进程、删 Kimi native 直接假成功、删 SDK 假成功；接入 `CompactDriver` + `OperationManager`；支持 `Prefer: respond-async` 与 body `async:true`；25s 同步窗口 + 数字业务码映射（`0` 成功 / `40910` 空历史 / `40911` 不支持 / `40912` 忙碌冲突 / `40913` 外部占用 / `40990` 超时转后台 / `40991` 失败或取消 / `40992` unknown，全 HTTP 200 信封）；**版本号只改 `pyproject.toml`（仓库无 VERSION 文件）**；新增 `GET /sessions/{session_id}/operations/{operation_id}` | 1~2d |
| `bridge/ws.py` | 支持广播带 `sequence` 的 `operation.updated` / `session.status` / `context.usage`（放在现有 `transcript.ops` 批帧里；连接重订阅/reset 时下发当前未完成 operation 与最新 status/usage 快照） | 1~2d |
| `tests/` | 状态机、幂等复用、25s pending 不取消后台（`asyncio.shield`）、HTTP 200 信封数字 code 契约测试 | 1~2d |

**Wave 1 验收**：旧客户端原样调 `:compact` 不崩；mock 一个 30s 的 compact，25s 收到 `code:40990` 且后台仍在跑并最终 `succeeded`；同一 session 并发两个请求只启动一次底层操作；未知 op 对旧三端无影响（可用 WS 客户端脚本验证帧形）。

### Wave 2：三后端 Compact Driver 实现（仅 `cotyk-bridge` 仓，约 8~12 人日，依赖 Wave 1）
| 文件 | 改动内容 | 估时 |
|---|---|---|
| `bridge/kimi_native_ws.py`（新增，或扩展 `kimi_native_proxy.py`） | 用 Python `websockets`（兼容 `additional_headers`/`extra_headers`）连接原生 `kimi_native_proxy.base_url()` 推导出的 `/api/v1/ws`（不要写死 `:58627`，支持 `KIMI_NATIVE_BASE_URL` 环境变量），发新协议 `subscribe`，处理 10s `ping`→`pong` 心跳，断线指数退避重连并重订阅；把 `context` 帧（`context_tokens`/`max_context_tokens`）转为 `context.usage`（平铺在 op 顶层，不用嵌套 payload，缺失为 null）+ `meta.merge`（`meta.agent.contextTokens`/`maxContextTokens`），`agent` 帧更新 `compacting`/`pending_compaction`/`busy` 状态；**解析 `item`/`item.started`/`item.ended` 帧里的 `item.kind=="compaction"` 以及 `notice` 帧（`compaction.cancelled` 与 `level:error`），配合 2s 汇聚窗口与 wire 兜底分发终态给当前活跃 compact operation（勿订阅不存在的 WS 顶层 `compaction.completed` 帧）** | 2~3d |
| `bridge/native_turn_events.py`（或独立 `kimi_wire_observer.py`） | 增加 compact wire 区间读取器：按 `inode + offset0` 读增量，解析 `full_compaction.begin / complete / cancel` 配对与 `context.apply_compaction` 辅助证据、cancel 时提取 `error.{code,message}`（含 1s 写盘等待窗口） | 2d |
| `bridge/claude_proc.py` | 单 reader 路由到 `ClaudeCompactCollector`；实现 Session 级 FIFO 命令队列（当前 Turn → Compact → 后提交 Prompt），维护 `turnBusy`/`operationBusy`/`busy` 与 `work.changed`；180s 超时回收进程并置 `requires_resume`；删除 `api_sessions.py` 里旧的 Claude 一次性子进程分支 | 2~3d |
| `bridge/codex_backend.py` / `codex_translate.py` | `compact()` 去掉 `except RuntimeError: pass`；用本机 Codex `0.167.0` `app-server` 录制 `thread/compact/start` 后的通知 fixture，识别 `contextCompaction` item 终态并回传给 `run_compact` | 1~2d |
| Driver 适配 + 测试 | 实现最小 `CompactDriver` 接口并注册；补 Kimi SDK `bridge_owned` 返回 `40911` 的分支 | 1~2d |

**Wave 2 验收（重点）**：
- Kimi：实测成功压缩返回 `succeeded` 与 `tokensAfter`（即使 `tokensAfter > tokensBefore`）；~31s 长压缩在新异步客户端正常跑完，旧客户端 25s 收到 `40990` 后后台继续到 `succeeded`；429/额度耗尽场景收到 `failed` 且 `error.message` 含真实原因（不能误判为 `cancelled`）；原生已在压缩时再发请求得 `40912`（`compact.conflict`）不串号；排队中被 `:abort` 取消或被自动压缩跳过得 `cancelled`（不悬挂在 `queued`）；桥中途重启后用 WS `turns` 快照 + `offset0`/wire 恢复出正确终态或 `unknown`。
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
  - 清理 `kimi-agent-sdk` 1.45 残留执行路径；用通用 ACP Driver 接入新长尾 CLI（接入时逐项实测 `compact` / `steer` / `cancel` 能力，不认广告盲信；对 Kimi 2.11+ 若经 ACP steer 须调用扩展方法 `_session/steering`，普通 `session/prompt` 在 busy 时仍返回 `turn.agent_busy`）。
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
