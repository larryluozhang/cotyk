# 版本记录

## 1.1.35 (2026-12-27)
- **清理 Kimi Mobile 旧名残留（统一 COTYK）**：Windows 安装包开始菜单分组 `menuGroup` 由 `Kimi Mobile` 改为 `COTYK`；WS `client_id` 改为 `cotyk-desktop`（桥端不依赖该值）；`config.properties` 注释头改为 `COTYK desktop`。
- **桌面运行数据目录统一收口 `~/.cotyk`**：`AppLog` 日志（`app.log`）、单实例锁（`app.lock`）、更新脚本日志（`update.log`）与 Windows 接力更新 bat 日志从遗留的 `~/.kimi-mobile/` 迁至 `~/.cotyk/`（配置此前已在 `~/.cotyk`，旧配置迁移逻辑保持不变）。`AppUpdater` 对远古 `/Applications/Kimi Mobile.app` 的残留清理兜底保留。
- **发版脚本仓名收口**：`pre-release.sh` / `release-upload.sh` 中的旧仓别名 `larryluozhang/kimi-mobile` 统一改为 `larryluozhang/cotyk`（GitHub 301 别名不再出现在新下载 URL 中）。
- 版本 `1.1.34` → `1.1.35`，零颜色/渐变/字号/材质令牌改动（§10 检查通过）。

# 版本记录

## 1.1.34 (2026-12-27)
- **修复崩溃弹窗「Reading a state that was created after the snapshot was taken」（FIX-SNAPSHOT-THREADING）**：侧栏刷新把「抓取 + 发布」整段包在 `withContext(Dispatchers.IO)` 里，多台主机并发在 IO 线程排序 `SnapshotStateList` 并在后台 `Snapshot.withMutableSnapshot` 提交，与 AWT/EDT 上的重组抢同一份快照（`~/.kimi-mobile/app.log` 里先出现 `ConcurrentModificationException` / `IndexOutOfBoundsException` / `SnapshotApplyConflictException`，最后是 `IllegalStateException` 弹窗，点确定后应用退出）。现在**网络留在 IO、Compose 状态只在 UI 线程读写**：`loadSidebar` 的退避判定/单机结果回写/`publishSidebar` 各自 `withContext(Dispatchers.Main)`，`fetchProfileSidebar` 收敛成纯 IO 函数（旧数据由调用方在 UI 线程取好传入），`reconcileSessions` 去掉后台可变快照提交，`AppUpdater.dispatch` 改 `SwingUtilities.invokeLater`。
- **同类隐患一并收口**：`AppState.server()` 改为纯函数（不再顺手写 `serverUrlError`；横幅改用新增的 `serverUrlDiagnostic()` 在组合期现算），`loadHistoryPage` 的 wire 兜底与状态回写改回 EDT；进会话并发拉取、审批/问答提交、分叉/压缩/改名/中断/发送/图片上传、归档管理、会话搜索、模型列表、联邦设置等 20 余处 `withContext(Dispatchers.IO)` 里的状态读写全部提到 UI 线程。
- **测试**：新增 `SnapshotThreadingTest` 5 用例（禁止后台可变快照提交 / 更新器回调投 EDT / 侧栏状态只走 Main 且抓取留 IO / `server()` 不写状态 / 在已提交快照里读后创建状态必抛该异常），`./gradlew check` 636 用例全绿（含 `verifyBrandAssets`）。零颜色/渐变/表面层级令牌改动。

## 1.1.33 (2026-12-26)
- **`/compact` 异步真实终态与上下文 token 实时推送（COMPACT-P0，依赖桥 ≥1.7.23）**：`/compact` 改为异步受理（`async: true` 立即返回 `operationId`），按 `operationId` 跟踪 WS `operation.updated` 终态（`succeeded` 才提示成功并刷新历史；`failed`/`cancelled`/`unknown` 如实展示服务端 `error.message`；240s 未终结自动走 `GET /api/v1/sessions/{sid}/operations/{id}` REST 对账兜底），不再凭 HTTP 200 或历史条数判成功。`40990` 转后台继续跟踪不报假失败；`40910`/`40911`/`40912`/`40913`/`40991`/`40992` 按业务码精确提示（空历史不再假成功，SDK 会话如实提示不支持）。
- **上下文 token 实时更新**：接入新 `context.usage`（`usedTokens`/`maxTokens` 为 null 时不清零已有显示）与 `session.status` op，同时保留原 `meta.merge` 解析路径兼容旧桥。桌面版本由未发布的 1.1.31/1.1.32 顺延至 `1.1.33`，三端桌面（macOS/Windows）同步升级。
- **视觉与测试**：新增 `CompactOperationTest.kt` 8 用例、更新 `CompactTimeoutTest.kt`；零颜色/渐变/表面层级令牌改动（§10 检查通过）。
- **预算耗尽阻塞任务支持在界面手动重派（BUDGET-AMENDMENT）**：账本 v0.12.14 起对 `attempts_exhausted` / `dispatch_budget_exhausted` / `reworks_exhausted` 类阻塞强制要求 `budget_amendment=true` 且追加理由 ≥10 字，旧客户端重派弹窗只传 `action`/`note` 导致 409 无法重派。现重派弹窗识别预算耗尽原因，展示说明并提供必填「预算追加理由」（<10 字禁用确认钮），随请求发送 `budget_amendment` / `amend_reason`；普通阻塞/接管行为不变。
- **对话消息顺序兜底（FIX-HOOK-RESULT-USER-ECHO）**：`Api.stripHookResultPrefix` 在 turns 与 canonical `/messages` 两条读径剥离开头的 `<hook_result>…</hook_result>`（配合桥 ≥1.7.16），避免旧桥/原生透传时 hook 注入包裹用户 prompt 导致本地回显无法确认、滞留列表尾部。
- **测试**：`LedgerApiTest` +1（预算追加字段透传与普通阻塞隔离）、`LedgerUiTest` +1（预算理由必填与提交）、`ActiveSystemPromptTest` +1（hook 前缀剥离与回显确认排序）；定向测试通过。

## 1.1.30 (2026-12-20)
- **新建会话选择器弹窗可滚动**：选主机 → 选工作区（或主机列表）过长时，`AlertDialog` 内容区限高 `dialogTextMaxHeight(0.65f, 460.dp)` 并启用 `verticalScroll(rememberScrollState())`——长列表可滚轮/拖动滚动，后面的工作区不再被截断看不到。
- **子代理历史回补（FEAT-DESKTOP-SUBAGENT-HISTORY）**：切换/打开会话时在订阅 WS 的同时并发回补历史子代理——优先使用桥会话子代理列表端点（若提供），否则从主会话原始 `turns`（旧桥回退 canonical `/messages`）与本地 `WireHistory` 中识别 `Agent` / `Task` / `collabAgentToolCall` / `subAgentActivity` 工具调用，提取 `agentId` / `receiver_thread_id(s)` / `agent_thread_id` / `agentsStates` 与 `description` / `subagent_type`，并通过 `GET /agents/{aid}/turns` 的 `meta` 校验 Running / Finished / 用量（40404 保持既有优雅空态）。解析器内聚于 `SubagentModels.kt`，新增 `SubagentDiskCache`（`~/.cotyk/subagents/`，仅元数据），App 重启后重进会话立即恢复卡片；回补与实时 WS 按 `agentId` 幂等合并（实时状态优先，`Finished`/`Failed` 不回退 `Running`），切会话按 `profileId:sessionId` 丢弃慢回调防串台。
- **可发现的常驻子代理入口**：当前会话存在子代理时，在对话页模式栏下方显示紧凑摘要条 `子代理 · N 运行中 / 共 M 个 ›`（无子代理不渲染、不占空间）；点击或 Enter/Space 展开/收起卡片列表并滚动定位到消息流子代理锚点，展开态与流内列表互斥防重复；卡片与摘要条复用既有 `StatusDot` / `CotykTypography` / `focusRing` 令牌，状态切换零位移。
- **失败原因可见**：`WsClient` 解析旧协议 `turn.upsert`（`state=failed`）、`llm.failed` 与新协议 `turn.ended`（`outcome=failed`）、`llm.failed`、`turns.failed` 及 `subagent.failed` 的 `error`（兼容字符串与 `{message, code}` 对象）；`ErrorBanner` 在对话流内联与顶部错误区展示明确失败摘要，`SubagentRun` 新增 `Failed` 态展示红色状态点 + 失败原因，不再无声停止。
- **测试与视觉核验**：新增 `SubagentHistoryTest` 9 用例（Claude 同步/异步 Agent、Codex collabAgentToolCall、canonical 无 tool_name 兜底、wire.jsonl 配对、幂等合并防回退、模拟重启磁盘恢复 + 40404 空态、跨会话慢回调丢弃、meta 探测）；扩展 `WsMappingTest`（+4 用例）、`SubagentStage2UiTest`（+2 用例）、`SubagentStage2RenderTest`（摘要条/失败卡片/错误条截图与令牌像素校验）；`./gradlew check` 全绿（含 `verifyBrandAssets`）。

