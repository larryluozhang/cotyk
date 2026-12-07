# Android↔服务端映射审计 + 双 P0 修复（2026-11-21 北京时间）

基线 `0f0c4eb`（API27-A，1.1.10 turns 适配）；参照：桌面 `~/kimi-desktop` 470f847（API27-D）、cotyk-bridge FIX-20261121-5。
分支 `bridge/2a45e3161b224a70aa83df31d00f2fc9`。

## 用户两连报的根因与修复

### ① 对话中注入指令显示"未送达"
- 根因（服务端链）：`bridge/bridge/kimi_backend.py` 的 `KimiSession` 缺 `queue_state()`，kimi 会话已入队时 GET `/sessions/{id}/prompts?status=queued` 直接 `AttributeError → 500`；桥重启后队列（内存态）丢失 + kimi 历史 v1 曾为空，app 侧 `pendingLocal` 回显既不在历史也不在队列，60s 兜底标记为"未送达"（ChatActivity `loadHistory` 调和逻辑）。
- 修复归属：**不在本仓**（本仓改动限 app/ 侧，G1 返工已撤回 `bridge/bridge/kimi_backend.py`）；桥侧修复为 cotyk-bridge FIX-20261121-5（`KimiSession.queue_state()`，对齐 codex/claude 形状：queued 项 `{prompt_id, content[], created_at}`，active 为原始 prompt dict），已在该分支实证。
- 本仓 app 侧调和逻辑核验：`listQueuedPrompts` 解析 queued[]（prompt_id/id、content 数组、created_at）与 active.content 均兼容新契约；`promptText` 加固为 content 为纯字符串时直接取（异构服务端容错）。pq 读取失败（旧服务端 500/网络）仍降级保留全部回显（旧行为），不误标。
- **部署项（桥外运）**：146:9100/9101 运行的是 `/mnt/存储/cotyk-bridge`（独立部署），其 kimi_backend 尚未含 FIX-20261121-5，需同步部署+重启后本修复端到端生效。

### ② 重进会话不落在最新消息（初始滚动定位回归）
- 根因：`Api.getMessagesTurns`（1.1.10 turns 实现）里 `var beforeOrdinal = beforeId?.let { turnCursor(it) }` 首载为 `null`，而翻页循环条件 `while (beforeOrdinal != null)` 首载直接跳过 → **首页恒为空**（HTTP 200 不触发 404 回退 /messages）→ `needInitialScrollToBottom` 在空列表上被消费，初始滚到底落空；后续轮询指纹无变化不再重排，用户被钉在顶部。
- 修复：循环改 `while (guard == 0 || beforeOrdinal != null)`（首载至少拉一页；仅整页被过滤光才 before_ordinal 续翻，"整页工具消息自动续翻"语义保留）。
- 影响面：2.7.0 native turns 主路径；老服务端 404 回退 /messages 路径不受影响。

## 映射审计矩阵（本次核对结论）

| 链路 | 现状 | 结论 |
|---|---|---|
| 历史读取 turns（404→/messages） | getMessagesTurns 首载 bug 已修；before_ordinal 翻页锚点 `{ordinal}:{item_id}` | 修后与桌面 470f847 同构 |
| 队列契约 prompts?status=queued | 桥三后端 queue_state 形状已对齐（本次补 kimi）；app 解析兼容 | ✅ |
| :undo | app 原仅 `{count}` 旧形式 → **已修**：turns 定位第 N 个 user turn 发 `{turn_id}`（不足取最早），404/200+unsupported action 回退 `{count}`（桌面同款） | ✅ |
| :abort/:cancel | abortTurn 已有 abort→404→cancel；本次回退条件扩为 `Api.isRouteUnsupported`（404 或 200+unsupported action）；斜杠 `/abort` 原直打无回退 → **已修**为统一走 `abortTurn()` | ✅ |
| fork/compact | `:fork`/`:compact` 走 `sessionAction`；桥实测支持（forkFromMessage 用 fork+undo 裁剪） | 无需按桥显隐（审计前提"桥不支持"不成立） |
| 会话模式 profile GET/POST | GET/POST `/profile` agent_config 双向映射已有（plan/swarm/permission/model/thinking/goal_objective）；桥侧 POST 仅落 plan_mode/permission_mode/model，swarm/thinking 恒默认——桥能力如实上报，app 侧 UI 已按 serverType 分文案 | ✅（桥外运 swarm/thinking 无源，属桥侧 backlog 非本次范围） |
| WS 流式三件套（桌面 bd90946） | turn.upsert/turn 完成兜底（busy 轮询 active 消失检测）/toolItems 关联已在 1.1.10 前后落地 | ✅ |
| interactions 审批/问答 | GET /interactions（404 回退 approvals+questions）、POST /interactions/{id}（回退旧端点）已随 0f0c4eb 落地 | ✅ |

## 改动清单
- `app/src/main/java/com/kimi/mobile/Api.kt`：getMessagesTurns 首载修复；undoSession 改 turn_id 语义+回退；新增 findUndoTurnId/isRouteUnsupported；promptText 字符串 content 容错。
- `app/src/main/java/com/kimi/mobile/ChatActivity.kt`：斜杠 /abort 统一走 abortTurn；abortTurn 回退条件改 isRouteUnsupported。

## 验证
- `:app:compileReleaseKotlin` BUILD SUCCESSFUL（146，SDK /mnt/存储/android-sdk，Gradle 8.14.4）。
- 桥端 `queue_state()` python 冒烟通过（在 cotyk FIX-20261121-5 分支验证，非本仓改动）。
- 已知环境坑（备忘）：146 ssh 非交互 shell 需 `LANG/LC_ALL/JAVA_TOOL_OPTIONS` 显式 UTF-8，且 JVM 无法从 `/mnt/存储` 直接 `-cp` 加载 jar（先拷 /tmp）——否则报 Malformed input / ClassNotFoundException。
