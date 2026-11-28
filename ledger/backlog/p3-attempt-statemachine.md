# P3 Attempt 状态机升级 + 结构化目标检测（记账：execution-lifecycle 三期）

## 启动前置
1. P2 Recovery Controller 已上线且影子期 ≥1 周
2. 影子期数据达标：提前收工率/恢复成功率/语义分类准确率可支撑定范围

## 范围
- Attempt 升为生命周期主体：RUNNABLE/AGENT_RUNNING/WAITING_MACHINE/WAITING_HUMAN/WAITING_EXTERNAL/RECOVERY_PENDING/ACCEPTANCE_PENDING/COMPLETED + 独立异常终态
- 结构化进度输出（Devin 式）：status/current_task/completed_tasks/next_task/waiting_for 外部可查，不靠最终自然语言回复判断进展
- 验收证据与执行状态关联；G0/G1/G2 与 execution 结果挂钩
- 统计看板：各后端提前收工率/恢复成功率/等待类型分布