## 1.1.28 (2026-12-19)
- **新建工作区入口更醒目**：①「新建到 → 选主机 → 工作区」对话框里「＋ 新建工作区（输入主机目录）…」从列表末尾挪到最上面（强调色，min 40.dp）；② 侧栏「新建到」指示器旁新增直达按钮「＋ 工作区」：对当前「新建到」主机弹「新建工作区」对话框，输入主机目录绝对路径 → `POST /api/v1/workspaces` 登记 → 设为新建目标。依赖桥 ≥1.7.10（`POST /api/v1/workspaces`）。
- **对话内子代理工作状态卡片**：消费 Stage 1 `WsClient.onSubagentEvent`，在主对话流 `frames` 之后新增独立「子代理」section（只走 WS 不落主 messages jsonl，`turn.upsert` 结束 `refreshHistory` / `frames.clear()` 不清空当轮卡片）。卡片对齐 `ToolActivityRow` 几何（宽上限 560.dp、水平 padding 32.dp、`SurfaceRaised` + `ShapeSm`）：运行中 `StatusInfo` 呼吸圆点 + 「子代理 · {subagentType} 工作中」，已完成 `StatusSuccess` 圆点 + 「子代理 · {subagentType} 已完成 ✓」+ `InteractionAccent`「查看过程 ›」；右侧 `numeric` 字阶实时显示 `↑{input} ↓{output} tokens`（无 token 维度时回落上下文占用）；固定右侧操作槽宽度保证状态切换零位移；整行支持点击与 Enter/Space 键盘激活，带 `contentDescription` 与 `focusRing`。
- **只读子代理过程面板**：点击卡片弹出同窗口居中 `Popup`（`focusable=true, dismissOnBackPress=true, dismissOnClickOutside=true` + 半透明遮罩 + `SurfaceOverlay` + `ShapeLg` + `dialogShadow()`，宽 `min(720.dp, 窗口宽*0.85)`、高 `min(560.dp, 窗口高*0.8)`），标题栏 `panelTitle`「子代理过程 · {subagentType}」+ `TextTertiary` `agentId` + 「只读」徽标 + 关闭按钮；有 `meta.description` 时展示任务描述。内容区复用 `MessageBubble`（user/assistant/thinking）与 `ToolActivityRow`（tool_call 名称/摘要/完成态），纯只读无输入/重试/steer/cancel；支持顶部「加载更早」（`hasMore` + `beforeOrdinal=oldestOrdinal` 前插并保持滚动位置不跳）、加载中 / 40404 空态（「子代理尚未产出可读取的转录」）/ 失败重试；Running 期间每 2.5s 静默刷新最新页（仅底部附近跟随滚动），Finished 或关闭即停；Esc / 点击遮罩 / 关闭按钮退出。
- **会话级状态隔离**：`AppState.subagents`（`SubagentSessionStore`）按 `sessionKey = "$profileId:$sessionId"` 维护子代理状态；切会话自动激活目标 key 并关闭旧面板，WS `onSubagentEvent` 双重校验 `activeSessionId/activeProfileId` 与 `sessionKey`，迟到回调直接丢弃防串台。
- **测试与视觉核验**：新增 `SubagentStage2UiTest` 7 用例（运行→完成切换、点击/Enter/Space 打开、关闭按钮/遮罩/Esc 关闭、40404 空态、失败重试 + `beforeOrdinal` 加载更早、防串台与驻留可查、`refreshLatest` 归并）与 `SubagentStage2RenderTest` 离屏渲染截图（`build/reports/subagent-ui/subagent-card-and-panel.png`、`subagent-cards.png`）；全部复用现有 `Theme.kt`/`CotykTypography` 令牌，无新增色值、无 `copy(alpha=)`、无渐变、无三层卡片嵌套。

## 1.1.26 (2026-12-17)
- **多主机侧栏刷新故障隔离**：旧 `loadSidebar` 一轮 `awaitAll` 等最慢主机（beelink 离线 4×30s 超时 ≈121s，6 主机 `limitedParallelism(3)` 分 2 波最坏 ~240s）且失败主机的会话被 `reconcileSessions` 删光。改为**每主机独立拉取 + 先完成先发布**（任一台回来即合并全部主机快照上屏，不等 `awaitAll`）；单请求超时 30s→**8s**（仅列表端点 `listSessions/listWorkspaces/listArchivedSessions/getMeta` 新增 `timeoutMs` 参数，聊天长接口不动）、单主机本轮总预算 **12s**（`withTimeoutOrNull`）、主机并发度 **8**（全并行取消分波）
- **失败保留旧快照 + 过期标注**：`HostSidebarSnapshot` 进程内保存每台主机上次成功数据（sessions/workspaces/archived/serverType/fetchedAtMs），失败时 `isStale=true` 保留旧会话（不消失、标 `staleProfiles`）；侧栏行透明度 0.65、状态显示「离线」且 busy 呼吸绿点降为静态灰点（防把旧数据的「运行中」当真）、行内标注「离线 · 数据截至 HH:mm」；横幅改按主机分组「主机名：离线/认证失效（原因）」（`sidebarErrorText`）
- **退避 + 失败分层**（`SidebarBackoff`/`HostFailureKind`）：瞬断（超时/5xx/连接拒绝）按 **2s→4s→8s→16s→32s→60s 封顶、±25% 抖动** 退避，到达 `nextRetryAt` 前本轮跳过该主机不发请求；`sessions` 成功即清零；**401/403/URL 缺失 → BLOCKED**：不进退避、停止自动轮询，等用户手动刷新（侧栏刷新按钮 / 已归档恢复传 `manual=true` 清 blocked 与退避后立即重试）；当前主机 401 仍触发 `onAuthFailure`
- **窗口焦点唤醒**：桌面窗口重新获得焦点（`LocalWindowInfo.isWindowFocused` false→true 边沿，5s 防抖）立即 `loadSidebar(manual=true, silent=true)`——无视退避与 authBlocked 逼退避/过期主机马上重试（对齐 T3 的 wakeup/network-changed 打断退避），切回 app 或睡醒恢复不再等 60s 退避
- **测试**：新增 `SidebarSnapshotMergeTest` 8 用例（合并排序/失败保留旧快照标 stale/fetchedAt 不变/主机移除清会话/成功后失败保留最后成功数据/401·403·URL缺失 BLOCKED 与超时·502 TRANSIENT 分类/退避阶梯+抖动/错误横幅按主机且仅含过期主机/已归档合并）；全量 572 用例绿

### FIX-ACTIVE-SYSTEM：对话目录忙/闲回归根治（owner 2026-12-16 报障）
- FIX-ACTIVE-SYSTEM 对话目录忙/闲回归根治：kimi 原生服务把后台任务回调通知（`<notification id="task:bash-…:failed" …>`）作为会话 `active` prompt 下发时，客户端 `promptText()` 按幻影文本规则把它滤成空串 → `active=null` → 对话页轮询误判「busy 消失」清掉「工作中」并再戳一次整表刷新（app.log 实证：`prompts?status=queued code=200 body=951B` 紧接着 `RECONCILE … active=null` + `轮询发现 busy 消失`，同刻 WS `reset 快照 phase=running`）
- 解析层：`Api.parsePromptQueue(data)` 抽成纯函数——**active 对象存在即忙**，文本全为系统注入时产出 `QueuedPrompt(system=true)`，绝不返回 null；`queued[]` 幻影纯文本条目仍跳过不显示（旧行为不变）
- 调和层：`reconcileHistory` 的 system active 仍计 `sessionBusy=true`（不标未送达），但不参与回显文本匹配、不重建「执行中」用户气泡（幻影文本不显示成用户消息）
- 同步层：新增 `AppState.setSessionBusy(sessionId, busy)`——对话页 busy 轮询（服务端 prompts 快照）与 WS `onWorkChanged`/`onPhase`/`onTurnState` 实时状态直接写回侧栏 `SessionItem.busy`，不再等被慢主机拖住的整表 `loadSidebar`（beelink:kimi 100.93.61.49:9102 离线、单主机 4×30s 超时 → 整表刷新约 121s 才落地，期间侧栏徽标与对话页相反；空闲刷新档为 300s 时最长滞后 ~7 分钟）
- 测试：`ActiveSystemPromptTest` 7 用例（native 通知 active 判忙 system=true / system-reminder与cron-fire 同判忙 / 普通用户 active 原样透传 / active=null 才空闲 / 空 active 对象按忙 / queued 幻影不显示 / reconcileHistory 遇 system active 计忙且不建执行中气泡不标未送达）

### E2-B3：桌面配置中心按后端裁剪字段（owner 2026-12-12 立项）
- 桌面配置中心按后端裁剪字段（B3，owner 2026-12-12 立项；实证：选 mac:kimi 配置中心出现 codex 专有项——模型下拉只有 auto:codex、提示「该值不在可用清单」、沙箱/审批/上下文窗口全显未设置）：
- `FederationApi.editableFieldsFor(backend)` 取代常量 `editableFields`：codex 全量（model/model_provider/sandbox_mode/approval_policy/model_context_window，防回归锚点 `codexEditableFields()`）；kimi 与 claude 只保留 model/model_provider，codex 专有键一律不渲染为可编辑字段（进脱敏只读 nested）
- claude 的 model_provider 只读展示（`readOnlyFieldsFor`）；`visibleFieldsFor` 去重（editable+readOnly 并集）防 model_provider 重复渲染；字段标签表 `configLabels(backend)` 按后端分组，claude/kimi 不再硬套 codex 通用表
- 空模型清单不再假警告：`modelOptions` 清单空时不把当前值当「自定义项」、`modelWarning` 清单空时返回 null，UI 改显示中性提示「该主机的模型清单暂不可用」——根治「该值不在可用清单」的误导警告
- CLI backend 区块下新增一行说明「由主机档案名决定（host:backend），不可单独修改」，讲清来源、杜绝用户误以为可独立配置
- `saveCliConfig` 保存白名单改用 `editableFieldsFor(backend)` 前置校验：kimi/claude 越界（沙箱/审批/上下文窗口）本地直接拒绝、不发请求
- 实测脚本 `scripts/verify-federation-field-matrix.py`（task 748f2943e677）：对 9100(claude)/9102(kimi) 双桥实调 /models、/cli-config，代入客户端决策逻辑输出「字段 x 后端 -> 渲染决策」对照表，不可达端点/不支持字段标 N/A 不报错
- 测试：`CliConfigBackendTest` 增 8 用例（三后端字段集合差异 / codex 字段集合与改动前完全一致防回归 / claude provider 只读 / kimi load 只收可见字段 / 越界本地拒写不发请求 / kimi save 白名单 / 空清单不假警告）

