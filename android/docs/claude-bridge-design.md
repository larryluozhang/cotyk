# 移动网关总体设计：claude-bridge + codex-bridge

> **实施状态（2026-09-10）**：claude-bridge M1-M4 已全部实现并 e2e 通过（代码在 `bridge/`）。
> 实现期关键修订：
> 1. **必须用 `--session-id <uuid>` 钉住会话 id**——bridge 建会话时的 uuid 若不传给 CLI，CLI 会自生成 id，导致 jsonl 历史对不上（M2 实测踩坑）；
> 2. **canUseTool 需要显式 `--permission-prompt-tool stdio`**——裸 stream-json 模式下工具权限请求不会出 control_request，而是直接报 "requires approval" 失败；
> 3. `--include-partial-messages` 在 managed:kimi-code 后端下**不产生 token 级增量**（设计预期内的降级），走整帧 upsert，体验=段出式流式，可用；
> 4. undo/fork 对 jsonl 的操作前必须停进程（设计 §5 已述，实测确认）。
> 5. e2e 测试脚本：`bridge/tests/m2_e2e.py`（对话）、`m3_e2e.py`（审批+abort）、`m3b_questions.py`（AskUserQuestion）、`m4_e2e.py`（fork/undo/archive/图片）。

让 kimi-mobile-app（当前 v0.7.3）无需改动即可驱动本机 **Claude Code** 与 **Codex CLI**。
在 Mac 上实现 `kimi web` 协议的核心子集，两个桥接服务各自对接工具后端：

- **claude-bridge**：Claude Agent SDK 包 claude 进程（Claude 无内建 server，§1-§8）
- **codex-bridge**：对接 `codex app-server` 官方 JSON-RPC 协议（Codex 有内建 server，§10）——**纯协议翻译，比 claude-bridge 薄得多**

- 契约来源：`app/src/main/java/com/kimi/mobile/Api.kt`（REST）、`WsClient.kt`（WS）、`CHANGELOG.md`（行为语义）
- 协议文档：`docs/kimi-openapi.json`、`docs/kimi-asyncapi.json`
- 目标主机：MacBook（Intel x86_64），经 Tailscale 供手机访问
- 技术栈：**Python 3.11 + FastAPI + uvicorn + `claude-agent-sdk`**（与团队 Python 栈一致）

---

## 0. 从 CHANGELOG 提炼的硬约束（app 端既定行为，bridge 必须满足）

| 约束 | 出处 | 对 bridge 的要求 |
|---|---|---|
| 「从这里分叉」= `:fork` + 新会话 `:undo{count}` | v0.7.1 | **`:undo` 是必须实现的一等端点**，不能降级 |
| turn 进行中才订阅的 WS 客户端收不到该 turn 的 ops | v0.4.7（kimi 服务端 bug 的 app 兜底） | bridge 的 `transcript.reset` 快照应带**最近 N 帧回放**（超越 kimi 服务端）；即使不带，app 的 phase+15s 轮询兜底也能用 |
| 队列语义：busy 时 POST /prompts 返回 `queued`；`GET /prompts?status=queued` 返回 `{queued[], active}`；active 不在 queued 里 | v0.4.3-0.4.8 | 严格按此实现，active/queued 都带 `created_at`（app 按 timeMillis 调和排序） |
| 会话列表 `busy` 字段 + `work_changed` 事件驱动徽标 | v0.4.6 | busy = 有活进程且 turn 进行中（含待审批） |
| 上下文用量优先级：WS meta > GET session usage；limit 取当前模型 max_context_size | v0.7.0/0.7.3 | `GET /models` 必须返回准确 `max_context_size`；WS `meta.merge` 持续推 `contextTokens` |
| 系统注入过滤（`<system-reminder>`/`<cron-fire`/`<notification`） | v0.5.1 | app 端做；bridge 历史**原样出**，不过滤 |
| 图片：POST /files → file_id → image 块混排；历史 image 块 GET /files/{id} 拉回 | v0.7.3 | FileCache 落盘即可 |

