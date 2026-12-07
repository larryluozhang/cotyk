# iOS 对齐桌面 1.1.x 功能带：现状盘点与差距清单

- 日期：2026-11-24（北京时间）
- 背景：X-ALIGN 原计划 iOS 段全量移植 1.1.x 功能带，5 次 attempt 全灭后 owner 拍板降级为「现状盘点 + 差距清单」，供未来是否真投 iOS 移植决策
- 功能基准：`/Users/cherrot/kimi-desktop` main 线（1.1.14/1.1.15 代，至 REL-1.1.15 及 G15-LLM-REVIEW）
- Android 参照：worktree `bridge/7a32905058bf42c7a087b8305e8ce037` main 线（REL-1.1.15(58)，桌面+安卓段 X-ALIGN 已 merged）
- iOS 盘点对象：`/Users/cherrot/kimi-ios` main 线（1.1.10(23)，commit `c3bfaec` + 编译修复 `2457d0a`）
- 前序文档：`docs/ios-android-desktop-gap-20261121.md`（MOB-IOS-1 已交付带的证据）

## 1. 桌面端 1.1.x 功能带清单（盘点基准）

按功能带归纳（标注桌面 git log / CHANGELOG 证据，以及 Android 是否已同步）：

| # | 功能带 | 桌面证据 | Android 段状态 |
|---|---|---|---|
| F1 | 快速搜索直达（侧边栏搜索即时过滤标题/首条用户消息/最近活动） | commit `8e81d97` X-ALIGN s1 侧边栏本地会话索引搜索 | ✅ 已有（0.8.x 起） |
| F2 | 搜索词级高亮（搜索框同对话内关键词找回 + 命中气泡原文内关键词亮色块 AnnotatedString 到词） | commit `c55079e` | ❌ 未见 |
| F3 | 回到底部悬浮钮（>300px 偏离浮现，圆形纯箭头；FAB 层级修复在消息区上层） | commit `228e85f` / `c55079e` | ✅ 已有（等价实现） |
| F4 | 确定性消息列表（弃 LazyColumn 组合窗口丢中段项，Column+verticalScroll 上限 250 全量组合；锚定窗口） | commit `2762a3f` | ✅ 已有（等价治理） |
| F5 | llm_review 审批卡渲染（LLM 预审意见：verdict 徽标/理由全文/模型耗时） | commit `548ad6d` G15-LLM-REVIEW | ❌ 未见 |
| F6 | 计划区详情（定时/派工对象/合同摘要三区块 + 定时配置 + 节点改派） | git log `2772411` 等 | ✅ 已有（含定时/改派） |
| F7 | 复制能力统一（会话列表右键复制标题/会话 ID；Inbox 审批 token 可复制 G1.5 卡 g15_token；计划区/确认弹窗单号可复制） | CHANGELOG 0.9.2；git `ac35ac4` FIX-COPYABLE | ✅ 已有（`3af5a31` 长按复制落地） |
| F8 | 图标规范统一（装机 C 渐变标全套密度 + adaptive foreground + 主图源权威化，杜绝 K 气泡滞留） | git `380e75e`/`c31e82f` ICON-FIX/ICON-SOURCE；Android `19d9e75` | ✅ 已有（`f8b152`/`b8de152`/`19d9e75`） |
| F9 | 本地 echo 显示链路根治（发送回显走帧渲染通道；local-echo 过渡帧；回放帧去重） | git `64b6195`/`0a5a2a0` | ✅ 已有（等价链路） |
| F10 | 用户消息帧到达即刷新（长回合期间用户消息即时渲染） | git `cd9e597` FIX-USERFRAME-REFRESH | ✅ 已有（等价） |
| F11 | wire 直读只取 agents/main 主线（子代理 wire 不混入对话视图） | git `42a09be` FIX-SUBAGENT-MIX | ✅ 已有 |
| F12 | 跨主机搜索合并去重 + 桥 scope=title 客户端兜底 | CHANGELOG 0.8.5；`iOS gap 文档已核查` | ✅ 三端已有 |
| F13 | 账本写操作 Bearer 鉴权（LedgerAuth 拦截层 / Android AUTH-2A） | CHANGELOG 1.1.14 | ✅ 已有（AUTH-2A/2B） |
| F14 | 设置页瘦身 v1/v2（CP-SLIM-1D/1D2、SLIM-V2-D；Android CP-SLIM-1A/SLIM-V2-AND） | CHANGELOG 1.1.14 | ✅ 已有 |
| F15 | auto_merge 放量卡（FIX-AUTOM-1C 桌面；FIX-AUTOM-1B 安卓） | git `bc2e408`/`ae9ad82` | ✅ 已有 |
| F16 | 审批/问答卡片浮层化 + 正文限高可滚动（0.8.3 起） | CHANGELOG | ✅ 已有（等价交互） |
| F17 | KPI 四时间戳（AND-RT-06 基线） | gap 文档 | ✅ 已有（KpiRecorder.swift） |

