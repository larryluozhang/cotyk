# COTYK 产品定位 v1.0（2026-11-19 定稿）

> 来源：三轮 GPT 架构质询（docs/rfc-001 同目录索引；全文见 ~/Documents/gpt-产品化两问-20261119.md）
> 修正记录：主控（本对话）对 GPT 原始定义补两处、对适配战略定三原则、对人主控形态作三分。

## 第一原则：人持主权、机治例外

**Owner 拥有策略与预算主权，机器在合同界内全速自治，越界才叫人。**

三种形态的分野（产品一切功能争论的裁判标准）：

| 形态 | 决策链 | 结局 |
|---|---|---|
| 全自动平台 | 机器决策→机器执行→人看结果 | 事故在产线里才被发现 |
| 逐步确认 | 机器决策→人点确认→机器执行 | 人被拖死，不可扩展 |
| **COTYK** | **人定政策（合同/预算/审批规则）→机器界内自治→例外才叫人** | 速度与治理兼得 |

演进实证：FIX-26 计划区预审批（消灭逐步确认）、AUTO-4 自动合并 canary、批2 仅限
high-risk——我们消灭的是"逐步确认"劣形态，强化的是"例外驱动"主权形态。
品牌口号 "One Human. Many Agents"  operational 定义即本原则。

## 产品定义（补全版，100% 背书版）

> **在人类主控之下，COTYK 通过标准适配契约，把任意合适的 Agent、模型和执行主机，
> 纳入统一的任务合同、权限授权、预算控制、证据验收与恢复体系。**

对 GPT 原句的两处必要补充：
1. **"任意"以标准适配契约为边界**——不是魔法任意，HarnessAdapter Contract + OpenAPI v1
   是"任意"二字的承重墙。
2. **冠以人类主控**——与"全自动 agent 平台"的本质分野是 Owner 主权（审批与预算归人），
   这是付费价值的锚点，不可在定义中丢失。

经济逻辑：执行自主随模型进步**贬值**，治理随 agent 数量/风险/监管**升值**。
我们卖的是正在稀缺化的东西。

## 架构分层（修正 GPT 的"四件平级"划分）

```
体验层    App（Android/macOS/Windows）+ OpenClaw/飞书/API（可替换入口）
控制层    Task Ledger（Plan/合同/Capability 授权/调度/预算/门禁/恢复/事件）★内核
执行层    COTYK Bridge（身份/会话/Worktree/Sandbox/Harness Adapter/用量证据）★内核
语境层    Memos/项目文档/ADR（ContextProvider——知识增强，不拥有任务状态真相）
生态      CLI/模型/通知渠道（BYO 或 Should-have 默认可换）
```

- 产品内核 = **Ledger + Bridge + Authorization + Adapter Framework**（后两件必须有最小版）。
- Memos 定位（主控修正）：第一方默认、可替换，但替换即讨论质量降级——按"默认体验核心件"
  对待，非纯外围。
- OpenClaw：保持外部，做成 Orchestrator Adapter（可替换入口，不当地基）。

## 适配战略三原则（红线）

1. **生命周期深适配**：只深在会话生命周期层（resume/steer/cancel/审批/usage/事件）。
   每啃下一个 CLI 差异 = capability 探测实一分 = 护城河厚一分（CP-PORT-01 执行中）。
2. **工具面零适配**：CLI 内部工具（Bash/Edit/MCP…）是 harness 私域，桥只透传审批与结果，
   不做工具级抽象——不建元 harness，维护面不随上游膨胀。我们卖治理，不卖工具市场。
3. **未来契约准入制**：新 CLI 接入 = 跑通 D6/D8 兼容矩阵 + capabilities 探测报告
   （CP-IND-01 建测试中）。三个真实实现已证契约通用性，不预建第四个。OpenClaw 的 ACP
   层可作新适配器的传输层加速器（ACP 是协议不是产品）。

适配深度跟着"治理需求"走，不跟着"功能清单"走。

## 权限与经济模型要点（CP-AUTH-01 落地中）

- 发现≠授权≠执行：--help/SOP/飞书入口只做能力发现，授权唯一裁判=账本。
- 五类 Principal（owner/dispatcher/worker/bridge_host/service）；Dispatcher 可提
  plan.draft/submit，task.dispatch 永远归 Scheduler。
- 分期铁律：token 堵口（P0）→ capability_grants（P1）→ **admin 应急 API 必须先于关
  SQL 直连**（P2，顺序不可反——2026-11-19 一日五场 SQL 手术救场实证）。
- 预算双账：cash + quota（免费额度也是预算）；--run-at 需独立 task.schedule 权限。

## 产品化准入（CP-IND-01 执行中）

Dependency Independence D1-D8 拔插矩阵；最高标准：无 OpenClaw/Memos/Unwalled/飞书/
zcode 的全新用户，最小组合（App+Ledger+Bridge+1 CLI+1 模型+1 Git）走通
Plan→Dispatch→Execute→Verify→Delivery。过不了不算产品化。

## 关联文档

- RFC-001 桥独立化：docs/rfc-001-bridge-independence.md
- 能力授权质询全文：~/Documents/gpt-产品化两问-20261119.md
- 创意箱语境化三轮定稿：~/Documents/gpt-创意箱语境化讨论-第{一,二,三}轮-20261119.md