## 1.1.25 (2026-12-14)
- `/compact` 超时误报根治：`MiniHttp readUntil` 由 O(n²) 改为增量环形窗口（仍逐字节读取，只消费到分隔符，不吞响应体）；compact 超时 30s → 180s（`Api.COMPACT_TIMEOUT_MS` 常量，调用点不硬编码）；超时后重拉一次历史，若已压缩（消息数明显下降）按成功处理，不再报假失败。测试 `CompactTimeoutTest` 2 用例覆盖「超时但实际成功」与「重拉未缩短仍失败」。
- `/compact` 进行中状态回显：复用既有 busy/工作中 状态条，显示「压缩中…」，`/compact` 协程置位、`finally` 复位，不另造 UI。

## 1.1.24 (2026-12-07)
- MSI 升级表配置核查（owner 2026-12-05 立项；背景：用户反馈 Windows 点更新无法替换/无法安装；按门禁范围只动打包配置 build.gradle.kts）：核查确认 MSI major upgrade 链完好——`upgradeUuid = C1DFF16D-D7E2-4598-9556-E7ACE97E0EC5` 为固定字面量（jpackage 生成固定 UpgradeCode 并传 `--win-upgrade-uuid`，其 WiX 模板带 MajorUpgrade：同版本重装幂等、跨版本清旧、同用户静默升版无需先卸载，故 upgrade table 侧无需补 RemoveOldVersions）；ProductVersion 仍由顶部 `version` 经 pkgVer 单一来源联动，发版必须递增否则 MajorUpgrade 不触发替换（"点了更新装不上"的另一实证路径）。决策：显式保留 perMachine——新增 `windows { perUserInstall = false }`，perUser（装 %LOCALAPPDATA%）虽免 UAC，但存量用户是 perMachine 安装（C:\Program Files\COTYK），MSI major upgrade 不跨 per-user/per-machine 安装上下文，切换会留旧残装 + 双副本并存；UAC 由 AppUpdater 接力的 `msiexec /passive` 吸收（另一单）。验证方式（同时写入 gradle 注释作为改动守卫）：Windows 主机 `gradlew.bat packageMsi` 构建成功后，用 PowerShell 读 MSI 属性表核对 ProductVersion 与 `version` 一致（步骤见 docs/WINDOWS-MSI-RUNBOOK.md 既有章节，本次未改该文件）；**同版本重装幂等 / 跨版本清旧 / 升级全链路（含一次 UAC）三项需 owner 在 Windows 实机执行**——构建机 jpackage 不跨平台无法产 MSI，本地无法实证，已标记人工验收项
- 品牌资产校验根治（owner 2026-12-05 立项）：基线 `verifyBrandAssets` 恒红（实证 17 项 STALE + 4 项 MISSING）——①按文件字节 SHA-256 比对，PNG 编码输出随 Pillow/zlib 版本漂移，像素逐字节一致仍判 STALE；②把 `build/generated/brand/tray/` 不入库产物也算进校验，干净检出必 MISSING；③校验任务声明了 outputs，Gradle 判 UP-TO-DATE 直接跳过；④只挂 `check`，打包不带校验。修：脚本改**像素级比对**（1024 主尺寸须完全一致，重采样尺寸容差 8；ico 逐帧、icns 取最大尺寸解码比对），tray 改 generate-only，无 iconutil 的平台跳过 icns 不误红；gradle 去掉 verify 的 outputs 保证每次实跑，并挂入 `packageImage`——资源层 `icon.png` 与打包层 icns/ico 任一与 brand/ 单源不一致，msi/exe/dmg 构建即失败
- Windows 接力 bat 代码页加固：脚本正文改纯 ASCII（cmd 按 GBK 等系统代码页逐行解析批处理，UTF-8 中文多字节可能吞掉紧随的引号/括号破坏 `if (...)` 配对）；bat 按 JVM 平台编码（`sun.jnu.encoding`，中文 Windows=GBK）落盘，中文用户名下 `%TEMP%` 路径不再乱码导致 msiexec 找不到包；命令序列（等进程 → `msiexec /i /passive /norestart` → 重启）与失败分支不变
- 测试：`BrandAssetsVerifyTest` 4 用例（仓内现状绿 / 资源层塞回旧 K 气泡被点名 STALE / 打包层 ico 被打回 / 缺生成物报 MISSING，经 `verify --root` 在临时副本上篡改不污染仓库）；`AppUpdaterWindowsRelayTest` 增 3 用例（正文纯 ASCII / 中文路径 GBK 落盘回读原样 / 非 Windows 回落 UTF-8），共 13 用例
- 桌面模型选择器按后端过滤（owner 2026-12-02 立项；实证：mac:kimi 对话模型下拉显示 claude:auto:cc-main，选中 HTTP502——kimi 原生服务拒绝，模型不在 config.toml）：根因为 `Api.fetchModelPool` 解析 /model-pool 的 models[] 时 ModelItem.provider 硬编码空串丢弃 backend，选择器把全 realm 模型（kimi/codex/claude 混合）无差别显示
- `Api.fetchModelPool` 解析 backend：优先读 models[].backend（服务端 model-pool-backend-field-01 已补字段），无则回落 model_key `:` 前段（形状校验：末段须等于 model_id，自由键不采），仍无则空串（旧账本兼容，不误伤旧服务端）
- 选择器按后端过滤（MainScreen/ModeBar 模型选择 UI）：只显示 backend == 当前对话 profile 后端的模型 + 无 backend 条目；profile 后端解析与 cli-config-ux 同口径（`FederationApi.resolveBackend`：route/name 取 `:` 后段，无 `:` 按 type 兜底）
- 兜底：当前会话已选模型不在过滤后清单内（历史对话选了别的后端的模型）→ 选择器显示「⚠ 当前值（自定义）」，菜单置顶「自定义（当前值）」项附警示（后端不匹配，发送可能被拒 502），不静默切换；池/桥条目全被滤时不回落 kimi 内置预设（预设显示即误导），按 CLI 默认可用态处理
- 测试：`ModelBackendFilterTest` 9 用例（backend 字段解析/model_key 回落与形状校验/backend 字段优先/缺字段容忍；profile 后端解析同口径；kimi 只见 kimi+无 backend 条目、auto:cc-main 被滤；claude 对称；未知后端只留无归属条目；兜底警示与三态不误报；loadModelList 集成过滤生效）
- 模型池适用范围 routable_scope 过滤（model-pool-routable-scope-01，owner 2026-12-07 实测事故衍生：原生会话选中 gateway-only 池别名 `auto:*` 不生效）：桌面端模型选择器按会话来源过滤，避免用户选到不会生效的模型
- `Api.ModelItem` 新增 `routableScope`（gateway/native/both，常量 `ROUTABLE_SCOPES`/`ROUTABLE_SCOPE_*`）：`fetchModelPool` 解析 `models[].routable_scope`，经 `Api.routableScopeOf` 归一（大小写/空白容忍，只认三值）——缺字段（旧账本）、空值、非法值一律回落 `both`（=不过滤，不误伤旧服务端）；桥 `GET /api/v1/models` 回落路径无该字段，走同一缺省
- 会话来源 `origin` 落到 `SessionItem.origin`（解析 `GET /api/v1/sessions` 列表项 `origin` 字段：bridge=桥/SDK 自建，native=原生 CLI 存量）；本地搜索命中行复用已知会话的 origin，未知留空（不过滤）
- `ModeBar` 选择器（MainScreen 会话内模式栏，数据源 `state.modelItems` → `visibleModelItems`）新增 `routableScopeFilterForOrigin` + `filterModelsForRoutableScope`：当前会话 `origin=="native"` 时滤掉 `routable_scope=="gateway"` 条目，`origin=="bridge"` 时滤掉 `"native"` 条目，其余（含 origin 未知）不过滤；both 与无归属条目两态都保留。过滤位于后端过滤之前，「自定义（当前值）」兜底与警示沿用既有 `customModelFallback`（`scopeNote` 追加不生效原因），不静默切换
- 新建会话/设置页档案默认模型列表（`SettingsScreen` 的 `state.modelItems`）不过滤：默认值面向后续会话，池条目一律可见
- 测试：`ModelRoutableScopeTest` 新增用例（routable_scope 三值解析/缺字段与非法值回落 both/桥回落路径缺省 both；origin→过滤口径映射含未知不过滤；native 会话滤 gateway 别名保留 both+native、bridge 会话滤 native 保留 gateway、未知 origin 不过滤；解析→过滤集成链路），`ModelBackendFilterTest` 补 scope 缺省断言
- CLI 配置面板 UX 根治（owner 2026-12-01 立项，两实证缺陷收口）：
- backend 下拉改只读自动跟随：删除可编辑下拉（原 `remember { … ?: "codex" }` 恒默认 codex、切主机不联动——x1:claude 也显示 codex），改从选中主机档案的 route/name 解析后端（取 `:` 后段：mac:codex→codex、x1:kimi→kimi；无 `:` 按档案 type 兜底），只读展示；切主机自动重解析并重载该后端的 cli-config 与模型清单（`FederationApi.resolveBackend`）
- 模型改下拉（原自由文本无校验，gpt-99-turbo 照存、CLI 运行时才发现）：选项=当前主机该后端经桥 `GET /api/v1/models` 拉取的可用清单（复用 `Api` 模型清单逻辑抽 `parseModelItems`，新增 `Api.listModelsForProfile`；proxy 档案经账本 bridge-proxy，鉴权与 FederationApi 同口径）；下拉不允手输；当前值不在清单内时显示为「自定义（当前值）」项并附黄色警告「该值不在可用清单，保存后 CLI 可能无法识别」，不静默接受；清单拉取失败降级为仅显示当前值+提示，不挡配置读写
- model_provider 联动校验：改下拉，选项=该后端 /models 的 provider 字段去重 ∪ CLI 已知 provider（codex→openai / claude→anthropic / kimi→kimi），当前自定义值前置保留；与 model 选择联动——所选 model 不属于所选 provider 时按清单 provider 归属出黄色警告（清单不含该模型时不误报）
- 保存仍走白名单 PATCH /api/v1/cli-config，下拉值即合法值；沙箱/审批下拉与密钥区不动
- 测试：`CliConfigBackendTest` 10 用例（backend 解析：name 冒号段/route 优先/无冒号 type 兜底/未知段回落 codex/null 档案；切主机联动重解析+重载；model 清单渲染/自定义值警告/空值；provider 去重∪已知/自定义前置；model-provider 不匹配警告与不误报；proxy 档案经 bridge-proxy 拉模型清单）

