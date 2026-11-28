# DIAG-EMPTY-LOOP：五任务同会话重复失败专项诊断

- 日期：2026-11-21，北京时间（UTC+8）。
- 交付工作树：`/mnt/存储/claude-bridge-worktrees/edb761011d2e451f85f6403a6e54b171`。
- 交付分支：`bridge/edb761011d2e451f85f6403a6e54b171`。
- 源码基线：`dc913f1ac957a078f821a7c7f2a9b0bb51e5def9`。本文源码行号均相对此基线，不指代不断变化的生产 main。
- 主要现场观测窗口：17:30–17:47；补充源码、合同字段核对截至 18:12。历史事件按其实际发生时间列出。
- 活账本：当前 Linux 工作机的 `/home/larry/task-ledger/data/task-ledger.db`；既有 WAL/SHM 已核实存在。未使用 deck/mac 的旧账本。
- 范围：运行现场全程只读；唯一交付写入为本报告。未重派、改任务状态、改生产库、运行派单脚本、kill 进程或启停服务。模板末尾的 `~/task-ledger` 与顶部工作树约束冲突，以顶部明确指定的工作树为准。

## 1. 结论先行

**“同会话被反复选中”属实；“每次失败必须换会话，否则必然无限循环”不成立。**

1. 分配器优先使用任务唯一的占用 binding；普通 attempt 失败不释放 binding。桥返回可续用后，同一 session、workspace 和 generation 会继续被使用。选择过程没有读取该 `(task, session)` 的失败次数、失败原因或交付 SHA 变化史。这是重复失败的放大器，但不等同于已证明的路由选择错误。
2. 五任务并非同一种失败路径：CP-WEB-01、RC-08 的旧失败发生在 **G1 之前**；REALM-P1-6、FIX-AND-1 已有提交，反复被 **G1 范围检查** 拒绝；FIX-CONFLICT-RECHECK 的第三次 attempt **通过 G0/G1 并产生 MR**，随后被门禁/人工处理，并非第三次“空交付秒拒”。
3. 成功反例 RC-02：attempt 1 被判 `empty_delivery`，attempt 2 使用同一 session、binding、workspace，随后通过 G0/G1 并合并。不能以“失败过”直接证明 session 损坏。
4. CP-WEB-01 的 146 指定 worktree 与中心仓交付分支实际不一致。桥和本地 Git 都指向停在 `f4030a9` 的旧树，中心分支已含 `56ecf2d`。该交付 **12:34 已人工合入 main，但账本任务没有相应 MR/merged 闭环**。因此 12:34 后再要求工人制造“新提交”有重复实现风险。
5. 创建原因在 allocator 与 repository 两层映射不一致，能够导致 `NO_AUTHORIZED_CREATE_REASON` 或 `SESSION_CONFLICT`。本次现场日志确实包含两类阻断；不能靠任意未知终止码改成 `ROUTE_ROTATION` 绕过治理。
6. 17:31 生产侧其他 actor 为五任务启用了新 generation。17:37–17:38，CP-WEB-01、RC-08、FIX-AND-1 **换新会话后仍被判 empty_delivery**；REALM-P1-6 新 SHA 仍因 `contracts/openapi.yaml` 越界失败。换会话不是充分修复。

**推荐修复顺序：交付事实对账 → 保留结构化失败证据 → 重复无进展保护 → 统一创建原因治理 → 精化范围/环境归责与执行主机验证。** 本报告只提出建议，没有实施任何修复。

## 2. 证据边界与版本控制

### 2.1 证据分级

- **DIRECT**：本次实际执行的只读 SQLite 查询、Git 对象/引用/工作树查询、桥 GET、journal 查询。
- **SOURCE**：基线源码和既有测试的静态分析，未执行测试。
- **WORKER_SELF_REPORT**：桥消息中的工人叙述、其粘贴的命令输出。能证明“消息存在”，不能单独证明命令确实执行或物理主机身份。
- **INFERENCE**：由多源事实推导，明确说明前提。
- **UNKNOWN**：没有独立证据，不用历史记忆或工人自述补成确定事实。

历史资料 `docs/diag-empty-delivery-20261121.md`、`fixtures/cp-web-01/` 已对照阅读，但不直接当作最新现场结论。特别是旧报告“未 push 导致 G1 判无提交”“push 即可过 G1”的说法与本次审查的 G1 实现不符。

### 2.2 生产代码在诊断期间变化

- 17:30，生产主克隆 HEAD 为 `3b95e410570af477bae61b17435df0ada366e982`。与诊断基线相比，dispatch 的变化是敏感文件提示注入，不是本文自动提交/路径解析代码的变化。
- 17:42，生产 HEAD 已变为 `4fdb8282505045b8a7e19786d0462cb7e66ac2aa`，新增验收器配置等内容；不能把不同时间的查询拼成一个原子现场。
- 诊断工作树始终以 `dc913f1` 为源码基线。历史自动提交缺陷区分 `302ecb1` 与 `46926fd` 两代，不把旧错误宣称为当前代码仍未修复。
- 任务重派事件的 actor 为 `human/app`；本文观察到它们，不是执行了它们。binding 终止码是谁、通过什么操作改变，现有查询不足以追溯，不作推断。

