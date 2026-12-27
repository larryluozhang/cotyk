## Unreleased (2026-12-27)
- **清理 Kimi Mobile 旧名残留（统一 COTYK）**：工程、target、scheme、App 入口结构（`COTYKApp`）与源码目录全部更名为 `COTYK`（`COTYK.xcodeproj` / `COTYK/`），同步 `project.yml`、`redeploy.sh`、`.gitignore`；`project.yml` 里过期的 `MARKETING_VERSION` 已对齐真源 `1.1.10(23)`，防止 `xcodegen` 回退版本。
- **Bundle ID 不变**：`PRODUCT_BUNDLE_IDENTIFIER` 仍为 `com.cherrot.kimimobile`（保证覆盖安装不丢钥匙串/UserDefaults），桌面图标显示名仍为 `COTYK`。
- **导入服务器深链更名**：新深链为 `cotyk://connect`（`Info.plist` 同时声明 `cotyk` 与旧 `kimi-mobile` scheme，`onOpenURL` 与 `ServerImporter.parse` 兼容旧链接），弹窗提示文案改为 `cotyk://connect`；HTTP multipart boundary 前缀与 WS `client_id` 改为 `COTYK-` / `cotyk-ios`。
- 版本号保持 `1.1.10(23)`，本次仅改代码未发装机包（本机无完整 Xcode，未做 `xcodebuild` 编译验证）。

# COTYK 版本记录

> One Human. Many Agents. —— 人类主控的 AI Agent 协作工作台
> 仓库：https://github.com/larryluozhang/cotyk (iOS)

## 1.1.10 (2026-11-21)
- iOS 1.1.x 全功能带对齐（MOB-IOS-1，对齐 Android 1.1.9 / 桌面 1.1.8，版本号与 Android 下一个统发版本 1.1.10 对齐）：
- 新增「待处理」收件箱页：聚合 task-ledger /inbox，分组 Tab（全部/待批准/待决策/待回答/异常）+ counts 汇总行 + 严重度着色；动作按钮按 kind 出——合并审批[批准]、计划审批[批准/驳回]、整批合并[批准整批]、计划任务[启动]、阻塞[重派/取消]、失联/超时[接管]、G1.5 二次批准（过期置灰，FIX-27a 对齐，风险命中明细展示）、创意分诊[去分诊]
- 新增合并证据页：merge_approval 点开看 head_sha + worktree 变更文件清单（增删行数着色，GET /sessions/{id}/worktree?files_only=true），批准走 POST /api/v1/approve（inbox 一次性凭证）
- 新增「计划区」：计划列表 + 详情（节点/stage）；审批 approve/reject/revise、整批 merge-batch、启动计划（409 缺项解析弹提示）；/api/v1/plans 404 时降级用 /inbox 计划卡合成列表（对齐 Android plansFromInbox）
- 新增「创意箱」三件套：四状态筛选列表 / 新增创意（原文留档，source=ios）/ 多选批量分诊 keep|merge|plan|reject（转计划可补任务标题）
- 顶栏溢出菜单：列表页右上新增溢出菜单收拢 待处理/计划区/创意箱/已归档/设置；会话页顶栏操作收拢为溢出菜单
- 账本地址设置：默认跟随当前主机换 :9300 端口（对齐 Android Prefs.inboxUrl），设置页「账本与调试」可覆写
- KPI 四时间戳埋点（AND-RT-06 对齐）：bridge WS 帧（frame.upsert/append、turn.state）到到达打点、渲染点补 rendered_at，环形缓冲 200 条，设置页新增「KPI 调试」查看/复制（北京时间展示）
- B1 品牌切换散落分支合流：AppIcon 全套尺寸资产 + Info.plist 品牌文案入 main 线
- 对照清单见 docs/ios-android-desktop-gap-20261121.md