## 1.1.23 (2026-11-30)
- HOTFIX：proxy 档案（M4 代理主机，token 为空是设计常态）调用账本/桥代理时，空白 token 不再显式发送空 Bearer 头覆盖 LedgerAuth 注入链——根治 family 等代理档案全部 401「Token 无效或已过期」（X1 实证）；新增 authHeader 空白安全帮手统一 getData/postData/patchData/文件下载四处

## 1.1.22 (2026-11-30)
- 模型池策略三态（与安卓同语义，ChatGPT 评审 P1-3/P1-4 桌面段）：`fetchModelPool` 解析扩展 policy_mode/policy_version/grants（decision/enabled），旧账本不发新字段按「未配置=OPEN」宽限
- 模型选择器三态落地：OPEN/未配置→池清单+「跟随 CLI 默认」首项、池空回落桥 /models、两路皆空维持 CLI 默认可用态；ALLOWLIST→白名单（服务端 allow 视图）+CLI Default（仅 CLI 默认可解析——default_model 在池内时提供）；显式锁定（ALLOWLIST 零 enabled 授权）→选择器禁用+「模型池已锁定（白名单为空）」，不回落桥/内置预设；显式 Deny（grants decision=deny）模型任何态不显示
- MODEL_NOT_ALLOWED 处理保留 force 刷池+patchProfile 回池默认模型，错误提示新增 policy_mode 标注（白名单策略/开放策略/策略未知）
- 模型池缓存比对升级为 revision+policy_version 双因子（策略切换独立自增，不动池 revision，单看 revision 会漏刷）
- 测试：`ModelPolicyTest` 12 用例（policy 字段解析/旧负载兼容/三态判定矩阵/Deny 前缀剥离/OPEN 加载+Deny 过滤/未配置按 OPEN/空池回落桥/两路皆空不锁定/ALLOWLIST 白名单不回落/零 enabled 锁定/policy_version 递增必刷/force 绕过 revision 比对）；`Prefs.inboxUrlOverride` 测试注入点（与 LedgerAuth provider 同模式，生产恒 null）
- Windows 接力式静默更新（owner 2026-11-29 定稿）：「立即更新」不再只打开浏览器手动下载——MSI 经既有下载通道（镜像回退 + SHA-256 校验）落临时文件后，`AppUpdater.installWindowsAndRelaunch` 在 %TEMP% 生成唯一名 `cotyk-update-<pid>-<ts>.bat` 并脱离本进程启动，app 立即退出由脚本接力：tasklist 按 PID 轮询等 COTYK 退出 → `msiexec /i <pkg> /passive /norestart` → 重新启动 COTYK.exe；bat 日志追加 `~/.kimi-mobile/app.log`（[update-bat] 标签可溯）；msiexec 非零走失败分支仅记日志，不删旧安装（升级回滚交由 MSI 自身）；bat 全文 CRLF 行尾（cmd goto 标签解析要求），路径双引号包裹且 % ! " 元字符拒绝生成；UAC 仅在写 Program Files 时由 /passive 弹一次（免交互）。macOS DMG 路径零改动（原 installAndRelaunch 更名 installMacAndRelaunch，行为不变）
- cotyk:// 协议注册补全（2026-11-30 X1 实证 MSI 装后 HKCR\cotyk 仅 'URL Protocol' 空壳、缺 shell\open\command，深链无法唤起）：`packaging/windows/cotyk-deeplink.wxs` 经 `appResourcesRootDir` 挂接进 jpackage `--resource-dir`（compose 1.10.3 机制：目录文件原样拷入 resourceDir，WiX 构建自动拾取 .wxs 片段），MSI 安装期写 HKCU\Software\Classes\cotyk → URL Protocol + shell\open\command（`[INSTALLDIR]COTYK.exe "%1"`，免管理员，卸载随 MSI 移除）；应用内 `PairingDeepLink.registerWindows()` HKCU 运行时兜底保留不动；macOS 侧该资源目录不进 DMG 产物
- 测试：`AppUpdaterWindowsRelayTest` 10 用例（bat 命令序列/等待行回跳/失败分支不重启不删旧装/CRLF/路径空格引号/cmd 元字符拒绝/PID 插值/按 OS 扩展名）；`DeepLinkWxsTest` 6 用例（wxs 片段 ProgId/shell open command/卸载移除/gradle 挂接/运行时兜底保留静态断言）
- 设置页补「账本写操作 Token」输入框（对齐安卓）：高级设置账本区新增密码输入框（PasswordVisualTransformation 掩码显示已存值），保存走 `Prefs.setRegistryToken`——复用 cred-invariants 的 putCredential 守卫（空白不覆盖已存值）+ `Keychain.setVerified` 写 Keychain（ACCOUNT_REGISTRY_TOKEN），读回校验未过保留 Properties 兜底；写操作每次请求现读 `Prefs.registryToken()`，保存即时生效无需重启；字段旁注明用途（审批/计划/开启自动合并）与获取路径（服务端 data/dispatcher.token）
- cotyk:// 深链任意界面可触发入网：pendingPairingDeepLink 消费从 PairingPanel 上移到 App 级（MainScreen 的 `PairingDeepLinkDialog`）——任何页面收到深链弹配对确认对话框（短码 + 目标 realm/主机数/服务端地址，确认/取消），确认后走 enroll 流程并刷新主机清单；消费即清（pendingPairingDeepLink=null）防重复触发，配对面板打开时同样经此对话框（行为与手动粘贴一致）；`PairingEnrollment.ParsedCode` 扩展解析深链可选 realm/hosts 参数
- LedgerUiTest 3 个基线失败修复（dc57c28 弹窗改造回归）：① g15 拒绝对话框确认逻辑正反向修正——选「取消任务」后初始「确认拒绝」，首次点击置确认标记（并入 G15RejectDialog 状态，同步赋值立即重组）按钮翻转「确认取消任务」，再次点击才提交（原逻辑反向，dc57c28 前 AlertDialog slot 缓存使文案不切换恰好掩盖）；② 拒因输入从共享 input 改对话框局部 remember——共享态残留「太短」前缀污染拒因正文；③ 对话框打开期间面板级 LedgerFeedback 隐藏错误，拒绝失败只在对话框内出现一次（修双节点断言歧义）；④ OwnerInboxState.act 成功后不再立即 reload（reload 清 message 竞态吞掉「已批准/已放行」回执）；测试侧对齐 Compose Desktop 1.10.3 语义树（弹窗标题与背景卡片双节点用 useUnmergedTree 断言、二次确认文案 waitForIdle 后断言、拒因清空用 Backspace 替代不可用的 performTextClearance）
- 品牌资产单源化根治（2939661 资源层 icon.png 滞留旧 K 气泡事故）：新建 `brand/` 单源目录——主标 `brand/icon/cotyk_icon_clean.png`（1024 RGBA，与 ~/cotyk-brand Clean.iconset 同源）+ `brand/overrides/` 人工微调变体通道；`scripts/generate-brand-assets.py` 从单源生成全部派生（packaging/icon.iconset 全尺寸、icon.icns、icon.ico 7 帧、win_256.png、src/main/resources/icon.png 1024、tray 16/22/24/32），生成物同目录 GENERATED.txt 标记禁止手改
- Gradle 挂接：`generateBrandAssets` 生成、`verifyBrandAssets` 校验（生成物与单源重生成结果 SHA-256 逐一比对，不一致退出 1 并提示重跑生成），verify 挂入 `check` 供 CI 防漂移
- 资源层 icon.png 由旧 K 气泡（base1024 系）切换为 C 渐变玻璃主标：连接页/窗口/设置窗口/托盘（PendingNotifier 运行时 /icon.png）全部与打包层 icns/ico 同源
- packaging/icon.iconset 补齐 icon_1024x1024.png；win_256.png 由深底方图改为主标透明底 256 重采样（与 ico 256 帧一致）
- 消费点清单与派生链见 brand/README.md；本段只动构建/资源/脚本，未动 Kotlin 业务代码
- 凭据写入不变量收口（设计评审两宗罪根治）：所有凭据字段（device_token / 账本 inbox token / registry token / 桥 token）写入统一走 `Prefs.putCredential` 守卫——value 空白且现值非空即拒绝写入（保留现值）+ AppLog 告警 + 设置页一次性横幅（复用 authError 通道，不阻断）；空→空视为无操作。根治「manifest/配对刷新传空 token 清掉账本 token → 全主机 401」回归（`setLedgerConfig` 原缺 token 空白守卫，逐字段打地鼠收口为统一守卫）
- merge-not-replace：刷新/配对/manifest 批量路径对 local-owned 字段（device_token、inbox/bridge token、档案别名、UI 偏好）只增不删——`saveProfiles` 重写档案列表时空 token 不再清 Keychain 桥 token；`setDeviceInfo` 对端空值不覆盖既有非空身份字段。显式清除（用户解绑/吊销）走 `clearDevice`/`setProfileToken(id,"")` 专用路径，语义可审计
- Keychain 迁移事务化：新增 `Keychain.setVerified`（写入+读回比对一致才算成功），`deviceToken`/`ledgerToken`/`registryToken`/档案 token 四处迁移点全部改走——`security` CLI 在锁屏/无头场景可能「写假成功」（返回 0 但读不出），读回校验未过则保留 Properties 旧明文兜底、功能不中断 + AppLog 告警，杜绝「set 假成功→删旧文件→读不出→401」实证链
- 读路径兜底值优先：Keychain 不可写时最新凭据落 Properties 兜底，读路径（device/ledger/registry token）改为兜底值优先于 Keychain 旧值并即时回迁，避免旧值盖新值
- config.properties 落盘权限收紧 0600（含凭据兜底；非 POSIX 文件系统静默跳过）
- 测试：`CredentialGuardTest` 20 格参数化（4 凭据字段 × 5 刷新路径——任何凭据由有值变无值即失败；Keychain 假成功/不可写迁移不丢值；0600；显式清除放行；空→空不告警；非凭据字段不误伤）+ `KeychainTest` 补 5 个 `setVerified` 用例；测试任务 user.home 重定向 build/test-home 隔离真实配置
## Unreleased
- 配对档案双胞胎根治（②设计评审收口，当日实证「配对后主机列表出现一批重复主机」）：
- 身份键正典化：`urlHost`（剥端口，同 IP 9100/9101/9102 三桥互判同一台的根源）更名 `urlAuthority` 并保留非默认端口——direct 档案身份键 = 规范化 `host:port`（小写 host、去尾斜杠、默认端口 80/443 省略），proxy 档案身份键 = route；`Prefs.identityKeyOf`/`findByIdentityKey` 统一 upsert 匹配口径
- 跨形态收敛（M4 契约 proxy 优先）：配对/manifest 下发 proxy 档案时，同 identity（visible_hosts "host:backend" 对得上）的旧 direct 档案软删除入 `retired_profiles` 备份区（UI 不显示、`restoreRetiredProfile` 可整对撤销——恢复 direct 时顶替它的 proxy 再退役，不并存双胞胎）；同名不同 identity（两台同名设备真实存在）不自动清理，设置页一次性横幅提示用户选择
- 同身份复活：配对命中 retired 备份区同身份档案时恢复原档案（同 id，别名/排序延续）而非新建——软删除不等于身份释放，恢复配对不产新双胞胎
- 写盘原子化：config.properties 写入 tmp+rename（ATOMIC_MOVE 优先，降级 REPLACE_EXISTING）+ 进程内写锁 `Prefs.withProfilesLock`（配对/设置/manifest 三路共用，upsert/retire/restore 的「读-改-写」全程持锁，锁可重入）——并发双配对不产双胞胎、崩溃不留半写文件；`rawProfiles` 的 Keychain 迁移落盘改 merge-on-write（重读最新列表只抹迁走字段，不再整表回写覆盖并发写入）
- proxy 档案 token 恒空显式化（M4 契约：桥凭证由服务端持有转发，不出服务端；M4 前遗留 proxy 档案本地 token 属应清理残留，与 cred-invariants 的 putCredential 守卫互补——守卫拦「有值→无值」误清，此处是契约形态正典化）
- 测试：`ProfileIdentityTest` 13 用例（urlAuthority 端口/默认端口/非法 URL、identityKeyOf route 优先、同 host 三端口三桥 upsert 不串、重复配对照 id 原地更新、direct→proxy 收敛入 retired 可恢复、恢复整对撤销、retired 不作活动档案回落、同名异 identity 不自动删+报告、并发双配对不产双胞胎不留半写文件）；`CredentialGuardTest` 的 applyEnrollment 格按收敛语义更新（被顶替 direct 入 retired 可恢复、恢复后桥 token 完整）
- serverUrl() 模式感知（⑤空 url 回落根治）：档案 mode 一等化——proxy 档案（route 非空，M4 契约 url 为空是设计常态）经唯一规范构造函数 `LedgerProxy.bridgeProxyUrl(ledgerBase, route)` 生成账本 bridge-proxy 基址；direct 档案空 url → fail-fast 抛带档案名的诊断异常（`档案 '<name>' 缺少 url（direct 模式）`），消费方（E2e/Main/Gate/设置/联邦/配对）捕获后给可读提示，绝不静默回落 127.0.0.1（当日全主机 Connection refused 六连实证根因）；DEFAULT_SERVER 仅保留为全新安装初始默认档案写入值，不再作运行时兜底
- 门控状态机（门控卡死根治）：`connecting → ok | failed(reason)`——healthz 探测连续失败 6 次（≈30s）进 failed 终态：显示目标 URL + 失败原因 + 「重试」「打开设置」入口；URL 解析异常（含 direct 缺 url 的 fail-fast）直接进 failed 态显示诊断；保留 5s 轮询与通了自动进主界面；状态机循环抽成可测纯函数 `runGateLoop`（fake prober 驱动）
- AppUpdater 代理分类器：新增 `proxyFor(url)`——loopback / RFC1918 / link-local / CGNAT 100.64.0.0/10 / .local / MagicDNS *.ts.net / 内网短名 → Proxy.NO_PROXY 直连；公网（github 及镜像）→ 默认 ProxySelector（保留系统代理可用性）；latest.json 检查与 DMG 下载两处 openConnection 统一走它，根治 useSystemProxies 下 LAN/tailnet 下载被 ClashX 类系统代理劫持。部署注记：本分类器落地后 COTYK.cfg 的 nonProxyHosts JVM 临时参数可撤
- 测试：ServerUrlModeTest 8 用例（空 url × proxy/direct 两模式 + 显式 url 优先 + bridgeProxyUrl 规范构造）；AppUpdaterProxyTest 12 用例（proxyFor 分类器全谱：127.x/192.168/10.x/172.16/100.64-100.127/.local/.ts.net/内网短名/github 公网/边界与非法 URL）；GateStateMachineTest 6 用例（状态机迁移：成功/瞬断恢复/阈值进 failed/BadConfig 直通/终态停探/生产阈值常量）

