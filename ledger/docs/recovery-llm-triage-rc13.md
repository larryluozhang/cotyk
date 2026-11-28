# RC-13 A+B：Recovery LLM 分诊接线与验收器配置

## A：建议层，不是动作授权层

`RecoveryOrchestrator` 默认懒加载 `RecoveryLLMRouter`，通过 `RecoveryLLMQueue`
执行模型调用；主连接在调用期间不持写事务。prompt 模板：
`ledger/prompts/recovery_triage_system.txt`。输入包括任务标题、失败分类、
attempt 历史；PENDING 重诊从决策快照重建 incident 摘要。

模型只生成 `proposed_action`。`recovery_decisions.decision='llm_triage'` 标记
本行的 LLM 建议，`diagnosis_json` 包含 `advisory_only`、真实 `model_id`、
`attempt_log`、配置 source/version/cache_hit、预算消耗和 elapsed_ms。
RC-08/RC-10/RC-11 仍负责确定性的批准、三护栏与熔断；模型不能填
`approved_action`、触发 merge 或绕开人工确认。`standard`/`high` tier 在模型
调用前直接走人工，模型不可用不是降低 tier 的理由。

429、5xx、timeout、预算耗尽、无法解析输出均 fail-closed：投影为 `PENDING`，
建议 `ESCALATE_HUMAN`，不批准、不执行、不静默重派。路由失败与解析失败的
attempt 日志也写入决策审计。

## B：管理 API

- `GET /api/v1/admin/verifier-llm`：`admin.ops`；返回 global/gate/tier 各层、
  最终解析结果与 builtin → global → gate → tier 解析链。
- `POST /api/v1/admin/verifier-llm`：`admin.ops`；body 含
  `scope`（global/gate/tier）、`model_id`、`gate`、`risk_tier`、
  `gateway_url`、`concurrency_limit`、`timeout_s`、`per_call_budget_usd`、
  `daily_budget_usd`。POST 是该层完整保存（不是局部 patch）：未提供字段为
  null，解析时继承下层/内置默认。写入插新 version，并写 `events` 的 diff 审计。
- 旧 `/api/v1/admin/verifier/config*` 路由保持不变；ops 别名 `/admin/verifier-llm`
  与既有别名注册方式一致。
- 缓存按连接隔离，按三层 version 指纹即时穿透；同版本命中带 `cache_hit=true`。
  写入同时失效 verifier 与 recovery 的缓存。

推荐生产种子（**仅示例，不由本单自动写生产表**）：以 gate 覆盖
`recovery_triage` 配置 `glm-5.3-flash` 为默认档；`concurrency_limit=2`、
`timeout_s=30`、`per_call_budget_usd=0.01`、`daily_budget_usd=0.5`。
先由管理员核对网关 URL、现金预算与免费窗，再通过 POST 写入；不要用 SQL
直接修改生产表。其余梯队模型只作故障降级，不是扩大权限。

## 临时库演练

用 `RecoveryLLMRouter(transport=...)` 注入网关响应，即可在 `Ledger(临时路径)`
中写入 gate=recovery_triage 覆盖，并执行真实 incident 的 triage；检查
`recovery_decisions` 中 `decision='llm_triage'`、配置版本、attempt_log 和
`approved_action`。此方式验证主链而不产生真实模型费用。生产启用前的真实
网关演练仍需 Owner 授权并准备预算。

## g15 人工代审降级路径

本单接的是 **recovery_triage**，并未把 g15/G2 的评判或 merge 权限交给模型。
当模型不可用、预算耗尽、429/5xx/timeout、输出不可解析或审计字段不完整时：
保留 incident 现场和 PENDING advisory；由现有主控人工审查失败分类、attempt
历史及三护栏结果，在 inbox 中人工批准/驳回。不得以“模型不可用”为理由
直接重派，也不得把 advisory 当 merge/G1.5 通过。

人肉代审可考虑关闭的时机（不是本单自动开启的开关）：
1. CP-WEB 页签可查看配置、解析链和失败原因，管理员已完成推荐种子配置；
2. 用带人工标签的 incident 回放验证解析率、Top-1、错升级/漏升级和预算，
   阈值由 Owner 验收，而非仅凭本单单测；
3. 连续生产观察期无静默重派、无 merge 越权、无 standard+ tier 自动动作，
   所有 LLM 调用均能关联 decision 和 attempt_log；
4. Owner 明确批准关闭对应的人工**分诊代审**。

即使达到上述条件，RC-08/RC-10/RC-11 的人工确认、三护栏、熔断和 tier 限制
仍保留；本单没有提供关闭这些策略门的开关，也不改变 g15 merge 审批。
