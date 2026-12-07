# Task Ledger · E2.1 工程规格（2026-11-13 四轮 ChatGPT 评审冻结版）

> 总纲：**任何外部动作，只要不能证明已经成功，就必须被视为结果未知；
> 结果未知时，禁止执行不可逆的重复动作。**
> spawn 未知→不重复 spawn 先对账；cancel 未知→不标 cancelled 先确认；
> 验收未知→不判通过；批准未知→不执行合并；workspace 未知→不删不覆盖。

## 1. 范围

E2.1 = 账本核心：schema、状态机（CAS+事务+事件原子性）、幂等写入、启动恢复、备份。
**不含**：ACP spawn、CLI 执行、G0/G1/G2 编排（E2.2-E2.6）。
判据：通过第 7 节六组故障注入测试 + 三个数据库级测试，否则不做 E2.2。

## 2. Schema（ledger/schema.sql）

七表：`tasks / task_dependencies / attempts / validations / artifacts / merge_requests / events`。

关键设计：
- **tasks.version** 乐观锁；每次合法迁移 version+1。
- **events** 与状态更新**同一事务**写入；`UNIQUE(aggregate_type, aggregate_id,
  aggregate_version)` 保证一版本一事件；`UPDATE … WHERE status=old AND version=v`
  影响行数=0 则整个事务回滚（不许写"成功"事件）。
- **attempts**：每次执行独立建模，`UNIQUE(task_id, attempt_no)`；`dispatch_id`
  UNIQUE 作派单幂等键；`supersedes_attempt_id` 记录替代链；合同/依赖快照
  创建时冻结（attempt 级只读）；`lease_until` 心跳租约（非进展证明）。
- **validations**：`idempotency_key` UNIQUE 去重 HTTP 重试；
  `validation_run_id` 区分重跑历史；旧 attempt 的结果标 `stale=1` 不参与门禁。
- **merge_requests**：批准绑定 head_sha/target_branch/target_base_sha/三验收 id；
  `approval_token_hash` 只存哈希；批准后 SHA 变 → 批准失效（不在本模块，
  E2.6 消费这些字段）。
- **task_dependencies**：PK(task_id, depends_on, plan_revision)；
  v1 仅 dependency_type='required' + on_failure='block'，DAG 变更=新 plan_revision，
  运行中 attempt 的快照永不可变；要改=取消旧 attempt 重派（supersedes 链）。

## 3. 状态机

### 3.1 task 主状态
```
draft → pending | cancelled | superseded
pending → dispatched | cancelled | blocked | superseded
dispatched → running | failed | blocked | cancel_requested
running → reviewing | failed | blocked | cancel_requested
reviewing → changes_requested | awaiting_merge | failed
changes_requested → dispatched | cancelled      （返工=新 attempt）
awaiting_merge → merged | changes_requested | cancelled
blocked → pending | cancelled | superseded      （可解除阻塞）
failed → pending | cancelled | superseded       （可重试）
cancel_requested → cancelled | failed           （清理失败不得假装取消成功）
merged / cancelled / superseded：终态
```
侧支语义：`cancel_requested` 是请求态，确认 CLI 退出+workspace 安全后才 `cancelled`；
`blocked` 必须带 `blocked_reason`。

### 3.2 attempt 状态
```
created → launching → running → completed | failed
running → suspected（租约缺失）→ running（恢复）| lost
任意 → cancel_requested → cancelled | cancelled_with_recovery_required
stale：被新 attempt 取代或结果过期，终态
```
`lost ≠ 代码丢失`：先查 workspace 的 git/文件事实再决定（E2.3 接线）。

### 3.3 合法迁移校验
`TRANSITIONS` 表是唯一权威；非法迁移抛 `IllegalTransition`，状态与 version 不变。

## 4. 事务边界（铁律）