## 1.1.21 (2026-11-29)
- 版本跳号说明：1.1.20 仅安卓发布（桌面端无 1.1.20 包），本版桌面直接 1.1.19→1.1.21 收口分叉，三端回归统一版本线

### 1.1.21 内容（承接「未发布」累积项）
- manifest 新契约消费：pairing manifest 的 visible_hosts 项支持 ADR-REALM-v1 M4 收口形态 `{route, name, proxy:true}`（不再下发桥长期 token），主机档案改经账本控制面 `bridge-proxy/{route}` 访问（`LedgerProxy` 解析/映射，proxy 档案 url/token 为空、route 非空，设置页标注「账本代理」）；旧服务端仍下发 `{url, token}` 直连档案时行为与现状一致（兼容不炸）
- manifest 新增 `ledger_url` 字段消费：配对落盘 prefs_inbox_url 优先取服务端下发值，缺省回退既有推导
- client token 存储升级 macOS Keychain：device token / 账本写 token（prefs_inbox_token）/ registry token（prefs_registry_token）/ 主机档案桥 token 全部改经 `security` CLI 入 login keychain（service com.cotyk.desktop），config.properties 不再明文落盘；读取时 Keychain miss 自动回退旧明文并即时迁移抹除；非 macOS 平台回退 Properties 旧行为不丢 token
- Prefs 迁移清理：host_profiles JSON 中的 token 字段读出即迁 Keychain 并从 JSON 抹除；prefs_device_token 等旧键迁移后删除
- 测试：LedgerProxyTest 13 用例（新契约 proxy 项解析/旧契约直连兼容/无效项拒绝/proxyUrl 拼接/档案映射）；KeychainTest 7 用例（内存后端注入，不触真实钥匙串）

## 1.1.19 (2026-11-29)
- 三端统一发版：macOS/Windows 桌面端侧栏折叠（sidebar-compact-01）——底部固定区折叠压缩、功能区管辖扩展、审批提醒独立、速记图标弹出
- 设备入网配对码客户端（ADR-DEVICE-ENROLLMENT-001）桌面端全量合入：cotyk:// 深链 + 短码粘贴 + 代发添加设备（设置页）
- 其余 main 累积修复：会话重命名 UI、打开的对话收不到外部 turn 回复根治（闲→忙对称检测）、Windows 图标与 mac 同源等 1.1.18 全部内容

## 1.1.18 (2026-11-28)
- 打开的对话收不到外部 turn 回复根治：轮询循环补「闲→忙」对称检测——CLI/cron/他端发起的 turn 无本地发送、native 会话又无 WS 事件，busy 永假按空闲间隔慢刷（owner 实证"回复看不到，切对话回来才有"）；轮询发现服务端 active/queued 即转忙回 15s 节奏（配套桥 f169734 /prompts 透传原生 active）
- 会话重命名 UI：列表右键/菜单「重命名」→ PATCH /sessions/{id}/title（标题首锁，CLI 自动改名不再跟随）；「恢复自动标题」解锁回落
- 设备配对入网（ADR-DEVICE-ENROLLMENT-001）：cotyk:// 深链 + 短码粘贴 + 代发添加设备（设置页）
- 修复 main 编译断裂：重命名功能调用 patchData 但帮手函数漏带（补 MiniHttp.patch 封装）
- Windows 图标补 icon.ico（此前仅 icns，Windows 构建回落默认图标与 mac 不一致）

## 1.1.17 (2026-11-26)
- REL-1.1.17 桌面正式发版：LazyColumn 虚拟化恢复（切换对话/滚动僵死根治——2762a3f 弃虚拟化全量重组根因，稳定 key+contentType 修复当年丢项 bug）；canonical 渲染过滤（think 折叠/工具原始 JSON 卡片化）；G15 审批卡「拒绝」按钮（理由对话框→/mr/reject，force 通道）；服务端版本联动（设置页版本行+兼容性横幅）；MessageListVirtualizationTest 前插断言修正

- 服务端版本联动（与 Android client-link 同款，逻辑对齐 kimi-mobile-app ServerVersion.kt）：设置页打开 / Owner Inbox 刷新时探测一次并缓存到本次会话——优先 GET {主机}/api/v1/server-info 的 server_version/min_client_version，回落 GET {账本}/api/v1/meta；两处都无版本字段 → 无显示零打扰（旧服务端行为与现状一致）
- 兼容性横幅（设置页顶部 + Inbox 列表上方）：服务端 min_client_version > 本客户端 → 提示到 GitHub 升级客户端；服务端 server_version < min_server_version(0.1.0) → 提示联系管理员升级；两条件同命中只出「客户端过旧」
- 设置页「关于」卡片新增服务端版本行（主机 server-info / meta 来源标注），无则隐藏
- ServerVersionTest 9 用例：版本比较（v 前缀/缺段/非数字段容错）/解析（data 根与 data.manifest 两承载）/manifest 优先/meta 回落/旧服务端 404 无横幅/两种横幅触发与优先级