## 0.9.0 (2026-11-14)
- 「🤖 调度任务」统一调度工作区：跨主机虚拟入口固定置顶，选中只看调度会话，未选时默认隔离不混入普通列表（与 Android/桌面同款）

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
- 会话列表新增归档/删除操作：会话行长按 context menu——「归档」（所有主机可用）；「删除」仅桥主机显示且需二次确认（文案说明可从已归档入口恢复，官方 kimi 服务端无 delete/restore 端点故不提供删除）
- 新增「已归档」入口（筛选区下方）：sheet 分「已归档」「已删除」两个区块，逐主机聚合查询（archived_only/deleted_only）；桥主机的条目带「恢复」按钮，恢复成功后自动刷新主列表与当前对话框；官方 kimi 主机的已归档条目显示「官方服务端暂不支持恢复」提示
- 主列表加载时缓存各主机 meta.server 后端类型，用于删除入口/已删除区块/恢复按钮的桥主机判断（缺失按 "kimi" 兜底，同 ChatViewModel 逻辑）
- 权限档提示：计划模式开启时权限按钮标注「（计划接管）」——bridge 会将计划模式直接映射为 Claude plan 档，权限选择（含常规自动）不生效，此前无任何提示易误认为映射错误（三端同步）
- 主机/工作区筛选改为级联：指定主机后工作区菜单只列该主机的工作区（标签不再带主机前缀），切换主机时自动重置属于别机的工作区筛选，杜绝"主机A + 工作区B"的空结果冲突（Android/macOS/iOS 三端同步）
- 修复 token 含换行/空白导致「加载失败：Unexpected char 0x0a in Authorization value」：新增 ProfileStore.sanitizeToken 去除 token 内所有空白字符（trimmingCharacters 只去首尾）；覆盖 token 读取、Keychain 写入、ServerImporter 导入全链路

## 0.8.2 (2026-11-08)
- 隐私清理：默认主机档案改为中性占位（127.0.0.1 + 我的服务器），不再内置内网地址/主机名；默认工作区路径同步中性化

## 0.8.1 (2026-11-08)
- 修复统一控制台逻辑：去掉冗余的 CLI 类型筛选；新增跨主机工作区筛选器；顶部改为显式「新建到：主机 / 工作区」指示器，点选可改；新会话创建始终使用显式目标，不再跟随最近打开的会话

## 0.8.0 (2026-11-07)
- 新增统一会话控制台：聚合所有已配置主机/后端的会话为单一列表，按 等待处理 > 运行中 > 空闲 与最近活跃排序；每项显示主机、workspace、状态徽标；支持状态/主机/CLI 类型筛选；点选任一会话自动激活对应主机，无需手动切 profile
- 历史搜索升级为跨主机：逐主机 POST /api/v1/search 合并去重，空结果时沿用本地回退（最近 25 个聚合会话标题+正文）
- 等待处理横幅改为跨主机聚合计数，点击直达最近 pending 会话并自动激活对应主机

## 0.7.9 (2026-11-07)
- 新增历史对话快速搜索：会话列表顶部搜索框支持按标题/内容检索，600ms 防抖、可取消；优先服务端 POST /api/v1/search，空结果/失败时回退到最近 25 个会话的本地标题+消息正文搜索（3 路并发、命中片段截取）；结果点击直达会话，清空恢复列表
- 回退搜索支持新查询取消旧查询，避免旧结果覆盖新输入

## 0.7.7 (2026-10-19)
- 新增实时注入（Steering）：busy 时发送按钮旁「实时注入」与排队气泡长按「立即注入当前轮」；先正常入队再取 prompt_id 调 POST /prompts:steer，注入当前 turn 影响后续决策（非 abort）；QueuedPrompt 增 prompt_id 解析；不支持的后端回退提示并保留排队
- 权限/计划模式联动提示：选「完全放权（危险）」时若该会话计划模式开启，额外弹「计划模式与完全放权」对话框（同时关闭并放权 / 仅开启放权（保持计划模式） / 取消）；计划模式关闭时原有警告不变

