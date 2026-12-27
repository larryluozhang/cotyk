## 1.1.42 (2026-12-28)
- **新建会话 502 根治（默认模型不再带写死前缀）**：安卓曾把本地记着的 `kimi-code/xxx` 当默认模型硬下发，桥模型池是 ALLOWLIST（放行 `kimi-for-coding`、`unwalled/kimi-for-coding`、`auto:kimi` 等，没有带 `kimi-code/` 前缀的写法）→ 400 `MODEL_NOT_ALLOWED`，经账本代理转成 502。新建会话的模型值改为只认该主机 `GET /api/v1/models` 下发的 `model` 字段并精确匹配：命中即原样发出，不在清单内或清单拉取失败（旧服务端/网络/鉴权）一律发空串跟随 CLI/桥默认路由，并提示用户；不再用 `substringAfter("/")` / `substringAfter(":")` 猜裸名。
- **删除写死的模型预置**：`Api.MODEL_PRESETS`（`kimi-code/k3` 等）移除。它是同一类 400 的第二个入口——`/models` 拉不到时会摆进选择器，选中即发。两路清单皆空时选择器只剩「跟随 CLI 默认」（空串）。
- **模型 id 的字符串处理只留在展示层**：`ModeTruth.modelLabel` 改为通用取最后一段（不按 provider 写死前缀），`SettingsActivity` 默认值下拉的旧存值标「（不可用）」保留末项、不回写；这些处理后的值绝不回流为请求参数（红线：各 harness 自己解析池 model_id → CLI 原生模型名）。
- 本地已存的旧值（如 `kimi-code/k3`）向后兼容：不崩溃、不改写，只是发请求时按「不在清单就发空串」处理。
- **测试**：`ApiModeTruthTest` 新增精确匹配/拉取失败/502 现场复现/可用值原样下发 4 例，`ModeTruthTest` 新增通用末段与原值不被改写 2 例，`ChatModelPoolUiTest` 新增两路皆空无写死 id 1 例；`./gradlew :app:testDebugUnitTest` 183 通过 0 失败。
- 版本 `1.1.41(84)` → `1.1.42(85)`，零颜色/字号/材质令牌改动。

## 1.1.41 (2026-12-27)
- **重命名支持经账本代理 `PATCH` 转发**：`LedgerProxy.methodAllowed` 增加 `PATCH`（配合账本 ≥v0.12.26 `bridge-proxy` 限定放行 `PATCH /sessions/{id}/title`），修复代理档案（`proxy://`）下重命名会话报 HTTP 405；搭配桥 ≥v1.7.35（重命名同步原生 `profile`、REST `GET /sessions/{id}` 返回 kimi-native 真实 `context_tokens`），代理轮询兜底也能显示上下文 token 用量。
- 版本 `1.1.40(83)` → `1.1.41(84)`，零颜色/字号/材质令牌改动。

## 1.1.40 (2026-12-27)
- **清理 Kimi Mobile 旧名残留（统一 COTYK）**：主题 `Theme.KimiMobile` → `Theme.Cotyk`，工程名 `KimiMobile` → `CotykAndroid`，KPI 导出分享标题改为 `COTYK KPI 导出`，WS `client_id` 改为 `cotyk-android(-connmgr)`（桥端不依赖该值）；扫码配对保留旧 `kimi-mobile://pair` 解析兼容。
- **APK 发版主资产名改为 `cotyk.apk`**：`release-upload.sh` 主下载地址与 latest.json `android.url` 使用 `cotyk.apk`，同时上传带版本号的 `cotyk-<版本>.apk`；修正 `pre-release.sh` 里旧的 `larryluozhang/kimi-mobile` 仓别名引用为 `larryluozhang/cotyk`。
- 版本 `1.1.39(82)` → `1.1.40(83)`，零颜色/字号/材质令牌改动。

## 1.1.39 (2026-12-27)
- **`/compact` 遵循服务端会话能力快照**：解析会话详情 `capabilities` 与 WS `session.status.capabilities`（三态 `supported`/`degraded`/`unsupported`），当桥报告 `compact: unsupported` 时从斜杠命令列表隐藏 `/compact` 并在执行前拦截提示，避免对不支持压缩的 harness/会话发无效请求；旧桥未下发 `capabilities` 时保持原行为。
- **发版脚本健壮性**：`release-upload.sh` 下载/回读 `latest.json` 改用独立 `mktemp -d` 目录，避免 `/tmp/latest.json` 残留导致误判并发覆盖。
- **测试**：新增 `SessionCapabilitiesTest.kt`；版本 `1.1.38(81)` → `1.1.39(82)`，零颜色/渐变/材质令牌改动。

## 1.1.38 (2026-12-26)
- **`/compact` 异步真实终态与上下文 token 实时推送（COMPACT-P0，依赖桥 ≥1.7.23）**：`/compact` 改为异步受理并跟踪 `operationId` 终态（WS `operation.updated` + REST `GET /api/v1/sessions/{sid}/operations/{opId}` 对账兜底），`succeeded` 才提示成功；`40990` 转后台继续跟踪不误报失败；`40910` 空历史、`40911` 不支持、`40912` 忙/冲突、`40913` 占用、`40991` 失败/取消、`40992` unknown 均如实提示服务端原因，不再凭 HTTP 200 假成功。兼容旧桥（无 `operationId` 时走原提示路径）。
- **上下文 token 用量显示**：解析 WS 新 `context.usage`（`usedTokens`/`maxTokens` 为 null 时保留当前显示不清零），保留原 `meta.merge` 处理路径；版本由 `1.1.36(79)` 升至 `1.1.38(81)`。
- **测试**：新增 `CompactActionTest.kt`（编译与单测通过）；零颜色/渐变/材质令牌改动（§10 检查通过）。

## 1.1.36 (2026-12-20)
- **修复新建会话 502（默认模型不在本机可用清单）**：手机端本地存的旧默认模型（如 `kimi-code/kimi-for-coding`）若不在目标主机 `GET /api/v1/models` 可用清单内，此前新建会话硬下发会被桥模型池策略拒绝（`MODEL_NOT_ALLOWED` → bridge-proxy 转 502）。现改为：建会话前先比对目标主机模型清单，不在清单（含剥 `kimi-code/` 前缀比对）则改为空串=跟随 CLI/桥默认路由，不再阻塞新建会话。

## 1.1.35 (2026-12-19)
- **「新建工作区」入口置顶**（对齐桌面 1.1.28）：工作区选择器对话框里「＋ 新建工作区（输入主机目录）…」从列表末尾挪到**最上面第一项**（原列表项整体下移一位），更容易看到。流程不变：点它 → 输入主机上的目录绝对路径（须已存在）→ `POST /api/v1/workspaces` 登记 → 设为新建目标。

## 1.1.34 (2026-12-19)
- **「新建到」工作区选择器加「＋ 新建工作区（输入主机目录）…」**（对齐桌面端 1.1.27）：点「新建到」→ 选主机 → 工作区列表末尾多一行，点它弹出输入框填主机上的目录绝对路径（须已存在）→ `POST /api/v1/workspaces {path}` 登记到桥配置 `workspaces` 清单（桥 ≥1.7.10/1.7.12 支持）→ 登记成功后自动设为新建目标并刷新「新建到」指示器；桥版本过旧（404/不支持）时提示需升级桥。之后在该目录新建的会话自动归入同一工作区。
- 关联：桥侧 `POST /api/v1/workspaces` 新端点（cotyk-bridge 1.7.10 并入 main）；绑定 `Api.createWorkspace(server, token, path)`。

