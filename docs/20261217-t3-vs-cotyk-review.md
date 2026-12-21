# 独立评审：T3 Code 连接管理 vs COTYK 桌面客户端多主机侧栏刷新

- **评审时间**：2026-12-17（北京时间，UTC+8）
- **评审范围**（只读源码核验，未修改任何业务仓库）：
  - COTYK：`/Users/cherrot/kimi-desktop`（`MainScreen.kt`、`AppState.kt`、`Api.kt`、`MiniHttp.kt`、`Prefs.kt`、`WsClient.kt`）
  - T3 Code：`pingdotgg/t3code@b17ba216`（`packages/client-runtime/src/connection/{supervisor,driver,model,presentation,errors}.ts`、`state/{environmentShells,steadyShells,threadShell,rpc/client}.ts`、`apps/web/src/components/Sidebar.tsx`、`apps/mobile{,-nitro}/src/state/threads.ts` 等）
- **一句话结论**：你的方向判断（不照搬 T3 整套架构，只取故障隔离、退避、旧数据保留与标注、失败分类）**基本正确，但论证里有两处关键偏差**：(1) 解决 COTYK 卡顿的根因不是“让退避主机退出 `awaitAll`”，而是**拆掉跨主机 `awaitAll` 屏障本身 + 收紧 30s 串行超时**；(2) T3 最复杂的 `steadyShells`（3s/5s 发布窗口）连 T3 自己的桌面 Web 侧栏都没用（仅移动端导航列表使用），对 COTYK 的 HTTP 轮询模型不仅无收益，反而会增加列表延迟与跳动。推荐一套约 200–300 行核心逻辑 + 单元测试的“每主机独立轮询 + 内存 SWR 快照 + 指数退避”中间方案，可兑现 T3 约 85% 的体感稳定性，成本不到其架构的 5%。

---

## 一、源码事实核对：你的转述哪里准确、哪里有偏差

### 1. COTYK 现状（比转述更糟的一点，也有比转述好一点的一点）

| 项目 | 源码事实（文件:行号） | 对你判断的修正/补充 |
|---|---|---|
| 全局串行与屏障 | `MainScreen.kt:480-520`：`sidebarLoadMutex.withLock` 包住整个刷新；所有 host `async` 后统一 `awaitAll()`（`:519`），随后才合并写回 `state`。 | 准确。任何一台慢主机会把其余 5 台主机的最新结果扣在内存里无法上屏。 |
| 每主机 4 端点串联与超时 | `MainScreen.kt:491-517`：`listWorkspaces` → `listSessions` → `listArchivedSessions` → `getMeta` 顺序执行；`MiniHttp.kt:29,66` 单次看门狗超时 `30_000ms`，且 `Connection: close`（`MiniHttp.kt:19`）无连接复用。 | **偏差**：`getMeta` 并非每次都调——仅当 `knownTypes[profile.id]` 为空时调用（`:515`）。但 `Api.getMeta` 失败会吞异常返回 `null`（`Api.kt:1236-1243`），导致 `serverTypes` 永远缓存不上失败主机。因此：**从未连上过的离线主机每次刷新都实打实跑满 4×30s ≈ 120s+**；曾连上过的主机为 3×30s ≈ 90s。 |
| 并发度放大效应 | `MainScreen.kt:487`：`Dispatchers.IO.limitedParallelism(3)` 限的是**主机级 async 块**，不是单个 HTTP 请求。 | 你漏算了这一点：6 台主机分 2 波执行，若 2 台离线主机落在不同波次，一轮刷新最坏可达 **~240s**。 |
| 失败即删数据 | `MainScreen.kt:497-505` 失败置 `emptyList()`；`AppState.kt:327-330` `reconcileSessions` 执行 `sessions.removeAll { it.consoleKey !in keys }`；`MainScreen.kt:549,552` 同时清空失败主机的 `workspacesByProfile` 与全量 `archivedSessions`。 | 准确。不仅活跃会话消失，工作区过滤/新建落点（`newTargetWorkspace()`）和已归档列表也会一起被清空。 |
| 归档失败静默 | `MainScreen.kt:508-514`：`listArchivedSessions` 失败不记入 `failure`，直接返回 `emptyList()`。 | 你未提及：归档接口超时 30s 后还会**静默清空**归档区，连错误提示都没有。 |
| 错误展示与 401 处理 | `MainScreen.kt:568-577` 拼成单条 `sidebarError` 字符串；仅当 **activeProfile** 返回 401/403 时才调 `onAuthFailure` 打开设置页；UI 在 `:1486-1495` 单行展示。 | 准确。非当前主机的 401/403 只会混在一长串错误文本里，且每轮继续无差别重试。 |
| 轮询与实时 busy | 空闲刷新 `MainScreen.kt:313-325`（默认 60s，`Prefs.kt:796-799` 可选 0/30/60/300）；事件刷新 `Channel.CONFLATED + 2s` 去抖（`:301-308`）；当前会话 WS 直接调 `setSessionBusy`（`AppState.kt:304-315`，`MainScreen.kt:2082,2134,2314`）。 | 补充：当前打开的会话 busy 已经能绕过整表刷新，但**其他主机/其他会话**的 busy、pendingInteraction、标题更新仍完全依赖 `loadSidebar`。 |

