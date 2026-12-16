# ADR: G15 v2 — 异步二审 Worker 与委托授权门（2026-11-25 设计定稿）

评审：ChatGPT 评审 2026-11-25。本文档落定六条不变量与配套架构。
实现：`ledger/g15_jobs.py`（表/状态机/授权门/覆盖核验/worker 一轮）、
`ledger/g15_worker.py`（异步进程）、`ledger/merge_gate.py`（入队与收结果）。
单测：`ledger/tests/test_g15_jobs.py`。

## 背景

G15-LLM-A 的 `_g15_llm_review` 在 merge_gate tick 内**同步**调 LLM
（curl 子进程 90s 超时），是 2026-11-24 tick 停摆 5 分钟事故的已知慢点
（FIX-TICK-HB 只能观测不能根治）。同时，委托审批（APPROVAL-DELEGATION）
落地后缺一层"证据/政策任一变化旧审批失效"的机器校验，critical 的人工
底线也没有显式闸门。

## 六条不变量（G15-INV）

- **G15-INV-01** LLM 只出审查结论，无执行权。LLM 结论只能落到
  `g15_jobs.llm_verdict` 与 `merge_decisions.decision='g15_llm_review'`；
  任何 status/g15_status 变更由确定性代码（merge_gate 收结果路径）执行。
- **G15-INV-02** 自动授权必须过确定性 Policy Gate（EligibilityChecker）。
  LLM APPROVE 只是输入之一；授权与否由全条件矩阵决定（见下）。
- **G15-INV-03** 二审不得覆盖硬阻断/异常标记。G1.5 确定性扫描 blocking
  （硬阻断）、anomaly_flags 非空、LLM fail-closed、证据覆盖不全——
  二审结论（含 APPROVE）一律不能解除，只能转人工或 NEEDS_EVIDENCE。
- **G15-INV-04** 证据/SHA/epoch 任一变化，旧审批失效。审批与结果绑定
  `(mr_head_sha, diff_hash, objective_hash, risk_scan_hash, g15_job_id,
  delegation_epoch, policy_version)`，收结果与落 DELEGATED_APPROVED
  前全量重验；任一不符 → stale 拒收（job 终态 REJECTED +
  `merge_decisions.decision='g15_stale_rejected'`）。
- **G15-INV-05** G15 Worker 不得直写 Task Ledger 业务状态或执行 Merge。
  Worker 只写 `g15_jobs`（自有表）与不可变 `merge_decisions` 审计行；
  MR 状态（status/g15_status/candidate 管道/合并）只能由 merge_gate
  tick 收结果后推进。
- **G15-INV-06** critical 人工二次批准，在 owner 改政策前始终保留。
  critical 档 job 结果恒 HUMAN_REQUIRED（APPROVE 仅作预审建议附卡），
  授权门对 critical 直接判否。

## 架构

```
merge_gate.tick（绝不同步调 LLM，tick 只做两件事）
  ├─ _g15_llm_review: 确定性扫描 critical/high → enqueue g15_job
  │    （证据采集/diff_hash 计算本就在 tick 内；幂等键去重）
  └─ _g15_jobs_tick: 收 g15_jobs 结果
       → 全量重验（INV-04 七元组）→ 落审计决策
       → 异步 REJECT/fail-closed/超时/critical → 阻断卡 + HUMAN_REQUIRED
       → APPROVE 且非 critical → EligibilityChecker
       → 全过 → DELEGATED_APPROVED（g15_delegated_approve 决策 + 批2 决策记录）
       → 任一不过 → HUMAN_REQUIRED（阻断卡照旧）
G15Worker（独立进程 ledger/g15_worker.py，轮询 g15_jobs）
  └─ 租约认领（lease + 过期接管）→ RecoveryLLMRouter 调用
     （软超时 25s 看门 / 硬期限 60s DB 兜底）→ 写 llm_* 列与终态
```

## g15_jobs 状态机

```
PENDING ──认领──▶ REVIEWING ──┬─ APPROVE/REJECT ─▶ ELIGIBILITY_CHECK ─▶ 终态
                              │      （worker 写，merge_gate 收）        │
                              ├─ 证据覆盖不全 ─▶ NEEDS_EVIDENCE（终）   ▼
                              └─ fail-closed/软超时 ─▶ ABSTAIN（终）  DELEGATED_APPROVED（终）
                              └─ 硬期限 60s 到期 ─▶ REVIEW_TIMEOUT（终）HUMAN_REQUIRED（终）
NEEDS_EVIDENCE / ABSTAIN / REVIEW_TIMEOUT / 任何 stale → MR 保持 g15_status='blocked'
（不判拒不判批，阻断卡转人工；MR 证据重采后新证据哈希→新 job 自动重审）
```

- `DELEGATED_APPROVED` 与 `MERGED` 分离：委托批准 ≠ 合并；合并仍走
  candidate → S0 → main 既有管道，两段审计各自留痕。
- `REJECTED`（job）只表示该 job 未产出可授权结论（stale/幂等让位）；
  LLM 判 REJECT 是合法结论，job 终态同样可为 HUMAN_REQUIRED。

## 结果绑定（INV-04 七元组）