## 1.1.33 (2026-12-17)
- 对话页忙/闲回归根治（与桌面端 1.1.26 同源）：kimi 原生服务把后台任务回调通知（`<notification id="task:bash-…:failed" …>`）当会话 `active` prompt 下发时，`active` 文本被系统注入判定滤空 → `active=null` → 轮询误判「busy 消失」把「工作中」误清（桌面实证 body=951B → active=null）。修：`Api.parsePromptQueue(data)` 纯函数——**`active` 对象存在即忙**，文本全为系统注入时产出 `QueuedPrompt(system=true, text="")` 绝不返回 null；`queued[]` 幻影仍跳过（旧行为）；`ChatActivity` 的闲→忙/忙→闲判定只认 `active != null || queued 非空`（system active 算忙），但 system active 不匹配本地回显文本、不建「执行中」用户气泡、不显示幻影文本
- 测试：新增 `ActiveSystemPromptTest` 7 用例（Robolectric）；全量 159 用例绿
- 另含工作树既有未提交的 FIX-SCROLL-FOLLOW 复发修复（`nextAutoFollow` 重锁条件改严格贴底 `isAtBottom()`、键盘弹出受手势锁门控；AutoFollowActivityTest/AutoFollowScrollTest 补用例）

## 1.1.32 (2026-12-13)
- versionCode 74→75 顺延（1.1.31 已发布，本版补齐同一组修复的最终形态）
- **失败主机冷却 + 沿用上次成功快照**：连续失败 60s→120s→240s→480s
  （上限 600s）退避，冷却期内不发请求、直接用上次快照——目录条目不会因
  主机掉线凭空消失，刷新也不再每轮为离线主机白等一轮预算。
- 被新一轮刷新打断的请求（`InterruptedIOException`）**不记失败**：否则打断
  会一路推高失败 streak，冷却形同失效（实测记了 240s 冷却却在 18s 后又
  发起请求）。
- 增量渲染阶段不覆盖「待处理」角标（pendingCount=null 时保持原样）。
- 新增 `SessionsLoadIsolationTest` 第二例（冷却跳过后第二轮刷新不再白等）；
  全量单测 147 passed。

## 1.1.31 (2026-12-13)
- versionCode 73→74 顺延
- **会话目录"一直在转"根治**（mi-9 实测：1.1.30 上 X1 挂死后目录卡死）：
  `loadAll` 原先对每台主机 `future.get()` 串行等待，一台离线主机的
  `readTimeout(30s)` 会把整个目录拖到 30s 后才渲染；60s 后自动刷新又重来，
  表现就是转圈不停。改为**增量渲染**：任一主机结果一到就立刻合并渲染，
  并给整轮加载加 12s 总预算——超预算的主机取消在飞请求、按失败提示，
  不再阻断其他主机。
- **`serverType()` 锁内网络请求移除**：原 `synchronized` 块里调 `getMeta`，
  同一轮其他主机的线程被串行阻塞（mi-9 日志实测 11s "Long monitor
  contention"），主机越多越慢。改为锁外探测、锁内只做缓存写入。
- **失败主机冷却 + 沿用上次快照**：连续失败按 60s→120s→240s→480s（上限
  600s）退避，冷却期内不再发请求、直接复用上次成功快照，目录条目不会因
  主机掉线凭空消失；成功即清零冷却与失败计数。被新一轮刷新打断的请求
  （`InterruptedIOException`）**不记失败**——否则打断会一路推高 streak，
  冷却形同失效（实测记了 240s 冷却却 18s 后又发请求）。
- 新增 `SessionsLoadIsolationTest` 两例：慢主机排前 + NO_RESPONSE 时快主机
  会话 12s 内渲染（实测 0.8s，旧实现 ≥30s）；第二轮刷新不再为离线主机白等。
  全量单测 147 passed。

## 1.1.30 (2026-12-13)
- versionCode 72→73、versionName 1.1.29→1.1.30 顺延（线上安卓实为 1.1.27(70)）
- **1.1.28 / 1.1.29 从未发布**：两者的代码改动自本版起一并生效。此前 CHANGELOG 里
  「线上安卓 1.1.28(71)」的说法不成立——`versionCode` 当年是从 70 直接跳到 72 的，
  71 这一号从未使用；两个版本都只提交进仓，未走 `scripts/release-upload.sh` 发版，
  所以 `latest.json` 的 android 段仍停在 1.1.27(70)。
- 模型池 grants[] 解析补 model_key 形态：账本下发的是
  `{realm_id, model_key, decision, enabled}`，没有 `model_id` 字段，原解析只读
  `model_id` → 每行被丢弃 → `deniedModelIds()` 恒空，显式 Deny 在选择器上完全
  失效（服务端 v0.12.7 与桥 1.7.5 同步修复同一链路）。新增
  `ModelPoolGrant.modelIdOf()`：model_id → model → model_key 去 backend 前缀；
  新增 ModelPoolTest 1 例（30 passed）

## 1.1.29 (2026-12-08)
- versionCode 71→72 顺延
- FIX-SCROLL-FOLLOW：上滑阅读最近几条内容时被闲时刷新（15s 轮询/WS 帧）拽底根治——原 `isNearBottom()` 阈值「倒数第 3 条内即算在底部」在阅读尾部时必然命中，刷新走 `atBottom -> scrollToBottom()`。改 `autoFollowBottom` 手势锁：`onScrolled(dy<0)` 或 `DRAGGING` 时解锁，`dy>0 && isNearBottom()` 回底重锁；刷新决策改 `autoFollowBottom && atBottom -> scrollToBottom()`，首进与发送后滚底行为不变。新增 AutoFollowScrollTest / AutoFollowActivityTest 回归

## 1.1.28 (2026-12-07)
- versionCode 70→71 顺延
- MODEL-POOL-ROUTABLE-SCOPE（客户端侧，配套服务端 model-pool-routable-scope-01）：模型池条目解析 `routable_scope`（`gateway`=仅网关路由别名 auto:*、`native`=仅原生真名、`both`=皆可；旧服务端无该字段时为空串，一律不过滤，向后兼容）；会话页模型选择器在 origin=native 的会话（kimi 原生服务持有，CLI 原生进程直连）剔除 `routable_scope=gateway` 条目——这类别名经桥边界会被剥离，native 会话选了不生效且会显示不实模型名；bridge 会话/未知 origin 不过滤，设置页「新会话默认值·模型」不改动（新建会话走 SDK/网关路径，别名合法）；过滤与既有主机后端收敛合并为 `ModelPool.forSelector(origin, backend)`（锁定/拒绝判定仍用未过滤池），当前值恰为被剔条目时沿用既有兜底保留「自定义（值）」不静默切换；新增 ModelPoolTest 6 例 + ChatModelPoolUiTest 4 例回归
- FIX-POOL-HOST-RACE（G0 连续打回的真正根因）：ChatActivity.hostBackend 由 `by lazy` 改计算属性——
  serverType 默认 "kimi"（meta 未回的占位），lazy 若在 loadModels 先求值会缓存成 ""，meta 回到 claude
  后仍不过滤（claude 主机残留 kimi 池模型 / 锁定标签冻成 kimi 文案），filteredOut/allowlistEmpty
  随机失败即此；改每次读重算 + meta 落 claude 时若已锁定则 relabelLockedSelector 按新 serverType
  重挂「跟随 CLI 默认」标签。
