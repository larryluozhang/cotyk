# 预算追加（budget amendment）——人工重派禁止隐式清零总预算

## 背景（账本实证）
2026-12-18 合并 d15b01b9（commit a44a591）：`ledger/retry.py::_maybe_rework`
新增 task 级总预算闸 `max_dispatches = int(contract.get("max_dispatches", 8))`，
统计该 task 全部 `status != 'stale'` 的 attempts，到顶转
`blocked / dispatch_budget_exhausted` 并写事件 `task.budget_exhausted`。

问题：人工在 app/API 对 blocked 任务点 redispatch/takeover 直接
`blocked → pending`，下一次 tick 仍以 `n_all >= max_dispatches` 立即再
blocked——人工重派看起来无效；若为了"能重派"去改写 attempts 或放宽
max_dispatches，等于把真实执行账本清零。

## 要求（架构评审）
- 实际 attempts 永不清零、不减记；`attempts` 表不做任何删除/改状态来"腾预算"。
- 人工重派本身不重置预算；突破总预算只能走显式、可审计的 budget amendment。
- 追加必须绑定当前合同 hash，并留下理由；合同 hash 变了旧追加不自动继承语义
  （按 amendment 记录里的 contract_hash 判定有效性）。
- 追加有上限：单任务默认最多追加 2 次（contract `max_budget_amendments` 覆盖），
  每次默认 +4（contract `budget_amendment_step` 覆盖）。

## 实现
### ledger/api.py
- `ActionBody` 增加 `budget_amendment: Optional[bool] = False`、
  `amend_reason: Optional[str] = None`。
- `task_action` 在 redispatch/takeover 分支：若任务 `blocked` 且
  `blocked_reason ∈ {dispatch_budget_exhausted, attempts_exhausted,
  reworks_exhausted}`：
  - 未传 `budget_amendment=True` → 409（提示需显式追加，不提供隐式清零）。
  - 传了但 `amend_reason` 空/长度 < 10 → 400。
  - 都满足 → 校验追加上限（`max_budget_amendments`），写
    `task.budget_amended` 事件（幂等键 `${task_id}:${contract_hash}:${amendment_no}`，
    payload 含 action/reason/contract_hash/from_max_dispatches/to_max_dispatches/
    amendment_no），再执行既有 `transition_task(..., "pending")`（保留
    task.redispatched / task.takeover 事件）。
- 新增 `_budget_amendment_count(conn, task_id, contract_hash)`：仅统计 payload
  contract_hash 与当前合同 hash 相等的追加事件（空 hash 忽略）。

### ledger/retry.py `_maybe_rework`
- `base = int(contract.get("max_dispatches", 8))`
- `step = int(contract.get("budget_amendment_step", 4))`
- `n_amend` = 该 task 有效追加事件条数（同样按 payload contract_hash 对账）
- `effective_max = base + n_amend * step`，用它与 `n_all` 比较。
- `task.budget_exhausted` payload 增加 `effective_max`，保留
  `n_dispatches` / `max_dispatches`（后者记为 base，便于区分基线上限）。

### 测试
`tests/test_budget_amendment.py`：
- `test_blocked_budget_requires_explicit_amendment`：不带追加 → 409，状态保持 blocked。
- `test_amendment_records_event_and_increments_budget`：显式追加 → 200/pending +
  `task.budget_amended`；随后 attempts = base，retry tick 因 effective_max =
  base + step 不再 blocked。
- `test_amendment_requires_reason`：理由太短 → 400 且无事件。
- `test_amendment_cap`：已达追加上限 → 拒绝（文案含"上限"）。
- `test_attempts_never_deleted`：追加前后 attempts 行数不变。

## 设计取舍
- amendment 有效性按"事件 payload contract_hash == 当前 task.contract_hash"
  判定：合同变更后旧追加不自增预算，需针对新合同重新追加（可审计）。
- retry 侧不强制追加上限——上限只在 API 追加端点拦截；即使历史遗留超额事件
  存在，retry 仍按 `base + n_amend * step` 诚实计算，避免前台拒绝与后台闸
  口径不一致造成"永远 blocked 却无提示"。
- 不改 `_infra_exempt` 语义；不改 attempts 计数口径。