`mr_head_sha`（norm_sha 后）、`diff_hash`（送审 diff 文本 sha256）、
`objective_hash`（任务标题+合同 objective）、`risk_scan_hash`
（确定性扫描报告 sha256）、`g15_job_id`、`delegation_epoch`
（realm 委托事件计数快照；owner 撤回/恢复委托即递增）、
`policy_version`（change_risk.POLICY_VERSION）。
收结果时逐字段与现场重算值比对，任一不符 → stale 拒收 + 审计。

## 授权门全条件矩阵（INV-02/03/06）

| # | 条件 | 不过去向 |
|---|------|----------|
| 1 | 无 anomaly_flags（异常标记） | HUMAN_REQUIRED |
| 2 | G1.5 确定性扫描非 blocking（无硬阻断） | HUMAN_REQUIRED |
| 3 | 任务持有 G0/G1（+合同声明的 G2）通过证据 | HUMAN_REQUIRED |
| 4 | 证据覆盖完整（git tree 变更清单 vs 送审清单） | NEEDS_EVIDENCE |
| 5 | LLM verdict=APPROVE 且非 fail-closed | HUMAN_REQUIRED |
| 6 | 风险档 ∉ {critical}（critical 恒人工） | HUMAN_REQUIRED |
| 7 | policy scope 匹配（委托未撤回、无 owner 红线、政策版本一致） | HUMAN_REQUIRED |

全过 → `DELEGATED_APPROVED`：落 `g15_delegated_approve` 决策
（含 diff 亲验摘要、七元组绑定、policy_version）+ MR 置
`status='approved', g15_status='approved', approved_by=actor`，
与人工批2 完全同效进入 candidate 管道。

## 超时与失败语义

- 软超时 25s：worker 看门线程标记，LLM 返回仍只记 ABSTAIN
  （软超时后返回的结论不授权——迟到结论不可信）。
- 硬期限 60s：`deadline_at` 落库，worker 认领前清扫 + merge_gate
  收结果兜底，到期 → `REVIEW_TIMEOUT`，MR 保持 blocked。
- LLM 调用失败/预算尽/解析失败 → `ABSTAIN`（fail-closed），
  MR 保持 blocked，绝不静默放行（承袭 G15-LLM-A）。
- 租约 180s：worker 崩溃 → 租约过期被其他 worker 接管重审；
  同一 job 重审次数无上限但幂等键防重复入队。

## 反模式（明确禁止）

- tick 内同步调 LLM（本 ADR 的根治对象）；
- worker 直接 UPDATE merge_requests 或触发 candidate/merge；
- 二审 APPROVE 解除 anomaly_flags/硬阻断（INV-03）；
- epoch 递增后仍消费旧 job 结果（INV-04，必须 stale 拒收）；
- critical 档任何形式的自动批准（INV-06）。

## 实施修订（2026-12-08，v0.11.2）

设计定稿后实现与文档长期脱节，二审实际从未运行（21 条 job 自 2026-11-25
起全部停在 PENDING）。以下是本轮修复后**生效**的语义，与上文冲突处以本节为准。

### 二审的三条硬性前提

1. **必须看见真实 diff**：入队时把送审材料（diff 正文 + 文件清单）持久化在
   `g15_jobs.prompt_json.evidence`；worker 用 `build_second_pass_prompt()`
   复用一审的 `build_review_prompt()` 组装，并前置「二审职责」段要求独立
   判断。授权门新增 `reviewed_with_diff`：没有 diff 正文的历史 job 一律
   转人工，**即使二审 APPROVE 也不授权**。
2. **必须与一审不同模型**：`second_pass_ladder()` 无条件剔除一审模型，
   缺省梯队 `auto:review01 → auto:review02`。`RECOVERY_LLM_LADDER` 可覆盖
   梯队，但覆盖后仍要过剔除逻辑；剔除后为空则抛错（宁可不审，不可自审）。
3. **必须真的做过覆盖核验**：`configure_ssh()` 是显式注入点，worker 自备
   `ssh -o BatchMode=yes` 缺省实现（主机名取自任务合同，不来自模型输入）。
   没注入时保持「覆盖未知」→ 授权门转人工，绝不落假阴性。

### 生命周期修正

- **过期 PENDING 必须有终态**：原 `claim_job` 只认 `deadline_at >= now`，
  清扫只扫 `REVIEWING`，过期 PENDING 既不执行也不终结。worker 每轮执行
  `sweep_expired_pending()` → `REVIEW_TIMEOUT`；存量用
  `scripts/sweep_stale_g15_jobs.py`（默认 dry-run，只碰「过期 PENDING 且
  MR 已终态」的孤儿）。
- **超时口径**：软超时 90s / 硬期限 180s，必须 > router `timeout_s`（120s），
  否则网关稍慢就被判「迟到结论作废」。
- **写事务不得跨 LLM 调用**：`claim_job` 的 UPDATE、`RetryBudget.record_cost`
  的 INSERT 都要在进入网络调用前提交，否则整个库的写者被堵 90s，worker
  自己写回时反而 `database is locked`。
- **policy_version 比的是 G15 自己的版本**（`G15_POLICY_VERSION`），
  不是 `change_risk.POLICY_VERSION`——后者是扫描器版本，两者永不相等，
  曾导致每条 job 收结果时都被判 stale 拒收。

### 部署

`deploy/task-ledger-g15-worker.service`（systemd --user）。**这个进程不在，
队列就永远没人消费**——二审是异步消费模型，调度器只负责入队。安装与验证
见 `deploy/README.md`。