- 内部（测试基建，非用户可见）：ChatModeTruthTest tearDown 补 finish Activity（此前不停 Activity 就 shutdown mock，残留轮询在飞请求会让 MockWebServer 抛 "Gave up waiting for queue to shut down"，全量套件高负载下必抖）；两处 waitUntil 默认超时 4~5s→15s（Robolectric 主线程 post 排队）；allowlistEmpty_lockedWithHint 等选择器等待用例改等「稳定 200ms」再断言（此前 30ms 单次轮询命中瞬时中间态即通过、真正的就绪态反而被判超时）；锁定用例超时断言带选择器实态（enabled/条目/概要/警示）便于定位

## 1.1.27 (2026-12-07)
- versionCode 69→70 顺延（线上安卓 1.1.26(69)）
- FIX-SCROLL-ANCHOR：上滑读历史被 15s 轮询拉回底部根治——考古确认守卫（isNearBottom/锚点恢复，v0.7.3 引入）从未被删，是 1.1.21 busy 渲染重构（28e8056）引入两个无守卫滚底点绕过了它：busy 首刷（turnActive && !busyFirstRenderDone）与 onToolFrame 工具帧新增，两处补 isNearBottom() 守卫；用户在底部时跟随滚动行为不变（owner 实证 + agent 考古定位）

## 1.1.26 (2026-12-07)
- versionCode 68→69 顺延（线上安卓 1.1.25(68)）
- FIX-ENTRY-BUSY：进入已「运行中」的会话，顶部「工作中」状态条不显示根治——turnActive 初值即真时不存在闲→忙跳变，而 showStatus 只在跳变点调用（实时注入按钮由 updateStopButton 驱动不受影响）；进入即忙直接补显示（owner 实证 session_75a4a89e）
- 配套服务端 v0.10.12（FIX-PROXY-QUERY）：bridge-proxy 转发丢 query string 根治——此前代理档案轮询 /prompts?status=queued 丢参返回空 active，进入 ~5s 后 busy 被误清、「实时注入」消失；服务端修复后本版进入即忙的显示链完整闭环

## 1.1.25 (2026-12-06)
- versionCode 67→68 顺延（线上安卓 1.1.24(67)）
- REALM-INBOX-01 客户端侧：inbox/ideas/plans 五个账本读请求带 Bearer（Api.ledgerReadTokenProvider 热生效，CotykApp 注入：配对设备 deviceToken 优先 → Prefs 账本 token 统一链 → 都空不带 header 维持旧行为）——配套服务端 v0.10.9+ 可选认证选库，family 配对设备待处理/创意/计划只显本 realm 内容，不再串 default
- 新建会话默认模型改「跟随 CLI」：Prefs.defaultModel 未显式设置时返回空串（不再回落 kimi-code/k3），设置页「新会话默认值·模型」空值时首项「跟随 CLI 默认」选中；新建会话下发 model="" 走 ChatActivity 既有空 model 链（桥省略 --model 走 CLI 自身路由）——配套服务端 model-pool allowlist 收紧（k3 系未授权 403），杜绝新会话默认烧 k3
- 配对链路修复（前批未发版改动随本版带出）：GateActivity proxy 档案 healthz 改探账本 /api/v1/health + 门控改查 PairingManager deviceToken（proxy 档案 token 空误判"未填 Token"卡设置页）；LedgerProxy 保留原 HTTP 方法（GET 不再统一 POST，bridge /workspaces 405→502「无可用工作区」根治）

## 1.1.24 (2026-11-30)
- versionCode 66→67 顺延（线上安卓 1.1.23(66)）
- FIX-AUTH-REVJUDGE：主机/会话"加载失败"误判根治——checkAuth 对 code=0 成功响应改用信封 code 字段判定模型拒绝，不再用 body.contains 匹配拒绝码（会话正文/标题含 MODEL_NOT_ALLOWED/MODEL_DISABLED 字样属正常内容，曾致 codex 桥（发版任务合同文本）与 openclaw 主会话（模型池讨论）被整主机/整会话误杀"加载失败"；owner 手机 mac:codex 与 session_75a4a89e 实证）；loadProfile 增加 listSessions 失败堆栈日志（此次确诊依赖）

## 1.1.23 (2026-11-30)
- versionCode 65→66 顺延（线上安卓 1.1.22(65)）
- FIX-TABLE-OVERFLOW：表格列宽溢出气泡被裁/整行叠字根治——TextViewSpan.applyTo 挂 textView 引用，SpanUtils.width 取 textView 宽-padding 而非整幅 canvas；含表格气泡 MATCH_PARENT（渲染后台线程拿不到 View 宽，回填时实测）；3 条 Robolectric 回归（ccdcefc）
- 模型选择器改账本 model-pool 数据源（revision 缓存+旧桥回落+MODEL_NOT_ALLOWED 明确提示不静默降级，90857f5）
- 全新 C 标应用图标启用（2939661）

## 1.1.22 (2026-11-30)
- versionCode 64→65 顺延（线上安卓 1.1.21(64)）
- CHAT-BUSY-RENDER-FU2：busy 高频 setAll 下 DiffUtil 派发串行化合并（pendingSetAll 帧合并）+ childCount/itemCount 脱节自愈回退（notifyDataSetChanged fallback）+ 116 行竞态单测（FIX-DIFF-RACE / FIX-DIFF-RACE-2）
- 审批/问答弹窗换 AppCompat AlertDialog（Material3 深主题下框架版回落浅色默认样式看不清实证，dc57c28）
- 助手气泡行距倍率 1.3→1.0（Markwon 表格行高不含倍率致多行单元格叠字，7ec7765）
- XML 注释挪出属性列表修 aapt BUILD FAILED（c8c8556）

## 1.1.21 (2026-11-29)
- versionCode 63→64 顺延（线上安卓 1.1.20(63)）
- FIX-AND-BUSY-BLANK：安卓端进入「运行中(busy)」大会话消息区永久空白根治——busy 轮询轮禁止全量重渲（turnActive 且非 justActivated 时 loadHistory 不 setAll，turn 结束统一刷一次；justActivated 轮只增量出尾部窗口）；进会话首屏只渲染最近 30 条（MessageAdapter.INITIAL_WINDOW_SIZE 可配，更早的靠「加载更早消息」先展开窗口再走网络分页）；MessageAdapter.setAll 由 notifyDataSetChanged 全量重建改 DiffUtil 增量派发；气泡 markdown→Spanned 渲染下放单线程池（主线程 bind 只做缓存命中回填/原文占位，渲染完成按 tag 校验回填，LRU 缓存 200 条）；流式帧 200ms 去抖合并刷新（refreshStreamingBubble 拆调度/渲染，连续 append 帧只在窗口尾刷一次气泡，turn 结束/重置撤掉未发任务）
- 会话权限/模型多客户端真值（bridge-mode-truth 客户端侧）：进入对话时权限模式与模型选择器显示服务端会话值（GET /sessions 列表/详情下发的 permission_mode/model）；服务端值为空（未知/旧桥无字段）回落本机档案默认值，概要条以「（默认）」弱化标注；本机档案的 permission_mode/model 降级为「新建会话默认值」（设置页新增「新会话默认值」卡片并注明语义，新建会话随 metadata 下发）；发送时选择器当前值 ≠ 服务端记录的该会话上次值（且服务端值非空）弹确认「此对话上次以 {X} 运行，本次将以 {Y} 发送」（权限/模型漂移合并同一弹窗，取消不发送）；发送成功后下一轮刷新自然对齐新服务端值，不做本地手动同步；旧桥（无字段/详情 404）整体回落现状行为，不弹漂移确认
- FIX-AND-API27：Android 8.x（API 27，小米5X 实测）进会话列表必闪退根治——CotykTypography 三处 TextView.setLineHeight（API 28+）改走 TextViewCompat.setLineHeight（appcompat 1.7.0 已有依赖），GateActivity 过健康检查跳 SessionsActivity 不再 NoSuchMethodError