## 2. iOS 现状逐项核对

| 功能带 | iOS 现状 | 证据 |
|---|---|---|
| F1 快速搜索直达 | ✅ 已有 | `MainView.swift` 搜索走 `POST /api/v1/search`；gap 文档核查确认 |
| F2 搜索词级高亮 | ❌ 没有 | `grep AnnotatedString/highlight` 于 ChatView/MainView 无命中；仅搜索列表无气泡内高亮 |
| F3 回到底部钮 | ⚠️ 部分有 | `ChatView.swift:226-289`：ScrollViewReader 滚底逻辑 + isAtBottom 跟踪在（用户离开底部不拽回），但**无悬浮回底 FAB**——列表在 LazyVStack 上，回底能力只有「停留在底部时跟随」 |
| F4 确定性消息列表 | ⚠️ 部分有（且风险更高） | `ChatView.swift` 用 LazyVStack（桌面 2762a3f 正是为此弃 LazyColumn）；有首载滚底 + 前插锚点处理，但组合窗口丢中段项病灶同桌面当年，长会话存在用户消息不渲染风险 |
| F5 llm_review 审批卡 | ❌ 没有 | `grep llm_review/verdict/预审` 于 Sources 全空 |
| F6 计划区详情 | ⚠️ 部分有 | `LedgerViews.swift:333/602/652` 仅展示 runAt「定时」文案，无定时配置、无节点改派、无派工对象/合同摘要区块（Android 2772411 已带，iOS 缺） |
| F7 复制能力 | ⚠️ 部分有 | 气泡长按复制全文（`ChatView.swift:641`）、KPI 导出复制（`KpiDebugView.swift:20`）；缺：会话列表标题/ID 复制、Inbox g15_token 复制、计划单号复制（Android `3af5a31` 全套已落） |
| F8 图标规范 | ✅ 已有 | `AppIcon 全套 + Info.plist`（B1 品牌合流入 main；图标 2efa808 满幅压平版） |
| F9 echo 显示链路 | ⚠️ 部分有 | 编译修复 `2457d0a` 提到 echo reconcile / queuedPromptId 笔误修复，说明链路存在但对症根治程度未实证 |
| F10 用户消息即时渲染 | ⚠️ 部分有 | 存在 reconcile 逻辑；桌面 cd9e597 的「用户消息 WS 帧到达即调和」专项未见对应提交 |
| F11 子代理 wire 隔离 | ⚠️ 未见专项 | Sources 无 agents/main 主线过滤命中，按现有 wire 处理逻辑推定未做专项隔离 |
| F12 搜索合并去重 | ✅ 已有 | gap 文档核查 |
| F13 账本 Bearer | ⚠️ 部分有 | 账本地址可配（ProfileStore.inboxURL）；LedgerAPI 写请求是否统一带 Bearer 未见专项提交（Android AUTH-2A 有，iOS 未见对应） |
| F14 设置页瘦身 | ❌ 没有 | 设置页为 iOS 自绘「账本与调试」组，未见 CP-SLIM 对齐项 |
| F15 auto_merge 放量卡 | ❌ 没有 | Sources 无 auto_merge 命中 |
| F16 审批浮层 | ✅ 已有 | 等价交互（gap 文档 0.8.x 带） |
| F17 KPI 四时间戳 | ✅ 已有 | `KpiRecorder.swift` + `KpiDebugView.swift` |

## 3. 差距分级表（用户可感知度 × 实现成本）

