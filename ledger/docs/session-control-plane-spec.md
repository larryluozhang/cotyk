# **COTYK Control Plane：重复对话痼疾的结构性根治**

我先给出一个明确判断：

**这不是 Session Reuse Bug，而是 Session Lifecycle 缺少权威状态机和唯一所有权的问题。**

你们五轮补丁所修复的都是局部故障，但系统的核心决策一直没有改变：

```
try:
    session = reuse_previous_session()
except Exception:
    session = create_new_session()
```

这个设计天然鼓励重复对话。

只要复用过程遇到任何不确定性，系统就会通过创建新会话恢复运行。五轮补丁只是不断缩小 `except` 的触发范围，并没有改变这个架构。

我建议这次不再增加第六个复用判断补丁，而是实施一次范围很小、但改变数据所有权的结构性改造。

## **一、首先冻结三个核心不变量**

不变量 1

**一个 Task 至多有一个活跃 Attempt。**

不管 Scheduler tick 多少次，不管多少个 Dispatcher 同时运行，都不能产生第二个活跃 Attempt。

不变量 2

**一个 Task 至多有一个占用会话槽位的 Session Binding。**

包括正在创建、可复用、运行中、可疑、状态未知、隔离中和等待终结的会话。

特别是 UNKNOWN 和 QUARANTINED 不能释放槽位。

不变量 3

**任何新建 Session 都必须有可审计的创建理由和唯一幂等键。**

没有明确 reason_code，数据库不得接受创建请求。

复用检查失败不构成创建理由。

我还建议补充第四条：

**Attempt 是一次执行，Session 是任务的对话资产。两者不是一一对应关系。**

例如：

```
Task-100
  │
  ├── Attempt-1
  │     └── Session-A
  │
  ├── Attempt-2（返工）
  │     └── Session-A（续会话）
  │
  ├── Attempt-3（再次返工）
  │     └── Session-A（续会话）
  │
  └── Attempt-4（旧会话确认损坏后）
        └── Session-B（新 generation）
```

Session-A 可以服务多个历史 Attempt，但同一个 Task 在任意时刻只能有一个活跃会话绑定。

这也是后面四个问题的统一出发点。

# **Q1. 不变量工程：在 SQLite 数据层强制唯一性**

我的建议是：

**增加一张** `task_sessions` **表，配合两个 Partial Unique Index。**

不需要另建庞大的 Session Management 微服务，也不需要重写现有 attempts 和 events。

## **1.1 增加 task_sessions**

这张表是新增的 Session 权威登记表。

现有 bridge session meta 文件降级为 CLI 会话元数据和运行状态的投影，不再决定一个 Session 是否属于哪个 Task。

建议结构：

```
CREATE TABLE task_sessions (
    binding_id TEXT PRIMARY KEY,

    task_id TEXT NOT NULL,
    generation INTEGER NOT NULL,

    idempotency_key TEXT NOT NULL UNIQUE,

    external_session_id TEXT,

    state TEXT NOT NULL CHECK (
        state IN (
            'CREATING',
            'READY',
            'RUNNING',
            'IDLE_REUSABLE',
            'SUSPECT',
            'UNKNOWN',
            'QUARANTINED',
            'TERMINATING',
            'CLOSED',
            'INVALID',
            'ORPHANED'
        )
    ),

    create_reason_code TEXT NOT NULL,
    create_evidence_json TEXT NOT NULL,

    resolved_target_json TEXT NOT NULL,
    target_fingerprint TEXT NOT NULL,

    worktree_id TEXT,

    created_for_attempt_id TEXT,

    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen_at TEXT,
    last_progress_at TEXT,

    terminal_reason_code TEXT,

    UNIQUE(task_id, generation),

    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);
```

注意两个设计。

**第一，binding****_****id 与 external****_****session****_****id 分离。**

`binding_id` 是 COTYK 自己生成的会话绑定身份。

`external_session_id` 是 Claude、Codex、Kimi 实际返回的会话 ID。

这样即使 CLI 创建过程还没有返回真实 session ID，也可以先在 Ledger 中建立权威占位记录。

**第二，generation 是单调递增的。**

例如：

```
task-100 / generation-1 / Session-A
task-100 / generation-2 / Session-B
task-100 / generation-3 / Session-C
```

历史 Session 永远保留，不通过复用同一个 ID 或物理删除重新制造历史。

## **1.2 用部分唯一索引锁死每任务一个活跃 Session**

```
CREATE UNIQUE INDEX uq_task_active_session
ON task_sessions(task_id)
WHERE state IN (
    'CREATING',
    'READY',
    'RUNNING',
    'IDLE_REUSABLE',
    'SUSPECT',
    'UNKNOWN',
    'QUARANTINED',
    'TERMINATING'
);
```

这是本次改造最重要的数据库约束。

SQLite 的 UNIQUE Partial Index 可以只针对满足 WHERE 条件的记录强制唯一，不影响已经终结的历史记录。

SQLite+1

因此：

```
Task-100 / Session-A / IDLE_REUSABLE    ✅
Task-100 / Session-B / CREATING         ❌ UNIQUE constraint failed
```

即使两个 Scheduler 同时执行创建，也只有一个事务能够获得活跃会话槽位。

特别强调：

`UNKNOWN`、`SUSPECT`、`QUARANTINED` 必须占据唯一索引。

因为这些状态恰好代表系统还不能证明旧 Session 已经安全退出。

不能因为“不知道它在哪里”就允许创建第二个。

## **1.3 Attempt 也需要同样的数据库约束**

在现有 attempts 增加一个明确的执行槽位字段，或者使用统一的活跃状态集合。

我更倾向于显式状态：

```
CREATE UNIQUE INDEX uq_task_active_attempt
ON attempts(task_id)
WHERE status IN (
    'created',
    'dispatched',
    'starting',
    'running',
    'awaiting_result',
    'verifying'
);
```

