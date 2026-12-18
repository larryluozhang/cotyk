## 派工 SOP（任何 agent 需要把任务入账本自动执行时）

**零上下文入口**（不需要懂合同/账本，一条命令）：
    ssh 146 "cd ~/task-ledger && python3 scripts/dispatch_nl.py '一句话任务描述'"
（账本数据库与调度器都在 146，`ssh 146` 走 Tailscale；旧入口 deck 已废弃勿用。
可选参数：--host mac/146、--backend codex/claude/kimi、--title、--dry-run。）
GLM 自动扩成合同 → 入账 → 调度器派给 codex/claude 执行 → 门禁 → 审批卡。

### 依赖声明（每次派单必做，服务端闸门强制执行）

派单前服务端自动查同仓在途任务（status 非 completed/cancelled/rejected）。
命中时必须二选一，缺则拒收：
1. `--deps <前序任务id>`：内容先后依赖（后者用前者产物/接口/数据结构），
   调度器阻塞至前序 merged；波次链式（W1→W2、P1→P2）后续必须挂前序；
   基础设施先行（桥/服务端/协议字段）消费方必须挂基础设施任务。
2. `--parallel-confirm`：无内容依赖确认并行——服务端记审计留痕；同仓活跃
   并行上限 2，超出请串行。并行任务的 prompt 应写"与 TASK-<前8位> 同仓并行，
   开工先 pull --rebase 对齐"。

多 realm：DB 路径 default 为 ~/task-ledger/data/task-ledger.db，
其它 realm 为 ~/task-ledger/data/realms/<realm>/task-ledger.db，
闸门对全部 realm 生效。

### 计划可追溯（owner 2026-12-18 立：记账派单必须有计划任务单供追溯）

派单产生任务必须同时有对应的计划行，否则计划区看不到、无法追溯：

- `plans` 表一行（status=materialized，objective=任务标题）
- `plan_nodes` 一行（task_id 指向该任务）
- `tasks.plan_id` / `tasks.plan_revision` / `tasks.stage_key` 非空
- `task_dependencies`（plan_id + plan_revision）保留该任务与 task_dependencies_legacy 的依赖边

**做法**：`dispatch_cli.py` 默认即走计划层（不带 `--direct`），批计划即启动；不要用 `--direct` 绕过计划区。
`dispatch_nl.py` 是旁路入口（直接 create_task 不建计划），用它派完须立即补挂单 stage 计划。

**自查**（每次派单后必跑）：
    ssh 146 "sqlite3 ~/task-ledger/data/task-ledger.db \"SELECT substr(task_id,1,8), status, CASE WHEN plan_id IS NULL OR plan_id='' THEN 'MISSING_PLAN' ELSE plan_id END FROM tasks WHERE created_at >= datetime('now','-1 hour') ORDER BY created_at DESC;\""

出现 MISSING_PLAN 即为违规派单：先补计划再放行。无计划任务数只减不增（基线 2026-12-18：166/494）。

补挂时注意（2026-12-18 实证）：146 库 `plan_nodes` / `plan_validations` 外键仍指向遗留 `plans_old`，
外部脚本需 `PRAGMA foreign_keys=OFF` 用原生 sqlite3 写入；`task_dependencies.plan_revision` 必须显式填 1
（plan_read 按 plan_id+plan_revision 过滤边）。