## 3. 五条失败链与成功对照

### 3.1 旧链路横向比较

下表范围为用户指出的旧 generation，不包含诊断期间新增的重派。

| 任务 | 旧 attempt 范围 | session / binding | workspace | 实际拒绝点 |
|---|---|---|---|---|
| CP-WEB-01 `d738962a` | 4–15，12 次 | `01a1fba5-cfda-79d1-b032-85c666cf0c52` / `bb54c097…` | `7f6cf42d0d4542a6a0974e78fd125dc0` | 4–14 为 empty_delivery，15 为 dir_drift；均无 validation |
| RC-08 `2750ed82` | 1–3，3 次 | `01a1fd1f-c85b-7792-b03c-e4444d8f0bdd` / `040cb9e9…` | `5fbf4c68c4c14cffbec79a9cac22566b` | 1 为 dir_drift，2–3 为 empty_delivery；均无 validation |
| FIX-CONFLICT-RECHECK `dd7dabf6` | 1–3，3 次 | `01a1fd1d-ddb1-7630-babd-af004884d464` / `059915c2…` | `38dc266d88d44dc0ab09f62b597d71e6` | 1 dir_drift，2 empty_delivery，3 completed、G0/G1 passed，随后 MR/人工处理 |
| REALM-P1-6 `ce8e9813` | 3–16；其中 13–16 连拒 | `01a1fba5-f1eb-72f0-8132-b8ab236fc1bf` / `1edd60fc…` | `6d226c5700244ee7ab499baa00276790` | 3–7 empty_delivery；8–16 completed 后 G1 范围失败 |
| FIX-AND-1 `7d997b96` | 4–16 | `01a1fba5-cbb3-7f32-ad96-89f05080a7a0` / `64a1cdc3…` | `9d9676effc8b4847ba20b6a82a296c00` | 4–5 empty_delivery；6–16 completed 后 G1 范围失败 |

旧 binding 均为 generation 1、`FIRST_SESSION`，后续普通返工没有重新生成创建原因。attempt 的 `host_id=146:codex` 是路由键，binding 的 `host_id=146` 是主机段；两种写法本身不构成主机错绑证据。

### 3.2 CP-WEB-01 关键时间线

| 北京时间 | attempt / 事件 | DIRECT 事实 |
|---|---|---|
| 09:08:29 | att4 创建 | 绑定上述 session / workspace |
| 09:12:25 → 09:12:29 | 自动提交失败 → att4 failed | journal：`fatal: 路径规格 'web/' 未匹配任何文件`；事件 reason=empty_delivery |
| 09:33:58、09:43:07、10:09:05、10:25:39、10:41:11 | att5–9 failed | 同一 session；reason=empty_delivery；没有 G1 记录 |
| 10:13:25 | Git `56ecf2d` | 交付提交存在，5 文件、614 insertions/1 deletion；确切 push 时刻 UNKNOWN。提交生成晚于 att4 判决，不能反称 att4 判决时已有此交付 |
| 10:52:12 | `302ecb1` | 第一代修补把 for 循环嵌进 `git add --` 参数，产生新 shell 语法错误 |
| 11:00:33 → 11:00:36 | att10 | journal 中出现 `git add -- for p in …` 的失败命令；随后 empty_delivery |
| 11:25:49 → 11:25:53；11:33:03 → 11:33:07 | att11–12 | 相同自动提交错误与 empty_delivery 事件 |
| 12:10:57 | att13 failed | empty_delivery；此前 journal 仍有错误命令 |
| 12:14:35 | `46926fd` | FIX-11b 改为整体替换 add 命令；此修复已存在于诊断基线 |
| 12:30:31 → 12:30:35 | att14 failed | journal 仍记录自动提交失败，但此条截断输出不足以证明仍是原语法错误；事件 empty_delivery |
| 12:34:34 | 人工 merge `80cacac` | Git main 已合入包含 `56ecf2d` 的分支；不等于账本 task 已 merged |
| 15:39:43 / 15:44:22 | att15 快照 / failed | 观察到旧 workspace、zero ahead、干净；reason=dir_drift，artifact 指向主克隆 `ledger/runner.py`；没有 G1 validation |
| 17:38 左右 | 本次桥 GET + 本地 Git | 老 workspace 仍为 ready、exists、zero ahead；本地 HEAD=`f4030a9`，中心 bridge ref=`f5f13d1` |

旧链路反复出现 `task.blocked(attempts_exhausted)` 后 `human/app task.redispatched`。这是**有限自动重试被人工重新开放后延长**的循环，不是没有上限的纯自动循环。`max_attempts` 未显式配置，源码默认 3；stale 被排除，但历史非 stale attempt 仍计数。

### 3.3 RC-08：已推分支并不代表指定 worktree 已收到交付