状态名称需要映射到你们实际的 attempts schema。

必须确保：

- 旧 Attempt 进入终态后才允许新 Attempt 占据槽位。

- 一个 Attempt 进入返工结束流程，不能让另一个 Attempt 同时运行。

- G2 验收尚未完成时，不能因为一次重复 tick 又生成一个新的执行 Attempt。

如果你们希望比状态列表更稳定，可以改为 `execution_slot_held` 显式字段，再用 Partial Unique Index：

```
CREATE UNIQUE INDEX uq_task_attempt_slot
ON attempts(task_id)
WHERE execution_slot_held = 1;
```

## **1.4 事件与状态必须在同一个事务提交**

这个细节不能遗漏。

当 Scheduler 决定创建新 Session 时：

```
BEGIN IMMEDIATE

1. 检查是否已有活跃 Session
2. 检查是否允许创建
3. 生成 generation
4. 插入 task_sessions，state=CREATING
5. 写入 session.create_decided
6. 写入 session.create_requested

COMMIT
```

实际调用 Bridge 放在事务提交之后。

如果插入任务会话绑定和事件其中任何一步失败，整个事务回滚。

`BEGIN IMMEDIATE` 能在事务开始时取得 SQLite 写事务资格，让并发写入竞争在数据库层序列化；若其他写事务正在进行，会得到 SQLITE_BUSY，需要有限退避后重试。

SQLite+1

**不要把网络调用放在 SQLite 事务内部。**

网络调用失败和数据库事务无法形成真正的原子事务，应通过后面的幂等请求与待处理状态解决。

## **1.5 一个需要明确的部署前提**

你们目前是 deck 上的 SQLite + systemd 调度器。

我建议继续保持：

- SQLite 数据库只在 deck 本地磁盘。

- 所有调度写操作通过唯一的 Task Ledger API / Scheduler Writer。

- 其他主机不能直接打开共享 SQLite 文件。

- 未来如果存在双 Scheduler，通过数据库租约和 fencing token 防止旧主控继续派单。

不能把 SQLite WAL 数据库放到三个主机共同挂载的网络文件系统上，指望 Partial Index 自动替你解决跨主机一致性。

**Q1 冻结结论：新增 task****_****sessions + 两个 Partial Unique Index；唯一性由数据库保障，应用层只负责提出合法状态迁移。**

# **Q2. 会话创建幂等：从调度器到 Bridge 双层去重**

这里不能只做一个 UUID 幂等键。

因为你们存在一个典型的分布式故障窗口：

```
Scheduler
   |
   | POST /sessions
   v
Bridge
   |
   | CLI 创建成功
   v
Claude / Codex / Kimi
   |
   | 返回 session_id
   v
Bridge 保存 meta
   |
   X Bridge 此时崩溃
   |
Scheduler 超时，不知道是否创建成功
   |
   v
Scheduler 重试
```

如果没有端到端幂等，第二次请求就可能再创建一个会话。

我建议采用：

**Ledger 负责分配唯一会话身份，Bridge 负责幂等执行，CLI Adapter 负责崩溃后的结果对账。**

## **2.1 幂等键不能包含 attempt_id**

这是一个关键设计选择。

你们的返工原则是同一任务尽量复用原对话。

因此：

```
错误：
task_id + attempt_id
```

因为每次返工生成新的 attempt_id，就会导致新幂等键，无法识别这是同一个 Session 的创建请求。

正确设计：

```
session_idempotency_key =
    cotyk:{environment}:{task_id}:session:{generation}
```

示例：

```
cotyk:prod:task-100:session:1
cotyk:prod:task-100:session:2
```

含义：

- 同一 generation 的所有创建重试，必须使用相同 key。

- Attempt-1、Attempt-2、Attempt-3 续用同一个 generation。

- 只有前一个 Session 被正式终结，才可以递增 generation。

- 不允许因为 HTTP 超时、Bridge 断连、重复 tick 自动增加 generation。

建议同时对请求内容计算：

```
request_hash =
    SHA256(
        task_id
        + generation
        + resolved_target
        + worktree_id
        + contract_hash
    )
```

相同 idempotency_key 但不同 request_hash，Bridge 应返回冲突，而不是把它当成一个新的创建请求。

## **2.2 另设执行 turn 幂等键**

Session 创建幂等不等于 Agent 执行幂等。

还需要防止：

同一个 Attempt 因重复 tick 被重复提交两次 Prompt。

建议：

```
turn_idempotency_key =
    cotyk:{environment}:{task_id}:
    session:{generation}:
    attempt:{attempt_id}:turn:{turn_sequence}
```

这样：

| 操作                    | 幂等键                                             |
| --------------------- | ----------------------------------------------- |
| 创建 Session            | task_id + generation                            |
| 续用 Session 启动 Attempt | session_binding_id + attempt_id + turn_sequence |
| 获取 Session 状态         | session_binding_id                              |
| 终结 Session            | session_binding_id + terminal_operation_id      |

最关键的是：

**重复创建请求和重复启动执行请求必须分别去重。**

否则你们即使不再创建重复对话，也仍然可能在同一个对话中重复执行任务。

## **2.3 Ledger 侧：将 Session 创建变成持久化请求**

在刚才的事务中插入 `task_sessions`：

```
state = CREATING
binding_id = UUID
generation = 1
idempotency_key = 固定值
```

这个 row 本身就承担待处理创建请求的职责，暂时不必增加专门的 Session Outbox 表。

Dispatcher 只处理：

```
SELECT *
FROM task_sessions
WHERE state = 'CREATING';
```

每次调用 Bridge 都使用同一个 idempotency_key。

Bridge 返回以后：

```
CREATING
    ↓
READY
```

Bridge 暂时不可用：

```
CREATING
    ↓
UNKNOWN
```

不能把 UNKNOWN 改成 CLOSED，再重新建一个。