## 1.1.20 (2026-11-28)
- Android 1.1.20(63) 热修：新装机配对"网络不可达"根治——账本地址默认值 127.0.0.1 非空导致"输入账本服务地址"对话框永不弹出，兑换请求打向手机本机；现默认值视为未配置必弹输入框（QR/短码两路径），对话框确认后写入 Prefs 供 manifest/审批共用；配套服务端 manifest 下发 ledger_url（LEDGER_PUBLIC_URL）

## 1.1.19 (2026-11-28)
- Android 1.1.19(62) 热修：配对全链路对齐服务端真契约——1.1.18 配对请求打错地址（主机桥而非账本、缺 /api/v1）、字段名/响应信封/manifest 参数全面错位致"配对无效"；QR/深链解析对齐 cotyk_pair 载荷；门控误伤存量用户修复（有主机档案+token 即视为已配对，老用户不再被强制配对）

## 1.1.18 (2026-11-28)
- Android 1.1.18(61)：打开的对话收不到外部 turn 回复根治——闲→忙对称检测（reconcile 发现服务端 active/queued 即转忙并当轮全量刷新）+ native 会话保持低频轮询（忙 15s/闲 30s；WS 对 native turn 静默，零轮询设计对 native 是盲区，bridge 会话维持零轮询省电不变）+ 进会话带 busy 初值；配套桥 f169734 /prompts 透传原生 active
- 设备配对入网（ADR-DEVICE-ENROLLMENT-001）：扫码/短码兑换 + Manifest 下发主机档案（权威整体替换，不再混入种子默认档）+ 配对 QR 解析修复（占位符/字段引用错误）
- 会话重命名 UI（标题首锁配套）
- 内部：G15ApproveTest 三连修复（appcompat 弹窗追踪/启动流量隔离/理由字数），全量 48 单测绿

## 1.1.17 (2026-11-26)
- Android 1.1.17(60) 正式发版：批2 审批 kind 修正为 g15_approval + 409 detail 原样展示；G15 批2 CP-ANOMALY 异常确认弹窗（owner 手动批2 不再被 409 卡）；服务端版本联动——设置页版本行 + 兼容性横幅；release APK 正式 keystore 签名构建通过（versionCode=60 versionName=1.1.17）

## 1.1.31 (2026-12-13)
- 服务端版本联动（server-version 客户端侧）：设置页「服务端」卡片显示已配对服务端版本（来源优先 Realm Manifest 的 server_version/min_client_version，回落 GET {账本}/api/v1/meta；两处都没有则隐藏该行）；兼容性横幅——服务端 min_client_version 高于本客户端时收件箱顶部提示「请到 GitHub 升级」，服务端版本低于客户端声明的 min_server_version（常量 0.1.0）时提示「请联系管理员升级服务端」；判定在进 app / inbox 刷新时做一次并缓存到本次会话；旧服务端（无 meta 端点 404）无任何横幅、行为与现状一致。
- 批2 G15 审批卡接入服务端 approval-harden-01 CP-ANOMALY 异常门槛：inbox 解析 `anomaly_flags`（兼容字符串数组与 {flag,name,check,detail} 对象数组）；命中非空时批准按钮变「批准（需确认）」，点击弹「该单命中交付异常启发式」确认框——flag 列表（单行截断点击展开）+ 理由输入（≥10字，不足本地拦截）+「确认合并/再想想」；确认后 POST /api/v1/approve 带 `kind=g15_approval` + `confirm_anomaly=true` + `confirm_note`，409 服务端 detail 原样展示在对话框底部可改理由重试；无 anomaly_flags 保持现有一键批准。批2 请求始终带 kind=g15_approval（服务端对 approved 态 MR 收 merge_approval 会 409），无裸批缺 kind 问题。

## 1.1.16 (2026-11-25)
- Android 1.1.16(59) 正式发版：launcher 图标核验与 Mac 版一致（aapt2 dump + PIL 像素 diff）；release APK 正式 keystore 签名构建通过（versionCode=59 versionName=1.1.16）

## 1.1.5 (2026-11-19)
- Android 1.1.5(47) 正式发版：launcher 图标统一为 mac 桌面端同款源图（MOB-ICON，各 mipmap 密度 + 自适应图标 XML）；release APK 正式 keystore 签名构建通过（versionCode=47 versionName=1.1.5）

## 0.9.2 (2026-11-16)
- 会话列表可复制标题/会话 ID：桌面端右键菜单、Android 长按菜单新增「复制标题」「复制会话 ID」（唯一性标志，跨主机定位/报障用）
- 修复长按「选择复制」卡死（ANR）：超长消息（base64/压缩代码等无空格长 token）直接进可选中 TextView 会在主线程触发近 O(n²) 行折计算——展示截断 2 万字并加「复制全文」按钮兜底

## 0.9.0 (2026-11-14)
- 「🤖 调度任务」统一调度工作区（Android 与 iOS/桌面同款逻辑）：跨主机虚拟入口置顶，选中只看调度会话，默认与普通会话隔离
- 侧边栏改造：调度任务区常驻（带进行中圆点计数），「已归档」收进功能区折叠
- FIX-3：codex 桥 /sessions 的 workspace_id 也映射调度工作区（此前 codex 通道调度会话漏过滤）

## 0.8.9 (2026-11-14)
- 侧边栏功能区可折叠：「功能区」开关一键收起/展开 状态筛选/主机·工作区筛选/新建到指示器/已归档入口，折叠状态持久化，列表纵向空间大幅释放

## 0.8.7 (2026-11-14)
- 待处理页证据审查：merge_approval 条目点开看 head_sha + 变更文件清单（增删行数着色），审批前看得到改什么
- 「🤖 调度任务」工作区全后端可见（codex/kimi 桥的调度会话归拢，此前仅 mac-claude）

## 0.8.6 (2026-11-14)
- 新增「待处理」收件箱页：聚合 task-ledger /inbox（合并审批/阻塞任务/执行失联/超时），严重度着色+下拉刷新，入口在会话列表顶部
- 修复「🤖 调度任务」工作区过滤为空：/sessions 列表项 workspace_id 同步映射虚拟工作区