- 16:06:13：att1 dir_drift；16:19:22、16:26:32：att2/3 empty_delivery。三次没有 validations。
- artifacts 中三次均记录绑定 workspace、zero ahead、干净；其中名为 `head` 的字段有语义缺陷，见 §5.5，不能单凭它认定 HEAD。
- 17:47 本次 Git 独立核对：146 旧 worktree HEAD=`8c593fd085fabc12600360a0616472a40efde8bd`，其 origin 同名分支和中心 ref 均为 `de6941335ed81da87c89f99478baccc7970cf3f9`。
- 中心交付 `de69413` 包含 `ledger/api.py`、`ledger/recovery_policy_gate.py`、对应测试，3 文件 +453 行。工人消息报告执行位置为 `/Users/cherrot/.zcode/shim-workspace/rc08`，此位置是 WORKER_SELF_REPORT，未独立登录 Mac 确认。
- DIRECT 已证明“指定 checkout 与中心交付 ref 不同步”；尚不能从本仓源码独立确定桥后面的真实 CLI 调度/执行位置。

### 3.4 REALM-P1-6：不是空交付，而是同一范围冲突未解决

- att8–16 的 G1 subject 提交部分都是 `0c93e2bcca81…`，G0 passed，G1 输出 `改动越界: ['contracts/openapi.yaml']`。
- allowed_paths 为 `["bridge/", "tests/", "docs/"]`，不含 `contracts/`。这是可复核的范围不匹配，不是“找不到交付”。
- 17:47 本地 Git 核实老树 HEAD=`0c93e2b`、工作区干净。干净不代表提交累计 diff 没有越界文件。
- 若该 OpenAPI 修改确属合同必要内容，应经授权修订合同；否则应由工人在交付分支消除越界修改。不能凭诊断自行扩大 allowed_paths。
- 17:31 换新 session 后 att17 的 subject 变为 `9127a30f2428…`，但同一个 `contracts/openapi.yaml` 越界仍然发生。

### 3.5 FIX-AND-1：额外脚本与忽略文件持续阻挡 G1

- allowed_paths=`["app/"]`。
- att6（09:56:49，subject=`404dcad954…`）G1 拒绝 `scripts/manual_check_plan_detail.py` 和测试生成的 `.pyc`。
- att7–16（10:21:56 至 13:58:43，subject 提交部分=`b60e52b40438…`）稳定拒绝 `.gitignore`、`scripts/manual_check_plan_detail.py`。
- 17:47 本地 Git 确认分支 HEAD=`b60e52b`，老工作树干净。工人自述反复“只核验、不重复修改”与 SHA 不变一致，但是否收到并理解每一条范围反馈仍需逐 turn 证据。
- 忽略 `.pyc` 是合理工程动作，但不自动获得修改 `.gitignore` 的合同授权。转新 session 不能替代范围协调。

### 3.6 FIX-CONFLICT-RECHECK：通过 G1 后仍可因无关残留被驳回

- att1（16:08:33）dir_drift 指向主克隆 `ledger/runner.py`；att2（16:12:22）empty_delivery。
- att3 completed，16:15:27 G0/G1 passed；G1 输出：`paths ok: ['drift-runner-142.patch', 'ledger/core.py', 'ledger/merge_gate.py', 'tests/test_merge_conflict_recheck.py']`。
- allowed_paths=`["./"]`，即仓库根，所以 patch 从路径门禁角度被允许，并不证明属于合同实现。
- MR `93d95bbb` 的 head=`2c582112bcf7…`，16:17:59 revoked，g15_status=blocked；16:20:23 的 `human/patrol task.changes_requested` 明确指出 `drift-runner-142.patch` 是漂移残留，不应作为合同实现交付。
- 工人消息报告“把漂移补丁也提交，让调度器看见新提交”，属于 WORKER_SELF_REPORT；patch 在 Git 和 G1 输出中存在、人工拒绝理由则是 DIRECT。错误漂移反馈诱导无关内容入库是可信风险，不把全部因果链当成已独立执行复现。

### 3.7 RC-01 / RC-02 成功对照

| 维度 | RC-01 `0af5021d` | RC-02 `21a00c96` | 与失败链的差异 |
|---|---|---|---|
| attempt / session | 1 次；`01a1fcab-9f0b-7ef3-a477-66815b3a7a59` | 2 次；均为 `01a1fd1f-c2a3-7ff1-acae-eda7f32c0a20` | RC-02 明确反驳“失败后复用必死” |
| binding / reason | `9fa8c6e6…` / FIRST_SESSION | 两次均 `400075d4…` / FIRST_SESSION | 创建原因和成功没有简单一一对应关系 |
| 交付观测 | 绑定树出现真实改动；多轮 G1 passed | att1 empty；att2 快照出现 dirty/untracked，16:13:35 commits_ahead=1 | 对照是在验收实际取件树里出现可观察进展，不仅仅是中心 ref 存在 |
| G1 范围 | 最终结果只含协议相关四个文件 | README、bridge、contracts、tests 均被根范围允许 | 与 REALM/FIX-AND 的合同范围不同 |
| MR / 合并 | 前三张 MR revoked，后 `f695904e` 于15:33:02 merged | `2c30c0b4` / `affde3e90c83…` 于16:20:30 merged | 成功不代表中间没有基线/指纹或审批问题 |

