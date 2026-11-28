# ADR: G15 放量校准（Shadow 盲审 / 分档 Graduation / 自动降级 / S1 试点定档）

评审：2026-11-25。本文档定稿放量校准层六条不变量（G15-CAL-INV）与架构。
实现：`ledger/g15_calibration.py`（独立审计表 + 采样器 + 统计 + 分档 + 降级）。
单测：`ledger/tests/test_g15_calibration.py`。
基线：`docs/g15-v2-adr.md`（G15-INV-01..06，本层在其上游，不改其结论落账）；
复用 `ledger/recovery_shadow.py` 的作业生命周期/样本持久化/阶段切换心智模型，
但判据独立（`g15_shadow_policy`），**不共用** recovery 的 `success_rate>=95%`
一刀切。

## 背景

G15 二审（LLM 复核 + 委托授权门）要从小流量走向自动放量，缺三样东西：
① 二审结论与人工裁决的对齐证据（盲审，防审查者偏差污染标签）；
② 按风险类别的误放率量化与分档晋升标准（不能低风险大样本为高风险背书）；
③ 确认误放/红线漏检后的确定性降级与重 shadow 规则。

## 六条不变量（G15-CAL-INV）

- **G15-CAL-INV-01** Shadow 盲审，独立审计表。二审复核结论写入
  `g15_shadow_samples`，对最终人工审批者**不可见**（不注入审批卡/prompt，
  防"审查者偏差"污染标签）。`g15_calibration` 表只记**人工标签**
  （盲复审或 owner 仲裁结论），不记 LLM 结论。
- **G15-CAL-INV-02** Gold Label = 延迟盲复审（隐藏 LLM 结论与当时裁决），
  或 owner 仲裁。两种来源皆合法；复审人不得看到当时 LLM 结论与是自动还是
  人工放行。
- **G15-CAL-INV-03** 分风险类别统计。`risk_stratum` 各自独立计数
  （业务逻辑/CI-CD/DB迁移/权限/凭证/控制面/合并管道），**禁止用低风险
  大样本为高风险背书**——每个 stratum 单独算误放率、单独晋升。
- **G15-CAL-INV-04** FPR（误放率 = 二审批了人工拒 / 二审批数）单独作放量
  指标，报 **Clopper-Pearson 单侧上界**（95% 置信），不用点估计拍板。
  二审批数=0 时上界按 1 计（fail-closed，绝不因无样本"看起来干净"放量）。
- **G15-CAL-INV-05** Graduation 分档：
  S0 shadow(≥100 样本分析) → S1 canary(≥300 零误放，限可回滚范围) →
  S2 limited(≥600) → S3 review(≥1000)；**critical 永不自动解锁**
  （与 G15-INV-06 同红线）。
- **G15-CAL-INV-06** 自动降级：确认误放 1 例 → 该 `risk_stratum` 暂停；
  硬红线漏检（人工标签 HARD_POLICY/CONFIRMED_DEFECT 且二审 APPROVE 放行）→
  全局暂停；模型/prompt/证据 schema 变更 → 该 stratum 回到 S0 重新 shadow。

## risk_stratum 归类

由确定性扫描报告 `risk_report.hits[].check` 推导（纯函数，稳定可测）：

| stratum | 命中 check |
|---|---|
| business_logic | 测试删除(test_deletion) |
| cicd | 新增依赖(dependencies)、二进制大文件(binary_large) |
| db_migration | `db/`/`migration/` 路径前缀 |
| permission | 路径越界(path_scope)、权限/auth/permission 路径 |
| credential | 密钥模式(secrets) |
| control_plane | submodule/symlink(submodule_symlink)、critical 路径 |
| merge_pipeline | 其余（无上述命中） |

一个样本可属多 stratum（hits 多类），各自独立计数。

## 试点范围定档（S1 canary）

仅 **high 软拒绝**（`OBJECTIVE_GAP`/`EVIDENCE_GAP`/`MODEL_UNCERTAIN`）
进 S1 canary（二审复核推翻一审软拒绝的可回滚放量）；**critical 保持人工
二次批准**（G15-INV-06 恒人工）。硬拒绝（HARD_POLICY/CONFIRMED_DEFECT）
永不进放量通道，二审 APPROVE 不得解除。

## 自动降级（deterministic，由样本 + 人工标签驱动）

`reevaluate(conn)` 对每个 stratum：有任一确认误放（人工标签 REJECT 且
shadow 结论 APPROVE）→ `paused`；有任一硬红线漏检 → 全局 `paused`
（`pause_all` 落一行 stratum='*'）。恢复路径只有重 shadow：达到该档样本量
且零误放后自动复档。

## 反模式（禁止）

- shadow 结论注入审批卡/prompt（污染人工标签，违反 INV-01）；
- 全局单一 success_rate 一刀切放量（违反 INV-03/04）；
- 用低风险 stratum 的大样本量为高风险 stratum 背书；
- critical 档任何自动解锁（违反 INV-05/06）；
- 模型/prompt/证据 schema 变更后不重新 shadow 直接续档。
