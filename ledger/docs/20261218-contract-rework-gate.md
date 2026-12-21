# 任务：重派准入门 + 同指纹熔断 + 重试预算诚实化（防无限自愈）

## 背景（已由账本实证，不要重新争论）

2026-12-04~06，任务 1831755f 连跑 521 个 attempt（32 小时）：
- `ledger/gates.py::_run_gate` 对 G0 失败一律归档 `environment_infra_error`（G0 新增失败也归 ENVIRONMENT）；
- `ledger/gates.py::_record_environment_failures` 写 `environment_infra_error` artifact；
- `ledger/retry.py::_infra_exempt()` 看到最新 attempt 有该 artifact 就把 `reworks = max(0, reworks - 1)`，导致 `reworks` 永远到不了 `max_reworks`，task 永远 `changes_requested → dispatched → 失败 → changes_requested` 循环 515 次。

另一实证：G1 `contract_violation` 已正确转 blocked（保持不动）。G0 `dir_drift` / `origin_drift` 由 `dispatch.py` 写入 artifacts 并记 `attempt.failed`。

## 要做的改动（4 项，全部必须）

### 1. 移除 reworks 计数回退（ledger/retry.py）
- `_maybe_rework` 里 `if self._infra_exempt(task_id): reworks = max(0, reworks - 1)` 删除：**不得**先把环境失败计成一次 rework 再减一。
- `_infra_exempt` 若仍被用来豁免 `max_attempts`（`test_infra_failures_exempt_from_attempt_cap` 依赖的是 `infra_attempt_ids`，不是 `_infra_exempt`），保留方法但只做「不再扣 reworks」语义即可；其它引用（第 99 行 retry_budget 闸）保持原义。
- 环境类失败仍可豁免 `max_attempts` 的 *worker* 封顶，但必须受第 3 条的总预算约束。

### 2. 同指纹熔断（ledger/retry.py + ledger/gates.py）
- `ledger/gates.py::_run_gate` 在写 `record_validation(...)` 前，对 `status in ('failed','error')` 生成规范化指纹 `failure_fingerprint`，写入 `evidence["failure_fingerprint"]`：
  - G0：`G0:{failure_class or 'failed'}:{sha256(规范化失败签名)}`，规范化失败签名 = 若输出含 `新增失败 N 条` 取 `- ` 开头的用例列表排序后再做 sha256 前 16 位；否则取 output_tail 去掉时间戳/数字后的 sha256 前 16 位。**不要**把时间戳、临时路径、随机端口算进去。
  - G1：`G1:{failure_class}:{sha256(排序后的 invalid_paths)}` 前 16 位。
  - 没有 invalid_paths / 没解析出用例时仍要有一个稳定的指纹（如上）。
- `ledger/retry.py::_maybe_rework` 在进入重派（`changes_requested→dispatched` 或 `failed→pending`）**之前**：
  - 取该 task 全部历史 validations（`stale=0` 或全部）里的 `failure_fingerprint`；
  - 若最新 attempt 的指纹在更早的 attempt 已出现过 ≥1 次（即同指纹第 2 次出现）→ **不再重派**，`transition_task_guarded(task_id, 'blocked', payload={'blocked_reason':'repeated_failure_fingerprint', 'fingerprint': fp})`，并 `write_event` 一条 `task.repeated_failure_blocked`（幂等键含 task+fp）；通知里写明 fp 与「同指纹已重复，停止自动重派」。
  - 指纹取不到时退化为 `(gate, failure_class)` 组合作为键，别跳过熔断。
  - 只有**可重试的失败**才走重派；熔断对 worker 与 environment 指纹一视同仁（不改责任归属，只停自动重派）。

### 3. task 级总预算（ledger/retry.py）
- `_maybe_rework` 进入重派前加：`max_dispatches = int(contract.get('max_dispatches', 8))`，`n_all = attempts 表里该 task 全部 status != 'stale' 的行数`（**不计** `_infra`/`_exec_dir` 豁免——总预算必须含全部真实执行）；`n_all >= max_dispatches` → `blocked`，`blocked_reason='dispatch_budget_exhausted'`，写事件 `task.budget_exhausted`（幂等）。
- 顺序：总预算闸 → 指纹熔断 → 原 `max_attempts` / `max_reworks` 逻辑。

### 4. 测试（必须补，不许删旧断言）
- `tests/test_retry_e2_5.py` 追加：
  - `test_infra_exempt_does_not_rewind_reworks`：构造带 `environment_infra_error` artifact 的最新 attempt + changes_requested，给定足够多 reworks，断言不再因「减一」而绕开 `max_reworks`（即 `reworks_exhausted` 仍会触发）。
  - `test_repeated_fingerprint_blocks_redispatch`：两次 attempt 的 validation 写同一个 `failure_fingerprint` → `tick()` 后 task 变 `blocked`、`blocked_reason='repeated_failure_fingerprint'`、事件 `task.repeated_failure_blocked` 存在。
  - `test_dispatch_budget_exhausted`：`max_dispatches=2`、2 个非 stale attempt（其中一个是 infra 豁免类）→ tick 后 blocked / `dispatch_budget_exhausted`。
- `tests/test_g0_baseline.py` 追加：同一 G0 输出两次生成的指纹一致；不同失败用例集合生成不同指纹（可调用 `_failure_fingerprint` 或经 `_run_gate` 验证 `evidence["failure_fingerprint"]`）。
- `ledger/tests/test_fix19b_preflight_v11.py` 保持 prev 断言（environment_infra_error artifact 仍写），如新逻辑影响它可最小修正。
- `tests/test_retry_e2_5.py` 原 `test_rework_cap` / `test_attempts_cap` / `test_infra_failures_exempt_from_attempt_cap` 必须继续绿。

## allowed_paths（只能改这些）
ledger/retry.py, ledger/gates.py, ledger/recovery.py, tests/test_retry_e2_5.py, tests/test_g0_baseline.py, ledger/tests/test_fix19b_preflight_v11.py, backlog/rework-admission-gate.md

## 验证（g0 命令，必须显式失败消息）
python3 -m pytest tests/test_retry_e2_5.py tests/test_g0_baseline.py ledger/tests/test_fix19b_preflight_v11.py -q || { echo "FAIL: rework admission/fingerprint tests failed"; exit 1; }
另：改完跑一次 `python3 -m pytest tests/ ledger/tests/ -q`（既有基线 `tests/test_dispatch_e2_2.py::test_dir_drift` 允许失败，其它不得新增红）。把全量结果行贴进报告。

## 合同纪律
1. 产出必须写进 /home/larry/task-ledger 内；
2. 禁 /tmp 落产物；
3. 禁 git commit（走合并门禁）；
4. 禁构建/安装命令；
5. prompt 自包含；
6. 属于既有任务 2482a0c9 / 866dde6a 之后的新任务，与仓库内 draft 任务无冲突；开工先 `git fetch origin main` 并基于最新 main。