RC-01 早期 G1 passed 输出还包括测试临时 DB 文件；这是路径允许，不是对 DB 入库的安全背书。本诊断没有重跑它们的测试，也不以历史 passed 证明当前所有业务正确。

## 4. 分配器解剖：为什么一直选同一 session

### 4.1 重派与新建 session 是不同状态迁移

1. `retry.py:91–103`：latest attempt 已 completed/failed/stale 等终态时跳过旧 session inspect；非终态才检查占用状态。
2. `retry.py:107–139`：预算/计数通过后，failed→pending 或 changes_requested→dispatched；没有“失败一次就释放 binding”的动作。
3. `api.py:1087–1106`：app redispatch 同样主要把 task 转 pending，只把 lost/suspected attempt 标 stale；既不承诺新 session，也不先对账已有中心交付。
4. `session_allocator.py:147` 调用 repository.active(task_id)。`session_repository.py:174–187` 仅按 task_id 和占用状态取唯一 binding；RELEASED 之外的状态占槽，多个占用 binding 会报冲突。
5. `session_allocator.py:103–133`：未授权 rotation 时采用 binding 已存 route_key，尽量保留 workspace identity；不是每个 attempt 重新自由选路。
6. `session_adapter.py:30–92` 检查目标指纹、已存 workspace 对应关系、tombstone、backend、可选 host/owner 字段、busy 等。桥没有明确 persistent_state_valid 时，最终存在性兜底可返回 RESUMABLE。
7. `session_policy.py:135–153`：RESUMABLE→REUSE；busy→BLOCK；UNKNOWN/bridge unavailable→RECONCILE；目标/工作树不匹配须 rotation_authorized 才能 TERMINATE。
8. `session_allocator.py:224–250`：没有未确认 pending turn，且可续用，就记录 session.reuse_decided；已有 workspace_path 不重新挑选“最新交付树”。

**因此 N 次失败后仍选相同 session 的直接条件，是 binding 仍占槽且桥 probe 继续表示可续用，而不是 N 的大小。** 完成 attempt turn（`session_allocator.py:452–458`）也不释放 session binding。

### 4.2 失败历史有没有参与选择？没有，证据不是“没搜到关键词”

- active 查询的条件是 task_id + session state，不读取 attempts、validations 或 failure_records（`session_repository.py:174–187`）。
- target_fingerprint 仅含 CLI/主机/bridge/namespace/workspace/协议身份（`session_policy.py:82–87`），不含失败计数或交付指纹。
- adapter.probe 输入只有 binding、target 和桥状态（`session_adapter.py:30–92`）；没有按 `(task_id, session_id)` 的失败查询。
- decide 的完整输入为 binding、probe、rotation_authorized（`session_policy.py:135–153`），无失败历史参数。
- retry 有**任务级** attempt/rework 上限，但不是 session 选择评分，也不识别重复同原因、同 SHA、同位置的无进展模式（`retry.py:107–139`）。

旧 CP-WEB chain 多次 human/app 重新开放 blocked 状态，dispatch 又创建新 attempt，然后复用原 binding；这解释了为什么默认三次上限并未使整天事故只出现三次。

### 4.3 create_reason_code 与 NO_AUTHORIZED_CREATE_REASON

- 没有历史 binding：FIRST_SESSION。
- 存在已释放 previous binding：allocator 由 terminal_reason_code 推导下一 generation 的创建原因（`session_allocator.py:176–199`）。
- NO_ROLLOUT/CORRUPT/NOT_FOUND 对应各 PREVIOUS_*；TARGET_MISMATCH→ROUTE_ROTATION；WORKSPACE_MISMATCH→WORKSPACE_ROTATION。
- 未识别的 terminal_reason_code：虽然第192行先赋 ROUTE_ROTATION，**第193行立即返回 BLOCK/NO_AUTHORIZED_CREATE_REASON**，并不放行。第186–188行注释与行为不一致。
- `STALE_RECALL_20261120` 已被 allocator 映射 ROUTE_ROTATION，但 `session_repository.py:256–267` 不认识该终止码，expected=None，reserve 会抛 `creation reason does not match termination evidence`，由 allocator 捕获为 SESSION_CONFLICT。
- repository 支持 OWNER_RESET / SESSION_SCHEMA_MIGRATION，而 allocator 的此处 replacement 映射遗漏这两项，存在相反方向的不一致。
- creation request 会携带 binding/generation/idempotency_key/reason/fencing，并先核验 request_hash（`session_allocator.py:301–344`）；这些治理约束应保留。

现场 journal：17:24 五任务出现 NO_AUTHORIZED_CREATE_REASON；17:29 五任务出现 SESSION_CONFLICT，原文为 `creation reason does not match termination evidence`。之后查询旧 binding 已 RELEASED/TARGET_MISMATCH、新 generation reason=ROUTE_ROTATION。**原先各 binding 在17:24当刻的 terminal_reason_code 缺少不可变快照，不能确定每次阻断具体由哪个码触发，也不能推断是谁归一化了它。**