这里要注意：`CREATING` 应有独立的创建执行租约，多个 Dispatcher 不能同时执行同一条创建请求。租约需要 fencing token，而不是只用一个本地 Python Lock。

## **2.4 Bridge 侧：建立持久化幂等登记**

你们目前 session meta 文件不适合承担这个职责。

建议每台 Bridge 主机增加一个轻量 SQLite：

```
CREATE TABLE bridge_session_requests (
    idempotency_key TEXT PRIMARY KEY,

    binding_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,

    state TEXT NOT NULL CHECK (
        state IN (
            'RECEIVED',
            'LAUNCHING',
            'CREATED',
            'FAILED_DEFINITE',
            'UNKNOWN',
            'TERMINATED'
        )
    ),

    external_session_id TEXT,

    process_pid INTEGER,
    process_started_at TEXT,

    response_json TEXT,

    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

Bridge 收到请求后的逻辑：

```
def create_session(request):
    with db.immediate_transaction():
        existing = find_by_key(request.idempotency_key)

        if existing:
            assert existing.request_hash == request.request_hash
            return replay_or_reconcile(existing)

        insert_request(
            idempotency_key=request.idempotency_key,
            binding_id=request.binding_id,
            request_hash=request.request_hash,
            state="RECEIVED",
        )

    return launch_session_once(request)
```

其中 `launch_session_once` 绝不能脱离持久化登记执行。

### **重复请求的返回规则**

| Bridge 中已有记录    | 重复请求行为                              |
| --------------- | ----------------------------------- |
| RECEIVED        | 继续原请求                               |
| LAUNCHING       | 查询原启动结果，不重新启动                       |
| CREATED         | 返回同一个 external_session_id           |
| FAILED_DEFINITE | 返回原失败结果，等待 Ledger 明确终结后换 generation |
| UNKNOWN         | 对账，不允许再次 launch                     |
| TERMINATED      | 返回已终结，不能复活同一个请求                     |

当同一个 key 对应不同 request_hash 时，返回 `IDEMPOTENCY_CONFLICT`。

## **2.5 一个必须诚实面对的工程限制：外部 CLI 的 exactly-once**

这里有个问题不能靠数据库魔法解决。

假设：

```
Bridge 已经启动 Codex
Codex 已经创建 rollout
Bridge 尚未保存 rollout ID
Bridge 突然断电
```

如果 Codex 没有提供可靠的客户端指定会话 ID，也没有提供可通过幂等键查询创建结果的接口，Bridge 无法凭空知道刚才创建的是哪一个 Session。

因此，仅靠 Ledger 和 Bridge 两个 SQLite，无法保证外部 CLI 副作用的严格 exactly-once。

我的建议是明确实现两种能力：

**能力 A：优先使用可预分配身份的 Adapter。**

如果对应 CLI 版本支持客户端指定 Session ID，使用 Ledger 生成的 `binding_id` 作为指定身份。

**能力 B：无法预分配时，采用保守对账。**

Bridge 启动 CLI 时：

- 设置环境变量 `COTYK_BINDING_ID`。

- 设置 `COTYK_CREATE_KEY`。

- 保存启动前的 session store 快照。

- 记录进程 PID、进程启动时间和工作目录。

- 捕获 CLI 创建的 session ID / rollout ID。

- 将该 ID 与 binding_id 建立映射。

Bridge 重启后，先扫描：

1. 是否有带该 key 的执行进程。

2. 是否有对应的新 session / rollout 文件。

3. 是否已有对应 meta。

4. 是否有已经创建但未完成登记的会话。

无法确定时进入 UNKNOWN，不再 launch。

这意味着你们追求的是：

- 正常路径严格幂等。

- 已知结果可重放。

- 不确定结果不重复执行。

- 通过对账处理崩溃窗口。

对于不能提供外部幂等能力的 CLI，**安全的选择是允许暂时停住任务，不允许用再创建一次来掩盖不确定性。**

## **2.6 双 Scheduler 也必须考虑**

你们虽然目前使用单一 systemd 调度器，但 Q2 要求覆盖双调度器。

建议：

```
Scheduler A ──┐
              ├── Task Ledger API ── SQLite
Scheduler B ──┘
                       |
                       v
                 Session Allocator
