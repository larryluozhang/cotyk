# iOS 1.1.x 全功能带对齐清单（MOB-IOS-1）

- 日期：2026-11-21（北京时间）
- 基线：Android 1.1.9(51)（versionName 1.1.9）/ 桌面 1.1.8（mac+Windows 同源）
- 对象：kimi-ios worktree `bridge/2a83015db457454994abb5c1cb563f09`（含 B1 品牌切换合流）
- 参考：`task-ledger/docs/desktop-android-gap-20261119.md`（八模块 diff 调查）
- 结论版本：iOS 1.1.10(23)（与 Android 下一个统发版本对齐）

## 0. 分支合流

| 项 | 状态 | 说明 |
|---|---|---|
| B1 品牌切换散落分支 | ✅ 已合 | `bridge/2f37666c`（图标资产全套 + Info.plist + CHANGELOG）以 theirs 合入；其余 4 条 bridge 分支对 main 无新增（对账为空，无需合） |

## 1. 功能对照（缺口补齐项）

| 功能带 | Android/桌面现状 | iOS 之前 | 本次动作 | 状态 |
|---|---|---|---|---|
| 账本产品化·待处理 Inbox | InboxActivity：分组 Tab（全部/待批准/待决策/待回答/异常）+ counts 行 + 严重度着色 | ❌ 无 | `LedgerViews.swift` InboxView 全量对齐（kind→组映射、动作按钮：批准/驳回/批准整批/启动/重派/取消/接管/G1.5 过期置灰/去分诊） | ✅ |
| G1.5 二次批准（FIX-27a） | `approve kind=g15_approval` | ❌ 无 | LedgerAPI.approveG15 + 过期判断（ISO 多格式）+ 风险命中明细展示 | ✅ |
| 合并证据页 | EvidenceActivity：head_sha + worktree 变更清单 + 批准 | ❌ 无 | EvidenceView：`GET /sessions/{id}/worktree?files_only=true`（APIClient.worktreeSummary 新增）+ `POST /api/v1/approve` | ✅ |
| 计划区 | PlansActivity/PlanDetailActivity（列表/详情/审批/启动/409 缺项） | ❌ 无 | PlansView + PlanDetailView：`/api/v1/plans` 404 降级 `plansFromInbox` 合成（对齐 Android）；approve/reject/revise、merge-batch、start（409 missing 解析） | ✅ |
| 计划定时调度/节点重指派 | 桌面独有 schedule/reassign | ❌ 无 | 端点已在 gap 文档标 P1 桌面独有，Android 也未消费——本次不超基线补入（保持「缺的补、不砍」，Android 无则不单端加） | ⏸ 超基线，随 Android 下带 |
| 创意箱三件套 | IdeasActivity：list/add/triage 批量 | ❌ 无 | IdeasView：四状态筛选、多选批量 keep/merge/plan/reject、plan 补任务标题、`POST /api/v1/ideas` 新增（source=ios） | ✅ |
| 账本任务动作 | redispatch/cancel/takeover（Inbox 内嵌） | ❌ 无 | InboxView 动作按钮 + `POST /tasks/{prefix}/action` | ✅ |
| 账本地址 | Prefs.inboxUrl：默认当前主机换 :9300，可覆写 | ❌ 无 | ProfileStore.inboxURL（同算法）+ SettingsView「账本与调试」组可覆写 | ✅ |
| 顶栏设置溢出 | 顶栏溢出菜单修复 | ❌ 仅 gearshape 直达 | MainView 顶栏新增 `ellipsis.circle` 溢出菜单（待处理/计划区/创意箱/已归档/设置）；ChatView 顶栏收拢为溢出菜单 | ✅ |
| 搜索修复 + kimi 桥搜索 | scope=title 桥优化、跨主机合并去重、官方服务端客户端兜底 | ✅ 已有（0.8.5 已同步） | 核查确认：MainView 搜索走 `POST /api/v1/search`（桥带 scope=title，官方不发该字段客户端过滤），无需改动 | ✅ |
| KPI 四时间戳（AND-RT-06） | KpiRecorder（bridge/poll 双路径、环形 200 条、DebugActivity 导出） | ❌ 无 | KpiRecorder.swift 同构实现（WS frame/turn.state 埋点 + 渲染点 markRendered）+ SettingsView→KPI 调试页（导出/复制，北京时间展示） | ✅ |
| 会话列表/收发/审批问答/归档删除/级联筛选/调度工作区 | — | ✅ 已有 | 0.8.x–0.9.0 带已同步，无需改动 | ✅ |
| COTYK 品牌视觉（九阶段） | CotykTypography 令牌 | DesignTokens 三层表面体系已有 | 新增 UI 全部走 DesignTokens（cardBackground/chipBackground 新令牌补入）；无新字体系统引入，沿用现有字阶 | ✅ |

## 2. 版本号

| 处 | 值 | 状态 |
|---|---|---|
| project.pbxproj | MARKETING_VERSION=1.1.10 / CURRENT_PROJECT_VERSION=23 | ✅ |
| CHANGELOG.md 最新段 | 1.1.10 | ✅ |
| 打包实证 | ❌ **阻塞**：本机无 Xcode（仅 CLT；外接盘 `/Volumes/Xcode`（Xcode 16.4）当前未挂载）。需挂载外接盘或重装 Xcode 后跑 `xcodebuild` + 冒烟 | ⛔ 待环境 |

## 3. 构建验证状态

- 语法解析（swiftc -parse）：4 个新文件全部通过
- 类型检查（swiftc -typecheck，macOS SDK）：LedgerAPI.swift + KpiRecorder.swift（纯 Foundation）通过
- 完整 xcodebuild（iOS Simulator）+ 冒烟（收发/计划区/创意箱/待处理）：**待 Xcode 环境**