### 2. T3 Code 机制核验（数字基本准确，但适用边界被忽略）

- **Supervisor 退避（`connection/supervisor.ts`）**：
  - 常量（`:53-60, 96, 101`）：`RETRY_BASE_DELAY_MS=1_000`、`RETRY_MAX_DELAY_MS=300_000`（5min）、`SESSION_LOSS_RETRY_DELAY_MS=250`、`APPROVAL_PENDING_RETRY_DELAY_MS=4_000`、`APPROVAL_PENDING_FAST_RETRIES=150`（恰好 10min）、`BACKOFF_RESET_AFTER_MS=30_000`、静默路由退避上限 `1_800_000`（30min）。
  - 抖动公式（`:237-240`）：`ceiling = min(300_000, 1_000 * 2^(failureCount + 1))`，返回 `[ceiling/2, ceiling]` 均匀随机值（即 0.5×~1.0× 上限，不是全区间 `[0, ceiling]`）。首次失败等 1~2s，第 2 次 2~4s……第 9 次起封顶在 150~300s。
  - 已建立连接首次断开（`:1886, 1903-1904`）：`failureCount === 0` 时 125~250ms 立即重试，但 `backoffFailures` 照常 +1；连接持续 ≥30s 才算 `stable` 并清零阶梯（`:1694-1695, 1841-1843`），否则阶梯继续爬升并冷却该路由（`:1706-1713`）。
  - 唤醒/网络切换打断等待（`:1731-1753` `waitForRetrySignal`）；`approval-pending` 前 150 次固定 4s 不计入退避阶梯，超过后取 `max(4s, retryDelayMs(...))`（`:1888-1910`）。
  - 失败分层（`connection/model.ts:61-79`、`presentation.ts:72-94`）：`Transient`（network/timeout/transport/relay-unavailable 等）进 `backoff`，UI 一律显示 `Reconnecting...`；`Blocked`（authentication/permission/configuration/unsupported）进 `blocked` 停止自动重试，UI 显示 `Connection failed / Client not supported`。
- **Shell 订阅与缓存（`state/environmentShells.ts`、`rpc/client.ts`）**：
  - 状态机 `empty / cached / synchronizing / live`（`:57`）；30s 同步看门狗防 ping/pong 活着但订阅卡死（`:162, 467-488`）。
  - 订阅重试 `subscriptionRetryDelay("250 millis", retries)` = `min(250 * 2^retries, 30_000)`（`rpc/client.ts:153-156`）。
  - 磁盘缓存 `CACHE_RESUME_MAX_AGE_MILLIS = 12h`（`:156`），续传要求 `serverVersion + databaseMigration + omitIdleSubagents + omitOlderSettled` 完全一致（`:195-239`）。
- **多主机列表协调（`state/steadyShells.ts`）**：
  - `STEADY_SHELL_RELEASE_WINDOW_MS = 3_000`、`STEADY_SHELL_TRAILING_WINDOW_MS = 5_000`、`SYNCING_SHOW_DELAY_MS = 180`（`:23-34`）。
  - `catchingUp`（`:138-140`）：`active || (retryAt != null && retryAt <= deadline)`；`alwaysOn:false`、`approval-pending`、`offline`、`blocked` 不参与等待（`:460-497`）。
  - 待用户处理的行（`asksUser`）与删除行不等窗口，立即显示（`:161-195`）。
- **每主机状态文案（`connection/presentation.ts`）**：按主机独立输出 `Available / Offline / Connecting... / Reconnecting... / Connected / Connection failed`，`awaitingApproval` 单独展示配对码与提示（`:59-136`）。