## 1.1.14 (2026-11-21)
- CP-SLIM-1D2 设置页瘦身 v1 重做（范围同 CP-SLIM-1D，服务端已独立）：主机档案改只读——新增/编辑/删除/导入服务器入口全部移除（属服务端管理台 CP-WEB-01 职责），保留只读展示、当前主机切换与连接测试；模型路由/权限默认改服务端职责只读（服务端 CLI 配置 model / approval_policy 统一定义），不再本地逐主机编辑；桥目录移除「添加」本地建档按钮；服务端职责卡片统一加管理台维护提示 + 「打开管理台」跳转；鉴权错误条文案同步指向管理台
- 本地可编辑项收敛为：账本地址、registry token（桥目录）、自动更新；飞书通知（TODO 未接线）、计划区演示模式开关、空闲自动刷新档位随瘦身自设置页移除（对应 Prefs 键保留，行为退回默认值）；计划区演示横幅文案同步去掉设置页指引
- 语音区核验零残留：sherpa-onnx / 语音 Prefs 键 / 模型下载器 / 语音 UI 在本基线已不存在，全库 grep（含 build.gradle.kts 依赖）无命中，无 Native 依赖遗留，无需 TODO 清理项；导入解析器 ServerImport.kt 随导入入口一并拆除（全库无其他引用）
- FIX-AUTH-1D：桌面端账本写操作统一带 Bearer——Owner 在 App 批卡 401 根治。新拦截层 LedgerAuth 挂到 MiniHttp 唯一出入口：所有发往 prefs_inbox_url 的读写（Owner Inbox 批卡/驳回、任务动作、创意箱留档/分诊、计划区启动/定时/改派）按 (方法, URL) 实时注入 Authorization: Bearer <prefs_registry_token>；token 逐请求读取，设置页改动下一次请求即生效；空 token 写操作请求不发出，直接提示「账本写操作需要 registry token（设置页填写）」，不再裸透传服务端 401；读端点空 token 行为与旧版一致。覆盖回归见 LedgerAuthTest 端点矩阵

## 1.0.0 (2026-11-17) — 代际版：COTYK
- 品牌焕新：更名 **COTYK**（Agent Workspace，One Human. Many Agents.），渐变玻璃"C"图标全套
- UI 玻璃质感重设计：深靛底+青蓝紫渐变+磨砂卡片+胶囊按钮（三端统一设计令牌）
- 桌面端配置中心：主机档案图形化管理（连接测试）/模型路由/权限默认/调度/品牌关于页
- 桌面端：运行中会话刷新优化、实时注入按后端能力显隐、待处理重派修复
- 调度区/审批流全链路加固（归属校验、防误清、批量合并批组、计划审批）
## 未发布 (2026-11-17)
- 品牌切换 COTYK（口号 "One Human. Many Agents."，中文副标"人类主控的 AI Agent 协作工作台"）：窗口标题/托盘名/连接页/顶栏/设置页品牌区等用户可见文案改为 COTYK；packaging/icon.icns 更换为 CotykIcon
- 铁律保持：packageName/upgradeUuid/安装目录名不变（内部仍为 "Kimi Mobile"，避免 Windows 覆盖安装链断裂）；AppUpdater 的 APP_NAME/INSTALLED_APP 相应保留
- Windows 图标：packaging 下无 .ico 且本机无 ico 工具/PIL 不可用，暂保留现状（gradle windows 块未配置 iconFile），后续补 ico
- 仓库 GitHub 链接更新为 larryluozhang/cotyk（原 README 无徽章/克隆链接，无现存链接可改）

## 0.9.2 (2026-11-16)
- 会话列表可复制标题/会话 ID：桌面端右键菜单、Android 长按菜单新增「复制标题」「复制会话 ID」（唯一性标志，跨主机定位/报障用）

## 0.9.1 (2026-11-15)
- macOS 单实例守护：文件锁防止同时启动两个 app（此前可双开，配置/WS 状态互相打架）；第二个进程启动时唤起已有实例到前台并自行退出

## 0.9.0 (2026-11-14)
- 「🤖 调度任务」常驻区：占原已归档位，进行中圆点计数，点击只看调度会话（默认与个人会话隔离）；「已归档」收进功能区折叠（与 Android/iOS 0.9.0 同款）
- 待处理审批修复：批准走 mr_prefix（此前传 task_id 必 404）；证据拉取按 host_id 路由到正确主机

## 0.8.9 (2026-11-14)
- 待处理页动作层：审批条目就地批准（证据页[批准]按钮→账本执行合并）
- 阻塞条目[重派]/[取消]、失联条目[接管]

## 0.8.9 (2026-11-14)
- 侧边栏功能区可折叠：「功能区」开关一键收起/展开 新建到指示器/状态筛选/主机·工作区筛选，折叠状态持久化，列表纵向空间大幅释放（macOS/Android 同步）
- 修复检查更新「connect timed out」：GitHub 直连在当前网络下完全握手失败——清单检查与 DMG 下载均改为「直连 → ghfast.top → gh-proxy.com」三通道自动回退，清单超时放宽到 15s、下载读超时 60s；镜像下载的完整性由 SHA-256 校验保证

## 0.8.8 (2026-11-14)
- 「🤖 调度任务」统一汇总：跨主机合并为一个工作区（此前各桥分散）
- 默认隔离：调度会话只进调度区，不与个人对话混杂
- 新增「待处理」收件箱页（审批/阻塞/失联/超时聚合，严重度着色）

## 0.8.7 (2026-11-14)
- 版本对齐（服务端能力：🤖 调度任务工作区全端可见/待处理 inbox 聚合）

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
- 会话列表归档/删除管理：侧边栏会话条目右键菜单——「归档」（所有主机）；「删除」（仅桥主机，二次确认，转录文件保留可恢复）；新增「已归档」入口（已归档 + 已删除两个区块，桥主机条目可恢复；官方 kimi 主机仅归档不可恢复/删除）
- bridge：会话归档/删除/恢复全链路——session_meta 增 deleted 标志；列表过滤支持 deleted_only（archived/deleted 互斥出列表）；新增 POST /sessions/{id}:delete、:restore 端点（幂等，40404 会话不存在），codex 后端补齐 archived/deleted 过滤；Mac 与 146 已部署

## 0.8.3 (2026-11-10)
- 修复 macOS 自更新死循环：build.gradle.kts 的 version（app 自报版本来源）未随发布更新，更新到 0.8.3 后仍自报 0.8.2 反复提示更新；安装脚本任一步失败时弹系统对话框并保留安装包（此前静默失败且删除安装包）
- 审批/问答卡片改为浮层：覆盖在消息区底部悬浮（带阴影，卡片内容限高可滚），不再行内挤压对话——审批时可回看上下文做决策（与 Android/iOS 弹窗交互一致）
- 权限档提示：计划模式开启时权限按钮标注「（计划接管）」——bridge 会将计划模式直接映射为 Claude plan 档，权限选择（含常规自动）不生效，此前无任何提示易误认为映射错误（三端同步）
- 主机/工作区筛选改为级联：指定主机后工作区菜单只列该主机的工作区（标签不再带主机前缀），切换主机时自动重置属于别机的工作区筛选，杜绝"主机A + 工作区B"的空结果冲突（Android/macOS/iOS 三端同步）
- 进入/切换会话提速：WS 订阅先行建立；getMessages/排队列表/会话 profile 并发拉取（此前 6 个请求串行累加 1-3s）；meta/usage 后台补齐；模型列表加 10 分钟 TTL 缓存；历史消息仅末屏 20 条同步解析 markdown，更早消息异步解析——长会话首帧不再整页解析卡顿，打开仍落在最底部
- 修复审批/问答卡片选项单选失控：选项选择状态从 id 比较改为下标跟踪，服务端/桥不给选项 id（全空串）时不再"选中一个全亮"；审批卡片正文（摘要/计划/选项/附言）限高可滚动，批准/拒绝按钮始终可达
- 修复 macOS 表格显示不全：①assistant 气泡宽度上限从固定 560dp 改为跟随窗口 85%，放大窗口可见更多列；②表格单元格启用字符级折行（LineBreak.Simple），长英文单词/路径无空格处分词失败不再裁掉右侧；③放开库默认 tableMaxWidth=600dp 的二次压窄
- 修复 token 含换行/空白导致「加载失败：Unexpected char 0x0a in Authorization value」：统一 Prefs.sanitizeToken 去除 token 内所有空白字符（trim 只去首尾，从卡片/终端复制常把换行带进中段）；覆盖 Prefs.token() 读取、设置页保存、ServerImport 导入全链路

## 0.8.2 (2026-11-08)
- 隐私清理：默认主机档案改为中性占位（127.0.0.1 + 我的服务器），不再内置内网地址/主机名
- 修复 Windows 端 Tailscale 误报：门控页不再用 macOS 专属 open -a 判断，改为按系统检测 tailscaled 进程/服务；已运行时不再提示"未找到 Tailscale"

## 0.8.1 (2026-11-08)
- 修复统一控制台逻辑：去掉冗余的 CLI 类型筛选；新增跨主机工作区筛选器；顶部改为显式「新建到：主机 / 工作区」指示器，点选可改；新会话创建始终使用显式目标，不再跟随最近打开的会话

## 0.8.0 (2026-11-07)
- 新增统一会话控制台：聚合所有已配置主机/后端的会话为单一列表，按 等待处理 > 运行中 > 空闲 与最近活跃排序；每项显示主机、workspace、状态徽标；支持状态/主机/CLI 类型筛选；点选任一会话自动激活对应主机，无需手动切 profile
- 历史搜索升级为跨主机：逐主机 POST /api/v1/search 合并去重，空结果时沿用本地回退（最近 25 个聚合会话标题+正文）
- 等待处理横幅改为跨主机聚合计数，点击直达最近 pending 会话并自动激活对应主机