## 5. empty_delivery、dir_drift、G1 路径全流程

### 5.1 真正的 empty_delivery 入口不是 G1

`dispatch.py:537–603` 的逻辑为：

```text
结束 attempt turn
  → _commit_delivery(bridge 返回的 worktree)
  → 若没有本轮自动提交，再查 _cumulative_delivery
  → 两者均确认无交付，才检测主克隆 dirty-file 启发式
  → 记录 empty_delivery 或 dir_drift，attempt/task failed，直接 return
  → 有交付才 completed → reviewing → GateRunner
```

`_commit_delivery` 路径取自 attempt 路由桥的 get_worktree；SSH 主机取 attempt.host_id 的主机段（`dispatch.py:411–448`）。累计判定检查同一路径的 `origin/main..HEAD`（`dispatch.py:505–535`），不是中心同名分支，也不是工人报告里的 commit。

查不到路径或累计 Git 查询失败时返回“不能证明空”，不是直接判空（`dispatch.py:418–423,519–535`）。因此**普通 lookup failure 不能直接解释本批明确 empty 判决**。

GateRunner 只扫描 reviewing，且要求 latest attempt completed（`gates.py:139–163`）。CP-WEB att4–15、RC-08 att1–3 的零 validations 与上述路径一致；不能称为“G1 paths ok 秒拒”。

### 5.2 CP-WEB-01 的交付位置与验收位置逐层还原

| 层 | 取到的值 | 证据性质 |
|---|---|---|
| tasks.contract | host=146，backend=codex，repo=`/home/larry/task-ledger` | DIRECT；repo 是主克隆，不是交付工作目录 |
| create request | cwd=contract.repo、worktree=true，然后向桥查询实际 workspace | SOURCE：`session_allocator.py:312–344` |
| generation 1 binding | host=146、bridge=`http://100.111.255.71:9101`、workspace_path=`/mnt/存储/claude-bridge-worktrees/7f6cf42d0d4542a6a0974e78fd125dc0` | DIRECT |
| 派单铁律 | 明确要求上述146 worktree，禁止主克隆修改 | SOURCE：`dispatch.py:39–54`；桥消息亦含该原文 |
| 工人报告的位置 | `/Users/cherrot/.claude-bridge/worktrees/7f6cf42d0d4542a6a0974e78fd125dc0`，tip=f5f13d1，并报告推中心/deck | WORKER_SELF_REPORT；未独立登录这些主机验证 |
| 桥实际返回 | 同一146 workspace，ready/exists，base=f4030a9，commits_ahead=0，dirty=false | DIRECT GET；session metadata 仅有 id/backend/busy/usage，不证明 CLI 的物理执行主机 |
| 本次本地 Git | 146 workspace HEAD=f4030a9；origin 同名 bridge ref=f5f13d1 | DIRECT，独立于快照字段 |
| 中心 Git | f5f13d1 包含56ecf2d；80cacac在12:34合入main，56ecf2d也是dc913f1的祖先 | DIRECT；确切 push 时刻 UNKNOWN |
| dispatcher 收件 | 在146旧工作树自动提交/累计计数；没有读取中心分支或工人 commit | SOURCE + 现场零ahead |
| G1（若能进入） | 仍在解析出的146 worktree做累计路径检查，而不是去Mac/deck找新文件 | SOURCE；旧CP-WEB链未实际进入 |

这证明了**canonical checkout 与交付 ref 分裂**，不是证明了 G1 选错了已登记的 worktree：它选到的正是 binding/桥共同给出的路径。桥背后是否把任务执行委派到 Mac、是否跨主机复制或重建 cwd，是 D/A 类边界问题，需桥/shim 侧日志补证，本报告不从用户叙述或内存历史中强行定案。

### 5.3 G1 的路径解析与比较规则

`gates.py:38–82`：attempt.host_id 选择桥，按以下顺序取第一个非空路径：

1. bridge.get_worktree(session_key).path；
2. session metadata.worktree_path；
3. 本地存在的 WORKTREE_DIR / attempt.workspace_id；
4. metadata.cwd；
5. supersedes_attempt_id 递归；
6. 空字符串。

它不读取 task_sessions.workspace_path，不校验哪个 checkout tip 更新；本地 exists 检查不等于远端该主机存在。G1 的 SSH 主机却取 contract.host（`gates.py:445–450`），未交叉校验 attempt/binding/path 的主机一致性。**本次五任务 contract.host 与 attempt 主机段都为146，不能把这个静态缺陷当成它们已发生的主机字段冲突。**

`gates.py:426–458`：tracked diff 相对本地 merge-base(HEAD, origin/main)，加非忽略 untracked，然后按 allowed_paths 前缀比较。没有 fetch、push、中心分支验证或“必须推送”条件。push 要求属于后续 candidate/merge 路径（`merge_gate.py:434–453,521–529`），不能混进 G1 的因果解释。

