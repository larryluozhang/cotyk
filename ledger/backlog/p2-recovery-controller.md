# P2 统一 Recovery Controller（记账：execution-lifecycle 二期）

设计定稿：ChatGPT 架构评审（2026-11-24 晚，标签组「工人空停根治评审」+ MemOS architecture/execution-lifecycle）

## 启动前置（缺一不可）
1. allocator-harden-01 R3（恢复语义重构）已 merged——同一片地，防工人互踩
2. execution-lifecycle-01 P1（Managed Exec + Execution Registry）已 merged——事件源

## 范围
- 合并 P0 的 steer 唤醒与 P1 的意图续接为单一 Recovery Controller（两个检测器→一个仲裁→唯一执行出口，防双重恢复竞争）
- steer 仅用于进行中 turn；已完成 turn 只能 turn/start 新开
- 等待意图四分类状态机：WAIT_MACHINE（监控）/WAIT_HUMAN（挂起绝不续投）/WAIT_EXTERNAL（等事件）/YIELDED_INCOMPLETE（有限续接）；UNKNOWN 进有限诊断
- 恢复预算：单 turn 续接≤1、单 attempt 恢复≤3、独立 token 预算、总时长 SLA；预算不随新 turn/session 重置
- 幂等：recovery_id 去重 + 同 attempt 单在途恢复（UNIQUE 约束）；网络重试不得双 turn
- 会话丢失+后台完成→结果接管+上下文重水合（合同/阶段/分支/execution 结果/恢复记录/未满足验收）
- 多维度心跳：agent_last_event/turn_progress/execution_output/execution_started/wait_entered/recovery_last_attempt

## 验收测试矩阵（13 场景见评审原文；含反向测试：残留 dev server 不得阻止完成）

## 交付记录（2026-12-08）
- P2 核心已并入主干（commit d6f3c25）：单一 RecoveryController 出口、双恢复互斥/
  recovery_id 幂等、等待四分类、恢复预算、死会话接管重水合。
- 本单补强（v0.11.2）：
  1. **steer 仅用于进行中 turn**：`recover(steering_wake)` 增 turn 状态闸
     （`_turn_is_terminal`，COMPLETED/ABANDONED 不 re-steer，返回 turn_completed），
     续接走 turn/start 新开（continue_nudge 经 submit_turn 建新 turn 不受闸）；
     `monitor._try_recovery` 对 turn_completed 让行收卷（不判死不唤醒）。
  2. **反向验收：残留 dev server 不得阻止完成**——busy 会话+已交付 → 接管重建
     结果转 completed，不判死不阻塞完成；补单测覆盖。
- 验收测试：ledger/tests/test_recovery_controller_p2.py（原 13 + 新增 6 = 19 全绿）；
  tests/ 门禁 647 全绿。