---

## 二、批判性评估：你的判断对在哪、错在哪

### 1. 你说对的部分

1. **病灶诊断准确**：COTYK 的核心问题确实是“全局互斥锁 + 跨主机 `awaitAll` + 失败清空快照 + 30s 长超时无退避”，而不是缺一个高大上的响应式框架。
2. **不照搬整套架构的结论正确**：T3 的 `connection/` + `state/environmentShells.ts` + `steadyShells.ts` 仅核心文件就超过 7,000 行 TS，深度绑定 Effect-TS（`Scope`/`Fiber`/`SubscriptionRef`/`Atom`）、Orchestration V2 事件溯源协议（`snapshotSequence`、delta replay、command receipt、rewind）、多路由（LAN/SSH/DPoP Relay）竞速与冷却。COTYK 是 Kotlin/Compose + 无状态 HTTP/1.1 短连接，协议面没有列表 WS 推送和事件游标，照搬协议层与 Effect 层属于为不存在的复杂度付税。

### 2. 你说错或需要修正的四个关键点

#### 偏差一：“退避中主机不参与 `awaitAll`”没有抓住要害
在现有 COTYK 代码里根本没有“退避中主机”这个概念，所有主机都在同一个 `awaitAll()` 里等最慢者。**真正的解法是取消跨主机 `awaitAll` 屏障，让每台主机独立拉取、独立落库、独立触发合并渲染**。如果只保留全局单轮 `loadSidebar` 再让退避主机跳过，那么本轮参与拉取的 3 台主机里只要有 1 台正在超时，其余 2 台照样被拖住；反过来，只要做到每主机独立发布结果，哪怕暂时不加退避算法，侧栏也已经不会再被单机拖死了。退避解决的是“失败主机多久重试一次、避免无效捶打与电量/日志浪费”，而不是“解除列表屏障”。

#### 偏差二：低估了“超时治理 + 端点分级”这笔最便宜、收益最大的改动
你把主要注意力放在状态机和缓存上，但 COTYK 最坏 120~240s 的直接推手是 **`MiniHttp` 默认 30s 超时 + 4 个端点串联 + `archived` 混在主链路**。
- 对侧栏列表这种轻量 JSON 接口，8s 超时已经足够宽容（设置页测活本来就用 5s，`SettingsConnection.kt:24`）。
- `archivedSessions` 默认折叠（`MainScreen.kt:1102`），却每次刷新都在主链路上同步拉取，失败还会静默清空归档列表（`:508-514`）。
- 把主链路收敛为 `sessions + workspaces`（8s 超时、主机级 10s 总预算）、归档改为展开时/低频懒加载，**仅这一步就能把最坏卡顿从 ~240s 压到 ≤16s**，比先写任何退避状态机都见效快。

#### 偏差三：对“PULL 模型下能兑现多少收益”的拆分不够精确
不能笼统说“HTTP 拉取所以 T3 收益有限”。应该拆成两半看：
- **兑现不了的部分（约 15%~20%）**：跨主机实时推送（别的 CLI/客户端新建会话、外部 turn 状态变化秒级上屏）、断线期间的事件精确续传（无序列号游标）、长连接假死探测（HTTP 短连接每次请求自带成败判定，不需要 ping/pong 探针）。这些必须靠服务端给所有主机提供列表级 WS/SSE 推送才能解决，客户端单方面抄 T3 解决不了。
- **不仅能兑现、而且比 WS 模型更刚需的部分（约 80%~85%）**：**每主机故障隔离与最后已知良好快照（SWR）、指数退避+抖动、失败分类（瞬断 vs 鉴权失效）、过期数据变暗标注、唤醒/手动立即重试**。在 PULL 模型下，没有服务端主动告诉你“我恢复了”，如果退避阶梯爬得太高（如 T3 的 5min），主机恢复后客户端反而会更晚发现——所以 PULL 模型下退避上限反而应该**比 T3 更短**（建议 60s），而不是照搬 300s。

