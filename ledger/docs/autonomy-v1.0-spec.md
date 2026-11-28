# COTYK 任务系统全自动化闭环 · v1.0 规格书

> 2026-11-17 定案。三轮 ChatGPT 架构评审（全文：~/Documents/gpt-全自动化闭环评审-第{一,二,三}轮-20261117.md，要点在 memos cube=shared）。
> 目标：把 task-ledger 从"半自动派单"推进到 **Agent Workforce Control Plane**——人只负责设定目标、授权边界、处理例外。

## 0. 最终验收标准

同一个任务，无论交给哪种 CLI（claude/codex/kimi）、跑在哪台主机（mac/146/deck），都受到**相同的**合同约束、权限边界、资源预算、故障恢复、交付验收机制。

人在环内保留 5 类决策（永不自动化）：目标授权、权限扩大、不可逆操作、高风险合并与发布、Unknown 故障。

## 1. 故障体系（12 类 + Unknown）

plane 三平面分离：**execution**（执行）/ **verification**（验收）/ **integration**（集成）。三平面不得共用同一重试策略。

| failure_class | 典型情况 | 耗 attempt | 默认恢复 |
|---|---|---|---|
| quota_exhausted | API/订阅额度墙 | 否 | 挂起至重置窗口 |
| provider_unavailable | 供应商 5xx/网络 | 否 | 指数退避+jitter |
| bridge_unavailable | 桥进程退出/WS 断 | 否 | 探活→重启→HALF_OPEN |
| worker_crash | CLI 崩溃 | 视证据 | 查 worktree 证据后续跑 |
| worker_timeout | 超合同期限 | 是 | 诊断后返工 |
| worker_noncompliance | 空交付/未执行合同 | 是 | 注入反馈返工 |
| partial_delivery | 部分完成 | 是 | 定向返工 |
| validation_failure | G0/G1/G2 不过 | 是 | 按门禁结果返工 |
| validator_failure | 验收器异常/超时 | 否 | 保留交付重验（结果记 inconclusive，不得当 fail） |
| repository_failure | 仓库损坏/锁冲突 | 否 | 暂停同仓任务+健康检查 |
| integration_conflict | rebase/merge 冲突 | 通常否 | 冲突报告+受控 rebase |
| policy_violation | 越权/危险操作 | 否，不自动重试 | 冻结 attempt+worktree 转人工 |
| unknown_failure | 无法可靠分类 | 否 | 隔离队列，不无限重试 |

**关键规则**：
- attempt 消耗由**执行证据**决定（CLI 实际进入执行入口 `execution_started_at`），不由错误类别决定；基础设施故障不惩罚 Agent。
- 同 attempt 可能命中多类 → 分类分三层：Failure Domain → Class → Recovery Action。
- 分类器只判断"发生了什么"，**永不授予权限**（判出 quota ≠ 可自动切付费模型）。
- 验收器必须带 validator_id/version/input_artifact_hash；inconclusive ≠ fail。
- 同一基础设施故障识别为 bridge/provider 级，开熔断器，不让 N 个任务各烧 attempt。

## 2. 模块架构

```
Owner（唯一授权机构）
  ↓ 飞书/app 双通道
OpenClaw/呆虾（交互入口，不是授权机构）
  ↓
Plan Compiler（独立服务，只出 ready_for_owner_approval）
  ↓ /plans/draft|validate|review|submit|approve
Task Ledger（合同持久化/状态机/事件溯源）+ 现有 Scheduler
  ↓
Recovery Controller（新增·唯一恢复决策中心）
  ↓ 决策租约+幂等键 recovery:{failure_id}:{action}:{retry_index}
retry.py（退化为执行适配器，不再自主决策）
  ↓
三 CLI 工人（执行沙箱+hooks+事后 G1 三层纵深）
  ↓
Merge Controller：G0/G1/G1.5/G2 → 风险 tier → Candidate→Staging→Main → Deploy(manifest)
横切：Resource Governor（预算/并发/熔断/重试预算）
```

retry.py 与 Recovery Controller 不得双决策（决策租约 + SQLite 事务）。四计数分离：attempt_count / rework_count / recovery_count / retry_index。

## 3. 执行期权限强制（Q13 定案）

**allowed_paths→CLI 配置由调度器在派单时生成 per-session 配置**，不改全局配置。

| backend | 执行期机制 | 残差（靠验收兜） |
|---|---|---|
| claude | `sandbox-bash`（seatbelt，写限 worktree+tmp，网络 deny 可白名单）+ deny 规则 + PostToolUse hook 越界 exit 2 | MCP 工具不受沙箱、WebFetch 内容、deny 列表维护 |
| codex | `sandbox_mode=workspace-write`（Landlock/seccomp 或 sandbox-exec）+ approval_policy 预配（禁用交互弹窗） | workspace-write 边界=cwd（worktree 天然对齐）；审批必须预配否则卡死 |
| kimi | **无 CLI 沙箱** → macOS sandbox-exec wrapper（Linux firejail），环境变量仅注入沙箱内 | 残差最高 → G1 权重加大 |

## 4. 合并与交付管道（Q9/Q14 定案）

