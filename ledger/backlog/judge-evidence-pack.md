# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# JUDGE-EVPACK：LLM judge 证据带全量 diff（已修 2026-11-24）

## 症状（2026-11-23 实证）
DEPLOY-UX MR cbaee63a（high）被 LLM 拒，理由：文件清单仅 M/A，缺少全量
diff，无法核验 network_egress 命中与 allowed_paths 越界——judge 想把关
但看不见货，对 high 单必然偏向拒（宁保守不放行）：误伤率高、owner 二次
批准负担重。同批 LEDGER-DUR 1a4cbf66（critical）diff 小，评审 APPROVE
且理由精准，证明 LLM 能力够，是证据薄。

## 修复
1. `ledger/change_risk.py`：`collect_diff_via_ssh` 增采全量 diff
   （`collect_full_diff`）：排除二进制/锁文件（FULL_DIFF_EXCLUDE：
   png/jar/apk/lock/db 等 + 各 lockfile），超 `FULL_DIFF_MAX_CHARS`=80KB
   截断并标 `truncated`，meta 记 `excluded/original_chars`。采集失败降级
   为空串（不 fail-closed）。
2. `ledger/g15_llm_review.py:build_review_prompt`：critical/high 档附
   【diff 全量】段（```diff 包裹，截断/排除有标注；缺失时明确"未提供，
   拿不准按纪律 REJECT"）；low/standard 不带，省 token。
3. `ledger/prompts/g15_recovery_judge_system.txt`：纪律 1 改为"优先依据
   diff 全量逐文件审阅；命中信息只作线索，不得未看 diff 正文就凭命中
   REJECT"；纪律 5 理由须引用 diff 实际代码/路径。
4. 成本兜底：不另造护栏，截断与成本由 verifier_config per_call_budget /
   daily_budget 兜底。

## 单测（ledger/tests/test_g15_llm_review.py，15 过）
- high e2e：mock 网关断言 prompt 含 `def pay(): pass` 正文（非仅清单）
- 截断路径：断言标注"截断/80KB/已排除 N 个二进制/锁文件"+ 截断点之后
  内容不进 prompt
- 采集层：二进制+锁文件排除（excluded=2）、超大 diff 截断 truncated=True
- 纯函数：low/standard 档不附全量 diff

## 验证
- PYTHONPATH=. pytest ledger/tests/test_g15_llm_review.py -q → 15 passed
- 相关回归（test_change_risk/test_auto_merge/test_recovery_policy_gate）
  → 59 passed
- 全量套件 23 failed / 770 passed：23 项失败已对照无改动基线逐项复跑，
  全部预存（含 test_g15_block_survives_sha_drift_to_revoked），与本修复
  无关。

## 回归遗留（待部署后人工复核）
挑一张之前被误拒的 high 单（如 DEPLOY-UX cbaee63a 或 HOTFIX-SOP
edcc9455）重置 g15 复核，确认 LLM 这次给出引用 diff 具体内容的实质裁决。
本 worktree 改动需经 candidate 管道合并进主克隆并重启 scheduler 后才对
线上生效；生产库直连改库风险高，未执行。

## 状态：已修（代码+单测）；线上回归待部署后补
# BACKLOG：LLM 评审证据包加厚（judge-evidence-pack）
发现（2026-11-23 实测验证 verifier LLM 配置时）：
- 现象：DEPLOY-UX MR cbaee63a（high）被 LLM 拒，理由是"文件清单仅 M/A，
  缺少 install-bridge.sh 与全量 diff，无法核验 network_egress 命中与
  allowed_paths 越界，宁保守不放行"。
- 根因：run_llm_judge 喂给评审的证据只有文件清单+扫描命中，无 diff 正文。
  LLM 想把关但看不见货 → 对 high 单必然偏向拒 → 误伤率高、owner 二次批准负担重。
- 方向：证据包加全量 diff（超大 diff 截断+二进制排除），critical/high 必带；
  预算护栏（per_call_budget/daily_budget 已具备）兜底成本。
- 佐证：同批 LEDGER-DUR 1a4cbf66（critical）因 diff 小而评审 APPROVE 且理由精准。
> 状态（2026-11-23）：已立计划 `judge-evpack-01`（rev2，硬门禁全过），awaiting_approval 等 owner 批准。