```

Ledger 侧的 UNIQUE Index 是最终裁判。

调度器的租约：

```
scheduler_id
leader_epoch
lease_until
heartbeat_at
```

每次获得领导权时递增 `leader_epoch`。

所有 Dispatch / Create 操作携带该 epoch。旧 Scheduler 即使恢复运行，也不能继续提交过期决策。

注意：Bridge 也要对创建请求做 fencing 检查，避免旧 Dispatcher 在新 Dispatcher 接管后继续启动执行。

**Q2 冻结结论：创建幂等键按 task****_****id + generation；执行幂等键按 session + attempt + turn；Ledger 和 Bridge 双层持久化去重；外部结果不明时 UNKNOWN 阻塞，不盲目重建。**

# **Q3. 复用语义重做：不要把进程活着当成 Session 活着**

我建议废弃现有笼统的：

```
is_session_reusable()
```

改成一个有明确结果分类的：

```
probe_session(binding_id) -> ProbeResult
```

因为 Session 的活性不等于 CLI 进程的活性。

例如：

- Claude Code 一轮任务结束，CLI 进程可以退出，但 transcript 仍然有效。

- Codex 的旧 rollout 文件存在，CLI 进程不在也可能能够 resume。

- Kimi 的 session state 和 wire 文件保留，原 Agent 进程退出不一定表示对话不可续。

反过来，一个仍然存活的 CLI 进程，也可能已经失去有效的执行状态。

## **3.1 先定义什么叫有效 Session**

我建议复用必须同时满足五项条件。

**1. Ledger 所有权有效**

必须

有 task_sessions 记录、状态可复用、非软删、非终结、generation 正确。

**2. Bridge 归属有效**

必须

bridge_id、host_id、external_session_id 和 binding_id 能够互相匹配。

**3. CLI 持久化状态有效**

必须

对应 transcript、rollout 或 session state 存在，且能被当前 CLI 版本识别。

**4. 执行目标兼容**

必须

CLI 家族、实际路由、host、session store、worktree 等兼容条件满足。

**5. Turn 状态明确**

必须

没有另一个正在执行的 turn；不存在未解决的执行租约。

这里最重要的是第 4 项。

## **3.2 重新定义 backend identity：请求路由不等于实际执行后端**

你们前面已经遇到过：

```
合同 backend = codex
host 146 实际路由 = claude
```

因此需要持久化两个不同概念：

```
{
  "requested_route": "auto:codex",

  "resolved_execution_target": {
    "cli_adapter": "claude",
    "host_id": "146",
    "bridge_id": "bridge-146",
    "provider": "anthropic",
    "model": "claude-sonnet-...",
    "session_store": "/home/agent/.claude"
  }
}
```

同时生成：

```
target_fingerprint = SHA256(
    cli_adapter
    + cli_major_version
    + host_id
    + bridge_id
    + session_store_namespace
    + workspace_identity
    + adapter_protocol_version
)
```

这个 fingerprint 是会话兼容性判断的基础。

不能再直接比较合同里声明的 backend 字符串。

但也不要走到另一个极端：只要 meta 存在任意 backend，就认为能够复用。

正确规则是：

**当前 Attempt 的实际解析目标必须与 Session 创建时绑定的兼容执行目标一致。**

### **路由要不要固定？**

我的建议是：Session 创建时固定实际执行目标。

后续返工优先使用同一个目标，不要在每次重派时重新自由选择路由。

例如：

```
task-100
  requested_route = auto:codex
  resolved_target = claude@146
```

即使 Owner 的 `auto:codex` 别名后来发生变化，已经绑定的 Session 也不要偷偷迁移。

需要切换实际 CLI 时，走显式 `session_rotation`：

1. 终结当前 Session。

2. 生成上一对话的摘要 artifact。

3. 经过路由兼容性检查。

4. 创建新的 generation。

5. 将摘要作为新 Session 的上下文输入。

不能把 Claude 会话 ID 直接拿给 Codex resume，也不能把一个 Host 的 session store 路径拿到另一台主机使用。

## **3.3 后端专属 Probe Adapter**

不建议在 Scheduler 里直接写三套 rollout 文件检查。

统一接口：

```
class SessionAdapter:

    async def probe(self, binding):
        ...

    async def resume(self, binding, turn_request):
        ...

    async def terminate(self, binding):
        ...

    async def reconcile(self, create_request):
        ...
```

`probe()` 返回标准状态：

```
ProbeResult(
    status="RESUMABLE",
    external_session_id="...",
    evidence={...},
)
```

建议定义以下结果：

| Probe 结果             | 语义                              |
| -------------------- | ------------------------------- |
| `RESUMABLE`          | 可以正常续会话                         |
| `IN_PROGRESS`        | 已有 turn 正在执行                    |
| `NO_ROLLOUT`         | 必需的持久化执行记录不存在                   |
| `NOT_FOUND`          | 外部 Session 不存在                  |
| `CORRUPT`            | 会话文件损坏或结构不可读                    |
| `TARGET_MISMATCH`    | 当前实际执行目标与原绑定不兼容                 |
| `WORKSPACE_MISMATCH` | worktree / project identity 不匹配 |
| `BRIDGE_UNAVAILABLE` | Bridge 暂时无法查询                   |
| `UNKNOWN`            | 无法确定状态                          |

各 CLI 的检查内容：

**Claude**

- 对应 session transcript 是否存在。

- JSONL 是否能完整解析。

- session_id 与 transcript 是否一致。

- 项目目录是否与原 binding 匹配。

- 是否有相同 session 的未完成执行。

**Codex**

- 对应 rollout 文件是否存在。

- thread_id 是否正确。

- rollout 是否能够被当前 CLI resume 入口识别。

- session store / CODEX_HOME 是否一致。

- 是否存在未完成 turn。

**Kimi**

- 对应 session state 是否存在。

- session ID、workspace ID 是否吻合。

- wire 历史是否可读取。

- 当前 CLI 配置是否仍支持该 session。

- 是否存在正在执行的 agent turn。

不要只检测文件存在。

空文件、半截 JSONL、错误 thread_id 都不能判为可复用。

## **3.4 最关键的问题：验证失败后，应该复活还是重新创建？**

我的建议非常明确：

**不进行盲目复活，也不进行盲目重建。根据故障证据分类处理。**

需要区分三种场景：

### **场景 A：进程已经退出，但持久化会话完整**

复用旧 Session

```
CLI process = dead
Rollout = valid
Transcript = valid
Target = matched
Active turn = none

=> RESUMABLE
```

这是最正常的续会话场景。

不能因为 PID 不存在就新建会话。

### **场景 B：Session 正在执行或状态存在疑问**

等待对账，不创建新会话

例如：

```
Ledger: RUNNING
Bridge: heartbeat missing
Process: possibly alive
Rollout: present
```

这时候应：

1. 标记 SUSPECT。

2. 检查 Bridge 的进程组 / 容器 / 子进程。

3. 检查 attempt lease。

4. 查询最近实际执行事件。

5. 确认原任务仍然运行，或者完成终止。

在这个过程中禁止创建新 Session。

尤其不能用单纯 PID 检查。应同时核对 PID、进程启动时间和 attempt / process group 身份，避免 PID 重用误判。

### **场景 C：确定旧 Session 无法恢复**

终结旧 Session，再创建新 generation

例如：

- Codex 已确认没有对应 rollout。

- Session 文件损坏且无法修复。

- CLI 版本已经不兼容。

- Worktree 已替换，原 session 不能安全继续。

- 原 Bridge 已确认执行终止，且会话状态不可恢复。

正确流程：

```
IDLE_REUSABLE / SUSPECT
       ↓
