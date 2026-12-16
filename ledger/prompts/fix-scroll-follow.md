# FIX-SCROLL-FOLLOW：阅读尾部内容被闲时刷新拽底——auto-follow 手势锁定替代位置硬判定

## 背景（owner 2026-12-08 实证，v1.1.27(70)）

会话阅读时的滚动保护对"很老的内容"生效（锚点恢复不拽底），但阅读
**最近几轮内容**时每次闲时刷新（15s 轮询/WS 帧）都被拉到最底部，
无法正常阅读。owner 已定位根因：

`ChatActivity.kt` 的 `isNearBottom()` 阈值是
`findLastVisibleItemPosition() >= last - 2`（倒数第 3 条内都算"在底部"）。
阅读尾部内容时必然命中 → 刷新走 `atBottom -> scrollToBottom()`。

读老内容不拽是因为锚点 else 分支（离尾部远）；读尾部内容被拽是因为
atBottom 分支。纯位置判定没有"用户正在向上阅读"的语义。

## 修法（标准聊天 auto-follow 模式）

1. 新增跟随锁 `autoFollowBottom`（默认 true）：
   - RecyclerView `addOnScrollListener`：`onScrolled(dy<0)`（用户上滑）
     → `autoFollowBottom=false`；`dy>0 && isNearBottom()`（滑回底部）
     → `autoFollowBottom=true`。
   - 手势优先：用户主动拖拽（`onScrollStateChanged` 到 DRAGGING 且 dy<0）
     立即解锁，避免慢速滑动漏判。
2. 刷新决策改造（现有 when 块）：
   - `needInitialScrollToBottom`（首进）与发送后滚底（1728 行）**保持不
     变**；
   - `atBottom -> scrollToBottom()` 改为
     `autoFollowBottom && atBottom -> scrollToBottom()`；
   - 其余分支（busy 首刷 isNearBottom 守卫、前插保持、锚点恢复）不变。
   - 效果：用户上滑阅读（哪怕只滑到倒数第 2 条）→ 解锁后所有刷新只
     做锚点保持；滑回底部 → 重新锁定跟随。
3. 边界：进入会话首帧/发送消息后维持现有行为（发送滚底不设锁问题）；
   列表无滚动事件时（内容不足一屏）autoFollow 始终 true，行为同现状。

## 验收

1. 单元/仪器测试（如仓库现有测试基建支持）：模拟 dy<0 滚动后触发
   刷新，断言未调用 scrollToBottom；滑回底部后断言恢复跟随。
2. owner 手工验收清单（写进交付报告）：
   - 长会话阅读最近 3~5 条内容时等 2 个轮询周期（≥30s）不被拽底；
   - 上滑阅读中部内容不被拽底（保持现状）；
   - 滑回最底部后发消息/等刷新正常跟随滚底；
   - 进入大会话 busy 首刷行为不变。

## 交付

- ChatActivity.kt 改动 + 版本号 bump **v1.1.29(72)** + 构建 release APK
  （`JAVA_HOME=/Users/cherrot/kimi-desktop-toolchain/jdk ./gradlew assembleRelease`）。
- **不发布 GitHub Release**（owner 攒批发版惯例），APK 路径写进交付报告。
- 顺带检查桌面端（~/kimi-desktop）同款判定是否存在（MainScreen.kt 搜
  isNearBottom 类似逻辑）——若存在一并修，不存在在报告里说明。