## 0.7.6 (2026-10-14)
- 审批/问答提醒三层体系：①会话列表角标「待审批/待回答」（读列表项 pending_interaction）②列表页顶部全局横幅（点击导航到最近 pending 会话）③系统通知（新增 PendingNotificationCenter：UNUserNotificationCenter 本地通知，前台也弹 banner+sound，点击通知直达会话；按 id 去重、消失移出可再通知）；通知仅 app 运行期间送达
- 无感刷新：applyHistory 加内容指纹，未变不赋值 messages（零 SwiftUI 重绘）；loadEarlier 前插走 force 始终应用
- 空闲自动刷新频率档：设置页「关闭 / 30 秒 / 1 分钟（默认）/ 5 分钟」（ProfileStore refresh_interval_sec）；busy 15s 与审批轮询节奏不动；历史调和与列表刷新各自独立计时、改动即时生效

## 0.7.5 (2026-10-13)
- 消息气泡全量 markdown 富文本渲染：引入 MarkdownUI 2.4.1（SwiftPM），粗体/标题/列表/表格/引用/链接/代码块全量 GFM；MarkdownContent 手工分段解析退役删除；「选择文本」sheet 保持原始 markdown 源；方案审批页（PlanReviewSheet）同步换 MarkdownUI 渲染；代码块一键复制按钮随旧实现退役（复制全文/选择文本仍覆盖复制需求）

## 0.7.4 (2026-09-18)
- 应用内更新提醒（仅提醒，Apple 禁止商店外自安装）：AppUpdateChecker 拉 app-latest 通道 latest.json 的 ios 节点比对 build 号；启动 24h 节流自动检查（ProfileStore.lastUpdateCheck）+ 设置页版本行「检查更新」；发现新版本弹 sheet 显示版本+更新说明+「iOS 无法自动安装，请联系管理员或用 Xcode 更新」
- 权限模式通俗命名：每步确认 / 常规自动 / 完全放权（危险）（值不变，未知值原样兜底）；picker 选 auto 前每次弹 confirmationDialog ⚠️ 警告（取消自动回退）；loadProfile 时拉 meta 的 server 字段识别后端，yolo 说明按后端切换
- 审批卡片显示方案全文（plan_review）：ApprovalItem 扩 displayKind/plan/options + isPlanReview；ExitPlanMode 审批点「查看方案」弹 PlanReviewSheet（全屏 sheet：MarkdownContent 渲染方案全文 + options 单选 + 驳回附言 TextField + 批准/驳回）；应答 body 支持 feedback/selected_label
- 修复打开会话不滚到底的潜在竞态（与 Android 同源）：首个内容到达时无条件滚到底（hasInitiallyScrolled，延迟一 runloop 执行，规避 ScrollViewProxy 对未布局行 scrollTo 静默失效），之后恢复「在底部才跟随」
- 「/」命令补全菜单：输入框上方弹过滤面板（8 命令带中文说明），点选填入「/cmd 」
- 消息部分复制：气泡 contextMenu 新增「选择文本」，sheet 内 Text.textSelection(.enabled) 框选复制原文
- 按会话输入草稿：新增 SessionDraftStore（UserDefaults session_drafts_v1，空草稿删 key）；init 恢复、onChange(of: input) 保存、发送后自然清除
- 移除内置 sherpa-onnx 离线语音引擎（包体瘦身；语音输入保留系统 SFSpeechRecognizer 路径）

