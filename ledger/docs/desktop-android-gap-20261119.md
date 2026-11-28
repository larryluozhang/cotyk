# 双端功能盘点 diff：Android 客户端 vs macOS 桌面端功能对齐清单

- 日期：2026-11-19（北京时间）
- 性质：只读调查报告，不改任何代码
- 调查对象：
  - 桌面端：`/Users/cherrot/kimi-desktop/src/main/kotlin/com/kimi/desktop`（Compose Desktop，34 个 kt，约 11205 行）
  - Android 端：`146:/mnt/存储/projects/kimi-mobile-app/app/src/main/java/com/kimi/mobile`（View 体系，25 个 kt，约 9497 行）
- 八模块覆盖：会话列表 / 对话 / Inbox / 计划区 / 创意箱 / 设置 / 调度区 / 证据页 ✅

## 一、逐屏对照（八模块）

| 模块 | 桌面端 | Android 端 | 差异与优先级 |
|---|---|---|---|
| 会话列表 | `MainScreen.kt` 内嵌：主列表 + 已归档 + 已删除三视图，搜索、新建会话 | `SessionsActivity.kt`：主列表 + 已归档 + 已删除，搜索、新建、长按操作 | 基本对齐。P2：Android 有 `SessionsHeaderScrollView` 下拉头部交互，桌面为常规侧栏；搜索 Android 支持 scope="title"（桥）由服务端过滤，桌面同样支持（对齐） |
| 对话 | `ChatScreen.kt` + `MessageBubble.kt`（400 行富渲染） | `ChatActivity.kt`（2116 行）+ `MessageAdapter.kt`：用户/助手/工具三种 item | 对齐项：历史轮询、steer、审批/提问内嵌。P2：桌面 MessageBubble 支持图片块经 `/api/v1/files/{id}` 渲染；Android 亦支持（Api.kt:548）。工具消息展示粒度两端文案/样式不同（P2 体验差） |
| 待处理 Inbox | `InboxScreen.kt`（333 行）+ `OwnerInboxState.kt` + `PendingNotifier.kt`（系统通知） | `InboxActivity.kt`（532 行）+ `ApprovalNotifier.kt`（前台服务通知） | 对齐。历史已修项：Android Inbox 曾为隐蔽入口，现已独立 Activity（已修，含通知跳转）。P1：桌面 Inbox 面板内直接内嵌 `InboxMergeEvidence` 证据渲染，Android 分离到独立证据页（入口路径不同，见下） |
| 计划区 | `PlansScreen.kt` + `PlanState.kt` + `PlanApi.kt`（399 行，全量端点） | `PlansActivity.kt` + `PlanDetailActivity.kt`（双页结构） | 已修项：Android `/api/v1/plans` 404 时降级用 `/inbox` 计划卡合成列表（`plansFromInbox`，已上线）。P1：桌面独有 `POST /plans/{id}/schedule`（定时调度）、`POST /plans/{id}/nodes/{nid}/reassign`（重指派）；Android 无对应端点消费 |
| 创意箱 | `IdeasScreen.kt` + `IdeasState.kt` | `IdeasActivity.kt`（284 行） | 对齐：list/add/triage（keep/merge/plan/reject）三端点两端均消费。P2：桌面 triage 为多选批量，Android 亦批量（`/api/v1/ideas/triage`，对齐）；交互样式不同（P2） |
| 设置 | `SettingsScreen.kt`（721 行）+ `SettingsConnection.kt` + `FederationSettings.kt`（479 行） | `SettingsActivity.kt`（546 行）+ `Prefs.kt` | P0/P1：桌面独有联邦设置（Federation：`/api/v1/config`、`/api/v1/cli-config?backend=` GET/PATCH，含 restart_pending 探测、CLI 配置切换）；Android 设置无联邦模块。Android 独有：本地模型下载 `ModelDownloader`、离线语音 `SpeechOnnx`/`NativeEngine`、前台会话服务开关，桌面无 |
| 调度区 | `LedgerUi.kt`（142 行）+ `LedgerModels.kt`：账本任务视图（inbox 条目上的任务动作：redispatch/cancel/takeover） | 无独立调度区屏幕；任务动作能力内嵌于 Inbox 条目操作（`Api.kt:940` `/api/v1/tasks/{prefix}/action`，blocked→redispatch/cancel、lost→takeover） | P1：桌面有独立账本/调度 UI（LedgerUi），Android 仅以 Inbox 动作按钮形式存在，无任务全景视图 |
| 证据页 | 无独立证据页；合并证据以 `InboxMergeEvidence`（InboxScreen.kt:302）内嵌于 Inbox 面板 | `EvidenceActivity.kt`（177 行）独立页面：头部/降级文案/错误态/下拉刷新，批准走 `/api/v1/approve` 后返回自动刷新 | P1：入口形态不同（桌面内嵌、Android 独立页）。功能等价，均为 `/api/v1/approve` + 证据展示。建议桌面补独立证据视图或维持内嵌（P1→P2 视交互验收） |
| 启动门控 | `GateScreen.kt`：探测 `/api/v1/healthz`，5 秒自动重试 | `GateActivity.kt`：探测 `/api/v1/healthz`，3s 超时 | 对齐（P2：重试参数 3s vs 5s 文案差异） |