probe_session()
       ↓
CONFIRMED_INVALID
       ↓
session.termination_requested
       ↓
Bridge 确认没有活跃 worker
       ↓
session.terminated
       ↓
state = INVALID / ORPHANED
       ↓
释放旧 Session Slot
       ↓
generation += 1
       ↓
创建新 Session
```

只有旧会话已经被证实终结，才允许分配新的 generation。

### **特别处理：没有 rollout 的僵尸会话**

这是你们第二轮故障的具体重演。

我的建议：

```
Session exists
Meta exists
No rollout
No active turn
Process absent
```

直接标记：

```
terminal_reason_code = NO_ROLLOUT
state = ORPHANED
```

然后允许新 generation 创建。

不能再把这个 Session 标记成可复用。

但如果 Bridge 暂时无法确认进程是否存在，应进入 UNKNOWN，而不是直接将它判定为 ORPHANED。

**物理删除 meta 不再作为恢复操作。**

应该采用数据库终态记录 + Bridge tombstone：

```
{
  "binding_id": "binding-001",
  "external_session_id": "session-001",
  "status": "TERMINATED",
  "terminal_reason": "NO_ROLLOUT",
  "terminated_at": "..."
}
```

之后可以物理清理旧文件，但 tombstone 仍保留，Bridge 收到同样的 session_id 时不得重新绑定。

## **3.5 自动 Zombie Reconciler**

我建议增加一个轻量后台组件：

`session_reconciler.py`

20 秒 tick 运行正常，但不要每 20 秒扫描全部 session store。

只扫描：

```
CREATING 超时
RUNNING 心跳超时
SUSPECT
UNKNOWN
QUARANTINED
TERMINATING
```

建议初始参数：

| 场景                  | 建议初始值          |
| ------------------- | -------------- |
| 创建请求超过时间未返回         | 60 秒进入 UNKNOWN |
| 执行心跳丢失              | 90 秒进入 SUSPECT |
| SUSPECT 首次对账        | 立即             |
| SUSPECT 最大自动等待      | 5 分钟           |
| UNKNOWN 重新查询 Bridge | 30～60 秒退避      |
| 已终结 meta 的物理清理      | 7～30 天保留后 GC   |

这些是初始工程参数，不是 CLI 的固定运行时保证。需要根据你们三种 CLI 的真实响应延迟和心跳机制调整。

Reconciler 只做状态核实和安全终结，不负责创建新 Session。创建仍统一交给 Session Allocator。

**Q3 冻结结论：复用看持久化状态、执行目标和 turn 状态，不以 PID 存活作为判断标准；确定损坏则先终结再创建；不确定则等待，不创建。**

# **Q4. 观测与护栏：让重复会话在创建之前就被拦截**

我建议你们不要只增加一个 `session_creation_count` 指标。

应该把“为什么创建会话”变成一个不可绕过的审计决策。

## **4.1 先建立 Session 创建理由码**

建议 v1.0 固定以下允许的新建理由：

| Reason Code                | 含义                  | 是否允许自动创建 |
| -------------------------- | ------------------- | -------- |
| `FIRST_SESSION`            | 任务首次创建会话            | 是        |
| `PREVIOUS_NO_ROLLOUT`      | 上个会话确认没有可恢复 rollout | 是        |
| `PREVIOUS_CORRUPT`         | 原会话已确认损坏且执行已终止      | 是        |
| `PREVIOUS_NOT_FOUND`       | 原会话确认不存在            | 是        |
| `ROUTE_ROTATION`           | 实际执行目标发生变化          | 需授权      |
| `WORKSPACE_ROTATION`       | worktree 不兼容        | 按合同策略    |
| `OWNER_RESET`              | Owner 明确要求重置对话      | 是        |
| `SESSION_SCHEMA_MIGRATION` | 不兼容的会话格式迁移          | 受控执行     |

以下情况**不是**创建理由：

```
REUSE_FAILED
BRIDGE_TIMEOUT
UNKNOWN
META_MISSING
PROBE_TIMEOUT
BACKEND_LOOKUP_FAILED
```

这些只能进入等待、对账或终止流程。

特别是 `META_MISSING`，不能再意味着“那我重新建一个”。

因为 Meta 缺失并不能证明外部 Session 不存在。

## **4.2 创建决策必须先于创建动作写入 events**

我建议新增以下事件：

| Event                          | 发生时机              |
| ------------------------------ | ----------------- |
| `session.reuse_decided`        | 决定续用或不续用          |
| `session.probe_completed`      | 活性探测完成            |
| `session.create_decided`       | 已批准创建新 generation |
| `session.create_requested`     | 请求已持久化            |
| `session.create_succeeded`     | Bridge 确认创建成功     |
| `session.create_failed`        | 创建明确失败            |
| `session.create_unknown`       | 创建结果不确定           |
| `session.terminated`           | Bridge 确认终结       |
| `session.tombstoned`           | 旧会话禁止重新绑定         |
| `session.idempotency_replayed` | 重复请求命中原有结果        |
| `session.idempotency_conflict` | 同 key 不同请求内容      |

其中最重要的是：

`session.create_decided`

建议 payload：

```
{
  "decision_id": "sd_xxx",

  "task_id": "task-100",
  "attempt_id": "attempt-3",

  "decision": "CREATE",
  "reason_code": "PREVIOUS_NO_ROLLOUT",

  "old_binding_id": "binding-001",
  "new_binding_id": "binding-002",

  "old_generation": 1,
  "new_generation": 2,

  "probe_result": {
    "status": "NO_ROLLOUT",
    "process_state": "ABSENT",
    "bridge_state": "CONFIRMED"
  },

  "resolved_target": {
    "cli_adapter": "codex",
    "host_id": "146"
  },

  "idempotency_key": "cotyk:prod:task-100:session:2",

  "policy_version": "session-allocation-v1",

  "decided_by": "session_allocator"
}
```

你以后遇到一项新建会话，直接查这条事件就能回答：

- 为什么创建？

- 原会话是什么？

- 原会话为什么不能复用？

- 是否确实完成了终结？

- 谁批准了新建？

- 是哪个策略版本做出的决定？

不需要再翻 Bridge 日志猜。

## **4.3 在 allocator 里实施创建护栏**

所有创建必须通过唯一入口：

```
class SessionAllocator:

    async def ensure_session(self, task, attempt):

        active = await ledger.get_active_session(task.id)

        if active is None:
            return await create_first_session(task, attempt)

        probe = await adapter.probe(active)

        if probe.status == "RESUMABLE":
            return await reuse_session(active, attempt)

        if probe.status == "IN_PROGRESS":
            return await wait_existing_turn(active)

        if probe.is_transient:
            return await defer_task(
                reason=probe.status
            )

        if probe.status in DEFINITELY_INVALID:
            await terminate_and_confirm(active)
            return await create_next_generation(
                task,
                attempt,
                reason=probe.status
            )

        return await block_and_reconcile(active)