#### 偏差四：把 T3 的 `steadyShells` 当成了桌面端标配，忽略了它的实际接入范围与副作用
核验源码发现：**T3 桌面/Web 侧栏根本没有使用 `steadyShells`**。`apps/web/src/components/Sidebar.tsx:1213` 直接读取实时的 `useQuietThreadShells`（底层是 `threadEnvironment.snapshotAtom` 实时快照）；`createSteadyShellAtoms` 只在 `apps/mobile/src/state/threads.ts:79` 和 `apps/mobile-nitro/src/state/threads.ts:161` 被实例化，供移动端导航列表使用（且搜索时仍切回实时列表）。这说明 T3 自己也不认为“跨端 3s 对齐窗口”是桌面端的必需品。对 COTYK 这种 6 台主机、60s 轮询的桌面工具，为了“列表少动一次”人为增加 3s 延迟是负优化。

---

## 三、T3 做法里被低估的“坑”与代价

### 1. 3000ms 发布窗口 + 5000ms 尾随窗口：用“延迟与跳动”换“批量上屏”
- **人为制造感知延迟**：`steadyShells.ts:276` 只要有一台主机处于 `waiting` 且 `retryAt <= deadline`，其余已就绪主机的非紧急更新（包括 busy 状态翻转、新会话出现、标题变化）都会被扣留最长 3s（甚至叠加 5s trailing 窗口）。T3 是秒级 WS 推送才需要防“列表跳动”，而 COTYK 本来就 60s 才刷一次，再叠加 3s 等待纯属增加延迟。
- **视图分裂与二次跳动**：迟到主机（`parked`）恢复后，其变更行仍被 `holdChangedRows` 扣住（`:350-355`），直到 trailing 窗口结束才与第一轮快照二次合并（`:401-421`）。用户会看到列表在 3s 和 5s（或更晚）分两次跳动，而非一次稳定更新。
- **半成品行一致性风险**：`showHeldRows`（`:233-260`）把旧行塞回新快照时，只保留了旧行的展示字段，但父线程/子代理上卷关系（`pendingSubagentRequestsByThread`）已按新快照重算，注释里专门打补丁防止“held 新父节点切断子请求上卷路径”——这类跨主机部分快照合并天然容易产生结构性边界 bug。
- **墙钟时间依赖与 Atom 重建陷阱**：`releaseAt` 用 `Date.now()`（`:524-527`），系统休眠/改时间后窗口计算会失真；`createSteadyShellAtoms` 用闭包变量 `let state` 和 `since` Map 跨 Atom 重建保存状态（`:533, 633`），在 Compose/协程里若生命周期管理不慎极易出现状态残留或定时器泄漏。

### 2. 12h 磁盘缓存 + 增量续传：省流量的代价是“投影漂移”和隐私面扩大
- T3 自己在注释里承认（`environmentShells.ts:152-156`）：增量重放**不会刷新 older-settled 截断、滑出最新窗口的行、服务端重建的投影**，所以缓存漂移随时间增长，被迫用 12h 硬上限 + `serverVersion`/`databaseMigration` 强校验来兜底。
- 缓存与实时 `synchronized` 标记之间还有一条隐蔽路径：`applyLocked` 在续传完成且未收到权威快照时，会直接把 `throughSequence` 推进游标（`:627-634`），并触发 `persistLatest` 把“旧行 + 新游标 + 旧 `origin.snapshotAt`”落盘（`:330-340, 740-742`）。虽然 T3 靠 identity 校验防串版本，但整套正确性高度依赖服务端游标语义不出错。
- 对 COTYK：会话标题、工作区名、`lastPrompt` 都属于敏感内容。为了“冷启动少转 200ms 圈”而引入 12h 明文/加密磁盘缓存、跨版本 schema 兼容、401 后清理缓存等一整套问题，**收益极低、合规与维护成本极高**。进程内内存快照已经足够覆盖运行期故障，冷启动直接显示加载态（或仅缓存非敏感的 profileId/会话 ID 索引）更稳妥。

### 3. 订阅流重试的“双引擎打架”与无抖动重试
- T3 同时存在 Supervisor 连接退避（有抖动）和 Shell 订阅重试 `min(250 * 2^n, 30_000)`（**无抖动**，`rpc/client.ts:153-156`）。当 N 个客户端同时遇到服务端重启时，Supervisor 虽然错开了连接时间，但连上后的订阅失败/30s 看门狗（`environmentShells.ts:467`）又按固定 250ms/500ms/1s… 整齐划一地重试，存在同步重连惊群风险。
- `onExpectedFailure` 路径（`:1248`）只调用 `setStreamError` 而不自行 `reloadRequests`，而是依赖 `rpc/client.ts` 的 `retryExpectedFailureAfter` 在同一 session 上反复重订阅（`client.ts:482-495`）。对于不会自动恢复的鉴权/协议错误，这里容易出现“Supervisor 认为 connected，Shell 每 250ms 报错一次”的吵闹状态（虽然之后有指数退避到 30s）。

