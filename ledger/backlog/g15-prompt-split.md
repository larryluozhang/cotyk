# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# G15 Prompt 分工定稿落地（backlog）

- 状态：定稿（docs/g15-prompts.md）已落；实现合同待接
- 基线：docs/g15-v2-adr.md（G15-INV-01..06）

## 背景

g15-v2-adr 落定异步二审架构，但 worker（g15_jobs.run_job_once）当前只复用
g15_recovery_judge_system.txt 单 prompt 单 VERDICT 协议。本条目把
docs/g15-prompts.md 的规范落成可执行实现。

## 范围（按 g15-prompts.md 验收）

1. 两份 system prompt 文件：ledger/prompts/g15_first_pass_system.txt（红线
   合规，宁拒倾向）与 ledger/prompts/g15_second_pass_system.txt（合同覆盖+
   主动反证，六字段输出）。
2. 输出 schema：schemas/g15-review.schema.json（四态 + 五分类 + 六字段），
   worker 侧校验（库内无 jsonschema 依赖，先用白名单键+枚举的确定性校验，
   schema 文件作规范源）。
3. 路由：g15_jobs.run_job_once 增加一审/二审两段装载与 §5 路由表
   （critical 全跑仅预审、high 软拒绝进二审队列、硬拒绝直接 blocked）；
   硬拒绝不可解除性落在 record_review/EligibilityChecker（二审 APPROVE
   不解除一审 HARD_POLICY/CONFIRMED_DEFECT）。
4. injection 装载协议：证据包 untrusted 标记 + system/user 分离装载
   （沿用 router system= 参数约定）+ 输出 schema 校验失败 → ABSTAIN。
5. 单测 ledger/tests/test_g15_prompts.py：五分类路由 / 硬阻断不可推翻 /
   四态边界 / injection 样本集（g15-prompts.md §7）。

## 当前状态

- [x] docs/g15-prompts.md 定稿（四态/五分类/六字段/触发范围/injection 协议）
- [ ] prompt 文件 + schema
- [ ] run_job_once 双段路由 + 硬拒绝不可解除
- [ ] test_g15_prompts.py