## 1. 总体架构

```
kimi-mobile-app (Android v0.7.3)
   │  REST /api/v1/*  +  WS /api/v1/ws   （Tailscale，Bearer token）
   ▼
claude-bridge (FastAPI, 默认 :9100)
   ├── SessionRegistry：活跃会话 → ClaudeSession 进程映射（闲置 30min 回收）
   ├── JsonlStore：扫 ~/.claude/projects/*/*.jsonl 提供会话列表/历史/用量
   ├── SessionMeta：bridge 侧会话配置（~/.claude-bridge/sessions/{id}.json：title/model/permission_mode/plan_mode/archived）
   ├── FileCache：图片上传/下载（~/.claude-bridge/files/）
   └── ClaudeSession：每活跃会话一个 claude-agent-sdk 长驻进程
          │  stdin/stdout: stream-json 双向 + control 协议（canUseTool）
          ▼
        claude CLI（复用本机 ~/.claude.json，含 managed:kimi-code K3 后端）
```

关键决策：
- **长驻 SDK 进程**而非每条消息 spawn —— 只有长驻才能支撑 canUseTool 审批回调与 steer/abort；进程回收后按 session_id `resume` 惰性重建，jsonl 是持久真相。
- app 端审批/提问是 **5s 轮询**（v0.5.0），bridge 只需内存 pending map，无需 WS 推送审批。
- 鉴权沿用 Bearer：bridge 首启生成 token 存 `~/.claude-bridge/token`（600），app 侧按 host profile 照常填写。

## 2. REST 端点映射表

响应信封统一 `{code:0, msg:"", data:{...}}`（`Api.checkAuth` 要求 code==0；401/403 触发 token 错误提示）。

| app 调用 | 端点 | bridge 实现 |
|---|---|---|
| `healthz` | `GET /api/v1/healthz` | 200 |
| `listSessions` | `GET /api/v1/sessions?page_size=50&include_archive=false&exclude_empty=false&archived_only=false` | JsonlStore 扫描：`items[]={id=session_id, title=summary行‖首条user消息前50字, last_prompt, updated_at=文件mtime(ISO), busy=Registry状态, workspace_id=cwd哈希}`；archived 从 SessionMeta 过滤 |
| `createSession` | `POST /api/v1/sessions {metadata:{cwd}, workspace_id}` | 注册 workspace_id↔cwd，生成 uuid4 作 session_id 入 SessionMeta，**不起进程**（首条 prompt 才起） |
| `getSessionUsage` | `GET /api/v1/sessions/{id}` | `usage={context_tokens, context_limit}`：取 jsonl 最后一条 assistant 的 usage 合计；兜底 0 |
| `getMessages` | `GET /api/v1/sessions/{id}/messages?page_size=100&before_id=` | jsonl 逐行 → `{id=uuid, role, content:[blocks], created_at=timestamp}`，**最新在前**，before_id 按 uuid 锚定向前翻页。只出 role∈{user,assistant}；保留 `text`/`image` 块；claude 的 tool_use/tool_result/thinking 块不进历史 |
| `getProfile`/`updateProfile` | `GET/POST /api/v1/sessions/{id}/profile` | SessionMeta 读写：`agent_config={plan_mode, swarm_mode:false, permission_mode, model, thinking:"", goal_objective:""}`；rename=顶层 `title` 字段（v0.7.0 约定） |
| `listModels` | `GET /api/v1/models` | 读 `~/.claude.json` 的 `[models]` 配置 → `{provider, model, display_name, max_context_size}`；max_context_size 必须准确（驱动 v0.7.3 的上下文百分比） |
| `sendPrompt` | `POST /api/v1/sessions/{id}/prompts {content, model, plan_mode, swarm_mode, permission_mode}` | §3；busy→入队 `{status:"queued"}`，否则 `{status:"running"}` |
| `listQueuedPrompts` | `GET /api/v1/sessions/{id}/prompts?status=queued` | `{queued:[{content,created_at}], active:{content,created_at}‖null}` |
| `sessionAction` | `POST /api/v1/sessions/{id}:{compact\|archive\|fork\|abort}` | compact=注入 `/compact`；abort=SDK `interrupt()`；fork=克隆 jsonl 到新 uuid 文件 + 复制 SessionMeta → 返回新 id（app 跳转）；archive=SessionMeta 打标 |
| `undoSession` | `POST /api/v1/sessions/{id}:undo {count}` | **§5 原地截断实现** |
| `listPendingApprovals` | `GET .../approvals?status=pending` | §4.1 |
| `respondApproval` | `POST .../approvals/{approval_id} {decision:approved\|rejected}` | §4.1 |
| `listPendingQuestions` | `GET .../questions?status=pending` | §4.2 |
| `respondQuestion` | `POST .../questions/{question_id} {answers}` | §4.2 |
| `listWorkspaces` | `GET /api/v1/workspaces` | jsonl distinct cwd + SessionMeta → `{id=cwd哈希, name=目录名, root=cwd, session_count}` |
| `uploadFile`/`fetchFile` | `POST/GET /api/v1/files[/{id}]` | FileCache 落盘，id=sha256前16位；prompt 带 image 块时读字节转 base64 注入 SDK user 消息；GET 返回原始二进制（注意 app 直读 bytes，不走信封） |

