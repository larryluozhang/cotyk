# P3 Attempt 状态机升级 + 结构化目标检测（记账：execution-lifecycle 三期）

## 启动前置（2026-12-12 owner 改定：可验收硬指标，替换原「影子期」说法）

原前置「P2 影子期 ≥1 周」作废：P2 Recovery Controller **没有实现 shadow 模式**
（代码里一上线即实跑，无 would-do 对照）；且文档要求的三项指标
（提前收工率/恢复成功率/语义分类准确率）**当前无任何统计出口**，无法客观判定。
改为下列硬指标，全部用 SQL/审计可复核：

### A. 观察窗（时间）
- P2 正式生效日 = **2026-12-10**（v0.11.2 合入 main 5526bb4）。
- 启动日 ≥ **2026-12-17**（满 7 天），且窗口内调度器心跳无「> 30 分钟断档超过 1 次」
  （`journalctl --user -u task-ledger-scheduler | grep TICK-HB`，实测 12-05~12-12
  45052 次心跳、最长断档 43.7 分钟、>30 分钟仅 1 次，据此定阈）。

### B. 恢复行为健康度（分母 = 窗口内 recovery_actions 总数）
- **升级 blocked 占比 < 20%**
  ```sql
  SELECT
    SUM(CASE WHEN action='escalate_blocked' THEN 1 ELSE 0 END)*1.0/COUNT(*)
  FROM recovery_actions WHERE created_at >= '2026-12-10';
  ```
  （若 action 命名不同，以实际枚举为准，等价判据为「因恢复预算耗尽/多次失败
  而升级到 blocked」那一类。）
- **恢复动作执行成功率 ≥ 80%**（status 落在 executed/completed 的比例）。
- 样本量保护：窗口内 recovery_actions **≥ 20 条**；不足 20 条则本项判
  「数据不足」，前置条件第 A 项满足即可启动，但报告中必须注明样本不足，
  且 P3 首版只允许开 admiralty 视图（见范围），不得直接接管调度决策。

### C. 关键回归零容忍（窗口内必须全为 0）
- 同一 attempt 因同一 failure 类型被重复处置 > 3 次（恢复预算失效）：
  ```sql
  SELECT COUNT(*) FROM (
    SELECT failure_id, COUNT(*) c FROM recovery_actions
    WHERE created_at >= '2026-12-10' GROUP BY failure_id HAVING c > 3);
  ```
- 恢复控制器导致的「任务被困在 running 状态且会话已死」超过 2 小时：
  以 events 中 `task.running` 后无任何后续事件且 attempt 无活动判据核算，必须为 0。

### D. 人工擦屁股率（趋势指标，如实记录即可，不设门槛）
- 窗口内 `human_intervention` / 总恢复动作，作为 P3 落地后的对比基线。

## 范围（首版收窄，分两期）

### 一期（本单交付）
- Attempt 升级为生命周期主体：RUNNABLE / AGENT_RUNNING / WAITING_MACHINE /
  WAITING_HUMAN / WAITING_EXTERNAL / RECOVERY_PENDING / ACCEPTANCE_PENDING /
  COMPLETED + 独立异常终态。**只做状态字段 + 迁移 + 读写接口，不改调度决策逻辑**
  （调度器继续按现有字段工作；新字段旁路写入，用于观测与对账）。
- 结构化进度输出（Devin 式）：status / current_task / completed_tasks / next_task /
  waiting_for 外部可查（REST 端点），不靠最终自然语言回复判断进展。
- 验收证据与执行状态关联；G0/G1/G2 与 execution 结果挂钩。

### 二期（一期运行 ≥3 天且新旧字段对账零漂移后另立单）
- 调度器改用 lifecycle_state 决策；统计看板（各后端提前收工率/恢复成功率/
  等待类型分布）。

## 验收（本单完成判据）
- 迁移脚本幂等，回滚脚本可执行（两套都给，附演练记录）。
- `lifecycle_state` 旁路值与现存 status/wait_kind 在全部历史 attempt 上对账一致
  （不一致项必须列出并解释，零未解释项）。
- REST 端点可查结构化进度，返回示例贴入报告。
- 全部单测通过；对账脚本作为工具提交（`scripts/audit_lifecycle_parity.py`）。

## allowed_paths（2026-12-12 修正：原声明缺 attempt_lifecycle.py/schema.sql/api.py，
## 导致连续两次 G1 越界打回）
```
ledger/attempt_lifecycle.py
ledger/schema.sql
ledger/api.py
ledger/core.py
ledger/dispatch.py
ledger/session_policy.py
ledger/recovery_controller.py
scripts/audit_lifecycle_parity.py
tests/
backlog/p3-attempt-statemachine.md
```
## 演练记录（迁移/回滚/对账，2026-12-17，批2 REJECT 补全）

对账/迁移/回滚全部收敛到 `scripts/audit_lifecycle_parity.py`（allowed_paths
内单一工具）。演练如下（临时库，测试自动验证，重复执行均通过）：