- 风险四档：**low**（文档类自动）/ **standard**（G1.5 后自动）/ **high**（鉴权/支付/依赖/构建配置→人工）/ **critical**（桥/账本/权限/发版→永远人工）。
- **G1.5 变更风险分析**（确定性，无 AST v1）：路径越界 / 新增依赖(lockfile) / 权限逻辑路径 / 网络出口(URL/socket) / 密钥扫描 / 测试删除 / 二进制大文件 / submodule-symlink。
- 管道：**Candidate（sha 固定+G1.5）→ Staging 分级验证（S0 编译级→S1 smoke 子集→S2 全量仅 mac，同机独立目录+独立端口/凭证+systemd 隔离，容器可选）→ Main 快进**。
- 测试记录绑 candidate_sha+base_sha+test_suite_version（防 staging 漂移）。
- **部署 ≠ 合并**：deployment manifest（repo/release_id/commit_sha/target/health_status/previous_sha）逐主机 checkout→restart→health probe→失败自动回滚 previous_sha；先 deck 试点。
- 放量按样本量：Shadow Mode（≥20 单观察不真合并）→ low canary → standard 逐步。merge_decisions 表绑 head/base sha+政策版本。
- revert 不是主防线：优先回滚部署；revert 只用于未推送的本地合并。

## 5. 资源治理

- 四级预算：Global / Provider / Backend / Task + **Retry Budget**（如初 80/20，耗尽停自动返工）。
- `budget_reservations` 预留→结算（SQLite 事务内检查防并发超支）；调度器重启不清零。
- 三 scope 熔断器（Task/Backend/Provider）+ HALF_OPEN 探测防恢复风暴；指数退避+jitter。
- 额度墙按 HTTP 状态码/Retry-After 分级（短期 429 退避 vs 日额度等重置 vs 权限失效人工），不只 stderr 正则。
- 成本数据源：claude jsonl usage（精确）/ codex rollout token 计数 / kimi 桥 usage+WS；统一 `resource_usage` 表，`cost_confidence` 三档（measured/estimated/unknown），估算随单价版本化；zcode 免费窗记 quota_unit 不算钱。

## 6. 可观测性（KPI 契约）

事件公共字段：schema_version / occurred_at≠recorded_at / correlation_id+causation_id / actor / host/provider/model / contract_hash。**事件不可原地修改，纠偏走新事件。**

KPI 八项：infra 故障误耗 attempt<2% / 重复派单<1%（区分 initial/retry/rework/duplicate）/ 最终 Unknown<5%（宁真 8% 不伪造 3%）/ 发布回滚<2%（≠Agent 返工）/ 零未授权超支（超 budget≠未授权，看 authorized_limit）/ 严重越权=0（需执行期沙箱证据，事后 G1 证明不了）/ 返工成功率 / **Owner 介入率**（介入次数+等待分钟，商业化核心指标）。

## 7. Plan Compiler（Q10 定案）

- 独立服务（OpenClaw 只是消费者/入口）；三阶段：GLM 草案（无决策权）→ 规则引擎校验（循环依赖/缺验收/越界/预算）→ 强模型评审 → Owner 批准。
- 合同五要素强制：objective / deliverable / allowed_paths / acceptance_criteria / dependencies。验收标准必须机器可验（反例："实现登录功能，完成后报告"）。
- **合同是运行时不变量**：Agent 不得自行扩大边界；合同不够走 Plan Revision 重新审批。
- 批准 token 绑 plan_id+**revision+content_hash**（防批准 r1 执行 r2）；与 merge approval 复用基础设施但 purpose 独立。
- 最小 API：`POST /plans/draft | /plans/{id}/validate | /review | /submit | /approve`，plan_id/revision/plan_hash 三段式。

## 8. 故障分类器（Q8 定案）

三层：L0 确定性（正则/exit code/HTTP，<10ms，覆盖≥95%）→ L1 上下文规则（<100ms）→ L2 LLM 只兜 Unknown（异步、<5% 覆盖率、≤1500 token、P95<5s）。
人工纠偏**离线累积**进 classifier_version 再发布，不在线改规则。failure_records 带 predicted/final_class + classifier_version。

## 9. 90 天五阶段（定序，不并行抢跑）

| 阶段 | 内容 | 出口标准 |
|---|---|---|
| **AUTO-1（1-2 周）** | 三张新表（failure_records/recovery_actions/circuit_breakers）+ KPI 事件契约 + Recovery Controller **Shadow 旁路**（只记录不执行） | 主链路零影响；KPI 可从 events 算出 |
| **AUTO-2（3-4 周）** | Recovery 接管 provider_quota/transient 首批 + 幂等恢复 + 三 scope 熔断 + Retry Budget + resource_usage | 额度墙不再烧 attempt；演练剧本①②⑥通过 |
| **AUTO-3（5-6 周）** | G1.5 + Candidate/Staging 管道（S0 先行）+ deployment manifest（deck 试点） | 合并走 sha 固定管道；不再裸 pull |
| **AUTO-4（7-9 周）** | 自动合并 Shadow→low canary→standard 放量 + merge_decisions 表 + 合并后健康检查 | 连续 20+ 单零严重事件 |
| **AUTO-5（10-12 周）** | Plan Compiler 产品化（API+三阶段+版本绑定审批） | 飞书"派工："→plan→批准→批量入账 |

Chaos 演练（AUTO-2 出口）：shadow 账本+假桥+测试 repo 跑 7 剧本——杀桥/假额度墙/corrupt .git/G2 超时/并发冲闸/重复 tick 幂等/恢复风暴，全过 = Recovery Controller 的 G0。

## 10. 商业化定位

卖 **Agent 的可控性、可信交付、责任边界**，不卖 Agent 本身。核心卖点 = Dispatch→Verify→Delivery。
- 个人/小团队 MVP：合同→派单隔离→自动验收返工→MR 审批追踪（砍 DAG/多租户/预算财务/多集群）
- 企业：Governed Execution + Verifiable Delivery，做客户已有 CLI 之上的控制层
- 明确不做：容器编排/CI 引擎/任务队列/日志平台（Argo/T3 已有）
- 近期原则：不扩 CLI 数量、不急接更多模型，先把三 CLI 一致性做扎实。
