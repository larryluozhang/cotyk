# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# stale-delivery-stranded（已修 2026-11-23）

## 现象（G15-LLM-A 实证）
worker 正常交付，但交付落在调度器重启窗口：attempt 被标 stale 后
recover() 不再监控（只扫 launching/running/suspected），attempt 分支上的
新提交永远无人收卷。任务永久 pending、MR 永不出现在 inbox（用户视角=
没交付）。人工恢复四步仍不被 gates 拾取——reviewing→MR 创建依赖门禁
扫描的静默前置（worktree/head/G0 快照），缺失时无任何状态可见。

## 根因
1. **stale attempt 无重交付检测**：stale 是终态，监控/恢复路径都不扫；
   分支再有新提交也不触发任何收卷。
2. **stale 复用死路**：`_dispatch` 的"未完成 attempt 续窗口"分支把 stale
   与 created/launching 并列，但 `stale→completed` 非法——即便复用也
   永远收不了卷（attempt 卡 stale，任务卡 running）。
3. **reviewing→MR 前置静默**：`GateRunner._process` 对每个前置缺失
   （无 attempt/未 completed/无 worktree/无 head）都静默 `return`，
   任务永远卡 reviewing，inbox 无任何卡面提示缺什么。

## 修复（本 worktree，分支 bridge/17fa1fe46ca3417e80556666a013bfaa）
1. **stale 重交付检测**（ledger/dispatch.py `recover()` +
   `_recover_stale_delivery`）：每 tick 扫 `status='stale'` 的 attempt，
   复用 FIX-40 `_branch_has_commits`（确定性 git 事实）查分支新提交；
   有提交 → 记 `stale_delivery_rescued` 事件 + attempt 转 `launching`
   （新增合法迁移，core.py ATTEMPT_TRANSITIONS stale→launching）+
   任务回 pending，走 `_dispatch` 续窗口正常收卷。
2. **复活幂等**（_complete_attempt）：stale attempt 被收卷时把 rescued_head
   （收卷 tip）写回 attempts.exit_reason；同 tip 重复 recover 不重复触发。
3. **_branch_has_commits 健壮性**（ledger/monitor.py）：host_id 未回填的
   旧数据从合同 host 回退取 bridge/ssh 别名。
4. **reviewing 卡点显式化**（ledger/gates.py `GateRunner.reviewing_hold_reasons`）
   + inbox 卡面（ledger/api.py `reviewing_stalled` kind，severity=high，
   counts.reviewing_stalled）：每个静默 return 对应一条可读 hold_reason
   （attempt_not_completed / no_worktree_path / no_head_sha / gate_missing /
   gate_failed / gate_error），inbox 可见"缺 G0 快照/缺 head"等具体前置。

## 验证
- tests/test_stale_delivery_rescue.py 7 项全过：stale 新提交复活、无提交
  保守不动、幂等、模拟重启窗口交付自动走完收卷进 reviewing、reviewing
  卡点可见（no_worktree_path / gate_missing / attempt_not_completed）。
- 回归：test_fix40_silent_rescue、test_monitor_e2_3、test_merge_gate_e2_6、
  test_plan_flow、test_plan_layer、test_plan_gate 全过。
- inbox 冒烟：counts.reviewing_stalled=1，reviewing_stalled 卡面带
  hold_reasons。

## 既有失败（与本修复无关，干净树同样复现）
- test_gates_e2_4（request_changes 缺 worker_source 证据链）
- test_batch_merge / test_ledger_e2_1 / test_dispatch_e2_2 / test_retry_e2_5

## 后续可选
- 复活前校验分支 head 是否已被收卷（除 rescued_head 外，可对账
  validations.subject_sha）——当前 rescued_head 已够幂等。
- reviewing_stalled 卡面的 auto-resolve：任务离开 reviewing 自然消失
  （inbox 按 status='reviewing' 实时查询，无需额外清理）。
# BACKLOG: stale attempt + 事后交付 = 搁浅任务（2026-11-23 G15-LLM-A 实证）
现象：worker 正常交付（74701b6+13单测全过），但交付落在调度器重启窗口——attempt 被标 stale，
重启后 recover() 不再监控它，任务永远 pending，MR 永不出现在 inbox（用户视角=没交付）。
人工恢复花了四步（attempt completed→task reviewing→补 head_sha/base→仍不被 gates tick 拾取→最终人工合并）：
说明 reviewing→MR 创建还依赖 gate 扫描的其他前置（疑似 worktree/G0 快照），恢复路径不通。
修法方向：①stale attempt 的重交付检测（监控分支新提交→复活 completed 流，类似 attempt_silent 抢救）
②reviewing 任务 MR 创建的前置依赖显式化并在 inbox 可见（卡住时显示'缺 G0 快照'而非静默）
> 状态（2026-11-23）：已立计划 `stale-dlv-01`（rev2，硬门禁全过），awaiting_approval 等 owner 批准。