## 3. 执行模型与流式翻译（stream-json → transcript.ops）

### 3.1 Claude 进程参数

- `claude-agent-sdk`（Python）：`resume=<session_id>`（非首条）、`cwd=workspace root`
- 等价 CLI 形态：`claude -p --output-format stream-json --input-format stream-json --verbose --include-partial-messages`
- 模式映射：`permission_mode: manual→default / auto→acceptEdits / yolo→bypassPermissions`；`plan_mode=true→plan`（每条 prompt 顶层下发，与 v0.7.3 约定一致：模式随 prompt 走，不以 GET /profile 回显为准）
- `model`：app 发完整 `provider/model` id，取尾段传给 claude；空则继承 CLI default_model

### 3.2 WS 协议（按 WsClient.kt 实测契约）

- Bearer 握手 → 服务端 `server_hello` → 收 `client_hello` → 回 `ack(code=0)` → 收 `subscribe_v2{session_id, transcript:{"*":"delta"}}` → 回 `ack`
- 每 10s `{type:"ping", payload:{nonce}}`，等 `pong`（3 次失招断开）
- 订阅后先发 `transcript.reset`：`payload={agent_id:"main", snapshot:{meta:{agent:{phase, contextTokens, maxContextTokens}}, frames:[最近 50 帧回放]}}`
- turn 开始/结束发 `event.session.work_changed {busy}`

### 3.3 事件翻译表

| claude stream-json 事件 | transcript.ops |
|---|---|
| assistant 消息开始 | `turn.upsert {turn:{state:"running"}}` + `frame.upsert {frame:{frameId:"<msgId>:t<块序号>", kind:"text", role:"assistant", text:""}, turnId}` |
| `stream_event.content_block_delta`（text_delta） | `append {target:{type:"frame",frameId}, offset=累计长度, text}` |
| thinking 块 | `frame.upsert kind:"thinking"`（app 正文不渲染，仅状态区） |
| `tool_use{id,name,input}` | `frame.upsert {frame:{frameId:"tool:"+id, kind:"tool", name, state:"running", display:{summary:summarize(input)}}}` |
| `tool_result{tool_use_id,content}` | `frame.upsert {frameId:"tool:"+tool_use_id, state:"done", display.summary+=" → 结果摘要"}` |
| `result` success | `turn.upsert {state:"completed"}` + `meta.merge {meta.agent.contextTokens=usage合计, phase:{kind:"ended"}}` + work_changed busy=false |
| `result` error_* | `turn.upsert {state:"failed", error:subtype}` + busy=false |
| interrupt 完成 | `turn.upsert {state:"cancelled"}` |

