# 任务：预算追加（budget amendment）——人工重派禁止隐式清零总预算

## 背景（已由账本实证）

2026-12-18 已合并 `d15b01b9`（commit a44a591）：`ledger/retry.py::_maybe_rework` 新增 task 级总预算闸
`max_dispatches = int(contract.get("max_dispatches", 8))`，统计该 task 全部 `status != 'stale'` 的 attempts，
到顶转 `blocked / dispatch_budget_exhausted` 并写事件 `task.budget_exhausted`。

问题：人工在 app/API 对 blocked 任务点 redispatch/takeover（`ledger/api.py::task_action`）直接
`blocked → pending`，下一次 tick 仍以 `n_all >= max_dispatches` 立即再 blocked——人工重派看起来无效；
而如果为了"能重派"去改写 attempts 或放宽 max_dispatches，就等于把真实执行账本清零。

要求（来自架构评审）：
- 实际 attempts 永不清零、不减记；`attempts` 表不做任何删除/改状态来"腾预算"。
- 人工重派本身不重置预算；要突破总预算只能走显式、可审计的 **budget amendment**。
- 追加必须绑定**当前合同 hash**，并留下理由；合同 hash 变了旧追加不自动继承语义（按 amendment 记录里的
  contract_hash 判定有效性，或简单记录并展示）。
- 追加有上限：单任务默认最多追加 2 次（可通过 contract `max_budget_amendments` 覆盖），每次默认 +4
  （可通过 contract `budget_amendment_step` 覆盖）。

## 要做的改动（全部必须）

### 1. ledger/api.py：`task_action` 支持显式追加
- `ActionBody` 增加可选字段：
  - `budget_amendment: Optional[bool] = False`
  - `amend_reason: Optional[str] = None`
- `action in ("redispatch", "takeover")` 时：
  - 若任务 `status == 'blocked'` 且 `blocked_reason` 属于
    `("dispatch_budget_exhausted", "attempts_exhausted", "reworks_exhausted")`：
    - 未传 `budget_amendment=True` → 返回 **409**，detail 说明"该 blocked 是预算耗尽，需显式 budget_amendment=true
      并附 amend_reason，不提供隐式清零"。
    - 传了但 `amend_reason` 为空/长度 < 10 → 返回 **400**，detail 说明需要说明追加理由（≥10 字）。
    - 都满足 → 走追加：
      - 写事件 `task.budget_amended`（aggregate_type='task'，aggregate_id=task_id，幂等键含
        `${task_id}:${contract_hash}:${amendment_no}`），payload 含
        `{action, reason, contract_hash, from_max_dispatches, to_max_dispatches, amendment_no}`。
      - 再执行既有 `transition_task(task_id, "pending", ...)`（保留原 task.redispatched / task.takeover 事件）。
  - 其他 blocked_reason 或非 blocked 状态的行为保持不变（兼容既有测试）。
- 不要改动 `cancel` 分支。

### 2. ledger/retry.py：预算闸读取追加
- `_maybe_rework` 的总预算闸改为：
  - `base = int(contract.get("max_dispatches", 8))`
  - 从 events 统计该 task 有效追加：`event_type='task.budget_amended'` 且 payload 的 `contract_hash` 等于
    当前 task 的 `contract_hash`（或为空则忽略）的条数 `n_amend`；
  - `step = int(contract.get("budget_amendment_step", 4))`；
  - `effective_max = base + n_amend * step`；用 `effective_max` 与原逻辑比较。
  - `max_amend = int(contract.get("max_budget_amendments", 2))`：`n_amend >= max_amend` 时，追加端点
    （见第 1 条）应拒绝并提示"已达追加上限"——**在 api.py 里实现这个检查**（读同样的事件计数），
    retry 侧只需按 effective_max 计算。
  - 事件写 `task.budget_exhausted` 时 payload 带上 `effective_max`（保留原 `n_dispatches`/`max_dispatches`）。
- 不得删改 attempts；不得改 `_infra_exempt` 语义。

### 3. 测试（必须补，不许删旧断言）
新文件 `tests/test_budget_amendment.py`（pytest，参考 `tests/test_retry_e2_5.py` 的 `fresh()`/`mk_task()` 风格，
或直接用 `Ledger` + 临时 db + FastAPI TestClient 调 `task_action`）：
- `test_blocked_budget_requires_explicit_amendment`：blocked(dispatch_budget_exhausted) 的 task 调 redispatch
  不带 `budget_amendment` → 409，状态保持 blocked。
- `test_amendment_records_event_and_increments_budget`：带 `budget_amendment=True` + `amend_reason` →
  200/pending，写 `task.budget_amended` 事件；随后构造 attempts 数 = base 的场景，retry tick 后
  因 effective_max = base+step 而**不再**blocked。
- `test_amendment_requires_reason`：reason 太短 → 400，且无事件。
- `test_amendment_cap`：已有 2 次追加时再追 → 拒绝（409 或 400，明确错误文案含"上限"）。
- `test_attempts_never_deleted`：追加流程前后 attempts 行数不变。

## allowed_paths（只能改这些）
ledger/api.py, ledger/retry.py, tests/test_budget_amendment.py, backlog/budget-amendment.md

## 验证（g0 命令）
python3 -m pytest tests/test_budget_amendment.py tests/test_retry_e2_5.py -q || { echo "FAIL: budget amendment tests failed"; exit 1; }

改完另跑 `python3 -m pytest tests/ -q`（既有基线 `tests/test_dispatch_e2_2.py::test_dir_drift` 允许红，其它不得新增红），把结果行贴进报告。

## 合同纪律
1. 产出必须写进 /home/larry/task-ledger 内；
2. 禁 /tmp 落产物；
3. 禁 git commit（走合并门禁）；
4. 禁构建/安装命令；
5. prompt 自包含；
6. 开工先 `git fetch origin main` 并基于最新 main（已含 a44a591）。