```

这里只是流程示意。`create_next_generation` 必须在数据库事务中重新确认旧 Session 已终结、旧槽位已释放，然后再申请新槽位，不能把上面的几个函数当成无约束的独立创建接口。

此外，代码库中应该只允许一个调用点：

```
SessionAllocator.create_session()
```

其他模块包括：

- dispatch.py

- retry.py

- monitor.py

- plan_layer.py

全部不能直接调用 Bridge 的 create API。

建议加 CI 静态检查：生产目录中出现未经授权的 `bridge.create_session` 调用直接失败。

这比给五个调用点分别补判断可靠得多。

## **4.4 指标：看新建率，而不是只看复用成功率**

建议至少监控以下指标。

| 指标                                   | 用途                             |
| ------------------------------------ | ------------------------------ |
| `session_create_total`               | 新绑定数量，按 reason/backend/host 分类 |
| `session_reuse_total`                | 成功复用次数                         |
| `session_reuse_rejected_total`       | 复用失败原因分布                       |
| `session_create_unknown_total`       | 创建结果不确定次数                      |
| `session_idempotency_replay_total`   | 幂等重放数量                         |
| `session_idempotency_conflict_total` | 幂等冲突数量                         |
| `session_orphan_detected_total`      | 检测到的僵尸会话                       |
| `session_active_slot_conflict_total` | 唯一槽位冲突                         |
| `session_create_suppressed_total`    | 因护栏拒绝的创建                       |
| `session_unbound_external_total`     | Bridge 有外部会话但 Ledger 无绑定       |

这里有一点 Prometheus 实践细节：

不要把每个 `task_id` 作为指标 label，否则会产生高基数问题。具体任务追踪放在 events / SQL 中，指标用低基数的 reason、backend、host、state 聚合。

## **4.5 我建议的初始告警与熔断阈值**

定义两个不同概念：

- 首次创建：正常。

- 旧会话终结后的替换创建：需要监控。

初始策略：

| 情况                            | 动作                  |
| ----------------------------- | ------------------- |
| 首次创建                          | 正常                  |
| 任务 1 小时内首次替换 Session          | Warning             |
| 任务 1 小时内第二次替换 Session         | 阻止自动创建，Owner Review |
| 同 Task 存在 UNKNOWN Session     | 立即禁止新建              |
| 幂等冲突                          | Critical            |
| 一次重复 tick 产生两个 active binding | 数据库拒绝 + Critical    |
| 创建结果 UNKNOWN 超过 5 分钟          | Warning             |
| 全局新建率相对首次派单数异常升高              | 系统级告警               |

对应的 SQL 诊断可以从 task_sessions 直接统计：

```
SELECT
    task_id,
    COUNT(*) AS session_generations
FROM task_sessions
WHERE created_at >= datetime('now', '-1 hour')
GROUP BY task_id
HAVING COUNT(*) > 2;
```

这里 `task_sessions` 每个 generation 只有一行，重复 HTTP 请求不会重复计数。

当然，数据库时间必须统一使用 UTC，时区展示在报表层处理。

### **为什么我不建议简单规定“每任务每小时只能创建一次”？**

因为首次创建之后，确实可能遇到一个真实的损坏会话，需要重建。

真正要限制的是：

**异常反复创建，而不是禁止必要恢复。**

我的建议是首次创建不计入替换额度，每小时最多允许一次自动替换；再次替换必须进入人工审查。若处于 Owner 明确授权的重置流程，则使用单独授权记录。

## **4.6 创建率还应与任务量联动**

还需要一个全局健康指标：

\[
SessionCreationRatio=
\frac{\text{新建 Session Generation 数}}
{\text{首次执行 Attempt 数}}
\]

正常情况下，重试和返工复用会让这个比率接近 1。

如果变成：

```
本小时：
首次执行任务 = 20
新建 Session = 37
```

这就不是正常波动，而是结构性异常。

建议：

- `ratio > 1.2`：Warning。

- `ratio > 1.5`：暂停非首次 Session 自动创建，进入检查。

- `ratio` 的阈值根据实际任务类型和路由变化进一步校准。

以上是初始运营阈值，不能作为永久 SLA。

**Q4 冻结结论：创建理由码必填、决策事件先写、所有创建统一走 Allocator、超额替换触发任务级熔断。**

# **Q5. 迁移：如何在现有生产系统上最小代价完成根治？**

我不建议一次性重构整个 Dispatcher、Retry、Bridge。

应该采取一个原则：

**新增一个唯一的 Session Allocator，逐步接管所有会话创建和复用决策；原有执行链路尽量不动。**

## **5.1 最小改造的模块边界**

我建议新增：

```
task-ledger/
  session_allocator.py       # 唯一会话决策入口
  session_repository.py      # task_sessions 数据库读写
  session_policy.py          # 创建理由与复用决策
  session_reconciler.py      # 僵尸会话检查
  session_adapter/
      base.py
      claude.py
      codex.py
      kimi.py
