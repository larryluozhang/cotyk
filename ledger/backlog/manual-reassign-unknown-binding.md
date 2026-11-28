# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# BACKLOG：手改派产生 UNKNOWN 孤儿绑定 + reconciler 永久重探无出路（2026-11-24 实证）

事故：owner 在 app 手改派 4 张计划任务（task-dedup/gate-schema/stale-dlv/REALM-DISC），
结果双重损坏：
1. 改派把 contract 的 host/backend 错位写（codex+mac / claude+mac），repo 保持
   146 本地路径——mac 工人永远跑不起来；
2. 改派同时生成 task_sessions 绑定（state=UNKNOWN，route=mac:*），reconciler 探测
   桥上报 CREATE_NOT_LOCATED 属 STUCK 态 → 只"退避重探，禁止新建"，永不终止——
   双重卡死：绑定占着坑不让新建，路由又指向不存在的位置。最长搁浅 22 小时无任何报错。

人工恢复四步（2026-11-24 已执行）：修 tasks.contract 路由 + 事件留痕 → orphan created
attempt 标 stale → UNKNOWN 绑定强制 RELEASED（terminal_reason=OWNER_ROUTE_REVERT）→
下一 tick 全部正常派发 146:claude。

修法方向：
1. app 改派入口（或其所调 API）写 host/backend 错位 bug——改派必须整组写 route+repo 一致性；
2. reconciler 对 UNKNOWN+CREATE_NOT_LOCATED 应有重试上限，超限转 QUARANTINED 并出
   inbox 卡"待人工"，不能无限静默退避；
3. plan_node_reassign 目前拒绝已启动计划（409），运行期改派没有正规入口——owner 只能走
   出 bug 的手改派路径，等于把 owner 逼进野路。应补运行期改派 API（联动 contract+绑定+attempt）。

> 状态（2026-11-24）：已立计划 `reassign-lane-01`（awaiting_approval，含改派 bug+reconciler 上限+运行期 API 三件）。
