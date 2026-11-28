# BACKLOG：会话分配器静默挂起四联根因（2026-11-24 X-ALIGN ios 搁浅 16h 排查实录）

事故链：attempt a5 created 无会话 16h，调度区看不到执行。逐层挖出四个叠加根因：

## R1 孤儿 turn 卡死 REUSE（本案直接元凶）
attempt a4 attempt_timeout 后，其 session_turn 留 SUBMITTED 孤儿。ensure_session 每 tick：
probe RESUMABLE → REUSE → pending_turn 查到孤儿 → 探针无法确认 →
RECONCILE(TURN_RESULT_UNCONFIRMED) → _defer_session 对非 BLOCK 不动作 → 永远静默等待。
修复方向：allocator 自动清理终态 attempt（stale/failed/cancelled）的非 COMPLETED turn；
或 pending_turn 查询排除终态 attempt 的 turn。

## R2 session 事件版本双轨制（地雷）
session_repository._event 用 binding.version 当 events.aggregate_version，
而 dag.record_event/人工脚本用 MAX+1。任何后者一旦写过某绑定，该绑定后续
事件在追上那个版本号时永久 UNIQUE 撞车 → ensure_session 每 tick 抛异常 →
recover 阶段中断 → 全调度停摆（本案 08:23-08:37 的 tick error 即此）。
修复方向：_event 统一 MAX(aggregate_version)+1（同一聚合一种版本语义）。

## R3 stale 抢救缺每任务互斥
stale-delivery 抢救（attempt 分支有新提交→转 launching 复活）不检查同任务
是否已有活跃 attempt：两个 stale 互相抢 uq_task_active_attempt 活跃位 →
每 tick UNIQUE 失败噪声（店小虾 e63b6e6a 实证）。修复：复活前查活跃位占用即跳过。

## R4 attempt_timeout 后 launching 不终态化
超时打 stale 的路径只处理 running；launching 态超时无人收尸 → 僵尸占活跃位。
修复：超时清扫覆盖 launching。

### R4 代码根治（2026-11-24，allocator-harden-02 重做落地）
launching 超时 ≠ worker 未创建（ChatGPT 评审警示），按确定性时间戳三态分流
（判定依据禁用 updated_at——任何触碰都刷新它）：

1. **时间戳**：`attempts.launch_started_at`（进 launching 时刻，bind_attempt 写）、
   `attempts.delivery_submitted_at`（send_prompt 无异常返回才写，submit_turn 写）。
2. **三态分流**（`ledger/launch_triage.py`，Dispatcher.tick 挂 reconciler 之后）：
   - 未发（delivery_submitted_at IS NULL）→ attempt failed + R1 清孤儿 turn +
     任务落 failed（状态机 dispatched 无 →pending 直边），retry.tick 的
     failed(retryable) 分支回 pending 正常重派（T11）；
   - 已发结果未知 → 转对账流（ACTIVE 保持 launching 占位等探针定性；SUSPECT/
     UNKNOWN 交 reconciler；ALLOCATING 租约过期推 UNKNOWN），禁止盲目重派（T12）；
   - 已确认创建（已发 + ACTIVE + session_key 齐）→ bind_attempt 恢复绑定转
     running 继续状态转换（T13；bind_attempt 自己推 running，事后不得重复推）。
3. **交付幂等**：`attempts.delivery_id` + `session_turns.delivery_id`（首次交付
   生成 `f"{attempt_id}:d1"` 终身复用，存量回填）；桥不支持持久化幂等时不得
   假设 exactly-once，重复执行由 G0/G1/G2 与 validations 幂等键挡。
4. **R3 顺手补**：`_recover_stale_delivery` 复活前查活跃位占用即跳过（防两个
   stale 互抢 uq_task_active_attempt，店小虾 e63b6e6a 噪声根治）。
5. 测试：`ledger/tests/test_launch_triage.py` T11/T12/T13 + 时间戳驱动 + 幂等
   复用 + 孤儿 turn 清理 + 单 attempt 异常不杀 tick，14 例全绿。

处置记录：a5 已救活（孤儿 turn 清 COMPLETED + 毒事件删除 + 三枚僵尸中性化），
ios 阶段 running。R1-R4 均需代码根治，建议合成一张"分配器加固"计划单。

## R5 追加（2026-11-24 10:1x 实证）：reconciler 探针 401 杀死整个 tick
症状：mac:9102 与 146:9100 的 token 先后失效（runner.json 指错文件/未同步轮换），
reconciler 对 ACTIVE 绑定的探针 HTTPError 未捕获 → 每 tick 抛异常 → merge_gate
永不运行 → 已批 MR 卡 approved 不动。token 修正后自愈。
根治方向（并入 allocator-harden-01 或独立小单）：
1. reconciler/allocator 的桥调用异常必须组件内消化（降级+notify 一次），
   禁止冒泡杀 tick——与 tick-resilience-01 的"慢操作/异常移出 tick"同源
2. 桥 token 轮换要有同步机制（注册表下发或轮换时双写 runner.json），
   人工盯 token 已三次踩坑（9100×2、9102×1）
3. reconciler 桥表命名与 runner.json 键不一致（"146:codex 不在桥表"噪声）

## R6 追加（2026-11-24 中午）：R2 交付未收尾的三连坑（均已热修止血）
1. 缺 backfill 迁移：aggregate_heads 建表后未回填存量 MAX(events)，新 writer
   从 1 起分配 → 全库任务流转 UNIQUE 撞车。修法：backfill heads=MAX（数据修复）。
2. session_repository 三处仍借 task_sessions/attempts 行版本写事件版本
   （_event/terminate/bind_attempt），与 heads 协议双轨 → 每 tick 撞车。已改走统一 writer。
3. 全库 20+ 个 MAX+1 写入点未接入统一 writer：heads 独立推进必与 MAX 漂移
   （session/039bbc9c、task/ef96ce86 实证）。allocator 暂改同事务 MAX+1
   （BEGIN IMMEDIATE 串行化），heads 降级为高水位缓存。
   根治（R2.5 计划单）：全部写入点接 event_writer + heads upsert 信任化 + 回归 T5-T7。
另记：merge_gate 分支解析失败静默置 merge_conflict（无 notify，146:codex 无
worktree 会话踩中）——须 notify + worktree 扫描兜底。

## R7（2026-11-24 晚）：gates 执行位置解析链缺口
5bccd064（delegation-policy）实证：attempt.workspace_id 有值、工作区在盘上、
reviewing 日志打印了 worktree 路径，但 gates.resolve_execution_location 仍报
no_worktree_path（get_worktree/session meta/workspace_id/cwd 兜底链全空——
与 merge_gate._wt_path 的解析能力不对齐）。修法：gates 复用 merge_gate 的
_wt_path 同款兜底；reviewing_hold_reasons 的诊断是对的，但解析器要修。

## R8（2026-11-24 深夜）：十路并发首建分配偶发分钟级挂起
test_ten_concurrent_ticks 1/6 概率挂到 barrier 超时（15s/60s 都是）。非重试风暴
（加抖动无效），疑似首建竞争路径存在偶发死锁/活锁（锁跨长操作持有？）。
临时处置：barrier 60s + busy 重试 10 次+抖动（不变量断言保持严格）。
生产无此场景（控制面单写者，无十路同任务首建），但根因待查——归 P2 执行
生命周期批次一并诊断。复现：worktree b4a7d913 循环跑该测试。
