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