## 0.7.9 (2026-11-07)
- 新增历史对话快速搜索：侧边栏搜索框支持按标题/内容检索，600ms 防抖、可取消；优先服务端 POST /api/v1/search，空结果/失败时回退到最近 25 个会话的本地标题+消息正文搜索（3 路并发、命中片段截取）；结果点击直达会话，清空恢复列表
- 回退搜索支持新查询取消旧查询，避免旧结果覆盖新输入

## 0.7.8 (2026-11-04)
- 修复表格长内容被截断：markdown 渲染库（mikepenz 0.45.0/0.46.0）表格单元格默认 maxLines=1+Ellipsis，长文本一律显示为省略号；覆写 table 组件放开行数限制改为自动换行显示完整内容，超宽表格沿用库的横向滚动兜底；新增长表格离屏渲染回归用例（MdRenderTest.bubbleRendersLongTable）
- 首个 Windows 版：Compose 桌面工程新增 MSI/EXE 打包（windows 块：packageVersion/upgradeUuid/menuGroup），在 Windows 主机上构建安装包

## 0.7.7 (2026-10-19)
- 新增实时注入（Steering）：busy 时发送按钮旁「实时注入」与排队气泡右键「立即注入当前轮」；先正常入队再取 prompt_id 调 POST /prompts:steer，注入当前 turn 影响后续决策（非 abort）；QueuedPrompt 增 prompt_id 解析；不支持的后端回退提示并保留排队
- 权限/计划模式联动提示：选「完全放权（危险）」时若该会话计划模式开启，额外弹「计划模式与完全放权」对话框（同时关闭并放权 / 仅开启放权（保持计划模式） / 取消）；计划模式关闭时原有警告不变
- app.log 滚动截断：写入超过 20 MiB 时先移为 app.log.1（只留一个备份）再开新文件，解决日志无上限增长（此前已达 800MB+）

## 0.7.6 (2026-10-14)
- 审批/问答提醒三层体系：①侧边栏会话角标「待审批/待回答」（读列表项 pending_interaction）②全局横幅（任何页面顶部，点击直达最近 pending 会话）③系统级通知（PendingNotifier：AWT SystemTray 气泡（macOS/Windows 通用）+ macOS Dock 弹跳与角标（反射 com.apple.eawt，Windows 静默跳过）+ 窗口标题 🔔 前缀；按 id 去重、消失移出可再通知）；通知仅 app 运行期间送达
- 无感刷新：reconcileHistory 加按会话内容指纹，未变跳过列表替换（零重排）；resetOlderHistory 同步清指纹
- 空闲自动刷新频率档：设置页「关闭 / 30 秒 / 1 分钟（默认）/ 5 分钟」（Prefs refresh_interval_sec）；作用于空闲历史轮询与侧边栏刷新，busy 15s 与审批 5s 不动；关闭时 10s 醒一次重读设置即改即生效
- 修复进会话不落底（0.7.5 markdown 引入的回归）：库默认异步解析、首帧按未解析高度测量导致滚动落点过期；历史气泡改同步解析（immediate = !streaming，流式气泡仍异步防 UI 线程每帧阻塞）

## 0.7.5 (2026-10-13)
- 消息气泡全量 markdown 富文本渲染（multiplatform-markdown-renderer 0.45.0，粗体/标题/列表/表格/引用/链接/代码块；选择复制仍输出原文）；工具链随之升级 Kotlin 2.4.21 + CMP 1.10.3 + gradle 8.14.4（库 0.45.0 二进制兼容要求；CMP 1.11+ 删了 TextManager.copy，1.9.3 缺 getApplyOnDeactivatedNodeAssertion，1.10.3 是双侧兼容点，离屏渲染测试 MdRenderTest 实证）
- 修复窗口间歇性冻结（死锁）：WS IO 线程在 withMutableSnapshot 里 apply 快照时，失效通知 invokeAndWait 跳回 AWT，与 AWT 上的状态写互等（jstack 实证双线程互锁）；改为回调统一 invokeLater 投到 AWT 线程执行，WS 线程完全不碰 Compose 状态

## 0.7.4 (2026-09-18)
- 修复打开 app 一段时间后崩溃（"Reading a state that was created after the snapshot was taken"）：WS IO 线程上的回调会创建/读写 Compose 快照状态，与 UI 线程快照提交竞态；WsClient 的消息分发/认证失败/断线三处回调入口统一包 Snapshot.withMutableSnapshot（AppUpdater 后台回调此前已同款修复）
- 应用内更新提醒与自动升级：app-latest 通道（latest.json + 资产，URL 恒定）；启动 24h 节流自动检查 + 设置页「检查更新」；macOS 端下载 DMG（sha256 校验）后退出并自动重装 /Applications、自动重启（独立脚本，日志 ~/.kimi-mobile/update.log）；Windows 端走浏览器下载解压替换（AppUpdater 按 os.name 选 macos/windows 清单节点）；回调统一 Snapshot.withMutableSnapshot 派发，修复后台线程写 Compose 状态的快照竞态崩溃
- 权限模式通俗命名：每步确认 / 常规自动 / 完全放权（危险）（值不变，未知值原样兜底）；选 auto 前每次弹 ⚠️ 警告；会话打开时拉 meta 的 server 字段识别后端，yolo 说明按后端切换
- 审批卡片显示方案全文（plan_review）：ApprovalItem 扩 displayKind/plan/options；ExitPlanMode 审批在卡片内渲染限高可滚动方案全文 + options 单选 + 驳回附言；应答 body 支持 feedback/selected_label
- 修复打开会话不滚到底（与 Android 同源回归）：首个内容到达无条件滚到底（pendingInitialScroll），scrollListToEnd 溢出补滚对齐末项底边；之后恢复「在底部才跟随」
- 「/」命令补全菜单：输入框上方弹过滤面板（8 命令带中文说明），点选填入「/cmd 」
- 部分复制显性化：assistant/tool 气泡的选择菜单从 Compose 默认英文 Copy 统一为中文「复制」（forkTextContextMenu 的 onFork 改可空）；user 气泡保持「复制 + 从这里分叉」
- 按会话草稿隔离：AppState.drafts（sessionId → 草稿，内存级）；input 改 remember(sessionId)，发送后清除——修复此前全局共享草稿串会话的问题
- 新增 Windows 版：同一套 Compose Multiplatform 代码，零刻（Windows 构建机）createDistributable 出免安装绿色包（jpackage，~61MB zip 含自带 JRE）

## 0.7.3 (2026-09-10)
- 图文消息：输入区新增「图片」按钮（AWT FileDialog 选图），选中后经
  POST /api/v1/files（multipart，字段 file）上传拿到 file_id 并暂存待发
  （输入区显示缩略图预览 + 移除按钮）；发送时 content 图文混排
  （{"type":"image","source":{"kind":"file","file_id":"..."}} 在前、text 块在后）
- 带图气泡显示图片：Api.getMessages 解析 image 块提取 file_id（纯图消息无文本也显示），
  MessageBubble 子线程 GET /api/v1/files/{file_id}（带 Bearer）拉回字节解码 ImageBitmap，
  简单 LRU 内存缓存（32 张）；本地回显在确认前直接显示本地字节，不必回拉
- Api.kt 新增 uploadFile / downloadFile；sendPrompt 增加可选 imageFileId 参数；
  MiniHttp 拆出二进制收发（raw/getBytes/postBytes），multipart 请求体手写构造（无 OkHttp）
- 模型选择器改为服务端动态列表：Api.kt 新增 listModels()（GET /api/v1/models，data.items[]
  含 provider/model/display_name/max_context_size）；模式栏模型下拉与设置页全局模型
  均改为动态列表（display_name 展示、model id 为值），进会话/开设置页时拉取，
  失败或为空回退原有 4 个内置预设
- 上下文上限按当前模型取：当前模型（会话级 profile.model，空则全局默认）映射到模型列表的
  max_context_size 作为 limit；优先级：当前模型 max_context_size > WS maxContextTokens
  > 兜底 1048576；模型切换后 limit 随重组自动更新
- 设置页全局模型由自由文本框改为下拉选择（与模式栏同一数据源）
- 自动刷新不再把阅读位置顶掉：底部跟随仅在用户本就在底部附近（允许 1 条容差）时
  animateScrollToItem 到底，否则不做任何滚动（keyed LazyColumn 天然保持视口）

## 0.7.2 (2026-09-05)
- 历史消息分页加载：GET /messages 只回最近 100 条原始消息（含 tool），过滤后可见气泡可能很少；
  聊天页顶部新增「加载更早消息」按钮，用 before_id=<当前最旧消息id> 向前翻页并前插
  （reconcileHistory 按时间排序天然兼容，pendingEchoes/queued/active 调和不受影响；
  keyed LazyColumn 前插保持滚动位置不跳动）
- 加载状态提示：加载中转圈 + 「加载中…」，翻到顶（本页原始 items 数不足 page_size）后显示「没有更多了」；
  WS 重连/busy 结束的全量历史刷新保留已加载的旧页（AppState.olderHistory 按 id 去重合并）
- Api.getMessages 增加可选 beforeId 参数，返回 MessagesPage(messages, hasMore)

## 0.7.1 (2026-09-05)
- 修复右键菜单只有复制：SelectionContainer 内建文本菜单遮蔽分叉项，改用 LocalTextContextMenu 提供自定义菜单（复制 + 从这里分叉）
- 上下文用量显示修复：格式固定「用量/上限 (百分比)」，任何情况都带百分比；
  上限取 WS maxContextTokens（>0 才用），否则兜底 1048576（1M）；
  小数格式化固定 Locale.US，修掉某些 locale 下出现的「690.k」类格式错误
- 从某条消息分叉：user 气泡右键菜单新增「从这里分叉」→ 统计该消息之后的 user 消息数 n
  （未送达回显不计入）→ :fork 全量克隆 → 新会话 :undo {"count":n} → 切到新会话；
  undo 失败（如 40911 无可 undo）不阻断切换，如实反馈；/help 同步补充说明
- Api.kt 新增 undoSession（POST /sessions/{id}:undo，body count 字段）