## 0.8.5 (2026-11-14)
- 搜索范围改为可选并默认仅标题：新增「同时搜索消息内容」开关（Android 复选框 / macOS 筛选芯片 / iOS 列表行开关，持久化记忆选择），默认只在会话标题里搜（快）；开启后才连消息正文一起搜（慢），切换后按当前关键词立即重搜。bridge /search 端点配套支持 scope=title（跳过昂贵的内容扫描）；官方 kimi 服务端不发该字段（避免不识别），由客户端按标题过滤结果兜底（三端 + bridge）
- bridge：worktree diff 摘要端点——GET /sessions/{id}/worktree 返回 summary 字段、支持 files_only 省流量，手机端 L1 证据审查基建（Android 提交随带）
- 会话归档/删除管理与「已归档」入口：桌面侧边栏右键菜单、iOS 会话行长按菜单——「归档」（所有主机可用）；「删除」仅桥主机显示且需二次确认（文案说明可从已归档入口恢复）；「已归档」对话框分「已归档」「已删除」两个区块，逐主机聚合查询（archived_only/deleted_only），桥主机条目带「恢复」按钮，恢复成功后自动刷新主列表与当前对话框；官方 kimi 服务端无 delete/restore 端点故不提供删除，已归档条目显示「官方服务端暂不支持恢复」提示（iOS/desktop 补齐对齐 Android 0.8.4 已有能力；APIClient/Api 新增 listArchivedSessions、listDeletedSessions、archiveSession、deleteSession、restoreSession 封装）
- 权限档提示：计划模式开启时权限按钮标注「（计划接管）」——bridge 会将计划模式直接映射为 Claude plan 档，权限选择（含常规自动）不生效，此前无任何提示易误认为映射错误（三端同步）
- 主机/工作区筛选改为级联：指定主机后工作区菜单只列该主机的工作区（标签不再带主机前缀），切换主机时自动重置属于别机的工作区筛选，杜绝"主机A + 工作区B"的空结果冲突（iOS/desktop，Android 0.8.4 已同步）
- 修复全局默认模型 k3 泄漏到桥主机：发送消息时 model 取值改为「会话级选择优先；未选时仅官方 kimi 主机回落全局默认，桥主机（claude/codex）不下发」——bridge 省略 --model/模型参数，CLI 走自身默认路由（auto:cc-main / auto:codex）；手动在桥会话选过的模型不受影响。配套修正显示：桥主机未选模型时模式栏标「默认（CLI 自动路由）」而非误显示 k3，上下文上限不再误映射 kimi 系模型、回落 WS 上报值（三端同步）
- 修复跨主机搜索结果被整体丢弃：原生搜索任一主机有结果时，其余主机仍补标题匹配合并（此前 Android native 非空即整体返回、desktop primary 非空即返回，不支持 /search 的桥主机结果被静默丢弃）
- 修复审批/问答卡片选项单选失控（desktop）：选择状态从 id 比较改为下标跟踪，服务端/桥不给选项 id（全空串）时不再「选中一个全亮」；审批卡片正文（摘要/计划/选项/附言）限高可滚动，批准/拒绝按钮始终可达
- 修复 macOS 表格显示不全（desktop）：assistant 气泡宽度上限从固定 560dp 改为跟随窗口 85%；表格单元格启用字符级折行（LineBreak.Simple）；放开库默认 tableMaxWidth=600dp 的二次压窄——长英文单词/路径无空格处不再裁掉右侧
- 修复 macOS 自更新失败无提示（desktop）：安装脚本任一步失败（挂载 DMG/删旧版/拷贝/重启）弹系统对话框告知并保留安装包，日志落 ~/.kimi-mobile/update.log（此前静默失败且删除安装包，无从排查）
- 修复 token 含换行/空白导致「加载失败：Unexpected char 0x0a in Authorization value」（iOS）：去除 token 内所有空白字符（trim 只去首尾，从卡片/终端复制常把换行带进中段），覆盖 token 读取、Keychain 写入、ServerImporter 导入全链路
- 进入/切换会话提速（desktop）：WS 订阅先行建立；getMessages/排队列表/会话 profile 并发拉取（此前串行累加 1-3s）；meta/usage 后台补齐；历史消息仅末屏 20 条同步解析 markdown，更早消息异步解析（LazyColumn 滚到才组合）——长会话首帧不再整页解析卡顿，打开仍准确落在最底部
- 审批/问答卡片改为浮层（desktop）：覆盖在消息区底部悬浮（带阴影、内容限高可滚），不再行内挤压对话——审批时可回看上下文做决策（与 Android/iOS 弹窗交互一致）
- 模型列表按主机加 10 分钟 TTL 缓存（desktop）：AppState.modelItemsCache 按 profileId 缓存，进会话不再每次重复拉取，切主机用对应缓存刷新避免串台
- 桥主机后端类型（serverType）在列表/搜索阶段缓存复用：scope 下发、删除入口、已删除区块、恢复按钮的桥主机判断统一依赖该缓存，未知后端不传 scope 由客户端过滤兜底（iOS/Android）
- 会话列表响应解析抽出公共函数（desktop parseSessions / iOS parseSessionItems）：主列表/已归档/已删除三个查询共用
- 版本号三端对齐 0.8.5：Android versionCode 36 / versionName 0.8.5；iOS MARKETING_VERSION 0.8.0→0.8.5；desktop version 0.8.5（macOS/Windows 包版本 1.0.35）

## 0.8.4 (2026-11-13)
- 会话列表新增归档/删除操作：长按会话条目弹操作菜单——「归档」（所有主机可用）；「删除」仅桥主机显示且需二次确认（文案说明可从已归档入口恢复，官方 kimi 服务端无 delete/restore 端点故不提供删除）
- 新增「已归档」入口（状态筛选行下方）：对话框分「已归档」「已删除」两个区块，逐主机聚合查询（archived_only/deleted_only）；桥主机的条目带「恢复」按钮，恢复成功后自动刷新主列表与对话框；官方 kimi 主机的已归档条目显示「官方服务端暂不支持恢复」提示

## 0.8.3 (2026-11-10)
- 修复「连接断开，正在重连…」横幅常显：重连成功后不隐横幅（一次瞬时断网后永久残留）；WS 加 35s 无帧看门狗，半开连接（弱网/Tailscale 抖动无 close 帧，OkHttp 不自知）主动断线重连
- 权限档提示：计划模式开启时权限按钮标注「（计划接管）」——bridge 会将计划模式直接映射为 Claude plan 档，权限选择（含常规自动）不生效，此前无任何提示易误认为映射错误（三端同步）
- 主机/工作区筛选改为级联：指定主机后工作区菜单只列该主机的工作区（标签不再带主机前缀），切换主机时自动重置属于别机的工作区筛选，杜绝"主机A + 工作区B"的空结果冲突（Android/macOS/iOS 三端同步）
- 修复 token 含换行/空白导致「加载失败：Unexpected char 0x0a in Authorization value」：统一 sanitizeToken 去除 token 内所有空白字符（trim 只去首尾，从卡片/终端复制常把换行带进中段）；覆盖读取、保存、导入（deeplink/JSON 卡片）全链路

## 0.8.2 (2026-11-08)
- 隐私清理：默认主机档案改为中性占位（127.0.0.1 + 我的服务器），不再内置内网地址/主机名；提示文案同步中性化
- Android/iOS/macOS 同版

## 0.8.1 (2026-11-08)
- 修复统一控制台逻辑：去掉冗余的 CLI 类型筛选；新增跨主机工作区筛选器；顶部改为显式「新建到：主机 / 工作区」指示器，点选可改；新会话创建始终使用显式目标，不再跟随最近打开的会话

## 0.8.0 (2026-11-07)
- 新增统一会话控制台：聚合所有已配置主机/后端的会话为单一列表，按 等待处理 > 运行中 > 空闲 与最近活跃排序；每项显示主机、workspace、状态徽标；支持状态/主机/CLI 类型筛选；点选任一会话自动激活对应主机，无需手动切 profile
- 历史搜索升级为跨主机：逐主机 POST /api/v1/search 合并去重，空结果时沿用本地回退（最近 25 个聚合会话标题+正文）
- 等待处理横幅改为跨主机聚合计数，点击直达最近 pending 会话并自动激活对应主机

## 0.7.9 (2026-11-07)
- 新增历史对话快速搜索：会话列表顶部搜索框支持按标题/内容检索，600ms 防抖、可取消；优先走服务端 POST /api/v1/search，空结果或失败时自动回退到本地内容搜索——最近 25 个会话按 updated_at 排序，先标题匹配，未命中再拉取消息正文做大小写不敏感匹配，截取命中片段展示；结果点击直达对应会话，清空恢复列表
- 回退搜索采用小型并发池（3 路）与取消机制，避免重复/过时结果覆盖新查询