## 0.7.3 (2026-09-10)
- 移除内置 sherpa-onnx 离线语音引擎（包体瘦身）；语音输入保留系统识别路径（仅 iOS/macOS，Android 引擎已改按需下载）
- Image attachments in chat: new photo button (PhotosPicker) in the input bar uploads the picked image immediately (`APIClient.uploadFile`, POST /api/v1/files, hand-written multipart body with field `file` → data.id) and keeps a small preview with a remove button until sent; sending now supports image+text mixed content — `APIClient.sendPrompt` takes an optional `imageFileId` and prepends a `{"type":"image","source":{"kind":"file","file_id":...}}` block to the content array (image-only messages with empty text are allowed; the send button stays enabled while a pending image exists). Picked photos are normalized to JPEG (compression 0.85) so HEIC shots stay compatible with the server and the local preview
- Message bubbles render image blocks: `APIClient.getMessages` now extracts `file_id` from `image` content blocks into the new `ChatMessage.imageFileId` (pure-image messages are no longer filtered out), and `MessageBubble` shows them via the new `AuthedImage` view (RemoteImage.swift) — since AsyncImage cannot send headers, images are fetched with `APIClient.fetchFile` (GET /api/v1/files/{file_id} with Authorization Bearer) returning raw Data → UIImage, backed by a simple in-memory NSCache (`ImageCache`); local optimistic echoes, history reconciliation matching (text + imageFileId), and queued/executing badges all work with image messages
- Model picker now uses a dynamic server-side list: new `APIClient.listModels()` (GET /api/v1/models → data.items[] with provider/model/display_name/max_context_size); ChatViewModel fetches on session entry (`loadModels()`), ModeBarView renders the dynamic list (display_name preferred, annotated with context size) and falls back to the built-in `Constants.availableModels` presets when the fetch fails or is empty; the currently selected model is appended if missing from the list so the Picker selection never dangles. SettingsView's global model row switches from free-text input to the same dynamic list (refetched when the active host profile changes), falling back to the TextField when unavailable
- Context limit now follows the current model: `ChatViewModel.effectiveContextLimit` resolves the session model's `max_context_size` from the server model list, with priority current-model max_context_size > WS maxContextTokens > fallback 1048576; `contextUsageText` uses it, so the limit updates automatically after a model switch
- Auto-scroll no longer yanks reading position: ChatView now tracks whether the last message bubble is visible in the LazyVStack (`isAtBottom`) and only scrolls to bottom on refresh/streaming updates when the user is already at the bottom; pagination prepend anchor scrolling (scrollAnchorAfterPrepend) is unchanged and takes precedence; sending your own message is treated as an explicit return-to-bottom intent

## 0.7.2 (2026-09-05)
- 新增历史消息分页加载：聊天页顶部「加载更早消息」按钮，点击按 before_id 拉上一页前插（GET /messages?page_size=100 只回最近 100 条原始消息含 tool，过滤后可见气泡可能只剩几条；before_id 实测有效）；APIClient.getMessages 支持可选 beforeId，返回 MessagesPage（过滤后消息 + 本页最旧原始消息 id/时间作游标 + hasMore 粗判=本页原始 items 数是否达到 page_size）；游标取各页最旧原始消息最小值（单调向旧，轮询带回的最新一页不回退游标）；earlierHistory 与最新一页按 id 去重后合并渲染（applyHistory 按 createdAt 排序自然前插，pendingLocal/queued/active 合成气泡不受影响；回显/队列文本匹配仍只针对最新一页，避免旧消息同文本误判"已确认"）；加载状态提示（加载中…/没有更多了，本页原始 items 数 < page_size 视为翻到头）；前插后滚动锚定原首条消息，不再跳到底部

## 0.7.1 (2026-09-05)
- 修复上下文用量显示：limit 取 WS maxContextTokens，>0 才用，否则兜底 1048576（不再因 limit 缺失/为 0 整条不显示）；格式固定「用量/上限 (百分比)」，任何情况都带百分比；修复小数格式 bug（formatTokens 改为先 %.1f 格式化再裁 ".0" 后缀，四舍五入到整数时不再漏出 "1000.0k" 这类小数）
- 新增「从这里分叉」：user 气泡长按 contextMenu 入口，统计该消息之后已在服务端历史里的 user 消息数 n（排除本地乐观回显 pendingLocal 与 queued-N/active 合成气泡，避免多撤）→ :fork 全量克隆当前会话 → 新会话 :undo {"count":n}（已实测有效）→ 切到新会话；APIClient.sessionAction 支持可选 body，新增 undoSession