| 优先级 | 功能带 | iOS 现状 | 用户感知 | 实现成本 | 建议落点 |
|---|---|---|---|---|---|
| **P0 必补** | F4 确定性消息列表 | LazyVStack 组合窗口病灶在 | 高（消息看不见=核心功能坏） | 中（限上限+回退渲染策略，可参照桌面 2762a3f 但 iOS 侧用 LazyVStack 上限裁切） | `ChatView.swift` 列表区 |
| **P0 必补** | F3 回底 FAB | 无悬浮钮 | 高（长会话翻阅后找不回底部） | 低（isAtBottom 已跟踪，补一个浮动按钮即可） | `ChatView.swift` 列表区上层 |
| **P0 必补** | F13 账本 Bearer | 未见专项 | 高（Owner 在 App 批卡 401，阻断审批链） | 低（请求头注入，参照 Android AUTH-2A） | `LedgerAPI.swift` 写请求出口 |
| **P0 必补** | F5 llm_review 审批卡 | 无 | 高（G1.5 审批看不到预审意见，与桌面/安卓同带不对齐） | 中（卡面加 verdict 徽标+理由区，数据已在 inbox 载荷） | `LedgerViews.swift` Inbox 卡面 |
| **P1 应补** | F2 搜索词级高亮 | 无 | 中 | 中（AnnotatedString 精确到词，参照桌面 c55079e） | `ChatView.swift` 渲染 + 搜索入口 |
| **P1 应补** | F7 复制能力 | 部分 | 中 | 低（长按菜单补项） | `MainView.swift` 会话行 / `LedgerViews.swift` Inbox·Plans |
| **P1 应补** | F6 计划区详情（定时/改派/三区块） | 部分 | 中 | 中（消费已有端点，参照 Android 2772411） | `LedgerViews.swift` PlansView/PlanDetailView |
| **P1 应补** | F15 auto_merge 放量卡 | 无 | 中（canary 开启通路手机端缺失） | 低-中（卡面+status 拉取+force 通道） | `LedgerViews.swift` Inbox 卡面 |
| **P1 应补** | F10 用户消息帧即时渲染 | 部分 | 中 | 中（WS 帧到达触发调和，参照桌面 cd9e597） | `WSService.swift` → `ChatViewModel.swift` |
| **P2 锦上添花** | F11 子代理 wire 隔离 | 未见 | 低-中（子代理爆发时混排） | 低（wire 直读过滤 agents/main） | `ChatViewModel.swift` wire 解析 |
| **P2 锦上添花** | F14 设置页瘦身 | 无 | 低（iOS 设置页本就轻） | 低 | `SettingsView.swift` |
| **P2 锦上添花** | F9 echo 链路根治 | 部分 | 低-中 | 中（已有编译修复，需实证） | `ChatViewModel.swift` echo reconcile |

## 4. 结论与建议：iOS 值不值得全量对齐

**建议：值得，但不是"全量移植"，而是按本清单 P0→P1 分批投入；P0 四项为必补，总成本可控。**

成本估算（以 Android 侧对应 MR 的体量为参照）：
- P0 四项合计约等于 Android 侧 2 个常规 fix MR（F3 回底 FAB ≈ 半天；F13 Bearer ≈ 半天；F5 llm_review 卡面 ≈ 1-2 天；F4 确定性列表 ≈ 2-3 天含回归验证），粗估 **4-6 人日**。
- P1 五项粗估 **5-8 人日**；P2 三项 **2-3 人日**，均可随后续版本带滚动。

收益判断：
- P0 的 F3/F4 直接决定"消息看得见、找得回"的日常体验底线；F13 决定审批链在 iOS 是否可用（Owner 批卡 401 是硬伤）；F5 是 1.1.x 带最新对齐点，缺它则 iOS 审批视图与桌面/安卓同源数据但信息少一截——三者都属"用户可感知 × 低成本"，投入产出比高。
- 此前 5 次 attempt 全灭的主因是"一次 MR 吞全功能带"体量失控；按本清单拆批（P0 单独成带、每带可独立验收）可显著降风险。
- 前置阻塞不变：**本机无 Xcode**（仅 CLT，外接盘未挂载），任何 iOS 代码改动都无法完成构建+冒烟实证。建议决策顺序：①先恢复 Xcode 环境；②P0 四项单带落地；③按用户反馈决定 P1 是否继续。

---

工作区状态（交付自查）：
- 本文件为 iOS 仓唯一改动；`git status --porcelain` 输出尾段（交付时附于 MR 描述）。