`summarize(input)`：Bash→`$ <command>`；Edit/Write/Read→文件路径；其余→JSON 截断（app 端会再截 80 字符去换行）。

### 3.4 prompt 队列

busy（turn 进行中或待审批）时 POST /prompts 存内存队列返回 `queued`，带 `created_at`（ISO）；`result` 后 FIFO 出队注入 stdin。active=当前执行中的 prompt。重启即丢（与 kimi 语义一致：队列本易失）。

## 4. 审批与问答（control 协议映射）

### 4.1 工具审批 → approvals

```
SDK canUseTool(tool_name, input)
  → bridge 生成 approval_id=uuid4，pending[approval_id]=(Future, tool_name, input)
  → app 轮询 GET approvals?status=pending
       → items[]={approval_id, tool_name, action:"execute",
                   tool_input_display:{summary:summarize(input)}, created_at}
  → POST decision:
      approved → control_response {behavior:"allow", updatedInput:input}
      rejected → control_response {behavior:"deny", message:"用户拒绝"}
兜底：pending 超 10min 自动 deny（防悬挂）；审批期间 busy 保持 true（徽标不消失）
```

### 4.2 AskUserQuestion → questions（天然同构）

canUseTool 收到 `tool_name=="AskUserQuestion"` 时改投 questions：

```
input.questions[]{question, header, multiSelect, options[{label,description}]}
  → QuestionItem{question_id=uuid4, questions:[{id:"q{i}", question, header,
       options:[{id:"q{i}o{j}", label, description}], allow_other:true}]}
app 回答 {answers:{"q0":{"kind":"single","option_id":"q0o0"}‖{"kind":"other",text}‖{"kind":"skipped"}}}
  → option_id 反查 label → control_response
      {behavior:"allow", updatedInput:{...原input, answers:{"<question文本>":"<label‖other文本>‖跳过"}}}
```

⚠️ `updatedInput.answers` 的确切 schema 按本机 SDK 版本实测（各版本有变动）；降级路径：deny 原调用，把答案作为普通 user prompt 注入（"用户对你的提问回答：…"）。

## 5. `:undo {count}` 原地截断实现（v0.7.1 分叉功能依赖）

Claude 无 undo API，但 jsonl 是会话的全部真相且只在 resume 时读取：

1. 停该会话进程（SDK close / SIGTERM）
2. 解析 jsonl：从末尾数第 N 条 **user 消息**（role=user 且非 tool_result 的消息行），取其行号 L
3. 文件截断到 L 之前（claude 按 parentUuid 链容错，截断即裁剪）
4. 原文件先备份为 `<id>.jsonl.bak-<时间戳>`（防误裁）
5. SessionMeta 标记 `truncated_at`；下条 prompt 用 `resume` 重建进程

风险：进程未停净时截断会丢进行中的写——必须先确认进程退出。kimi 的 40911（无可 undo）对应：jsonl 中 user 消息数 < count 时返回业务错误码。

## 6. 会话/历史解析（JsonlStore）

- 目录：`~/.claude/projects/<cwd净化>/<session_id>.jsonl`
- 行结构：`{uuid, parentUuid, type(user/assistant/system/summary), message.content[], timestamp, cwd}`
- `type=="summary"` → title；无则用首条 user text 前 50 字
- 历史 image 块：jsonl 内嵌 base64 → 首遇落 FileCache 换 file_id
- 性能：列表页只读 stat + 首尾部行；历史页增量 tail（记 offset）；>10MB 文件按字节倒序扫描取页

## 7. 风险与降级