## 0.7.0 (2026-09-05)
- 新增上下文使用量显示（聊天页状态区，如「上下文 23.5k/1000k (2%)」）：数据源优先级 ① WS transcript.reset 快照 payload.snapshot.meta.agent 的 contextTokens/maxContextTokens → ② transcript.ops meta.merge 的 agent.contextTokens/maxContextTokens（缺失字段保留旧值）→ ③ GET /sessions/{id} 的 usage.context_tokens/context_limit 兜底（实测可能全 0，此时不显示）；WSService 新增 .contextUsage 事件，APIClient 新增 getSessionUsage
- 聊天页工具栏新增「分叉」按钮：与 /fork 同路径（POST :fork，成功经 forkTarget 切到新会话）；/fork 处理逻辑抽为公开的 ChatViewModel.fork() 复用
- 新增 /rename（或 /title）命令：POST /sessions/{id}/profile，body 顶层 {"title":"..."}（已实测）；取首个空格后全部剩余文本为新标题，空参数提示用法；成功刷新导航栏标题（sessionTitle 改 @Published）并发 kimiSessionRenamed 通知让 MainView 静默刷新列表；/help 同步补充

## 0.6.2 (2026-09-05)
- 修复 / 命令按首 token 匹配（/fork 带参数不再被当普通消息发送）

## 0.6.1 (2026-09-05)
- 离线语音模型改按需下载（对齐 Android）：模型不再打进 bundle（project.yml 去掉 Resources/models 引用，目录只留 .gitkeep）；SpeechOnnx.modelAvailable 改查运行时目录 Application Support/models/zipformer-bilingual/；设置页新增「离线语音模型」区块：模型状态、可编辑下载地址（UserDefaults voice_model_url，默认 GitHub Releases v0.6.1-models/model-zipformer-bilingual.zip）、「下载离线模型」按钮 + 进度文本（ModelDownloadManager：URLSessionDownloadTask 下载到 tmp → ZIPFoundation 解压到 Application Support，新增 ZIPFoundation SwiftPM 依赖）；语音按钮在仅离线模式且模型未下载时提示「请先到设置页下载离线模型」
- 新增 / 命令支持（发送前拦截，对齐 macOS/Android）：/compact→POST :compact、/archive→:archive（成功返回列表）、/fork→:fork（解析 data.id/session_id 切到新会话）、/abort（/stop）→:abort、/new→返回列表并新建会话（通知 MainView）、/help→命令列表弹窗；其他 / 开头输入当普通 prompt 发送；APIClient 新增通用方法 sessionAction（POST /sessions/{id}:{action}，abortSession 改复用）

## 0.6.0 (2026-09-05)
- 新增自载离线语音识别：sherpa-onnx（SwiftPM 依赖，Apache-2.0）+ streaming-zipformer 中英双语流式模型（int8，约 189MB，放 KimiMobile/Resources/models/zipformer-bilingual/，folder reference 打进 bundle，目录已加入 .gitignore 不入 git）；新增 SpeechOnnx（16kHz 单声道重采样 + 流式喂入 + 端点检测分段，接口对齐 SpeechInput）
- 设置页「偏好」新增语音识别引擎选择（自动优先离线 / 仅离线 / 仅系统，存 UserDefaults voice_engine）；语音按钮 auto 模式下模型存在时优先走离线识别，加载失败自动回退 SFSpeechRecognizer（旧 SpeechInput 代码保留）