### 5.4 dir_drift 当前是归因启发式，不是责任证据

`dispatch.py:465–503` 仅在收件为空时看 contract.repo 的前20条 porcelain status，命中 `.kt/.py/.xml` 或 layout 组件便认为漂移。

缺少 task/session/作者/PID/cwd/时间归属、allowed_paths 匹配、与该 worktree 差异的对应关系。CP-WEB att15、RC-08 att1、FIX-CONFLICT att1 的 artifacts **都指向同一个主克隆 `ledger/runner.py`**。这不能证明三个工人分别写错目录，也不能据此命令每个工人搬同一份文件。

本次读取时主克隆 runner.py 已没有 diff；现时干净也不能反证历史未脏。结论应保留为“发现主克隆脏文件，归属未证”，不能直接生成“你的文件写错了”的确定性反馈（当前反馈模板见 `dispatch.py:579–586`）。

### 5.5 诊断证据字段也有缺陷

- `monitor.py:98–109` 把桥 `wt.base` 写入 artifact 的 `meta_json.head`。这个字段是**工作树创建基线**，不是 Git HEAD。因此 FIX-CONFLICT att3 的快照仍显示8c593fd，而 G1/MR subject已是2c582112，两者并不自动矛盾。
- CP-WEB/RC-08 HEAD停留结论使用了独立 Git 查询；不靠此字段证明。RC-02 进展使用 dirty/untracked/commits_ahead 与 MR 等多源事实。
- `dispatch.py:571–578` 的失败原因在事件 payload.reason；此路径不填 attempt.exit_reason。
- `recovery.py:301–337` 虽 SELECT 了 event.payload_json，却只分类 attempt.exit_reason + 失败 validation tails。pre-G1 empty 没有 tails，现场 failure_records 全为 `unknown_failure`，证据是 `{ "exit_reason": null, "validation_tails": [] }`。
- `recovery.py:122–141,175–186` 的关键字还存在 `empty delivery` 与机器码 `empty_delivery` 的差异。传递机器码后也应显式映射，而不是靠自然语言关键词兜底。

### 5.6 G1 重复拒绝与错误归责

- `_latest_result` 的缓存键含 attempt_id（`gates.py:575–579`）。新 attempt 即使 SHA 相同也会重新验收；REALM/FIX-AND 连拒不是“跨 attempt 复用了旧 validation”。
- 同一 attempt 的 subject 是 HEAD + porcelain-status 的哈希，不是文件内容哈希；相同状态/路径上的进一步编辑可不改变指纹。error 也被当前存在性缓存命中，这是另一个静态缺口，并非本批跨 attempt 连拒的已证根因。
- `gates.py:350–360` 把所有非 CONTRACT 的非零失败兜底归为 environment_infra_error/ENVIRONMENT，连明确的范围越界 rc=1 也如此。上述 REALM/FIX-AND 的 validation 已实证带此标签。
- `retry.py:57–69,81–90,117–125` 的 infra 豁免可免预算检查/减一次rework，但 **不免 `retry.py:107–115` 的非stale attempt上限**。所以“提示环境豁免”后又 attempts_exhausted 并不矛盾，当前实现实际如此；是否符合治理目标需修订策略。
- 五任务 G0 合同中三张为 `true`，另两张为 import检查接 `|| echo G0_FAIL`。历史 G0 passed 不等于业务测试通过；本诊断未执行这些命令。

## 6. 根因归类及修复建议

| 类别 | 已证事实 / 缺口 | 置信度与边界 | 建议位置 |
|---|---|---|---|
| A：分配器/重试控制 | 普通失败不释放session；选择不读失败史，重复无进展没有分诊；人工redispatch重新开放同一槽 | SOURCE + 五任务DIRECT；是放大器，不证明原路由非法 | `session_allocator.py:135–255`、`session_repository.py:174–187`、`retry.py:71–139`、`api.py:1087–1106` |
| A：创建原因治理 | allocator/repository终止原因映射不一致；未知码注释与返回相反 | 确定源码缺陷；现场SESSION_CONFLICT报错匹配，但17:24具体终止码UNKNOWN | `session_allocator.py:176–199`、`session_repository.py:239–267`、`session_policy.py:20–29,67–73` |
| B：收件与验收观测 | CP-WEB/RC-08中心分支有交付，指定checkout没有；CP-WEB已入main但task未闭环 | DIRECT；不能说所有原empty判决当刻均已有交付 | `dispatch.py:401–545`、`gates.py:38–82`、Recovery交付对账入口 |
| B：漂移误归属 | unrelated dirty main文件生成多个任务的dir_drift指令 | DIRECT + SOURCE；各worker实际写错目录未证 | `dispatch.py:465–503,579–586` |
| B：失败证据/归责 | structured reason丢失，snapshot head是base，scope失败被标ENVIRONMENT | DIRECT + SOURCE | `recovery.py:301–337`、`monitor.py:98–109`、`gates.py:350–360` |
| C：交付范围/无关残留 | REALM/FIX-AND累计diff不在allowed内；FIX-CONFLICT交付含无关patch | DIRECT；是否合同漏列必要路径须授权判断 | 工人返工指导、合同revision、`gates.py:445–458` |
| D：环境/执行边界 | shim 429消息存在；CP-WEB/RC08/CONFLICT消息报告Mac路径，而桥/checkpoint为146 | 429消息存在DIRECT，物理执行位置/对应attempt的精确影响仍WORKER_SELF_REPORT/UNKNOWN | 桥/shim执行日志、executorHost→workspaceHost约束、provider失败采集 |