```

Bridge：

```
bridge/
  session_request_store.py   # 持久化幂等请求
  session_lifecycle.py       # 创建、检查、终结、对账
  session_meta.py            # 仅作为 CLI 元数据投影
```

原有模块的改造控制在：

| 模块            | 改动                              |
| ------------- | ------------------------------- |
| dispatch.py   | 创建或复用统一调用 Allocator             |
| retry.py      | 删除自行决定新建会话的逻辑                   |
| monitor.py    | 将异常 session 交给 Reconciler       |
| gates.py      | 不直接修改 Session 生命周期              |
| plan_layer.py | 不感知 Session 内部实现                |
| Bridge API    | 新增幂等 create / probe / terminate |

我不建议修改现有 G0/G1/G2 门禁逻辑。

会话生命周期与交付验收应该是两个独立的控制平面模块。

## **5.2 五阶段迁移计划**

**阶段 0：立即止血**

今天必须做

先切断重复创建的默认路径。

① 删除所有 `reuse_failed → create_new` 的宽泛 fallback。

② 将复用结果改为明确枚举：  
`REUSE / CREATE_ALLOWED / DEFER / BLOCKED`。

③ UNKNOWN、META_MISSING、PROBE_TIMEOUT 一律 DEFER 或 BLOCKED。

④ 为全部新建操作增加非空 reason_code。

⑤ 禁止再用物理删除 meta 作为常规修复手段。

**阶段 1：Ledger 强制约束**

今天开始

① 创建 task_sessions。

② 清理现有重复活跃绑定。

③ 创建 active attempt 和 active session 两个 Partial Unique Index。

④ 增加 attempts.session_binding_id。

⑤ Session 创建决策和 events 在同一事务提交。

⑥ 开启单任务会话槽位检查。

**阶段 2：Bridge 幂等化**

紧接实施

① 每个 Bridge 增加持久化请求表。

② create API 接受 idempotency_key + request_hash。

③ 同 key 重复请求返回原结果。

④ 创建结果不明确时返回 UNKNOWN。

⑤ Bridge 重启后能够 reconciliation。

⑥ tombstone 防止旧会话重新绑定。

**阶段 3：统一复用判断**

核心功能

① Claude / Codex / Kimi 分别实现 probe。

② 引入 target_fingerprint。

③ 固定 Session 的实际执行目标。

④ 增加 Session Reconciler。

⑤ 对损坏会话执行终结、generation 递增和重建。

⑥ 所有创建入口收敛到 SessionAllocator。

**阶段 4：护栏与运营观测**

纳入 AUTO 系列

① Session 创建率监控。

② 单任务创建速率熔断。

③ Bridge / Ledger 状态不一致检测。

④ 幂等冲突告警。

⑤ 会话 tombstone 定期 GC。

⑥ 多 CLI、跨 Host Chaos 测试。

## **5.3 现有数据如何平滑迁移？**

这是最容易出事故的地方。

你们现在可能有：

```
Task-100
  Attempt-1 -> Session-A
  Attempt-2 -> Session-B
  Attempt-3 -> Session-C
```

需要先做一次历史会话盘点，而不能直接给所有 meta 补上 task_id 后创建唯一索引。

建议做一个一次性迁移工具：

`migrate_session_bindings.py`

### **第一步：统计冲突**

先找出有多个活跃 Attempt 的任务：

```
SELECT task_id, COUNT(*)
FROM attempts
WHERE status IN (
    'created',
    'dispatched',
    'starting',
    'running',
    'awaiting_result',
    'verifying'
)
GROUP BY task_id
HAVING COUNT(*) > 1;
```

再从现有 Attempt 关联、Bridge meta 和 session store 中收集实际会话：

```
task_id
attempt_id
session_id
backend_actual
host_id
worktree_id
rollout_exists
transcript_valid
active_process
last_progress_at
soft_deleted
```

### **第二步：为每个任务确定唯一的权威会话**

选择顺序：

1. 与当前正在执行的 Attempt 明确绑定的有效 Session。

2. 最近一次成功执行且可以恢复的 Session。

3. 最近一次具有完整 rollout / transcript 的有效 Session。

4. 如果均不存在，则当前没有可复用 Session。

例如：

```
Session-A：rollout 有效，来自 Attempt-1
Session-B：没有 rollout，来自 Attempt-2
Session-C：meta 软删，来自 Attempt-3
```

如果 Session-A 仍然可以安全恢复，则选 A。

B、C 进入历史孤儿会话处置，不允许再被 Allocator 读取和复用。

注意：如果发现某个孤儿会话仍有活跃 worker，必须先终止并确认。不能仅在数据库里把它标为无效，就假设外部进程也消失了。

如果无法确认执行状态，则暂停该任务，不允许创建新的 Session。

### **第三步：回填新表**

```
task_id       = task-100
generation    = 1
binding_id    = binding-A
external_id   = Session-A
state         = IDLE_REUSABLE
create_reason = LEGACY_MIGRATION
```

旧 meta 需要增加：

```
{
  "schema_version": 2,
  "binding_id": "binding-A",
  "task_id": "task-100",
  "generation": 1,
  "idempotency_key": "cotyk:prod:task-100:session:1",
  "host_id": "146",
  "resolved_backend": "claude",
  "worktree_id": "worktree-A"
}
```

无法可靠确定 `resolved_backend` 的旧会话，不要从合同字符串猜测，标记为待核实。

### **第四步：历史事件不重写**

保留原 events 不动。

迁移动作追加：

```
session.legacy_binding_reconciled
session.legacy_session_orphaned
session.legacy_session_tombstoned
```

并引用原始 event_id。

这样将来审计时，能区分：

- 原来系统记录的事实。

- 新架构对历史数据的归属判断。

- 实际执行的清理动作。

### **第五步：安装 UNIQUE Index**

在全部历史冲突处理完毕之后再创建唯一索引。

如果建立索引失败，必须停止迁移，不能删除重复记录或临时取消约束来强行上线。

## **5.4 迁移期间的开关设计**

建议：

```
session_allocator:
  enabled: true

  legacy_create_path: false

  fail_closed: true

  session_creation:
    enabled: true
    require_reason_code: true
    require_idempotency_key: true
    require_active_slot: true

  reuse:
    require_ledger_binding: true
    require_bridge_confirmation: true
    require_target_fingerprint: true

  recovery:
    unknown_action: defer
    corrupt_action: terminate_then_rotate
    missing_rollout_action: terminate_then_rotate

  limits:
    max_automatic_replacements_per_task_per_hour: 1

  reconciler:
    enabled: true
    interval_seconds: 60