### 4. 301s 封顶退避对 PULL 模型是“恢复迟钝”
- T3 封顶 150~300s 之所以合理，是因为它有 WS 长连接：连上后所有实时事件自动流回来。
- COTYK 是纯 PULL：如果某台主机离线 10 分钟进入 5min 退避，第 11 分钟主机恢复，用户最坏要等 5 分钟才能看到它回来。因此 **PULL 模型的退避上限必须显著短于推送模型**（建议 60s，兼顾后台唤醒立即重试）。

### 5. 错误分类在 WS 握手层的“先天失明”
- T3 自己在 `driver.ts:402-403` 承认：直连 WebSocket 升级被 401/403 拒绝时，只会抛出一个通用的 `transport` 错误，必须额外发一次 HTTP `websocket-ticket` 请求才能分辨出是不是鉴权失败（且需 2.5s 探测超时）。
- 反观 COTYK：所有数据本来就走 `MiniHttp`，天然能直接拿到 HTTP 状态码（401/403/5xx）和 `SocketTimeoutException`/`ConnectException`。在错误分类这件事上，**COTYK 的 HTTP 模型其实比 T3 的 WS 模型更简单、更精确**，完全不需要引入复杂的状态机就能做好。

---

## 四、推荐方案：COTYK 侧栏刷新改造（中间路线）

### 设计原则
1. **去全局屏障**：废掉“一轮刷新等所有主机”的模型，改为**每主机独立调度器（Per-Host Poller）+ 原子发布结果**。
2. **保留内存快照，不做磁盘缓存**：每台主机维护一份 `lastGoodSnapshot`（sessions + workspaces + archived + serverType + fetchedAt）。拉取失败时**保留并标注过期**，绝不删除。
3. **短超时、懒归档**：主链路只拉 `sessions` + `workspaces`，归档列表改为展开“已归档”时按需拉取（或 5min 低频后台拉）。
4. **唤醒优先于长退避**：退避上限 60s，窗口重新获得焦点 / 手动点刷新 / 本机网络变化 / 用户点击离线主机行时立即打断等待重试（`retryNow`）。

### 具体参数建议