### 6.1 P0：先恢复交付事实，禁止通过造新提交消除告警

1. 对账指定 workspace 的 `(host, path, branch, base, HEAD)`、已授权中心 repo 的交付 ref、reported commit、当前 main 祖先关系、现有 MR/task。
2. CP-WEB 已合入 main，优先走有审计、正常审批的既有交付认领/账本闭环流程，不再要求重复实现。
3. RC-08 等中心已有未收件交付，先验证 commit、合同范围与测试证据。必要时由有权限的工作区管理层在**指定交付树**采用安全快进/收敛流程；不得 reset 主克隆、硬重置脏树、静默丢弃旧 session 代码。
4. 检索中心 ref只是发现线索，不自动授予合并权限；不要把任意同名分支当可信交付。

### 6.2 P0：结构化失败证据与重复无进展保护

- 在失败事件/记录中传递 machine reason、自动提交rc/stderr、resolved path/host、HEAD/base/branch、中心ref、turn/model状态、gate subject及范围输出；改正snapshot命名。
- 先执行确定性的已有交付检查。连续两次同binding、同subject/原因且无进展，可作为候选阈值进入诊断/人工升级，而非直接生成第三个相同turn；阈值须按既有policy/预算制度定案。
- 失败史可决定“是否还允许自动继续”，不应单独决定“旧session必须被销毁”。确认可续用且有合理返工动作时继续复用；只有损坏/身份不匹配或经过授权reset，才终止并创建下一generation。
- quota/纯shim error不要伪装成worker没改文件；记录环境失败与hold/backoff。不可用模型时保持fail-closed，不借此重派。

### 6.3 P0：创建原因使用唯一允许表

- allocator/repository共享canonical terminal→creation映射，补齐受支持的人为reset/schema迁移。
- 人工召回使用有审计、可验证的受支持原因；任意 `STALE_RECALL_*` 不应靠默认ROUTE_ROTATION放行。
- 保留release-before-replace、CAS、fencing、幂等与UNKNOWN对账；不通过删session metadata或清binding绕过治理。

### 6.4 P1：范围、漂移与执行主机

- 范围失败保留WORKER/CONTRACT的确定证据；只有工具链/网络/执行环境证据才标ENVIRONMENT。确需新增contracts/scripts/.gitignore时走合同revision审批。
- 主克隆dirty仅报警“疑似漂移、归属未证”；搬移建议须有task/session级归属证据，避免把运维runner补丁塞入所有任务。
- 对逻辑route、bridge endpoint、实际CLI executor host、workspace host/path建立明确协议；缺失host字段的存在性兜底不得被解释为“真实执行主机已核验”。
- 收件结果用结构化rc和HEAD差异，不以任意stdout/stderr非空当“成功提交”；自动add应精确支持新增/修改/删除且传播错误。

### 6.5 P1：G1 静态边界补强（非本批已证原因）

`gates.py:426–458` 的 `origin/main` 硬编码、merge-base失败退化HEAD、diff错误被丢弃、semicolon使cd失败后仍可能ls-files、out.split拆空格文件名、startswith允许文件名前缀碰撞，都需测试后修复。

建议使用合同target/base、明确的Git失败判定、`-z`路径解析及目录边界匹配；不要为“通过门禁”放宽范围。当前五任务未给出缺origin/non-main/空格文件的实证，不能把这些反例写成事故已发生原因。

## 7. 既有测试与待补验收

本节为静态覆盖检查，**全部 NOT_RUN**。

已有测试说明：

- `ledger/tests/test_session_control_plane.py:110–123` 明确三次返工共享一个session，这是现有设计，不是测试漏写“必须新建”。
- `ledger/tests/test_session_operations.py:132–148,195–209,225–238` 覆盖工作树/路由轮换及未知worktree查询；`260–280` 覆盖两次nudge上限，但收件完成被stub，不能证明真实交付链正确。
- `ledger/tests/test_fix18_rework_redispatch.py:77–115` 覆盖终态attempt不再探测旧session。
- `tests/test_gates_e2_4.py:81–104,126–168` 的基本G1为mock；error恢复改变SHA，未证明同subject error重跑。
- `ledger/tests/test_merge_gate_plain_reuse.py:45–64,133–160,167–177,184–220` 覆盖桥路径优先与metadata/workspace兜底；其中supersedes名义用例可能先被当前metadata.cwd满足，不能据此宣称递归分支已覆盖。

建议新增验收矩阵：