## 0.5.2 (2026-09-02)
- 问答卡片/弹窗内容区限高可滚动：题目和选项多时底部提交按钮始终可达（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示：isSystemInjected 补充 <notification 前缀（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示：isSystemInjected 补充 <notification 前缀（三端同步）


## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示：isSystemInjected 补充 <notification 前缀（三端同步）
## 0.5.0 (2026-09-02)
- 新增审批 UI：轮询 GET /sessions/{id}/approvals?status=pending（data.items[] 含 approval_id/tool_name/action/tool_input_display.summary），审批卡片显示工具名·动作+摘要，批准/拒绝按钮 POST /sessions/{id}/approvals/{approval_id}（body {"decision":"approved"|"rejected"}）；提交时乐观移除卡片，失败回滚轮询
- 新增问答支持：轮询 GET /sessions/{id}/questions?status=pending（data.items[] 含 question_id、questions[]（每题 id/question/header/options/allow_other））；问答卡片逐题单选（kind=single/option_id），allow_other=true 时提供"其他"文本框（kind=other/text）；提交 POST /sessions/{id}/questions/{question_id}（body {"answers":{"<问题id>":{...}}}），另有"跳过"按钮（全部题目 kind=skipped）
- 新增中断按钮：busy 时输入栏显示红色停止按钮，点击调 POST /sessions/{id}:abort（冒号后缀语法，服务端实测返回 {"aborted":true}），发送按钮保留可用（busy 时仍可排队）
- 审批/问答随历史调和同一周期轮询（busy 15s / 空闲 60s，startBusyPolling 同节奏），onAppear 首次即拉一次；拉取失败不清空已有卡片避免闪动

## 0.4.9 (2026-08-21)
- 设置页「偏好」底部新增版本号显示（"版本 0.4.9 (2)"），取自 Bundle.main 的 CFBundleShortVersionString / CFBundleVersion，随 project.yml 的 MARKETING_VERSION / CURRENT_PROJECT_VERSION 自动生成

## 0.4.8 (2026-08-20)
- 修复"对话顺序错乱"：applyHistory 调和原来把本地回显/排队中/执行中气泡无条件堆在列表末尾，早于最新历史条目时顺序就乱；ChatMessage 已有 createdAt，APIClient.listQueuedPrompts 改返回带 created_at 的 QueuedPrompt 结构（active/queued 均含），调和完成后全列表按 createdAt 升序排列（无时间戳的排最后）
- 修复"空闲会话徽标状态冻结"：busy 轮询原来只在忙时跑；busyPollTask 改为 busy 时 15s 一轮、空闲时 60s 一轮兜底调和（onAppear 启动、视图消失停止、幂等防叠加），转闲不再停轮询
- applyHistory 调和入口新增 [Reconcile] 前缀诊断日志：history 条数、queue/active 摘要、每个本地回显的判定（历史确认/执行中/排队中/未送达/POST 在途）
- 与 macOS 端 0.4.8 同步修复

## 0.4.7 (2026-08-20)
- 修复"turn 进行中才进入会话时无任何流式内容/状态"（v0.37.2 服务端实测：迟到订阅者收不到该 turn 的 transcript.ops）：
  - WSService 处理 transcript.reset 时解析 payload.snapshot.meta.agent.phase 补发 .phase 事件（多 agent 多个 reset 只取 main：agent_id=="main" 或 meta 非空），ChatViewModel 据此立即显示"工作中/正在思考"（phase kind 新增 tool_call 识别）
  - busy 期间每 15s 轮询一次历史（含队列调和），busy 消失时最后刷一次收尾；视图消失/转闲自动停止，幂等防叠加；work_changed 同样可能收不到时由 phase 事件（running/tool_call/streaming 启动、ended/interrupted 停止）兜底触发；loadHistory 的"流式中不覆盖"守卫放宽为"有流式帧才不覆盖"，无帧的迟到订阅者照常调和