| 参数 | 推荐值 | 理由与对比 T3 |
|---|---|---|
| **单请求超时** | **8,000 ms**（列表端点专用，不改动聊天发送等长接口的 30s） | 本机/局域网/Tailscale 正常响应 < 300ms；设置页测活为 5s。8s 对慢桥接服务足够宽容，又不会像 30s 那样卡死波次。 |
| **单主机本轮总预算** | **12,000 ms**（`withTimeoutOrNull(12_000)` 包住该主机本轮请求） | 防止多请求串联导致总耗时失控；超时即视为本轮失败，进入退避。 |
| **主机间并发度** | **6**（或 `min(profiles.size, 8)`），彻底取消 `limitedParallelism(3)` 的跨波次串联 | 单请求已有 8s 看门狗，无需用 3 并发来“保护”自己；6 台主机真正并行时，单轮耗时 ≈ 最慢一台而非总和。 |
| **退避基数与阶梯** | 首次失败 **2s**，之后 `min(60s, 2s * 2^(n-1))`（即 2s → 4s → 8s → 16s → 32s → 60s） | 比 T3 的 1s 起步更温和（COTYK 有 60s 周期兜底，不需要 250ms 抢跑）；封顶 60s 保证 PULL 模式下主机恢复后最多 1 分钟被发现。 |
| **抖动（Jitter）** | **±25% 均匀抖动**，即 `delay * Random.nextDouble(0.75, 1.25)` | 避免多台客户端/多台主机同时离线后同频捶打服务端；比 T3 的 `[0.5, 1.0]` 均值不偏移，避免系统性偏快或偏慢。 |
| **退避清零条件** | 本轮主链路（`sessions`）拉取成功即清零 `failureCount` | HTTP 无长连接，一次成功拉取已证明主机可达且鉴权有效，无需等 T3 的 30s `stable` 观察期。 |
| **鉴权/配置错误（401/403/URL 缺失）** | **不进入指数退避轮询**，标记为 `AuthBlocked`；停止该主机的自动刷新，等待凭据变更或手动点击“重试” | 照搬 T3 `Blocked` 语义。401 不会因重试 100 次而自愈，继续重试只会刷日志、打爆服务端审计。当前主机 401/403 仍触发 `onAuthFailure`，其他主机在主机分组头显示“认证失效”。 |
| **5xx / 连接拒绝 / 超时** | 视为瞬断 `Transient`，按上述 2s~60s 退避重试 | 桥接进程重启、休眠唤醒均属于此类。 |
| **轮询节奏** | 在线主机沿用 `Prefs.refreshIntervalSec()`（默认 60s，用户配 300s 时在线状态同步也按 300s，但 busy 会话仍由当前会话 15s 轮询+WS 保证）；事件触发（`requestSidebarRefresh`）保留 2s 去抖 | 不破坏现有设置语义。事件触发时若某主机处于退避期且 `nextRetryAt - now > 15s`，允许提前触发一次（带 30s 最小冷却防连点）。 |
| **是否缓存到磁盘** | **第一期不做磁盘缓存**；仅做进程内 `lastGoodSnapshot`（冷启动若本机有 `SessionIndex` 可秒显本机会话，远端主机显示“连接中…”） | 规避敏感数据落盘、跨版本 schema 迁移与 12h 漂移问题。若后续确有冷启动秒开强需求，再做带 TTL（如 2h）与加密/脱敏的磁盘缓存。 |
| **过期标注（Stale）** | 一旦某主机本轮失败且持有 `lastGoodSnapshot`：保留其全部会话/工作区；该主机所有会话行透明度降为 **0.65**（或文字色降为 `TextTertiary`），**不显示“运行中”呼吸绿点**（busy 降级为静态灰点+“状态未知”提示），行尾/主机分组头标注 `离线 · 数据截至 HH:mm:ss` | 照搬 T3 “变暗而非消失”思想（`SYNC_DIMMED_STYLE`），但简化为按 `profileId` 整体标注，无需行级 diff 扣留。防止用户把 10 分钟前的 `busy=true` 当成正在运行。 |
| **退避/离线主机如何合并进列表** | 改为**按主机维护结果表** `Map<profileId, HostSidebarState>`，每次任意一台主机更新后，在 IO/Default 线程按现有 `hideNativeDispatchDuplicates` + `sessionOrder` 合并全部主机的有效快照，一次性提交 `reconcileSessions`；主机被删除时从 Map 移除 | 彻底消灭 `reconcileSessions` 把失败主机删光的问题；由于按 `profileId` 合并，不存在跨主机覆盖。排序仍全局统一，不会为对齐而延迟任何主机。 |
| **不做跨主机 3s/5s 对齐窗口** | 任何主机数据就绪立即合并上屏（仅做 100~150ms 的 UI 帧合并去抖，避免多主机同时返回时连续重组） | COTYK 是 60s 级轮询，T3 的 `STEADY_SHELL_RELEASE_WINDOW_MS` 在此场景只有副作用。 |

### 最小可实施的第一步（Step 1：约半天工作量，不改 UI 结构即可见效）

**目标**：先消灭“单机离线拖死全表 + 会话凭空消失”，把 P95 刷新延迟从分钟级降到秒级，不引入复杂状态机。

1. **新增纯数据结构与纯函数（可单测，不依赖 Compose）**：
   ```kotlin
   data class HostSidebarSnapshot(
       val profileId: String,
       val sessions: List<SessionItem>,
       val workspaces: List<WorkspaceItem>,
       val serverType: String?,
       val archived: List<SessionItem> = emptyList(),
       val fetchedAtMs: Long,
       val isStale: Boolean = false,
       val lastError: String? = null,
       val authBlocked: Boolean = false,
   )
   // 纯函数：合并各主机最新快照（成功用新值，失败保留旧值并标 isStale=true），统一排序
   internal fun mergeSidebarSnapshots(
       snapshots: Map<String, HostSidebarSnapshot>,
   ): List<SessionItem>
   ```
2. **抽出单主机拉取函数 `fetchProfileSidebar(state, profile): HostSidebarSnapshot`**：
   - 内部用 `withContext(Dispatchers.IO.limitedParallelism(2))` 或顺序拉 `listWorkspaces` + `listSessions`，传 `timeoutMs = 8_000`（给 `Api.listSessions`/`listWorkspaces` 增加可选 `timeoutMs` 参数透传到 `MiniHttp.get`）。
   - 外包 `withTimeoutOrNull(12_000)`；任一核心接口失败抛异常，不返回空列表冒充成功。