1. 支持的每个terminal reason跨allocator/repository一致；unsupported原因仍BLOCK；OWNER_RESET完整授权链。
2. event-only empty/dir_drift分类，禁止丢payload.reason；worker报告缺失仍UNKNOWN。
3. 同session有真实进展可成功返工（保留RC-02反例）；同binding同证据连续无进展必须停止机械续跑。
4. 中心ref有交付但canonical checkout落后；交付已入main但task未闭环；缺证据不自动认领。
5. unrelated main dirty文件不能归罪本任务；无关patch不能因为allowed根范围便获得内容验收背书。
6. 范围失败分类不冒充环境；infra/stale在attempt/rework/全局预算间计数一致。
7. snapshot输出真实HEAD及base；同status但内容变动能改变subject；同subject transient error可受控重验。
8. target非main、缺origin、SSH/cd/git错误、空格/中文文件名、文件/目录前缀碰撞、历史累计越界、删除路径自动提交。
9. contract/attempt/binding/path/executorHost不一致时 fail-closed；缺少物理执行身份不得确认可收件。

## 8. 验证、未解决事项与交付约束

### 已实际执行

- pwd、git status/log/rev-parse/diff、Git对象/引用/祖先关系核对；工作树基线和生产版本分开记录。
- 数据库stat，`sqlite3 -readonly` + `PRAGMA query_only=ON`，schema/SELECT，部分多表查询使用只读BEGIN/COMMIT；没有DDL/DML、checkpoint、迁移或Ledger实例初始化。
- 146桥的session/worktree/messages GET；没有prompts/create/delete/abort等写端点。
- 历史scheduler journal查询；没有启停或重启服务。
- 基线源码、测试、旧诊断/fixture静态阅读。
- 一次并行源码分析的Git元数据读取被目录门禁拒绝，未执行、未原样重试、未通过修改权限旁路；版本证据使用主会话的已成功只读Git结果。

### 未执行 / 未解决

- 本次合同 G0（`python3 -c "import ledger.session_allocator; print(\"G0_OK\")" || echo G0_FAIL`）：实际执行，输出 G0_OK。pytest/unittest、完整业务测试：NOT_RUN。调度器侧 G0/G1、MR验收：NOT_RUN，不据本报告或工人/调度器自述宣称通过。本报告里的其他历史passed来自现有validation记录，不是本次运行。
- 五任务及桥/shim代码修复：NOT_RUN。
- 独立确认Mac/deck物理执行主机、每次纯429对应turn/attempt、交付确切push时刻：UNKNOWN。
- 17:24原终止码的不可变快照与后续归一化操作者：UNKNOWN。
- 报告提交后的G0/G1/MR审核结果由调度器与人工产生；不手工修改生产库、任务或MR表来宣称通过。

## 附录 A：可复用的只读取证形状

以下为本次使用的查询形状，可缩小到指定task；不执行项目代码，不启动服务。凭证只从现有机制取值，不写入报告或日志。

```bash
sqlite3 -readonly -header -column /home/larry/task-ledger/data/task-ledger.db \
  "PRAGMA query_only=ON;
   SELECT a.attempt_no,a.status,a.session_key,a.session_binding_id,a.host_id,
          datetime(a.created_at,'+8 hours') AS created_bj
   FROM attempts a WHERE a.task_id='d738962a7c624e6c8d9c0952bbd3502f'
   ORDER BY a.attempt_no;"
```

```sql
-- 必须在只读连接执行；验证pre-G1与实际G1失败不要混用。
SELECT a.attempt_no,e.event_type,json_extract(e.payload_json,'$.reason') AS reason,
       datetime(e.occurred_at,'+8 hours') AS bj
FROM attempts a JOIN events e ON e.aggregate_id=a.attempt_id
WHERE a.task_id='d738962a7c624e6c8d9c0952bbd3502f'
  AND e.event_type='attempt.failed' ORDER BY a.attempt_no;

SELECT a.attempt_no,v.gate,v.status,v.subject_sha,
       json_extract(v.evidence_json,'$.output_tail') AS output
FROM attempts a LEFT JOIN validations v ON v.attempt_id=a.attempt_id
WHERE a.task_id='d738962a7c624e6c8d9c0952bbd3502f'
ORDER BY a.attempt_no,v.created_at;
```

Git检查必须指定**交付worktree**，不能只看主克隆/中心同名分支；同时查看HEAD与origin ref，并做祖先关系核对。不得运行fetch/reset/merge来“验证”，因为那些会改变待诊断事实。

## 附录 B：最终判断

这是多层闭环缺口叠加，不是一个“session UUID选错”的单点缺陷：**失败原因和交付位置没有进入重试分诊；指定worktree与已交付ref分裂未对账；已有越界内容没有被实质修正；漂移启发式把共享主克隆残留归给工人；创建原因治理在人工召回后又不一致。**

根治应保证“相同证据不反复制造相同turn/attempt”，同时保留可续用session与已有交付。**不能用无条件换会话、扩大allowed_paths、制造标记提交或清除binding/metadata来替代事实对账和正常门禁。**