两端共有但归属不同的能力：

- 应用自更新：两端均有 `AppUpdater.kt`（桌面 233 行 / Android 230 行），对齐。
- 连接保活：桌面 `WsClient.kt`（442 行）直连 WebSocket；Android `ConnectionManager.kt`（729 行）+ `WsClient.kt` + `ConversationForegroundService.kt` 前台服务保活。P2：Android 保活策略明显更重（badge dispatch、idle close、watchdog），桌面无需。
- 二维码/服务器导入：桌面 `QrCode.kt` + `ServerImport.kt`；Android 无扫码导入（P1：Android 加服务器只能手填）。

## 二、接口消费对照

### 桥/会话端点（Bearer 鉴权，双端均对 {server} 调用）

| 端点 | 桌面 | Android | 备注 |
|---|---|---|---|
| GET /api/v1/healthz | ✅ | ✅ | 门控探测 |
| GET /api/v1/sessions（含 archived_only / deleted_only 变体） | ✅ | ✅ | Android 注明 deleted_only 仅桥主机支持 |
| POST /api/v1/search | ✅ | ✅ | Android 支持 scope=title |
| POST /api/v1/sessions | ✅ | ✅ | |
| GET /api/v1/sessions/{id}/messages | ✅ (page_size=100) | ✅ (MESSAGES_PAGE_SIZE 分页轮询) | |
| GET /api/v1/sessions/{id} | ✅ | ✅ | |
| GET/POST /api/v1/sessions/{id}/profile | ✅ | ✅ | 桌面另有 PUT title 重命名（`/profile` + title，Api.kt:697）；Android 未见重命名消费（P1 小缺） |
| GET /api/v1/sessions/{id}/prompts?status=queued | ✅ | ✅ | |
| POST /api/v1/sessions/{id}/prompts | ✅ | ✅ | |
| POST /api/v1/sessions/{id}/prompts:steer | ✅ | ✅ | |
| POST /api/v1/sessions/{id}:{abort,compact,archive,delete,restore,fork,undo} | ✅ 全套 | ✅ 全套（`:{action}` 泛化封装） | 对齐 |
| GET /api/v1/sessions/{id}/approvals(+/{id} resolve) | ✅ | ✅ | |
| GET /api/v1/sessions/{id}/questions(+/{id} resolve) | ✅ | ✅ | |
| GET/POST /api/v1/files(+/{id}) | ✅ | ✅ | |
| GET /api/v1/sessions/{id}/worktree?files_only=true | ✅ | ❌ 未消费 | **桌面独有**：变更文件清单（计数统计） |
| GET /api/v1/meta | ✅ | ✅ | 对齐（桥类型识别 kimi/claude/codex） |
| GET /api/v1/models | ✅ | ✅ | |
| GET /api/v1/workspaces | ✅ | ✅ | |

### Ledger/Inbox 端点（无鉴权，Tailscale 内网 {inboxUrl}）