## 0.7.0 (2026-09-05)
- 上下文使用量显示：会话头部标题旁展示「23.5k/1000k (2%)」；数据源优先级
  ① WS transcript.reset 快照 payload.snapshot.meta.agent 的 contextTokens/maxContextTokens（与 phase 同层取）；
  ② transcript.ops meta.merge 的 agent.contextTokens（与 phase 独立处理，无 phase 也取）；
  ③ 兜底 GET /sessions/{id} 的 usage.context_tokens/context_limit（实测可能全 0，全 0 视为无数据不显示）；
  切会话时重置，WS 上报覆盖兜底值
- 话题分叉按钮：会话头部工具区新增「分叉」按钮，与 /fork 命令同一路径
  （Api.forkSession + 成功后切到新会话；/fork 分支重构为复用同一 doFork）
- /rename（或 /title）命令：POST /sessions/{id}/profile，body 顶层 title 字段；
  取首个空格后全部剩余文本为新标题，空则提示用法，成功后刷新侧边栏/标题；/help 同步补充
- Api.kt 新增 renameSession / getSessionUsage

## 0.6.2 (2026-09-05)
- 修复 / 命令按首 token 匹配（/fork 带参数不再被当普通消息发送）

## 0.6.1 (2026-09-05)
- 输入框支持 / 斜杠命令（发送前拦截，精确匹配忽略大小写；未识别的 / 开头文本仍当普通 prompt 发送）：
  /compact → POST /sessions/{id}:compact 压缩历史（空历史服务端报 40910，以错误气泡反馈）；
  /archive → POST :archive 归档后清 activeSessionId 并刷新侧边栏；
  /fork → POST :fork 成功后切换到返回的新会话；
  /abort（或 /stop）→ POST :abort 中断当前 turn；/new → 同侧边栏「新会话」流程；/help → 弹出命令说明
- Api.kt 新增 compactSession / archiveSession / forkSession（fork 返回新会话 id）

## 0.5.2 (2026-09-02)
- 问答卡片/弹窗内容区限高可滚动：题目和选项多时底部提交按钮始终可达（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示：isPhantomUserText 补充 <notification 前缀（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示：isPhantomUserText 补充 <notification 前缀（三端同步）

## 0.5.1 (2026-09-02)
- 修复后台任务通知（<notification ...>）被当作用户消息显示：isPhantomUserText 补充 <notification 前缀（三端同步）
## 0.5.0 (2026-09-02)
- 审批 UI：轮询 GET /sessions/{id}/approvals?status=pending（5s 一轮），agent 卡审批时显示审批卡片（工具名/动作/摘要 + 批准/拒绝按钮），
  POST /approvals/{approval_id} 提交 decision（approved/rejected）；agent 在 manual 权限下发起需审批工具调用时挂起，本端决策后服务端恢复运行
- 问答 UI：轮询 GET /sessions/{id}/questions?status=pending（5s 一轮），单选 RadioButton 组渲染 questions[]，allow_other 时追加"其他"+文本输入框，
  "跳过"按钮；answers 为 问题id → 答案对象 的映射（kind=single 带 option_id / other 带 text / skipped）；
  POST /questions/{question_id} 提交后 agent 恢复运行，turn 继续
- 中断按钮：busy 时聊天头部显示"停止"按钮，调 POST /sessions/{id}:abort（实测返回 {"aborted":true}）中断当前 turn

## 0.4.9 (2026-08-21)
- 设置窗口底部显示当前版本号：build.gradle.kts 的 version 为唯一来源，
  构建时由 generateVersionProperties 任务写入资源 version.properties，
  运行时 AppVersion 从 classpath 读取（读取失败显示 "unknown"）

## 0.4.8 (2026-08-20)
- 修复对话顺序错乱：回显/排队中/执行中气泡原先无条件追加到列表末尾，现携带时间戳
  （ChatMessage.timeMillis；Api.QueuedPrompt 带 created_at），reconcile 输出按时间排序（旧→新）
- 徽标错乱排查：reconcileHistory 增加 RECONCILE 诊断日志（调和输入 + 每个回显的判定结果）；
  refreshHistory/进会话加载增加跨会话竞态防护（拉取期间切走则丢弃结果）
- 空闲会话也每 60s 兜底调和一次（busy 时仍 15s）——WS 探活修复后不再有重连刷新，
  空闲会话的排队/执行中/未送达状态只能靠周期调和保持新鲜

## 0.4.7 (2026-08-20)
- 修复打开正在运行的会话界面死寂（实测 v0.37.2：turn 进行中才订阅的 WS 收不到该 turn 的
  任何 transcript.ops，连 turn.upsert 完成事件都没有）：
  WsClient 处理 transcript.reset 时解析 payload.snapshot.meta.agent.phase 实时阶段
  （running/streaming/tool_call/ended…；多 agent 多条 reset 只取 main agent——
  agent_id=="main" 或无 agent_id 且 meta 非空），MainScreen 据此立即亮"工作中"状态并落 busy
- busy 期间每 15s 轮询历史（含队列调和）：进行中的 turn 完成时 15s 内即可看到回复，
  不再依赖收不到的 turn.upsert；onWorkChanged(false) 立即做最后一次对齐，
  轮询发现服务端已无 active/queued（busy 消失但事件缺失）时落 busy 并做最后一次对齐；
  轮询为 LaunchedEffect(sessionId)，同一会话不会叠加多个定时器
- 执行中不再叫"排队中"：GET /prompts?status=queued 的 data.active 是当前执行中的 prompt
  （v0.37.2 起不在 queued[] 里），Api.listQueuedPrompts 返回 PromptQueue(queued, active)；
  调和时 active 文本匹配本地回显 → 标"执行中"（样式随"排队中"），active 中的消息绝不标"未送达"；
  无本地回显的 active 条目（其他端提交）重建为"执行中"气泡

## 0.4.6 (2026-08-20)
- 修复侧边栏 busy 徽标陈旧：会话列表只在进会话/turn 结束时刷新，其他会话的"运行中"标记会停留在旧状态；
  MainScreen 增加 30s 定时器周期调用 loadSidebar（historyLoading/加载中途跳过，不打断当前 UI），
  WS onOpen 重连成功时也顺带刷一次侧边栏
- 排队消息被服务端丢弃的兜底（上游 MoonshotAI/kimi-code#3127：幻影 busy 下排队 prompt 被静默丢弃）：
  PendingEcho 记录创建时间戳；调和时回显既不在历史也不在服务端队列且已存在超 60s → 标记"未送达（服务端已丢弃）"
  红色警示，不再显示"排队中"假状态；POST 在途（<60s）仍原样保留，queued 状态以服务端队列为准；
  队列重建气泡（queued-$sessionId-hash）本轮队列与历史都没有时直接消失（真在队列下轮会重建）

## 0.4.5 (2026-08-20)
- 修复 WS 每 ~40s 被看门狗断开重连（累计上万次，每次重连全量拉历史）：
  实测 v0.37.2 服务端在非 loopback（Tailscale IP）连接上不发心跳 ping，
  原 35s 无包即断的被动判活不适用；改为空闲 15s 主动发协议级 ping(0x9) 探活，
  35s 仍无任何帧才判定掉线重连（已用 --wsprobe 探针验证连接可稳定保持）

## 0.4.4 (2026-08-20)
- 修复切换会话排队回显被永久抹掉：pendingEchoes 按 sessionId 隔离，LaunchedEffect 不再无脑 clear
- 以服务端队列为真相来源：新增 GET /sessions/{id}/prompts?status=queued（Api.listQueuedPrompts），
  历史刷新（进会话、turn 结束、WS 重连）时同时拉取队列调和——
  历史已确认的回显移除；队列中的显示为“排队中”气泡（本地回显与队列条目同文本去重只显示一份）；
  既不在历史也不在队列的回显（POST 在途）保留；其他端提交/重启前排队的消息也能重建出“排队中”气泡
- 排队中 user 气泡带“排队中”小标记

## 0.4.3 (2026-08-20)
- 修复排队回显被抹：sendPrompt 返回 status（running/queued）；本地回显登记为 pendingEchoes，
  历史刷新（turn 结束、WS 重连）按文本确认移除，未确认的保留在列表末尾；发送失败移除回显
- queued 时头部状态区提示“排队中…”
- 工具流水可见：WS frame.upsert 中 kind="tool" 的帧渲染为工具活动条目（🔧 名称: 摘要，done 标 ✓），
  摘要取 display.summary ?: inputText ?: input，去换行截断 80 字符

## 0.4.2 (2026-08-15)
- 修复会话丢失：listSessions 不再带 busy=false（运行中/卡审批会话被过滤）
- 会话列表 busy=true 显示“运行中”标记（小圆点 + 文案）

## 0.4 (2026-08-15)
- 会话模式栏：计划/Swarm 开关、权限模式、模型下拉、目标模式（创建/暂停/恢复/取消）
- 模式状态按官方机制实现：按会话本地持久化（config.properties），prompts 顶层随带模式字段
- 服务端发现：GET /profile 不回传真实 agent_config（v0.35.0 硬编码空壳）
- 新增 --e2e-profile 自检入口

## 0.3.1 (2026-08-15)
- 修复历史消息倒序（API 返回最新在前，需反转）
- Enter 发送 / Shift+Enter 换行

## 0.3 (2026-08-15)
- 业务错误（HTTP 200 包 code!=0）显示红色错误气泡
- 幻影消息过滤（<system-reminder> 等系统注入 user 消息）
- WS 帧级日志；--e2e 全链路自检

## 0.2 (2026-08-14)
- 全链路文件日志 ~/.kimi-mobile/app.log
- 门控重试循环 catch Throwable；启动自动选中最近会话建立 WS

## 0.1 (2026-08-14)
- 首版（Compose Multiplatform Desktop）
- 手写 NIO 传输层（MiniHttp/WsClient）绕过本机 OCLP 的 JVM 网络栈缺陷（java.net/OkHttp 连得上读不到数据）
- Tailscale 门控、会话/工作区、WS 流式聊天、多主机档案