1. 状态 UPDATE + event INSERT 必须同事务；`BEGIN IMMEDIATE`。
2. CAS：`UPDATE … SET status=?, version=version+1 WHERE task_id=? AND status=? AND version=?`，
   rowcount==1 才继续，==0 抛 `VersionConflict` 回滚。
3. 所有写入口接受 `idempotency_key`：命中已存在 event 则直接返回首次结果（不重复生效）。
4. 多步写（如 create_attempt + 状态推进）包在同一事务。
5. `occurred_at`（外部发生）与 `recorded_at`（入账）分列；处理顺序以
   aggregate_version 与写入序为准。

## 5. 启动恢复（E2.1 落最小版）

调度器启动：取进程唯一锁 + 新 `scheduler_epoch` → 对账（读侧）：
- attempt in (launching,running) 且租约过期 → 标 `suspected`，**绝不自动重派**
  （重派是 E2.2+ 在证据充分时的动作，E2.1 只要求落点正确）。
- task in dispatched/running 但其 attempt 全部 stale/suspected → `blocked`+
  `blocked_reason='attempt_unconfirmed'`。
- 恢复动作全部写 event（reason_code），"安全停下等人工"视为成功恢复。

## 6. 备份

- 热备用 SQLite Backup API（`Connection.backup()`），禁止直拷 .db/.wal。
- 目标：146 存储盘（/mnt/存储/task-ledger-backup/），systemd timer 每日。
- 每周恢复演练：恢复到临时目录、行数核对、只读实例能查未终态任务。
  （E2.1 交付演练脚本 `scripts/backup.py` + `scripts/restore_check.py`。）

## 7. 故障注入测试矩阵（一票否决）

| 组 | 文件 | 必过断言（节选） |
|---|---|---|
| A 状态迁移 | tests/test_transitions.py | 合法迁移 version+1+1 event；非法迁移拒绝且无副作用；并发 CAS 只一成功；同态重设幂等 |
| B 事件原子性 | tests/test_atomicity.py | 事务中 kill（env LEDGER_KILL_POINT）：无半状态、无"状态变而事件缺"；重复 idempotency_key 只生效一次 |
| C DAG 与冻结 | tests/test_dag.py | A→B→C 成、A→B→C→A 拒环、自依赖拒；attempt 快照=当时 plan_revision；运行中改依赖拒；supersedes 链完整 |
| D Attempt 幂等 | tests/test_attempts.py | 同 dispatch_id 不建第二 attempt；attempt_no 递增且唯一约束；失败重试保留旧记录 |
| E 并发与恢复 | tests/test_concurrency.py | 10 并发写无损坏；SIGKILL 后事务原子；schema 迁移中断重启状态明确；备份→恢复→计数核对 |
| F 启动对账 | tests/test_recovery.py | launching/running 租约过期→suspected 不重派；dispatch 未知→blocked 不猜；cancel_requested 恢复后继续取消语义 |

数据库级三测：事件/状态版本一致性；events 重建投影与 tasks 表比对；
备份恢复演练（脚本化）。

## 8. 反目标（明确不做）

stages 表、route_decisions 独立表、Event Bus、多主机/多写者、完整 event sourcing、
自动合并。进展健康工具级埋点（E2.3 前用租约+截止+人工接管兜底）。

## 9. 计划层（Plan Layer，T1 起生效）

Plan 是 tasks 的父对象：一个方案（plan_id+revision 联合主键）带多个 Stage，每个 Stage 落成一条 task。JSON Schema 见 `schemas/plan-v1.schema.json`（day-one 字段，手写校验，不引第三方库）。

### 表职责（一句话 each）
- `plans`：方案正本（plan_json + plan_hash 冻结），状态机 proposed→…→materialized/rejected/cancelled/superseded。
- `task_dependencies`：计划内 DAG 边（predecessor/successor task 对，condition ∈ completed/gates_passed/merged，on_failure 策略），UNIQUE 到 (plan_id, plan_revision, 前驱, 后继)。
- `plan_validations`：计划级验收（validator_type ∈ rule/llm_reviewer/human，gate ∈ P0-P5）。
- `tasks` 新增三列：plan_id / plan_revision / stage_key，部分唯一索引 idx_tasks_plan_stage 保证同 plan revision 内 stage 唯一。
- 事件：复用 events 表，aggregate_type='plan'，event_type ∈ plan_proposed / plan_reviewed / plan_approved / plan_materialized / plan_rejected / plan_superseded。

