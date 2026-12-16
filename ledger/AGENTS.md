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
