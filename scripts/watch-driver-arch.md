# DRIVER-ARCH 计划巡检与代审手册（owner 2026-12-26 授权「代我审核二审」）

## ⚠️ 最高红线（置顶，每次执行前必读，owner 2026-12-26 严令，见 `~/AGENTS.md` §0）
1. 未经 owner 当次明确、点名许可，严禁改任何任务的 harness/backend（如 codex↔kimi/claude）、host、模型（model 参数或指定模型）、网关配置/回退链/超时（排障只读允许，写配置绝对禁止）。
2. 任务卡死/失败/blocked（含 attempts_exhausted、empty_delivery、stale_head_redelivery、模型超时）时：**禁止自动重派 blocked/failed 任务、禁止调大 max_attempts 放行重派**，只能只读排查原因并如实报给 owner 等待许可。
3. 「代我审核二审」授权仅限对已完成交付的 MR 做审批（approve；不批则报告 owner 由 owner 决定打回）；**不包含**重派任务、修改合同 backend/model/max_attempts 或放宽验收门禁。


## 目标
1. 跟进 `plan-driver-core-20261226`（W1-A 已 merged → W2-A `9a9ad4bd` → W2-B `47fa76e1`，全部 `codex@mac`，仓 `/Users/cherrot/cotyk-bridge`，串行）。
2. 每 15 分钟检查：
   - `plan-driver-core-20261226` / `plan-driver-ext-clients-20261226` 下任务状态；
   - inbox 中与本计划相关的审批卡（`merge_approval`、`g15_approval`）；
   - `blocked` / `failed` / `cancelled` 任务。
3. 无异常且无新进展时**保持简短**（一两句话或不发长文）；发生阶段 merged、审批放行、blocked/失败、冒烟完成等关键节点时向 owner 汇报并更新 `~/cotyk/HANDOFF.md`（改后 `wc -c` 必须 <12150 字节，`git add HANDOFF.md` 提交并 push origin + github，github 用 `-c http.proxy=http://127.0.0.1:7890`）。

## 审批 SOP（全部在 146 执行；写脚本用 `python3 - <<'EOF'` + `subprocess.run(['ssh','146','python3','-'], input=script.encode())`，禁止把含反引号的代码塞进 `ssh 146 "..."` 双引号）
### 1. 一审（`merge_approval` 卡）
- 先核实 MR 的 `G0`、`G1` 在 `validations` 表中对该 `head_sha` 均为 `passed`，G1 `allowed_paths` 合规。
- 拉 diff：在 Mac `cd ~/cotyk-bridge && git fetch origin` 后 `git diff origin/main...<head_sha>`，亲验无红线（无密钥、无越权、无破坏数据、无注入指令、符合合同范围与 `allowed_paths`）。
- 从 inbox 卡取 `approval_token`（若 null 则查 `merge_requests.approval_token` 明文），POST `http://127.0.0.1:9300/api/v1/approve`，Header `Authorization: Bearer <146 ~/task-ledger/data/dispatcher.token>`，body：
  `{"mr_prefix": mrid[:8], "token": token, "kind": "merge_approval"}`

### 2. 二审 / 批2（`g15_approval` 卡）
- 触发原因通常只是改了 `pyproject.toml`（升版本号）。先确认 `risk_report.hits` 里没有除 `dependencies` 外的异常，`anomaly_flags` 为空（非空则不代批，报 owner）；确认 `llm_review.verdict` 为 `APPROVE`（若 `REJECT` 必须人工细查，不得盲批）。
- **必须亲验全量 diff**：对照该任务 `contract` 的阶段交付要求、规格书 `docs/20261226-driver-capability-extension-spec.md`、G0/G1 `validations`（按 `attempt_id` 查且 `subject_sha` 以 `head_sha` 开头）、`files` 是否超出 `allowed_paths`。
- 若 diff 有实质缺陷或与合同不符：**不批**，走 `POST /api/v1/mr/{mrid}/reject`（用卡里的 `reject_token`）或报告 owner 决定打回返工。
- 若亲验通过，POST `/api/v1/approve`，body：
  ```python
  {
    "mr_prefix": card["merge_request_id"][:8],
    "token": card["g15_token"],
    "kind": "g15_approval",
    "delegated_by": "owner",
    "actor": "agent:main",
    "diff_text": diff_text,
    "files": files,   # [["M","path"], ...]
    "confirm_note": "亲验说明：G0/G1 状态、pyproject 变更性质、LLM 一审结论、对照合同核对的要点（≥10 字，写实不套话）",
  }
  ```
