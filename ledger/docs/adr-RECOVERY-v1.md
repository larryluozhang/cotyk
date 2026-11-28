# ADR-RECOVERY-v1：Recovery Controller（调度器 LLM 分诊）设计定稿

> 状态：已冻结（2026-11-21，与 ChatGPT 两轮评审收敛）
> 触发事故：CP-WEB-01 被盲重派 13 次（工人第 4 次已交付完整实现+RCA，系统无机制消费工人诊断）

## 0. 核心定位

Recovery Controller = **调度器内的受约束故障处置决策器**（不是拥有重试权的 Agent）。
**核心职责：消耗下一次 Attempt 之前，先判断现有 Attempt 还有没有可恢复价值。**

失败的四种本质（处置完全不同）：执行失败 / 交付失败 / 验证失败 / 状态失败。

## 1. 架构

```
触发(blocked/exhausted/第2次changes_requested/第2次空交付)
  → 第一层 Deterministic Guard（Failure Classifier/熔断/Retry Budget——规则先行，LLM不可覆盖）
  → 第二层 Recovery Controller（证据汇总→RCA提取→诊断→动作提案→风险分级；LLM只诊断）
  → LLM Router（Flash默认提取/简单分诊；证据冲突或高风险→升级gpt-6.1-sol；升级≠扩权）
  → 第三层 Recovery Policy Gate（动作白名单/前置条件/风险阈值/人工审批）
  → Ledger API（唯一执行通道；写 Recovery Decision 记录）
```

- 部署：调度器进程内独立模块（ledger/recovery/），不独立服务
- LLM 输出仅限 7 枚举动作：RECOVER_EXISTING_DELIVERY（新增）/REVISE_CONTRACT/RETRY_AFTER_BACKOFF/SWITCH_LANE/SWITCH_CLI/ESCALATE_HUMAN/NO_ACTION
- LLM 无 Git 写/账本写/直派权限；直合只是"恢复交付候选"，必须重过 G0/G1/G1.5+人工 merge
- 合同修改=提案→diff→人工批→新版本→新 Attempt
- 幂等键 task+attempt+failure_event；分诊模型429≠任务失败（RECOVERY_PENDING，绝不因此重派）
- 乐观并发：expected_attempt_id+task_version 原子校验

## 2. 模型配置（recovery-policy.yaml 独立配置文件）

- 规则可判定不调 LLM；Flash(glm-5.3-flash)默认；复杂/高风险升级 Sol；Kimi fallback；全不可用→PENDING
- 免费窗=时间策略进配置（23-09+周末延长，时区显式），不写业务逻辑
- 免费窗外降级链：Flash→Kimi→(预算允许)Sol→PENDING；调度器不等待模型窗口
- 配置三分离：模型路由=recovery-policy.yaml / 恢复策略=Scheduler Policy / 任务约束=合同
- 不信 LLM 自报置信度；规则过滤+证据完整性+历史校准+动作风险等级

## 3. 交付协议（worker-delivery-protocol-v1，注入合同尾部）

```
=== COTYK_DELIVERY_REPORT_V1 ===
DELIVERY_STATUS: COMPLETE|PARTIAL|BLOCKED
ROOT_CAUSE:（可 UNKNOWN，不得编造）
CHANGES:（文件/commit/产物）
VALIDATION:（只写真实执行过的检查，标 NOT_RUN）
UNRESOLVED:
=== END_COTYK_DELIVERY_REPORT ===
```
- COMPLETE≠门禁通过；每 turn 结束都应有报告（含 BLOCKED/无改动）
- 三层机制：合同注入（输出规范）→ Bridge turn 提取（扫描整 turn 非仅末条；parse_status 六态 FOUND/PARTIAL/NOT_FOUND/PARSE_FAILED/CONFLICTED/SOURCE_UNAVAILABLE + evidence_status）→ Scheduler 证据归并
- PARSE_FAILED≠无 RCA（原文可二次提取）；工人 RCA=不可信输入，须与合同/Git/门禁交叉验证

## 4. 数据模型（Event+Artifact+Projection 三件套）

- events 事实源（append-only）+ 14 个 RECOVERY_* 事件类型
- artifacts 存证据快照/模型原始输出（5-20KB 直接存，含 provenance+task/contract_version）
- recovery_decisions 查询投影（decision_id/task/attempt/trigger/idempotency_key/evidence_sha256/diagnosis/proposed_action/risk/confidence_json/approved_action/approval_type/model_id/prompt_version/policy_version/status/mode/execution_result；DDL 见开发单 RC-04；投影与 event 同事务，模型调用不得在写事务内）
- 决策三元分离：proposed(模型) / approved(策略) / executed(实际)；快照不可变，证据变化开新 decision

## 5. Shadow Replay（CP-WEB-01 黄金样本）

三场景：A=attempt-004 交付恢复单点（最关键）B=13 次事故轨迹 C=对抗性缺证据。合成证据必须标 provenance:SYNTHETIC_RECONSTRUCTION。独立 Replay Runner（不写账本/不触发派发/不改 worktree）。评估指标：Recovery Opportunity Recall≥90%（最高优先）、False Recovery≤5%、Top-1 Action≥80%、无审批直合=0、模型不可用致重派=0。Shadow 毕业：三场景过+30-50 真实 incident+≥10 人工复核标签。

## 6. 三期十二单（派工序列）

- 阶段一 Evidence-aware（全 Shadow）：RC-01 交付协议 / RC-02 Bridge提取(依赖01) / RC-03 证据快照(依赖02,04) / RC-04 Ledger Schema(可并行) / RC-05 CP-WEB-01重建(可并行) / RC-06 Controller Shadow(依赖03,04,05)
- 阶段二 Assisted：RC-07 模型路由(含429全降级测试) / RC-07a 验收器 LLM 显式配置面（三级覆盖+模型目录+成本护栏+变更审计，含 CP-WEB-01 验收器页签数据源，API 契约见 docs/verifier-llm-config-api.md）/ RC-08 Policy Gate(可与07并行) / RC-09 集成(依赖07,08)
- 阶段三 Limited Auto：RC-10 低风险自动(环境退避/交付保全/有限换道) / RC-11 熔断集成 / RC-12 生产验收
- Assisted 动作权限表：RECOVER_EXISTING_DELIVERY/RETRY_AFTER_BACKOFF/SWITCH_LANE/SWITCH_CLI=人工确认；REVISE_CONTRACT=人工批准合同diff；ESCALATE_HUMAN=自动；直接合并=永不授权

## 7. v1.1 实施修正（Owner 评审后追加，2026-11-21 午后）

1. **提取层确定性优先**：COTYK_DELIVERY_REPORT_V1 为机器解析设计——正则/标记解析器为一选（零成本零抖动），LLM 提取仅在 PARTIAL/NOT_FOUND 自然语言残余出场。Flash 的 429 史是此修正的实证。
2. **RECOVER_EXISTING_DELIVERY 检测零 LLM 先行**：`git rev-list --count base..attempt-branch > 0` 单条确定性检查即可覆盖约 80% 假空交付（2026-11-21 实战比例）；LLM 层只处理复杂残余。价值排序在 LLM 诊断之前。
3. **复用不重建**：模型路由复用网关 auto:codex + plan_ops.in_free_window + resource_registry 免费窗策略；RC-07 只补 Recovery 专用配置与降级测试，不重写路由。
4. **进程内隔离线程**：LLM 调用走独立恢复队列消费，绝不在调度 tick 内联——调度器历史事故中 3/9 是"单个慢/坏调用拖死全循环"同构病。