1. **迁移 up 幂等**：`python3 scripts/audit_lifecycle_parity.py --migrate --db <tmp>`
   连续执行两次：第二次不报错、不重写已迁移行（新增列=0、回填=0）。
   `ledger/core.py.__init__` 亦在每次初始化幂等 ALTER+回填，双重覆盖。
2. **回滚 down 可执行**：`... --rollback --db <tmp>` 删除 5 个 P3 列，
   输出「剩余 P3 列=无（已回滚）」；再次执行（幂等）仍退出 0。
3. **对账零漂移**：`... --db <tmp>` 对全部历史 attempts 比较持久化
   `lifecycle_state` 与实时投影 `migrate_status(status, wait_kind)`，
   输出「漂移=0」退出码 0；`--fix` 幂等可跑。
   - 旁路值由两处写入口同步：`core.py._transition`（attempt 状态迁移，
     落新 status 时同事务更新投影列）+ `recovery_controller.set_wait_kind`
     （wait_kind 变化影响 WAITING_* 细分，重算投影列）。
   - 读端 `get_attempt_progress` 恒用实时投影 `migrate_status(status,
     wait_kind)`，不依赖持久化列，杜绝「生命周期态恒定不变」。
4. **结构化进度写入方**：`Ledger.set_attempt_progress(...)` 在派发/交付时
   更新 `current_task/completed_tasks/next_task/waiting_for`（completed_tasks
   落 JSON 数组），并写 `attempt.progress` 审计事件。
## 批3 REJECT 修复记录（2026-12-17）

### 1) 对账零漂移（迁移后新建 attempt 不产生 NULL 漂移）
- `create_attempt` / `create_recovery_attempt` 的 INSERT 显式写
  `lifecycle_state=RUNNABLE`，新行不再落到 NULL。
- 迁移（`core.py.__init__` 与 `audit_lifecycle_parity.py --migrate`）的
  `ALTER TABLE attempts ADD COLUMN lifecycle_state` 改为
  `NOT NULL DEFAULT 'RUNNABLE'`（与 schema.sql 对齐）；其余结构化进度列
  也带 DEFAULT。老库 ALTER 不再产生 NULL。
- 实测复现：老库（删 P3 列）→ 迁移 → `Ledger.create_attempt` → 新行
  lifecycle_state=RUNNABLE（非 NULL）→ `audit_lifecycle_parity` 报「漂移=0」rc=0。

### 2) 旁路写点覆盖（直写 status 不经过 _transition）
- 新增 SQLite 自愈触发器 `attempts_lifecycle_state_sync`（schema.sql 与
  core.py 迁移/audit --migrate 同款，幂等）：任何写路径直改
  `attempts.status`（bind_attempt / plan_ops / migrate_session_bindings /
  core._transition 等）都按 `NEW.status + NEW.wait_kind` 重算
  `lifecycle_state`，持久化投影列恒与实时投影一致。
- 读端 `lifecycle_of()` 改为恒实时投影（不依赖持久化列），
  `get_attempt_progress` 亦实时投影——lifecycle_of()/看板绝不读落后值。
- 实测：旁路直写 status='launching'/'running'/'running'+WAIT_HUMAN/'stale'
  → lifecycle_state 分别=RUNNABLE/AGENT_RUNNING/WAITING_HUMAN/FAILED。

### 3) 结构化进度字段接线（派发/交付真实写入）
- `ledger/dispatch.py` 两处接线 `Ledger.set_attempt_progress`：
  - 派发（claim/launch）：`bind_attempt` 后写 current_task/next_task/
    waiting_for；
  - 交付（complete）：`_complete_attempt` 转 completed 前写 next_task/
    waiting_for 完成态。
- 补测试：`test_dispatch_wires_set_attempt_progress`、
  `test_dispatch_module_wires_progress_call` 验证接线存在且生效。
### 批3-REJECT 唯一未闭环修复（老库迁移后全库漂移，2026-12-18）
- 病灶：ALTER `NOT NULL DEFAULT 'RUNNABLE'` 会把存量行全填默认值 RUNNABLE，
  而回填查询只挑 `lifecycle_state IS NULL OR lifecycle_state=''` 的行 → 一条
  也选不中，回填=0 → 全部历史行停留在 RUNNABLE → 对账漂移 1914 条。
- 修法：`core.py.__init__` 与 `audit_lifecycle_parity.py --migrate` 在 ALTER
  前记录 `PRAGMA table_info(attempts)` 已有列集合；若 `lifecycle_state` 是本次
  实际新增的列，则对**全部存量行**按 `migrate_status(status, wait_kind)` 重写
  （覆盖默认 RUNNABLE），不再依赖 NULL/'' 判定。列已存在时（重复迁移）不重写。
- 补回归测试：`test_legacy_db_migrate_backfills_historical_rows`（老 schema 库
  含 completed/cancelled/running/stale 历史行 --migrate 后对账必须漂移=0）、
  `test_ledger_init_migrates_legacy_db_backfills_historical`（Ledger(path) 初始化
  老库把 completed 行回填为 COMPLETED）。合计 23 项单测全过。