```

这里最重要的是：

**回滚开关不能重新启用旧的宽泛 fallback。**

如果新 Allocator 出现故障：

- 暂停新 Session 创建。

- 保留既有有效 Session 的安全续用。

- 不确定的 Session 等待对账。

- 恢复 Allocator 服务后再处理。

宁可某些任务暂时不执行，也不能通过回到旧逻辑重新制造重复对话。

# **六、最终验收：这次必须用测试证明根治**

我建议不要把“连续运行几天没发生重复对话”作为验收标准。

应该用确定性测试证明不变量成立。

## **Session Lifecycle v1.0 验收清单**

0 / 12 项通过

0%

**重复 tick**

同一 Task 同时触发 10 次，只有一个 Session Binding。

**双 Scheduler**

两个进程同时申请同一 Task，只有一个获得会话槽位。

**创建后 Bridge 崩溃**

重复请求使用原幂等键，不重新创建。

**CLI 创建后响应丢失**

进入 UNKNOWN，对账完成前禁止新建。

**返工续会话**

Attempt-1、2、3 绑定同一个 Session。

**无 rollout 僵尸**

确认旧会话终结，generation 才能增加。

**软删会话**

tombstone 阻止重新绑定。

**后端回退路由**

按实际执行目标匹配，而不是比较合同别名。

**Bridge 暂时不可用**

DEFER，不新建第二个会话。

**worktree 替换**

旧会话不兼容时明确终结和旋转。

**同一 Attempt 重复提交**

turn 幂等键保证不会重复启动任务。

**旧 Scheduler 恢复**

fencing token 阻止过期调度器执行创建。

重置验收清单

建议这些测试全部自动化，成为 Session Allocator 的 CI 回归套件。

尤其前三项和创建响应丢失场景，不允许任何一项失败。

# **七、最终架构：把 Session 从文件属性升级为 Ledger 管理的资产**

以前的逻辑：

**旧模型**

```
Attempt
  ↓
找 meta
  ↓
检查 backend / host
  ↓
试图 resume
  ↓
任何异常
  ↓
create new session
```

隐式降级到创建

新模型：

**新模型**

```
Task
  ↓
Session Allocator
  ↓
查询唯一 Session Binding
  ↓
┌─────────────┬──────────────┬────────────┐
│             │              │            │
RESUMABLE   INVALID       UNKNOWN
│             │              │
REUSE      TERMINATE       DEFER
│             │              │
│          RELEASE SLOT      │
│             │              │
│          NEW GENERATION    │
│             │              │
└─────────────┴──────────────┘
              ↓
        Bridge Idempotency
              ↓
         CLI Session
```

显式生命周期状态机

我还建议把下面这句话写进代码架构文档：

> Session Creation Is A Governed State Transition, Not A Fallback Operation.

会话创建不是异常处理的默认出口，而是经过明确授权、取得唯一槽位、拥有固定幂等键、记录创建理由之后才能执行的状态迁移。

## **八、我的最终优先级判断**

| 改造                        | 优先级  | 原因                   |
| ------------------------- | ---- | -------------------- |
| 删除静默 create fallback      | P0   | 立即阻止病根继续扩散           |
| task_sessions + 唯一索引      | P0   | 数据层硬约束               |
| 固定 session generation 幂等键 | P0   | 防止重复 tick / 崩溃重试重复创建 |
| Bridge 持久化幂等登记            | P0   | 覆盖外部副作用              |
| 统一 SessionAllocator 入口    | P0   | 消除多处创建分支             |
| Target fingerprint        | P1   | 防止错误跨后端复用            |
| 三 CLI Probe Adapter       | P1   | 保证复用判断准确             |
| Session Reconciler        | P1   | 自动处置僵尸会话             |
| 速率告警与自动熔断                 | P1   | 防止异常重新扩散             |
| 高级 Dashboard、自动 GC        | AUTO | 不阻塞核心不变量             |

**我的最终判断：这次真正需要动的不是五个补丁，而是三个所有权问题。**

1. Task Ledger 拥有 Session 的唯一逻辑归属。

2. Bridge 拥有 Session 创建请求的持久化幂等执行记录。

3. Session Allocator 拥有唯一的创建决策权。

把这三件事做实，之前五轮故障中导致重复对话的几条路径就不再有机会各自绕开约束。

我特别建议把 `task_sessions`、双层幂等和删除静默 fallback 放在同一个实施批次中，不要先上线新表，却让旧创建入口继续运行。

**验收目标不应只是“复用率提高”，而应该是：同一个 Task 无论经历多少次 tick、重试、返工、进程崩溃和 Scheduler 重启，都不会因为系统的不确定性而偷偷产生第二个活跃会话。**
