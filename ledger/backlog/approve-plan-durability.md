# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# BACKLOG: approve_plan 耐久性 bug（2026-11-22 实证丢单）
事故：disp-0822fbd3（FIX-DIALOG-1，dispatch_cli 提交，awaiting_approval）21:03:48 经 POST /api/v1/approve（journal 200 OK）后 plans 行消失、events 审计被物理删除、materialize 未产出 task——计划无声蒸发。
根因（ledger/plan_flow.py approve_plan ~L341-380）：先 commit 两个 DELETE（events+plans 占位行）→ materialize 自插 → 失败恢复路径（第二个连接 INSERT）未生效且无兜底；events 提前物理删=审计断尾。
修法：单事务/savepoint 包裹；events 软删；先物化 staging 再原子翻转；API 响应记录物化结果。
佐证：同函数 21:56 批 rc09 成功=边界失败非必现；三表均无该 plan 痕迹。