| 风险 | 影响 | 对策 |
|---|---|---|
| AskUserQuestion answers schema 版本差异 | 问答失效 | §4.2 降级：deny+文本注入 |
| `--include-partial-messages` 与 managed:kimi-code 后端兼容性 | 无 token 级流式 | 降级为消息级整帧 upsert（段出而非打字机） |
| undo 截断时进程未停净 | 丢进行中内容 | 先停进程再动文件 + .bak 备份 |
| 长驻进程泄漏 | Mac 内存涨 | 闲置 30min 回收；崩溃惰性 resume 重建 |
| SDK control 协议未完全文档化 | 审批失灵 | 参考 [claude-rc-api](https://github.com/ThatCrispyToast/claude-rc-api) 逆向笔记 + 本机实测锁定版本 |
| 多客户端同连 | 状态竞争 | v1 单人使用不管；WS 天然广播，REST 无锁 |

## 8. 项目结构（kimi-mobile-app 仓 `bridge/` 子目录，随 app 同仓演进）

```
bridge/
├── pyproject.toml            # fastapi, uvicorn, claude-agent-sdk
├── bridge/
│   ├── main.py               # FastAPI 装配、Bearer 中间件
│   ├── api_sessions.py       # sessions/messages/prompts/profile/queue
│   ├── api_interact.py       # approvals/questions
│   ├── api_misc.py           # healthz/models/workspaces/files
│   ├── ws.py                 # hello/subscribe/ping/广播/reset快照+帧回放
│   ├── claude_proc.py        # ClaudeSession 生命周期
│   ├── translate.py          # stream-json → transcript.ops 纯函数（可单测）
│   ├── jsonl_store.py        # 会话列表/历史/用量
│   └── filecache.py
└── tests/
    ├── fixtures/             # 真实 stream-json 抓包 + jsonl 抽样
    ├── test_translate.py
    └── test_jsonl_store.py
```

## 9. 里程碑

1. **M1 只读**：healthz/models/workspaces/sessions/messages/profile —— 手机看会话列表+翻历史（纯 jsonl，无 SDK）
2. **M2 对话**：prompts + WS 流式 + turn 状态 + work_changed —— 能发消息看流式回复
3. **M3 交互**：approvals/questions/abort/queue —— 手机审批、答问、中止
4. **M4 完整**：undo（分叉）、compact/fork/archive、图片、上下文用量条
5. **app 侧**：目标零改动；`GET /api/v1/meta` 返回 `{"server":"claude-bridge","version"}` 备将来按工具类型条件渲染（codex-bridge 共用）

验收：用本机 Claude Code 一个真实会话（session_id 从 `~/.claude/projects/` 挑）在手机上打开 → 翻历史 → 发 steer → 批 Bash → 从这里分叉，全通即 M4 达标。

---

## 10. codex-bridge（对接 `codex app-server` 官方协议）

本机 codex-cli **0.153.4**（`/usr/local/bin/codex`）。app-server 是官方实验特性，协议 schema 可本地生成：

```bash
codex app-server generate-json-schema --out <dir>   # v1/v2 全套 JSON Schema
codex app-server daemon start                        # 常驻守护（control socket）
codex app-server proxy                               # stdio ↔ daemon 桥
```

### 10.1 为什么 codex-bridge 比 claude-bridge 薄

| 能力 | claude-bridge | codex-bridge |
|---|---|---|
| 进程模型 | 每会话长驻 SDK 进程，自管生命周期 | app-server 统一托管所有 thread，bridge 只是 JSON-RPC 客户端 |
| 历史/列表 | 自写 jsonl 解析（JsonlStore） | `ThreadList` / `ThreadRead` / `ThreadItemsList` / `ThreadTurnsList` 原生返回 |
| 分叉 | 克隆 jsonl 文件手工实现 | **`ThreadFork` 原生** |
| undo | 停进程+截断 jsonl（§5） | **`ThreadRollback` / `ThreadRevert` 原生** |
| compact/archive | 注入命令/自打标 | `ThreadCompactStart` / `ThreadArchive` 原生 |
| steer | stdin 注入 | **`TurnSteer` 原生** |
| 队列 | 内存自建 | `ThreadQueueChangedNotification` 原生通知 |
| 用量 | result.usage 换算 | `ThreadTokenUsageUpdated` 原生推送 |
| 审批 | canUseTool 映射 | `CommandExecutionRequestApproval` / `FileChangeRequestApproval` / `PermissionsRequestApproval`（ServerRequest，双向应答） |
| 问答 | AskUserQuestion 映射 | `ToolRequestUserInput` 映射 |
| 流式 | stream-json 事件翻译 | `AgentMessageDelta` / `ItemStarted` / `ItemCompleted` / `CommandExecutionOutputDelta` 通知 |

### 10.2 架构

```
kimi-mobile-app ──REST/WS（kimi web 子集，Bearer）──▶ codex-bridge (FastAPI :9101)
                                                          │ JSON-RPC 2.0
                                                          ▼
                                              codex app-server daemon
                                              （codex CLI 0.153.4，pinned）
```

- bridge 与 app-server 同机；daemon 模式常驻（`app-server daemon start`，systemd/launchd 托管），bridge 经 control socket 或 stdio proxy 连接
- **版本钉死**：app-server 标 experimental，协议可能变——bridge 仓 vendored 一份 `generate-json-schema` 输出，升级 codex 时先 diff schema
- 会话存储契约（`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`，首行 `session_meta` 含 session_id/cwd/model_provider）仅供只读兜底，正常路径全走 app-server

### 10.3 端点映射（kimi web 子集 → app-server v2）

| kimi 端点 | app-server 方法 |
|---|---|
| `GET /sessions` | `ThreadList`（busy 由 `ThreadStatusChangedNotification` 维护） |
| `POST /sessions`（cwd/workspace） | `ThreadStartParams{cwd, ...}` |
| `GET /sessions/{id}/messages` | `ThreadItemsList` / `ThreadRead`（翻页参数对齐 before_id） |
| `POST /sessions/{id}/prompts` | `TurnStartParams`（busy→排队，靠 `ThreadQueueChanged` 回报） |
| `prompts:steer` | `TurnSteerParams` |
| `:abort` | `TurnInterruptParams` |
| `:fork` / `:undo{count}` / `:compact` / `:archive` | `ThreadFork` / `ThreadRollback{n}` / `ThreadCompactStart` / `ThreadArchive` |
| `GET/POST approvals` | `CommandExecutionRequestApproval` 等 ServerRequest → pending map，decision→JSON-RPC response |
| `GET/POST questions` | `ToolRequestUserInput` → 同 §4.2 映射 |
| `GET /models` | `ModelList` |
| WS 流式 | 订阅通知 → 翻译成 transcript.ops（复用 §3.3 翻译表，`AgentMessageDelta`→`append` op 等） |
| 上下文用量 | `ThreadTokenUsageUpdated` → `meta.merge {contextTokens}` |

### 10.4 共享与复用

两个 bridge 共享同一套 **kimi-web 协议前端**（FastAPI 路由、信封、Bearer、WS 握手/ping/广播、transcript.ops 模型）——抽成 `bridge/common/` 包；差异只在后端适配层（`claude_proc.py` vs `codex_rpc.py`）。app 侧用 `/api/v1/meta` 的 `server` 字段区分工具类型。

### 10.5 里程碑调整

- M1-M4 照旧先 claude-bridge（需求最迫切，且最难——自管进程+jsonl）
- **M5 codex-bridge**：common 包抽离 + codex_rpc 适配层；因有官方协议，预计工作量 ≈ claude-bridge 的 1/3
- M6：app 多工具 profile UI 打磨（如有需要）