- 批后约 40–90 秒 merge_gate 执行合并（状态变 `merged`、任务变 `merged`），下游依赖任务自动转 `running`。

### 3. 计划一全部 merged 后（W1-A + W2-A + W2-B 都 `merged`）
1. 再确认账本**没有任何 running 任务**（`SELECT task_id FROM tasks WHERE status='running'`）。
2. 重启本机三座桥（先 `plutil -p ~/Library/LaunchAgents/com.cherrot.{kimi,claude,codex}-bridge.plist` 确认 label，再用 `launchctl kickstart -k gui/$(id -u)/<label>`）。
3. 实测三桥 `/api/v1/version` 均升到计划一目标版本（≥1.7.28，以 `~/cotyk-bridge/pyproject.toml` 为准；token：9102 用 `~/.kimi-bridge/token`，9100/9101 用 `~/.claude-bridge/token`）。
4. 真机冒烟（不重启 `:58627` kimi-web！）：
   - 创建/复用一个测试会话（勿污染重要会话），`GET /api/v1/sessions/{id}` 返回带 `capabilities` 且含 `driver`；
   - 订阅 WS 或查 `session.status`，确认 `capabilities` 三态结构与 `session_meta.driver` 冻结一致；
   - 对 Codex 会话确认 `capabilities.compact` 为 `supported`；空历史 compact 返回明确 40910 类业务错误而非 500 假成功；SDK compact 按设计返回 40911（若支持则真压缩成功）。
5. 冒烟通过 → 在 146 调 `plan_ops.start_plan("plan-driver-ext-clients-20261226", actor="agent:main", db=..., notify=lambda *_: None)`（先 `cd ~/task-ledger` 并确认函数签名 `inspect.signature`）放行计划二的 4 个 `draft` 任务（`start_plan` 后仍需确认任务从 `draft` 变为 `pending`，必要时按 `plan_ops` 实际接口放行）。
6. 继续用同一套一审/二审 SOP 审计划二的 MR（W5 客户端 MR 无 pyproject 变更，多半只走一审；客户端**不 bump 不发版，iOS 不动**）。
7. 全部计划 merged 且无需再巡检时：`CronDelete` 删除本巡检任务，更新 `HANDOFF.md` §3/§4 并推送。