### 与 attempt 级门禁的关系
plan_validations（P0-P5）是计划级验收；现有 validations（G0/G1/G2）是 attempt 级门禁。两者并存，gate 编号不许混用。

### 迁移
`ledger/plan_layer.py` 的 migrate_up/migrate_down（幂等、单事务），Ledger.__init__ 打开库即自动 migrate_up。历史遗留的同名 E2.1 旧 task_dependencies 表自动改名为 task_dependencies_legacy（数据保留，core.py 旧逻辑改指 legacy 表），migrate_down 可完整还原降级。

### v1 明确不做
动态 DAG（运行中改边）、条件分支 Stage、跨 plan DAG、自动 merge。

## 10. DAG v0：依赖感知调度（T5）

定位：不做独立 DAG 引擎，只在调度器/门禁上加依赖感知。实现集中在 `ledger/dag.py`（纯查询 + 可注入 ssh/bridge），`dispatch.py` / `gates.py` 最小接线。

### Ready 判定（dispatch.tick）
- 每 tick 对 `ready_tasks()`（pending 集合）逐任务调 `dag.task_ready`：未满足的不派单，首次等待写一次 `dependency_wait_started` 事件（写前查重，防每 tick 刷屏）。
- condition 语义：
  - `completed`：上游 task status ∈ ('awaiting_merge', 'merged')；
  - `merged`：上游 task status = 'merged'；
  - `gates_passed`：上游当前有效 attempt（latest_attempt 且状态不在 failed/lost/cancelled/stale 等失效集）的 required_gates（缺省 G0/G1）全部有最新非 stale 的 passed 记录。
- 依赖全部满足、真正派单时写 `dependency_satisfied` + `task_released` 事件（各一次，查重）。

### SHA 快照（派单时冻结）
- `_dispatch` 创建新 attempt 后写 `attempts.dependency_snapshot` = `{"snapshot_version":1,"dependencies":[{"task_id","condition","sha"}]}`。
- `dag.upstream_shas`：每个前驱取"当前代表 SHA"——优先其最新 merge_request 的 head_sha（'sha|statushash' 取 '|' 前段）；无 MR 则取其最新 completed attempt 对应 worktree 分支 HEAD（bridge get_worktree → ssh `git rev-parse HEAD`）。sha 全部查不到 → 空列表（视为无快照可用）；个别查不到的依赖项 sha 记 ""。

### stale 检测（gates.py，保守规则）
- 门禁聚合全过、转 awaiting_merge 之前调 `dag.stale_check`：读该 task 最新 attempt 的 dependency_snapshot，逐依赖比 sha——快照非空且与 upstream_shas 当前值不同 → stale。
- stale：不转 awaiting_merge，task 保持 reviewing，写 `dependency_invalidated` 事件（上游、旧 sha、新 sha）并 notify 提示需基于新基线 rebase 后重跑门禁；不自动 rebase。
- 不判 stale 的情况（查不出 ≠ 过期）：无快照（旧 attempt）、上游 sha 查不到、快照 sha 为空。

### on_failure（v1 仅 block 语义）
- dispatch.tick 调 `dag.propagate_failure`：前驱进入明确失败终态（failed/cancelled）时，后继写一次 `dependency_blocked` 事件（payload 含前驱与 on_failure 值）并保持 pending，人工决定。
- `continue_with_warning` / `skip_optional`：同样只写事件 + notify 提示人工，不自动放行。

### 事件版本对齐
task 聚合事件（dependency_* / task_released）由 dag.record_event 写入，占用 tasks.version 序列（version+1），与 transition_task 的事件版本互斥对齐，满足 events 唯一约束。