## 0.7.7 (2026-10-19)
- 新增实时注入（Steering）：busy 时发送按钮旁「实时注入」与排队气泡长按「立即注入当前轮」；先正常入队（不丢消息）→ 从队列取 prompt_id → POST /api/v1/sessions/{id}/prompts:steer，注入当前 turn 影响后续决策（非 abort）；QueuedPrompt 新增 prompt_id 解析；不支持该端点的后端回退提示「已保留排队」，不崩不丢
- 权限/计划模式联动提示：选「完全放权（危险）」时若该会话计划模式开启，额外弹「计划模式与完全放权」对话框（同时关闭并放权 / 仅开启放权（保持计划模式） / 取消）；计划模式关闭时原有放权警告不变
- bridge：新增 prompts:steer 端点——Claude 直接对运行中进程注入 user 消息（绕过队列，turn 不中断），Codex 映射官方 turn/steer（threadId+expectedTurnId+input）；队列项新增稳定 prompt_id；无活动 turn 或未知 id 返回 40001 且消息保留队列

## 0.7.6 (2026-10-14)
- 审批/问答提醒三层体系：①会话列表角标（读列表项 pending_interaction，零额外请求；bridge 已同步补该字段）②列表页全局横幅（N 个会话待处理，点击直达最近 pending 会话）③系统通知（新增 ApprovalNotifier：渠道 approvals IMPORTANCE_HIGH 声音+震动+状态栏，Android 13+ 运行时申请 POST_NOTIFICATIONS，点击直达会话；按 id 去重、消失移出可再通知）；通知仅 app 运行期间送达（设置页注明）
- 无感刷新：历史调和加内容指纹（id+文本 hash+图片+徽标状态），未变不触 UI 重建（日志可见「指纹未变，跳过列表替换」）；覆盖 busy/空闲轮询，首进/翻页前插/流式路径不受影响
- 空闲自动刷新频率档：设置页新增「关闭 / 30 秒 / 1 分钟（默认）/ 5 分钟」（Prefs refresh_interval_sec）；作用于空闲历史轮询与会话列表轮询，busy 15s 与审批 5s 不动；0=关闭时 WS 推送与手动重进仍更新
- bridge：会话列表补 pending_interaction；修复老会话（磁盘建档）meta cwd 为空导致 CLI --resume 在项目目录找不到会话、消息静默丢失（jsonl 记录读真实 cwd 并持久化；CLI stderr 接管落 bridge 日志；turn 进行中进程退出广播 failed 帧）；权限模式热切换（配置变了 stop+resume 重建进程，不再要重开会话）；yolo 映射 Claude CLI≥2.1.111 原生 auto 分类器模式（老版本回退 acceptEdits）

## 0.7.5 (2026-10-13)
- 消息气泡全量 markdown 富文本渲染：引入 Markwon 4.6.2（core + ext-tables），粗体/标题/列表/表格/引用/链接/代码块全量 GFM；代码块沿用 code_bg/code_text 配色（AbstractMarkwonPlugin.configureTheme）；流式气泡逐帧重渲染容忍不完整语法；选择复制/复制全文仍输出原始 markdown 源（注：表格插件类名为 TablePlugin 单数且 create(ctx) 需传 Context）

## 0.7.4 (2026-09-18)
- 应用内更新提醒与自动升级：app-latest 通道（GitHub Releases 固定 tag，latest.json 清单 + APK/DMG 资产，URL 恒定）；启动时 24h 节流自动检查 + 设置页「检查更新」手动按钮；发现新版本弹窗（版本+更新说明限高滚动）→ 下载（进度显示，sha256 校验不符拒绝）→ FileProvider 调起系统安装器（AndroidManifest 新增 REQUEST_INSTALL_PACKAGES + FileProvider/res/xml/file_paths.xml）；GateActivity 自动检查入口，Prefs 记录上次检查时间
- 权限模式通俗命名：每步确认 / 常规自动 / 完全放权（危险）（服务端值 manual/yolo/auto 不变，未知值原样兜底）；切完全放权每次弹 ⚠️ 警告（取消回退原模式）；进会话拉 GET /api/v1/meta 的 server 字段识别后端（kimi/claude/codex，失败静默按 kimi），yolo 说明文案按后端切换（敏感仍询问/只自动接受编辑/失败才询问）
- 审批卡片显示方案全文（plan_review）：ApprovalItem 扩 displayKind/plan/options（解析 tool_input_display.kind/plan/options）；ExitPlanMode 审批用限高可滚动弹窗展示方案全文（复用 MessageAdapter.decorateCode 代码装饰，改 internal）+ options 单选 + 驳回附言输入；应答 body 支持 feedback/selected_label（snake_case，REST spec 字段）
- 修复打开历史会话不滚到底（0.7.3 阅读位置保持引入的回归）：首轮刷新无条件滚到底（needInitialScrollToBottom，恢复旧版语义）；scrollToBottom 加固——末项底边超出可视区时按差值补滚（长末条只露顶部的边角一并治）
- 「/」命令补全菜单：输入 / 且无空格时弹 ListPopupWindow 过滤列表（8 命令带中文说明，item_slash_command.xml），点选填入「/cmd 」并置光标末尾；空格/换行/发送自动收起
- 消息部分复制：长按菜单新增「选择复制」（assistant/tool 分支从长按直接复制改为对称菜单），弹窗内 ScrollView+TextView（setTextIsSelectable）框选复制原文
- 按会话输入草稿：Prefs 新增 session_drafts（仿 sessionMode 的 per-session JSON，空草稿删 key）；onPause 保存、onCreate 恢复、发送成功清除，覆盖 finish/压栈/杀进程路径
- sherpa-onnx 引擎 .so 改按需下载：gradle packagingOptions.jniLibs.excludes 剔除 4 个 .so（APK 36.6→5.2MB）；新增 NativeEngine（反射 dexPathList nativeLibraryDirectories + 按依赖序 System.load：onnxruntime→c-api→cxx-api→jni，版本目录 filesDir/native-engine/1.13.7）；设置页语音卡片新增「下载离线引擎（约 12MB）」（Prefs voice_engine_url，默认 GitHub Releases v0.6.1-models 资产）；引擎缺失时 auto 静默回退系统识别、onnx 提示去下载（与模型缺失同路径）
- 新增停止按钮：turn 进行中状态条右侧显示红色「停止」（与 macOS/iOS 对齐），点击 POST :abort（防重复点击），turn 状态回推自动隐藏；状态条改为横排容器（statusBar）
- bridge：修复权限模式映射与 kimi 语义方向相反（安全 bug）——claude_proc 改为 auto→bypassPermissions / yolo→acceptEdits，codex_backend 改为 auto→never / yolo→on-failure（原来对调，选 auto 只得 acceptEdits/on-failure、选 yolo 反而真全放权）