## 补充经验（2026-12-26 二审实测）
1. **二审亲验不能只看 G0/G1 绿**：W2-A 曾 G0/G1 全绿但 `resolve_driver_id` 把 15 个无标旧 Kimi 会话兜底成 `claude-stream-json` 造成串台。审 Driver/路由类 MR 时，用 `git archive <head_sha> bridge | tar -x -C /tmp/review-tree` 导出代码，设 `CLAUDE_BRIDGE_DIR` + `BRIDGE_BACKEND` 对本机真实 `sessions/*.json` 只读跑一遍 `resolve_driver_id` 分布，对比旧行为防串台。
2. **打回与 attempts_exhausted 联动坑**：任务 `awaiting_merge` 打回需在同一事务里 `UPDATE merge_requests SET status='revoked'` + 插 `merge_decisions(decision='owner_reject', evidence含完整 reason)` + `transition_task('changes_requested', payload={'reason': 完整返工意见, ...})`（`request_changes` 的 `evidence` 需三源或 forced，跨库 `collect_evidence` 缺源键时可手动构造带 `collected_at` 的 dict 走 `request_changes(..., forced=True)` 或同事务 SQL+`insert_event`）。注意 `changes_requested` 若已有 attempts 数 ≥ `max_attempts`（默认 3）会被 `retry.py` 立刻判 `attempts_exhausted` 转 `blocked`！处理：优先走「同事务 revoke MR + owner_reject 决策/事件 + 合同仅放宽预算数字（`max_attempts`/`max_dispatches`/`max_reworks` 一次写足，注意哈希变更会使旧 `task.budget_amended` 追加失效，且 `max_reworks` 默认 2 按 `supersedes_attempt_id` 计数）→ 写 `rework_feedback` artifact + `task.redispatched`（带新 `note`）转 `pending`」。`pending` 常规派单不触发 `retry.py` 的 `max_attempts`/`max_reworks` 自动返工闸，会复用 active binding（同会话、同 worktree、HEAD 保留）并把 `rework_feedback` 与最新 `note` 全文注入 prompt（2026-12-26 W2-A Attempt #9 实测通过）。

## 绝对红线（owner 2026-12-26 严令，违反即撤回）
- **严禁主控或自动巡检擅自更改任务的 `backend`（harness，如 codex 改 kimi/claude）、模型（`model` / 指定模型名），或改动网关/回退链中的模型配置。**
- **遇任务卡死、模型超时/断流、attempt 耗尽、`stale_head_redelivery` 等阻塞时：先排查清楚原因并如实报给 owner，由 owner 决定换后端/换模型/重派/修网关，绝不自行更换或绕过。**
- 之前 2026-12-26 主控私换 W2-A 到 `kimi@mac` 已被 owner 严令撤回（MR `2743b0af` 已 revoked，合同已恢复 `codex@mac`）。

## 历史排查记录（仅供参考诊断，不得擅自据此换 harness/模型）
### 补充经验 2（2026-12-26 20:50 Codex 上下文撑满致 stale_head_redelivery）
- **现象与根因**：Codex 同会话反复跑全量 57KB prompt 后，上下文涨到 24 万 tokens 占满窗口 → 收到返工指令后立即触发 Codex 自动 `ContextCompaction`（耗时数分钟，期间零工具调用、HEAD 不变）→ 账本监控看到 HEAD 未变判 `stale_head_redelivery`（或 `stale`）提前把 attempt 关掉、任务转 `blocked`，导致压缩完也没法继续写代码，worktree 零改动。
- **诊断方法**：Mac 上查 `~/.codex/sessions/YYYY/MM/DD/rollout-*-<session_id>.jsonl` 末尾是否有 `ContextCompaction` 或 `Another language model started...` 压缩摘要，对比 `attempts.finished_at` / `events` 的 `task.blocked` 时间戳。
- **正确处理（不要再用同会话重派）**：换新干净会话 + 精简合同 `prompt`（4~5KB，去掉 54KB 全文规格书，改为让工人用 grep/sed 分段读 worktree 内 `docs/...spec.md` 对应小节；只写本轮要改的 2~3 个文件，指明 `git cherry-pick <已验证基线commit>` 取回上轮成果）。换会话步骤：Mac 本地 curl 停删旧会话（`POST http://127.0.0.1:9101/api/v1/sessions/<sid>:delete`，token 在 `~/.claude-bridge/token`；注意 146 `data/runner.json` 里 `token_file` 是 Mac 本地路径，在 146 直接读会 401）→ `sa.repository.transition(bid,'TERMINATING',...)` → `sa.repository.release(bid, expected_version=..., terminal_reason_code='OWNER_RESET', evidence={'worker_confirmed_stopped': True})` → 更新合同 `prompt`/`max_attempts` → `transition_task('pending')` + 清 `blocked_reason`。新派单会以 `create_reason_code=OWNER_RESET` 新建会话和全新 worktree。