### v1 明确不做
条件表达式依赖、条件分支 DSL、循环、动态子图、跨 plan DAG、可视化、自动 rebase。

## 计划审批流（T6a）

Plan 从提交到批准到物化的闭环：**审批唯一入口在 app 待处理区（inbox 计划卡），共享同一 approval_token**（FEISHU-RETIRE：飞书三命令通道已退役）。

### 流程（文字版）
```
submit_plan(plan_json)
  → INSERT plans(status='proposed')
  → plan_gate.evaluate_plan（registry=data/resource_registry.json；逐 H 组检查
    映射为 P0-P5 写 plan_validations(validator_type='rule')：H0/H1/H4→P4、
    H2/H3/H6→P3、H5→P2）
  ├─ overall=reject → status='rejected'，notify 明细，结束（不进 reviewer）
  └─ 否则 plan_reviewer.review_plan（shadow，可注入 LLM）
       → plan_validations(validator_type='llm_reviewer', gate='P1'，verdict=聚合)
  → status='awaiting_approval' + approval_token(32hex) 落行
  → 发审批卡通知（app 待审核区操作）+ events: plan_proposed / plan_reviewed / plan_awaiting_approval

approve_plan(prefix, token)   reject_plan(prefix, token, reason)   revise_plan(prefix, token, instruction)
  → token+status 校验           → status='rejected' + event + notify    → 作废 token、status 回 'proposed'
  → plan_compiler.materialize                                            + event plan_revise_requested
    （共享审批事务、幂等）                                            （v1 不自动出新 revision，
  → status='materialized' + notify                                        等主控对话修订）
```

### 审批命令（FEISHU-RETIRE：飞书三命令已退役，统一走 app）
- 批准 → app 待审核区 `POST /api/v1/plans/{prefix}/action {action:approve}` → 物化入账
- 拒绝 → app 待审核区 `POST /api/v1/plans/{prefix}/action {action:reject, reason}` → status=rejected
- 要求修改 → app 待审核区 `POST /api/v1/plans/{prefix}/action {action:revise, reason}` → 回 proposed，作废 token

### app API（ledger/api.py）
- `GET /api/v1/inbox`：新增 `kind='plan_approval'` 条目（plans status='awaiting_approval'：plan_prefix / objective / mode / risk / stage_count / gate_overall / reviewer_verdict / findings 计数 / approval_token）。
- `POST /api/v1/plans/{prefix}/action`：body `{action: approve|reject|revise, token, reason?}`，审批走 plan_flow 同一函数。不改现有 `/approve`（MR 级）语义。

### CLI
- `python3 scripts/plan_submit.py --plan plan.json [--db PATH]`：提交计划并打印审批卡；0 成功 / 1 失败。

### 前缀/token 规则
前缀唯一匹配（LIKE prefix%，多匹配且无法唯一定位 awaiting_approval 行 → 409 歧义）；token 精确比对（secrets.compare_digest），错 token 报 403 且不改状态。v1 不做过期（plans 无过期字段）。

### 实现注记
- gate 与 compiler 的 depends_on 形状差异（str vs {stage,condition}）由 plan_flow._gate_view 在评估前转换，落库/物化用 compiler 形状。
- approve_plan 在 `BEGIN IMMEDIATE` 后校验 token/status，审批记录与物化共享连接和事务；compiler 用 SAVEPOINT 原地更新占位行，任何失败整体回滚，原 token 可重批。提交期 events 永不删除，plan_proposed/plan_materialized 均按聚合 MAX+1 追加；重复批准幂等返回已有映射。
- notify 可注入（测试禁真发）；reviewer LLM 可注入（禁真网关）；ssh 探测在测试中 mock。

### v1 明确不做
token 过期、批量 merge 审批（=T6b）、计划级自动执行（批准后仅物化，派单仍走既有调度）。