- 修复"正在执行的消息显示成排队中"：GET /prompts?status=queued 的 data.active 是当前正在执行的 prompt（不在 queued[] 里），APIClient.listQueuedPrompts 改返回 (active, queued)；applyHistory 调和时与 active 同文本的本地回显标"执行中"（ChatMessage 新增 isExecuting，ChatView 气泡下小字标记），不再标"排队中"/"未送达"；active 无本地回显的（重进会话/重启 app）补渲染"执行中"气泡

## 0.4.6 (2026-08-20)
- 修复"会话列表 busy 徽标陈旧"：列表只在进入/手动刷新时更新，"运行中"转圈会停留旧状态；MainView 改为 .task 循环每 30s 静默刷新会话列表（只更新 sessions，不动 loading/错误条），视图消失时随 .task 取消自动停止
- 排队消息被服务端丢弃的兜底（上游 bug #3127：幻影 busy 下排队 prompt 被静默丢弃，既不在队列也不进历史）：applyHistory 调和时 pendingLocal 条目若既不在历史也不在队列且已超 60s → 标记"未送达（服务端已丢弃）"（ChatMessage 新增 deliveryFailed），不再显示"排队中"；POST 在途（<60s）正常保留
- ChatView 用户气泡新增"未送达（服务端已丢弃）"红色小字警示；服务端队列重建的 queued-N 气泡本就随每次调和重建，队列与历史都没有时自然消失

## 0.4.4 (2026-08-20)
- 修复"重进会话/杀 app 后排队消息消失"：v0.4.3 的 pendingLocal 只在内存，排队消息虽在服务端队列但 UI 不再显示；改为以服务端队列为真相来源 —— 新增 GET /sessions/{id}/prompts?status=queued（APIClient.listQueuedPrompts），拉历史时同步拉队列调和：历史已确认的回显移除、队列里的回显标"排队中"、队列里本地无回显的补渲染为排队气泡（按文本去重）；发送返回 queued 时本地回显即时标"排队中"
- ChatView 用户气泡新增"排队中"标记（气泡下方小字 + 转圈）

## 0.4.3 (2026-08-20)
- 修复"排队消息被抹"：busy 时 POST /prompts 返回 status="queued"，被排队的用户消息在轮到执行前不进 GET /messages 历史；发送后的本地乐观回显进入 pendingLocal 待确认，历史刷新时服务端已出现相同文本的 user 消息才移除，否则保留在列表末尾；queued 状态条提示"排队中…"；发送失败移除回显（APIClient.sendPrompt 返回 status）
- 新增工具流水可见：WS transcript.ops 中 frame.kind=="tool" 的帧在消息流中显示工具活动条目（"🔧 Bash: date"，running 转圈 / done 标 ✓，summary 取 display.summary ?: inputText ?: input 描述，去换行截断 80 字符），turn 结束历史刷新时临时条目自然消失
- 与 Android 0.4.3 同步修复

## 0.4.2 (2026-08-15)
- 修复"会话丢失"：GET /sessions 不再带 busy=false，正在运行/卡审批的会话恢复在列表中显示（列表行内已有 busy 转圈标记）
- 与 Android / macOS 端同步修复

## 0.4 (2026-08-15) — 首个版本
- SwiftUI 原生客户端，功能与 Android 0.4.1 / macOS 0.4 对齐
- Tailscale 门控（healthz 探测 + 引导页 + 自动重试）
- 会话列表 + 工作区切换（默认 mobile 工作区）
- WS 流式聊天（transcript.ops 全协议；ping/pong；指数退避重连）
- 语音输入（SFSpeechRecognizer zh-CN）
- 多主机档案（预置 146 工作机 / Mac 笔记本，token 存 Keychain）
- 会话模式栏：计划/Swarm/权限/模型/目标；模式状态按会话本地持久化（UserDefaults）+ prompts 随带模式字段（官方机制）
- 幻影消息过滤（<system-reminder> 等）；200 包错解析并向用户显示