## 0.7.3 (2026-09-10)
- 图文消息（发送图片）：输入栏新增图片按钮，走系统 Photo Picker（ACTION_PICK_IMAGES，无需存储权限）；选中后子线程上传 POST /api/v1/files（multipart，字段名 file，Api.uploadFile 返回 data.id），期间输入区上方显示缩略图预览条（上传中…/待发送 + 移除按钮，上传失败 Toast 并清除）；发送时 image 块（{"type":"image","source":{"kind":"file","file_id":…}}）与 text 块混排随 prompt 一起下发（Api.sendPrompt 新增可选 imageFileId 参数），纯图片（无文本）也可发送；图片上传中点发送会提示稍候
- 历史图片显示：Api.getMessages 解析 image 块提取 source.file_id（HistoryMessage 新增 imageFileId，text 过滤逻辑不变，纯图片消息保留）；气泡内嵌 ImageView，imageFileId 非空时子线程 GET /api/v1/files/{id} 拉回二进制解码显示（降采样至长边 ~1280px，MessageAdapter 内置 file_id→Bitmap 简易内存缓存，tag 防回收错位）；user/assistant 气泡均支持；本地乐观回显带 imageFileId 即时显示，回显确认匹配增加图片比较
- 纯图片消息隐藏空文本气泡，长按入口挂到图片上（复制/从这里分叉菜单不变）
- 模型选择改为服务端动态列表：Api 新增 listModels（GET /api/v1/models → data.items[]，含 provider/model/display_name/max_context_size）与共享兜底预置 MODEL_PRESETS；聊天页模式栏模型 Spinner 进会话时拉取服务端列表（显示 display_name，值为完整 model id），拉取失败/为空静默回退 4 个预置（k3 / kimi-for-coding / kimi-for-coding-highspeed / k3-256k），服务端新配置模型（如 amd/deepseek-v4-flash）直接可见；当前会话模型不在列表时追加保留
- 设置页全局模型选择由手输 EditText 改为同款动态 Spinner（进设置页拉取，失败/为空回退预置；已保存的自定义值不在列表时追加保留），保存取选中项的完整 model id
- 修复上下文上限与当前模型不符（选 k3-256k 也显示 1000k）：limit 优先级改为 当前模型的 max_context_size > WS maxContextTokens > 兜底 1048576；当前模型取会话级模式档 model（空则全局 Prefs.model），模型切换/模型列表到达后 limit 跟随刷新
- 修复自动刷新把阅读位置顶到底部：loadHistory 轮询刷新前判断用户是否在底部附近（2 条容差），在底部照旧滚到底；不在底部则记录首可见项消息 id+偏移，setAll 后按 id 找新下标恢复阅读位置（前插翻页不漂）；流式新帧跟随（refreshStreamingBubble）同样只在底部时跟随
- 键盘遮挡输入框加固：ChatActivity 新增 IME insets 监听（ViewCompat.setOnApplyWindowInsetsListener），IME 可见时聊天滚到底保证最后消息+输入框不被遮；第三方输入法（如 MIUI）insets 异常、IME 底边盖过输入栏时给输入栏手动补 paddingBottom（差值>0 才加），IME 关闭复位

## 0.7.2 (2026-09-05)
- 历史消息分页加载，修复重度工具会话「只显示 3 条」：GET /sessions/{id}/messages 只回最近 100 条**原始**消息（含 tool 角色），过滤后可见气泡可能只剩几条；Api.getMessages 新增可选 beforeId 参数（before_id 实测有效），返回 MessagesPage（可见消息 + 最旧原始消息 id 锚点 + 原始条数，hasMore 按原始条数是否达到 page_size=100 粗判）
- 聊天页顶部新增「加载更早消息」入口（仅当可能有更多时显示，加载中显示「加载中…」）：点击后以当前最旧原始消息 id 为 before_id 拉上一页，结果前插合并进列表（时间戳更早，经现有按 timeMillis 排序调和后自然排在最前，与最新页按 id 去重；排队/执行中/未送达气泡不受影响），前插刷新保持阅读位置不跳底部；加载到 0 条提示「没有更早的消息了」并隐藏入口，整页被过滤（全是 tool）时提示可继续加载

## 0.7.1 (2026-09-05)
- 修复上下文用量显示：limit 取 WS maxContextTokens（>0 才采纳），否则兜底 1048576（1M，实测服务端快照值）；显示格式固定为「用量/上限 (百分比)」（如「上下文 690/1000k (0%)」），任何情况都带百分比；fmtTokens 小数格式化固定 US locale，修复「690.k」类显示错误
- 新增「从这里分叉」：user 气泡长按弹菜单（复制 / 从这里分叉）；分叉逻辑：统计该消息之后已进入服务端历史的 user 消息数 n → :fork 全量克隆 → 对新会话 :undo {"count":n} 裁掉其后内容 → 跳转新会话（Api 新增 undoSession，POST /sessions/{id}:undo）；过程中状态条提示「分叉中…」，fork 失败 Toast，undo 失败保留新会话并提示内容未裁剪

## 0.7.0 (2026-09-05)
- 上下文用量显示：模式概要条右侧新增「上下文 23.5k/1000k (2%)」；数据源优先级 ① WS transcript.reset 快照 meta.agent.contextTokens/maxContextTokens ② transcript.ops 的 meta.merge agent.contextTokens ③ GET /sessions/{id} 的 usage.context_tokens/context_limit（实测可能全 0，非 0 才采纳，仅兜底）；busy 轮询（loadHistory）与 WS 事件时刷新，无数据时隐藏
- 聊天页头部新增「分叉」按钮：与 /fork 命令同一代码路径（Api.sessionAction("fork") → 跳转新会话）
- 新增 /rename（/title）命令：取首个空格后全部文本为新标题，POST /sessions/{id}/profile 顶层 title 字段（非 metadata.title）；为空 Toast 用法提示，成功 Toast + 同步更新顶部标题；/help 命令列表同步补充

## 0.6.2 (2026-09-05)
- 修复 / 命令按首 token 匹配（/fork 带参数不再被当普通消息发送）

## 0.6.1 (2026-09-05)
- 离线语音模型改按需下载（APK 体积从 ~213MB 回落到 ~35MB）：移除 assets/models/ 内置模型；SpeechOnnx 改为从 filesDir/models/zipformer-bilingual/ 加载（四文件齐全才算可用，OnlineRecognizer 传 null assetManager 按绝对路径加载）；设置页语音卡片新增"下载离线模型"按钮 + 可编辑下载地址输入框（存 Prefs voice_model_url，默认 GitHub Releases v0.6.1-models），HttpURLConnection 子线程下载 zip 到 filesDir/tmp 再解压（java.util.zip，按文件名匹配 4 件套，兼容 zip 内一层目录），进度（已下载 MB/总 MB）显示在按钮旁；ChatActivity 联动：onnx 强制模式模型未下载时点击麦克风提示"请先到设置页下载离线模型"，auto 模式模型缺失静默回退系统识别
- 输入框斜杠命令支持：发送前拦截 / 开头文本，精确匹配（忽略大小写）/compact /archive /fork /abort /stop /new /help 走服务端会话动作 POST /api/v1/sessions/{id}:{action}（Api.sessionAction）或本地流程；/archive 成功返回会话列表，/fork 成功跳转新会话，/new 复用列表页建会话流程（工作区选择策略与 SessionsActivity 一致），/help 弹窗列出命令；其他 / 开头文本按普通 prompt 发送（与官方一致）；命令均在子线程执行，结果 Toast/状态条反馈

## 0.6.0 (2026-09-05)
- 新增自载离线语音识别引擎 sherpa-onnx（1.13.7 本地 AAR，Apache-2.0）：内置中英双语流式模型 zipformer-bilingual-2023-02-20（int8 量化，约 190MB assets，不入 git）；AudioRecord 16kHz 单声道采集 + 流式识别，partial 显示在状态条，endpoint/停止时最终结果追加到输入框；识别中再点一次麦克风结束并冲刷尾段结果
- 设置页新增"语音引擎"选项（auto/onnx/system，默认 auto）：auto 下模型存在时优先离线，模型缺失或初始化失败自动回退系统 SpeechRecognizer（旧路径保留）；onnx 强制离线、system 强制系统
- 录音权限沿用现有 RECORD_AUDIO 申请逻辑

## 0.5.2 (2026-09-02)
- 问答卡片/弹窗内容区限高可滚动：题目和选项多时底部提交按钮始终可达（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示在发送侧：系统注入过滤器补充 <notification 前缀（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示在发送侧：系统注入过滤器补充 <notification 前缀（三端同步）


## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示在发送侧：系统注入过滤器补充 <notification 前缀（三端同步）
## 0.5.0 (2026-09-02)
- 新增问答支持（pending_interaction="question" 场景）：服务端发 AskUserQuestion 时，ChatActivity 每 5s 轮询 GET /questions?status=pending（与审批共用 5s 轮询定时器），有 pending 时弹窗：每题渲染 RadioGroup 单选（label — description），allow_other 时追加"其他（自定义回答）"+文本输入；提交 {"kind":"single","option_id":...} / {"kind":"other","text":...}；"跳过"按钮发送 {"kind":"skipped"}；未作答完不关闭弹窗（手动接管提交按钮校验）；多条 pending 逐条处理（同审批）

## 0.4.9 (2026-08-21)
- 设置页底部显示当前版本号（versionName + versionCode，取自 BuildConfig）

## 0.4.8 (2026-08-20)
- 修复对话顺序错乱：loadHistory 调和此前把本地回显/排队中/执行中气泡无条件追加在列表末尾，早于最新历史条目时顺序错乱；改为按 timeMillis 升序排列（历史用 created_at，queued/active 气泡用队列接口的 created_at，本地回显用发送时间，无时间戳的排最后）再 setAll
- Api.listQueuedPrompts 连 created_at 一起解析：新增 QueuedPrompt(text, createdAt)，PromptQueue.queued/active 均改为 QueuedPrompt
- 空闲也兜底调和：历史轮询改为前台常驻（busy 15s / 空闲 60s，onPause 停止，防止叠加）；WS 稳定后空闲会话的徽标状态（排队/执行中/未送达）不再冻结
- 新增调和诊断日志（tag "Reconcile"）：history 条数、queue/active 摘要、每个本地回显的判定（历史确认/服务端队列/执行中/未送达/POST 在途）

## 0.4.7 (2026-08-20)
- 修复"turn 进行中进入会话看不到任何进展"（v0.37.2 服务端：turn 进行中才订阅的 WS 客户端收不到该 turn 的 transcript.ops，含流式内容和 turn.upsert 完成事件）：
  - transcript.reset 分支解析 payload.snapshot.meta.agent.phase 实时阶段并回调 onPhase（多 agent 的多个 reset 里取 main：agent_id=="main" 或带 meta 的），进会话立即显示"工作中/正在思考"（新增 tool_call 阶段展示）
  - busy 期间每 15s 轮询一次 loadHistory（turnActive 时启动，onPause 停止，防止叠加定时器）；轮询中检测 busy 消失（data.active 为空且队列清空）→ 立即统一刷新；onWorkChanged(false)/phase ended 也兜底刷新。进行中的 turn 完成后 15s 内可见回复，不再依赖收不到的 turn.upsert
- 执行中不再叫"排队中"：GET /prompts?status=queued 的 data.active 为当前正在执行的 prompt（v0.37.2，不在 queued[] 里）；与本地回显匹配 → 标"执行中"小字（ChatMsg 新增 active 字段），重进会话无回显时渲染 active-0 服务端气泡；active 中的消息不标"未送达"
- Api.listQueuedPrompts 返回类型改为 PromptQueue(queued, active)

## 0.4.6 (2026-08-20)
- 修复会话列表"运行中"徽标陈旧：resumed 期间每 30s 自动 loadAll()（onPause 停止；loadAll 只读，不打断下拉刷新/输入）
- 排队消息被服务端丢弃的兜底（上游 bug #3127：幻影 busy 下排队 prompt 被静默丢弃）：既不在历史也不在服务端队列、且已存在超过 60s 的本地回显 → 标记"未送达（服务端已丢弃）"（红色警示，不再显示"排队中"）；POST 在途（<60s）正常保留
- ChatMsg 新增 undelivered 字段；queued-* 气泡行为不变（每轮按服务端队列重建，队列与历史都没有即自然消失）

## 0.4.4 (2026-08-20)
- 修复“排队消息重进会话/杀掉 app 后消失”：以服务端队列为真相来源，loadHistory 同时拉 GET /prompts?status=queued，队列中的消息渲染为带“排队中”小字标记的用户气泡（与本地回显同文本去重，只显示一份）
- pendingLocal 调和升级：历史已确认 → 移除；服务端队列中存在 → 转由服务端队列气泡渲染；既不在历史也不在队列（POST 在途）→ 保留
- 队列接口拉取失败时降级为旧行为（保留全部未确认回显），不阻塞历史加载
- POST 返回 queued 时本地回显立即打“排队中”标记（MessageAdapter 新增 markQueued；ChatMsg 新增 queued 字段）

## 0.4.3 (2026-08-20)
- 修复“发送的消息消失”：busy 时服务端返回 queued 且消息暂不进历史，loadHistory 的 setAll 会抹掉乐观回显 → 维护 pendingLocal，未确认回显追加在历史末尾，重连/刷新后仍保留；历史中出现相同文本的 user 消息后自动确认移除
- sendPrompt 返回服务端 status：queued 时状态条提示“排队中，等待当前任务完成…”
- 发送失败时撤回乐观回显（MessageAdapter 新增 removeById）
- 新增工具工作流水：解析 WS frame.upsert 的 kind=tool 帧（display.summary ?: inputText ?: input，截断 80 字符），消息列表插入小字灰色临时条目（running 🔧 / done ✓），状态条显示“工作中：工具名”；turn 结束后随 loadHistory 自然清除

## 0.4.2 (2026-08-15)
- 修复“会话丢失”：listSessions 不再带 busy=false，运行中/待审批会话恢复可见，标题旁显示“运行中”标记
- 新增工具审批：进会话后每 5 秒轮询 pending approvals（仅前台时），弹窗显示工具名+摘要，支持批准/拒绝，多条逐条处理
- 默认工作区改为“上次选择 → session_count 最大的工作区 → 第一个”（旧逻辑写死 Linux 路径，Mac/iOS 主机上误落到 Downloads）
- WorkspaceItem 新增 session_count 解析

## 0.4.1 (2026-08-15)
- 模式状态机制对齐官方 web UI：按会话本地持久化（SharedPreferences），发消息时 prompts 顶层随带模式字段（plan_mode/swarm_mode/permission_mode/model）
- 背景：服务端 v0.35.0 GET /profile 不返回真实 agent_config，回显不可信

## 0.4 (2026-08-15)
- 会话模式栏：计划模式/Swarm 开关、权限模式（手动/自动/YOLO）、模型切换、目标模式（设定/暂停/恢复/取消）
- 修复：明文 HTTP 白名单写死 146 地址导致无法添加其它主机 → 全局放行（自用 tailnet 内网）
- 修复：门控页加常驻"服务器设置"入口，防止连不上时被锁死
- 修复：Tailscale 调起（Android 11+ 包可见性 queries 声明）+ 系统 VPN 设置兜底

## 0.3.2 (2026-08-15)
- 修复用户气泡文字横向截断（布局约束）
- 修复最后一条消息被输入框遮挡（RecyclerView padding + 滚动时机）
- 修复历史消息倒序（API 返回最新在前，需反转）

## 0.3 (2026-08-15)
- 过滤系统注入的幻影用户消息（<system-reminder> / <cron-fire 开头的块）

## 0.2 (2026-08-14)
- Material Design 3 美化：新图标（蓝紫渐变+气泡K）、日夜双主题、splash、聊天气泡重设计、长按复制、代码块渲染

## 0.1 (2026-08-14)
- 首版：Tailscale 门控、会话列表+工作区切换、WS 流式聊天（transcript.ops）、语音输入（SpeechRecognizer zh-CN）、多主机档案