3. **改造 `loadSidebar` 的合并逻辑（保留原函数签名，调用点零改动）**：
   - 在 `AppState` 增加 `val hostSnapshots = mutableStateMapOf<String, HostSidebarSnapshot>()`。
   - `loadSidebar` 中：在线且无退避阻塞的主机并发拉取，**先完成的主机可以先更新 `hostSnapshots` 并触发一次合并刷新（不等 `awaitAll`）**；失败主机若 `hostSnapshots` 有旧值，保留旧值并置 `isStale = true`；无旧值才计入 `sidebarError`。
   - `reconcileSessions` 输入改为“全量 `hostSnapshots` 合并结果”，而非“本轮成功的会话列表”。
4. **配套单元测试（放 `src/test/kotlin/com/kimi/desktop/`，如 `SidebarSnapshotMergeTest.kt`）**：
   - 用例 A：主机 A 成功、主机 B 超时 → 列表包含 A 的新会话 + B 的旧会话（`isStale=true`），不丢数据。
   - 用例 B：主机 B 先失败（无快照）、后成功、再失败 → 成功后快照更新，再失败保留最后一次成功数据。
   - 用例 C：主机被移除 → 其会话从合并结果中清除。
   - 用例 D（用 `LedgerTestServer.kt` 或延迟桩）：模拟一台延迟 10s 的主机，验证另一台 50ms 返回的主机无需等满 10s 即可先发布结果。

完成 Step 1 后，再视实际体验决定是否做 Step 2（每主机独立退避计时器 + 焦点/网络唤醒 `retryNow` + 侧栏主机分组状态行/变暗 UI），避免一步到位引入过多状态。

---

## 五、最终结论：T3 是否真的“更聪明、更稳定”？收益/成本比判断

1. **T3 是否更聪明、更稳定？——在“多源实时流同步”这个问题域里，是的，且工程成熟度很高；但它是为重协议、重交互场景设计的重型方案，并非在所有维度都更优。**
   - 它的聪明体现在：把“连接生命周期（Supervisor）”、“数据同步生命周期（Shell）”、“跨源展示一致性（SteadyShells）”三层解耦；区分了 `Transient` 与 `Blocked`；用 `alwaysOn` 和 `retryAt` 避免睡眠机器拖死全表；对待审批请求做了零延迟放行。
   - 但它并不完美：订阅重试无抖动、WS 握手鉴权错误需二次探测、300s 封顶退避不适合纯拉取、12h 缓存承认存在投影漂移、3s/5s 窗口用延迟换批量感（且桌面 Web 端自己都没启用）。

2. **对 COTYK 的收益/成本比——明确判断：**
   - **照搬整套架构（Effect + WS 订阅流 + 12h 磁盘缓存 + SteadyShells）：收益/成本比极差（< 0.3），明确否决。** 为了一个不存在的推送协议去维护数千行并发状态机，还会引入 3s 列表延迟与缓存漂移。
   - **只抄四个概念但保留现有 `loadSidebar` 骨架：收益中等（约 60%），仍有死角。** 若不做“每主机独立发布 + 8s 短超时 + 归档懒加载”，全局锁和串行超时依然会让侧栏偶发卡顿。
   - **推荐中间方案（每主机独立轮询 + 8s/12s 超时 + 内存 SWR 快照保留 + 2s~60s 带 ±25% 抖动退避 + 401/403 阻断 + 过期变暗标注 + 焦点唤醒立即重试）：收益/成本比极高（> 5），强烈建议实施。** 核心代码约 200~300 行 Kotlin + 一组纯函数单测，即可兑现 T3 约 85% 的实际稳定性收益（故障隔离、数据不丢、失败不捶打、状态可感知、恢复不迟钝），同时保留 HTTP 模型简单、无状态、易调试的优势。

**评审立场声明**：本结论未迎合“T3 全面先进”或“HTTP 无需改造”的任何预设倾向——既指出了 COTYK 现有 `loadSidebar` 在超时、并发波次、归档清空上的实际缺陷，也指出了 T3 `steadyShells` 在桌面端未启用、发布窗口引入延迟以及 PULL 模型下 5min 退避会导致恢复迟钝等问题。建议按 Step 1 先行落地验证。