| 端点 | 桌面 | Android | 备注 |
|---|---|---|---|
| GET /api/v1/inbox | ✅ | ✅ | |
| POST /api/v1/approve | ✅ | ✅ | |
| POST /api/v1/approve kind=g15_approval | ❌ | ✅（FIX-27a，Android 独有） | **Android 独有**：G1.5 二次批准 |
| POST /api/v1/tasks/{prefix}/action | ✅ | ✅ | 动作约定一致（redispatch/cancel/takeover） |
| GET/POST /api/v1/ideas、POST /api/v1/ideas/{id}/triage | ✅ | ✅ | 对齐 |
| GET /api/v1/plans | ✅ | ✅（404 降级 /inbox 合成，已修） | |
| GET /api/v1/plans/{prefix} | ✅ | ✅（404 返回 null 只读降级） | |
| POST /api/v1/plans/{prefix}/action | ✅ | ✅ | approve/reject/revise |
| POST /api/v1/plans/{prefix}/merge-batch | ✅ | ✅ | |
| POST /api/v1/plans/{prefix}/start | ✅（409 缺项弹窗） | ✅（同样解析 409 missing） | 对齐 |
| POST /api/v1/plans/{prefix}/schedule | ✅ | ❌ | **桌面独有**：定时调度 |
| POST /api/v1/plans/{prefix}/nodes/{nid}/reassign | ✅ | ❌ | **桌面独有**：节点重指派 |

### 联邦端点（桌面 FederationApi，指向 registry/profile 主机）

| 端点 | 桌面 | Android | 备注 |
|---|---|---|---|
| GET /api/v1/config（restart_pending） | ✅ | ❌ | **桌面独有**联邦模块 |
| GET /api/v1/cli-config?backend= | ✅ | ❌ | **桌面独有** |
| PATCH /api/v1/cli-config?backend= | ✅ | ❌ | **桌面独有** |

### 一端未消费汇总

- **桌面未消费**：`POST /api/v1/approve {kind:"g15_approval"}`（G1.5 二次批准，Android FIX-27a 已上线）——若桌面也会出现 G1.5 卡，这是 P0 缺口。
- **Android 未消费**：`worktree?files_only`（变更文件清单）、`plans/{id}/schedule`、`plans/{id}/nodes/{nid}/reassign`、`profile` title 重命名、联邦三端点（config / cli-config GET+PATCH）。
- **Android 独有非桥接口**：本地模型下载、ONNX 语音（SpeechOnnx/NativeEngine）为端侧能力，不消费桥端点。

## 三、优先级建议

### P0（功能缺失，建议补齐）

1. **桌面缺 G1.5 二次批准（`approve kind=g15_approval`）**：Android 已修（FIX-27a），桌面无对应代码路径；若 G1.5 审批卡出现在桌面 Inbox 将无法批准。
2. **桌面缺独立证据页**：证据渲染内嵌 Inbox 面板，合并详情一屏展示受限；Android 有完整 EvidenceActivity（错误态/降级/刷新）。至少把 `InboxMergeEvidence` 升级为等价能力（错误态+降级文案）。

### P1（入口差异，影响可用性）

1. **Android 缺计划定时调度（schedule）与节点重指派（reassign）**：桌面已可操作，Android 只能审批/启动，移动端无法完成调度闭环。
2. **Android 缺联邦设置模块**：config/cli-config 三端点零消费，移动端无法切换 CLI 配置或感知 restart_pending。
3. **Android 缺 worktree 变更文件清单**：会话详情看不到工作区改动概览。
4. **Android 缺服务器扫码导入**：桌面有 QrCode/ServerImport，Android 只能手填服务器地址。
5. **Android 无独立调度区/账本任务视图**：任务动作（redispatch/takeover）埋在 Inbox 条目里，缺全局视角。
6. **桌面缺会话重命名入口的消费端差异**：桌面有 `profile {title}` 重命名，Android 未消费——移动端无法改标题。

### P2（体验差异，可排期靠后）

1. 会话门控重试节奏（桌面 5s 自动重试 vs Android 3s 超时文案）。
2. 工具消息渲染粒度与样式两端不一致。
3. Android 保活/通知策略更重（前台服务+badge），桌面轻量——属平台合理差异，不建议强行对齐。
4. Android 会话列表有定制头部滚动（SessionsHeaderScrollView），桌面为标准侧栏。

### 已修项存档（勿重复报）

- Android Inbox 隐蔽入口 → 已升级为独立 Activity + 通知跳转。
- Android `/api/v1/plans` 404 → 已实现 `plansFromInbox` 降级合成 + 详情页只读降级。
- Android G1.5 二次批准 → FIX-27a 已上线（桌面尚未跟进，见 P0-1）。

### 建议排期

1. 桌面补 G15 approve（P0-1）——改动小（一次 POST），收益直接。
2. Android 补 schedule/reassign + worktree files_only（P1-1/3）——均为现成端点，纯消费侧工作。
3. 联邦模块是否下沉 Android 需产品决策（P1-2，涉及移动端安全边界）。
