# 桌面端 2.7.0 双桥映射审计（2026-11-21，北京时间）

基线：bd90946 + 470f847 + API27-D2（7ee929a）已合并，HEAD 即基线。
范围：①重进会话初始滚动定位 ②swarm/权限/plan/模型 profile 双向映射 ③fork/undo/compact 能力显隐 ④WS 阶段映射回归测试。
方法：4 路只读探查代理并行审查 + 直接修复。修复仿 FIX-20261121-3/4 先例（小缺口定点补，不动已对齐语义）。

## ① 重进会话初始滚动定位（用户实测回归）

**机制**（src/main/kotlin/com/kimi/desktop/MainScreen.kt）
- 首载滚底：`pendingInitialScroll`（ChatPane 内，~1961 行）首次内容到达时 `scrollListToEnd`（~124 行，scrollToItem + 一帧后按溢出补滚）。
- 翻页锚点：`loadOlderMessages`（~519 行）以首条真实消息 id 为游标前插；LazyColumn 全部 keyed（`h-`/`f-`/`load-older`），靠 key 保位。

**回归根因（已修）**：WS 先于历史建立（有意设计，busy 会话流式帧不等历史）。原逻辑 `itemCount>0` 即消费首滚标记 → busy 会话 WS 帧先到时提前滚底，历史到位后视口停在列表中上部，且"接近底部才跟随"判断不成立，用户落在中间。
**修复**：历史未就绪（`historyLoading=true`）时不消费标记，等历史落定后的下一次触发再滚；`remember(sessionId)` 改 `remember(sessionKey)` 与会话 key 约定一致（MainScreen.kt:1958-1972）。

**已知残留（未修，接受）**：末页 `historyHasMore` 翻转时顶部条目 key 从 `load-older` 换 `no-more-history`，视口锚定退化按 index，轻微漂移；滚底判定 `lastVisible >= itemCount - 2` 与 header 计数口径差 ±1。均为轻症状，留观。

## ② swarm/权限/plan/模型 profile 双向映射

**现状**：`SessionProfile`（Api.kt:473-495）读 `agent_config.*`；GET /profile 404（2.7.0 移除）回退本地 Prefs（MainScreen.kt:1826-1845）；PATCH 经 POST /profile（Api.kt:511-514）；sendPrompt 模式随每条 prompt 顶层下发（Api.kt:711-717，与官方 Web UI 一致）；UI 侧 ModeBar plan/swarm 开关、权限三选、模型选择双向接通（ModeBar.kt:134-233）。

**修复的缺口**：2.7.0 404 回退档原硬编码 `permissionMode="manual"`，而 sessionProfile 恒非 null、sendPrompt 只要 modes 非空就下发 permission_mode → 用户第一条消息会把服务端实际 auto/yolo 会话静默降权为 manual，且 UI 显示与服务端不符。
**修复**：回退档 permissionMode 留空=未知（Api.kt:507、MainScreen.kt:1844）；sendPrompt 权限档为空时不下发（Api.kt:716-717）；permissionLabel 空档显示"未知（随服务端）"（ModeBar.kt:76）。用户显式选择后才随 prompt 下发。

**残留缺口（本轮不改，备案）**：
- Prefs.sessionMode 只按 sessionId 键控，跨主机理论上可撞 key（低概率）。
- 本地档无条件压过服务端回显（旧桥 GET 真回显时陈旧本地值会盖住服务端）。
- 主机级 defaultPermission/defaultModel 只写不读（设置页两项未接线）。
- thinking 字段半悬空：存取存在但 UI 无入口、sendPrompt 不下发。
- swarm 对 claude/codex 桥无能力探测（PATCH 被宽松接受但无效）。

## ③ fork/undo/compact 能力显隐

**现状**：:cancel 404→:abort、:undo turn_id→count 双回退已齐（7ee929a）；fork/compact 直打现端点，两端（2.7.0 native / 老桥）实测均 200。无按主机显隐（isBridgeHost 只管 delete/restore）。

**修复**：fork/compact 补 `isRouteUnsupported` 拦截（404 或 "unsupported action"），命中时抛明确中文错误"当前服务端不支持分叉/压缩会话历史"，不再裸 HTTP 错（Api.kt:776-810）。斜杠命令/头部按钮保持恒显（两端实测可用，且回退后错误文案可读）。

**残留（备案）**：无 per-profile 能力缓存（首次 404 后才暴露不支持）；无 /undo 斜杠命令（仅"从这里分叉"间接触达）。

## ④ WS 阶段映射回归测试（补齐）

bd90946 的映射此前零测试。新增 `src/test/kotlin/com/kimi/desktop/WsMappingTest.kt`（7 用例）：
- item.delta 阶段判定：reasoning→thinking（item.started+delta 各一次）、assistant→streaming、缓存未命中回退 streaming
- turn.ended outcome：failed(+end_reason)/interrupted→cancelled/其余→completed（含缺失 outcome）
- session activity=turn→busy、异会话过滤
- tool_call 帧：summary 三级回退、80 字符截断、running→outcome 状态映射
- turns 快照：回放不刷阶段 + 预填 itemKinds 后 delta 正确判 thinking
- interaction 按 session_id 过滤、context 按 agent_id 过滤

支撑改动：`WsClient.handleNew` 改 internal + `forceNewProtoForTest()`（实例化不建连，脱离 socket 直测）。

## 验证

- `compileKotlin --rerun-tasks` BUILD SUCCESSFUL
- `test` 全量（排除 RenderTest e2e）BUILD SUCCESSFUL，含新增 WsMappingTest 7 用例

修复提交：本文件同 commit。工作目录：bridge worktree（主克隆未动）。
