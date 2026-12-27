# Changelog

All notable changes to this project will be documented in this file.

## [v0.12.27] - 2026-12-28

**FIX-PROXY-4XX-PASSTHROUGH：bridge-proxy 上游 4xx 原样透传，5xx 仍映射 502。**

146 journal（2026-12-27 23:46）实证：手机端经 bridge-proxy 新建会话报
`502 Bad Gateway`，真实原因是上游桥返回
`400 {"code":40001,"msg":"model 不在本 realm 允许集（MODEL_NOT_ALLOWED）..."}`，
被代理压成 `502 + "桥 mac:kimi 返回 400: ..."` 拼串。

1. `ledger/bridge_tokens_api.py` `bridge_proxy`：上游 `< 500` 的 4xx 改为用
   `JSONResponse` 以原状态码直出桥的错误信封（仅剥凭证字段），客户端可按
   `status>=400` 读原始 body 里的 `code`/`msg`（安卓 `LedgerProxy.execute` 不拆
   非 `{ok,data}` 信封、`checkAuth` 的 `modelRejectCodeIn(body)` 与 `code=40001`
   同口径）；非 JSON 错误体兜底 `{"code": status, "msg": <原文>}`。
   上游 5xx 与连接级异常维持 502；warning 日志保留。
2. 测试：`tests/test_bridge_proxy_async.py` 原「4xx→502」用例改为 4xx 透传
   （400 + code=40001 可读 / 非 JSON 体 / 凭证剥离 / HTTP 层端到端原始信封），
   新增上游 500→502 用例，共 6 条通过。

## [v0.12.26] - 2026-12-27

**FIX-PROXY-PATCH-TITLE & 半迁移库自举死锁修复。**

1. `bridge-proxy`（`ledger/bridge_tokens_api.py`）方法白名单新增 `PATCH`，但**仅放行**
   `/api/v1/sessions/{id}/title`（其余路径 PATCH 一律 405，DELETE/PUT 仍不放行），
   转发保留原 `PATCH` 方法与 JSON body。修复手机/桌面经配对 `proxy://` 代理档案
   重命名会话报 HTTP 405（`PATCH /sessions/{id}/title` 被代理拦截未到桥）。
2. **family 调度器崩溃循环自愈**（`ledger/core.py`、`ledger/gates.py`）：
   半迁移库存在 `attempts_lifecycle_state_sync` 触发器但 `attempts` 缺 `lifecycle_state`
   列时，`legacy_alter_table=0` 下 `gates.migrate_up` 的 `ALTER TABLE validations RENAME`
   会因触发器引用 `NEW.lifecycle_state` 报 `no such column` 失败，而补列代码排在
   `_gates_migrate` 之后，形成自举死锁。现抽出幂等函数 `ensure_attempt_lifecycle_columns`，
   在 `gates.migrate_up` 重建表**之前**调用，补齐 5 个 P3 列并回填存量行。
3. 测试：新增 `tests/test_bridge_proxy_patch_and_migrate.py`（PATCH title 放行、其它路径
   PATCH/DELETE 拒绝且不打上游、半迁移库自举与幂等），相关 34 用例全绿；并在 146 上
   对 family 库副本跑完整 `Ledger()` 初始化实测通过。

## [v0.12.25] - 2026-12-26

**FIX-RECOVER-IDLE-GUARD：修复 recover() 绕过空交付护栏误收卷（W2-A attempt #7 事故）。**

背景：2026-12-26 W2-A（`9a9ad4bd`）attempt #7 中，Codex 上游网关超时进入 `willRetry=True`
内部重试，桥误报会话 `busy=False`；账本 `tick()` 每轮调用 `recover()`，`recover()` 见
`busy=False` 且超过 90s 宽限便**直接调 `_complete_attempt`**，绕过 `_watch()` 的「无提交
先发最多 2 次 continue_nudge」护栏，在工人尚未改任何文件时判 `empty_delivery`，触发
`task.failed` → `attempts_exhausted` 耗尽预算。

变更：

- `ledger/dispatch.py` `recover()`：
  - `session_info.updated_at` 在近 300s 内（容差未来时钟偏移 120s，合同可用
    `recover_idle_activity_window_s` 覆盖窗口）仍有更新 → 视为会话仍活跃，不收卷。
  - 确过宽限期且无近期活跃后，无分支提交（`_has_commits` 为 False）且
    `continue_nudge < 2` 时与 `_watch()` 同一纪律先补交 nudge（`launching` 先转
    `running` 再催），本轮绝不 `_complete_attempt`；nudge 未发出/被策略拦下同样跳过本轮。
  - 见过桥侧 `busy=True` 时同步写入 `_seen_busy` 并持久化，重启后 `_watch` 不失明；
    每轮仅在有变更时持久化一次，对正常在跑 attempt 零额外 ssh 探测。
- `ledger/bridge_client.py` `BridgeClient.busy()`：由遍历分页列表 `GET /sessions`（找不到
  误当 `busy=False`）改为直查单会话 `GET /sessions/{sid}`；查不到或返回缺 `busy` 字段时抛
  `LedgerError`，由 `_watch` / `recover` / `monitor` 既有异常分支保守处理（不猜空闲）。
- 新增 `tests/test_recover_idle_guard.py` 覆盖：桥误报 idle 但转录仍活跃不收卷、过活跃期
  无提交先 nudge 不误杀、nudge 发出失败不收卷、nudge 满 2 次后才允许收卷、有提交过活跃期正常
  收卷、`BridgeClient.busy` 单会话查询与异常语义。

## [v0.12.24] - 2026-12-26

**FIX-PROBE-BATCHMODE：`plan_gate._ssh_probe_repo` 修复 `-o BatchMode` 缺 `=yes` 导致 H2/H3 误报主机不可达。**

- OpenSSH 对 `-o BatchMode`（无 `=yes`）报 `no argument after keyword "batchmode"` 退出 255，
  使 `_ssh_probe_repo` 永远返回 `(False, False)`，所有计划 H2/H3 均带误报 warning。
- 改为 `BatchMode=yes`、`ConnectTimeout=5`，Mac/Linux OpenSSH 实测探测返回 `true`、退出码 0。

## [v0.12.23] - 2026-12-26

**REMOVE-PERSONAL-WINDOW：移除个性化固定时段免费窗，保留通用 ISO 定时启动。**

背景（owner 2026-12-26 指示）：`codex_zcode`（23:00–09:00 + 周末延长）与写死的
`run_at="free_window"`（北京 23–09）属于个人套餐时段定制，不应留在产品化结构里。

变更：

- 计划提交硬门禁删除 `gate_h6_window`（H6 固定时段窗口告警）及其辅助函数；
  `resource_registry.json` 不再含 `windows.codex_zcode`（即便外部传入残留 `windows` 字段也忽略）。
- `plan_scheduler` 删除写死北京 23:00–09:00 的 `in_free_window()` 与 `run_at == "free_window"` 分支；
  `plan_ops.configure_run` 与 `/plans/{prefix}/schedule` 只接受 ISO 时间 `run_at`。
- `scripts/dispatch_cli.py` 删除 `--run-at free_window` 别名与 `resolve_free_window()`；
  `--run-at <ISO>` 通用定时启动保留（格式非法在鉴权前直接返回用法错误 exit 2）。
- 顺带根治 `plan_flow.submit_plan` 未把 `plan_json.run_mode` 写入 `plans.run_mode` 列的缺陷
  （原 INSERT 漏列导致传 `run_mode=scheduled`/`auto` 落库均为 `manual`，定时计划永不到点）。
- 修复 `scripts/dispatch_cli.py --self-test` 内 `read_only=True` 连接建 trigger/签发/撤销 token
  报 `attempt to write a readonly database` 的历史缺陷，自测 8 项断言全部通过。
- 不受影响：撞 429 配额墙按上游重置时间设置 `hold_until` 的通用退避机制保留不变。

## [v0.12.22] - 2026-12-24

**MODEL-POOL-UNKNOWN-CAP：目录新增模型在客户端选择器里被误滤。**

背景（k3.2-flash 实证）：后台给 `kimi:k3.2-flash` 授了 allow，桌面端模型
下拉里却始终看不到。账本 19 条 allow 行实际只下发 12 条，被吞掉的 7 条
里有 `claude:auto:claude`、`codex:glm-5.3-flash` 这类明显该可用的模型。

根因在 `ledger/model_pool.py:available_models()`：不传 `runner_id`（客户端
选择器就是这条路径）时仍用**全库**能力行当 `runner_caps`，于是
`runner_known = bool(runner_caps)` 恒为 True，「零能力行」的模型被当成
「目标桥下线」直接滤掉——与函数自身注释「完全无能力行的模型保留（未知
≠ 不可用）」自相矛盾。原测试 `test_unknown_capability_stays_visible` 只覆盖
「全库一条能力行都没有」的场景，漏了混合场景。

修法：

- `runner_known` 只在显式传 `runner_id` 时按该桥能力行判定；未指定时固定
  False，模型只按自身能力行判 stale/不可用，零能力行一律按未知保留。
  显式 `runner_id` 语义完全不变（目标桥无行→回落 realm 全量视图；有行但
  该模型全 stale→滤掉）。
- 删除 `if runner_id` 分支之后那句无条件 `runner_known = bool(runner_caps)`
  覆盖赋值——它是修掉分支判定后修复仍不生效的原因。
- 新增回归测试 `test_partial_capability_rows_keep_unknown_models`：混合场景下
  未知模型保留、自身全 stale 的模型滤掉、显式 runner 的跨机过滤不变。

测试：`tests/test_model_pool.py` 56 项全过。

## [v0.12.21] - 2026-12-22

**REL-RELEASE-SCOPE：发布类门禁误判导致普通任务必然 blocked。**

背景（dc9c5108 / fdd09e7e 实证）：两单普通开发任务被判为「发布类合同」，
附加了 `REL-release-assets` 门禁，而它们的仓（unwalled-api、kimi-mobile-app）
并不产 `dist/latest.json` 双件套，每次 attempt 必然失败 → 同指纹熔断 /
attempt 耗尽 → `blocked`。工人交付其实是好的。

两个独立缺陷，分别根修：

- `is_release_contract()`（`ledger/contract_preflight.py`）：旧实现对
  title+objective+**prompt 正文**做全文子串匹配，于是「随 1.4.1 上线」
  「发版由主对话统一核验，子任务只做代码+构建」这类背景/免责句也命中。
  改为只看结构化发布信号：标题/objective 含 REL 词边界或发布词，或合同
  显式声明 `release_assets`。prompt 语境不再是判据。
- `probe_release_assets()` / `verify_release_assets()`：旧判据只认扁平
  `{version, sha256, file}`，各仓自有发布指针格式（Android 按平台分段
  `{android:{version_name,version_code,url,sha256}}`、unwalled-api
  `{channel,version,manifest}`）全被误判缺件。改为格式无关：顶层 + 一层
  嵌套平台段都认；只有在指针**声明了本地产物**时才校验产物在场与 sha256
  复算一致（rel-1.1.16 防线保留）。

测试：`ledger/tests/test_rel_release_preflight.py` 22 项全过，新增 6 项
覆盖事故原文（prompt 发布语境不构成发布类、Android/manifest 型指针放行、
声明 sha256 但无本地产物仍打回）。

## [v0.12.20] - 2026-12-21

**PUSH-MAIN-GUARD：堵住「合同要求直推 main」绕过全部门禁的通道。**

背景（273a800c / 2a1253ac 实证）：两单合同原文要求执行者
`push origin main`，工人直接 ff 推入中央仓 main。结果账本
`merge_requests` 零行、`validations` 零条——G0/G1/S0/G1.5/G15 二审
全部被跳过，而任务状态停在 `blocked`（`empty_delivery`×3），账本
永远收不到交付信号。中央仓 `hooks/` 目录为空，无任何拦截。

- `scripts/dispatch_nl.py`：
  - `SYSTEM_PROMPT` 增第 9 条纪律「禁推 main」：prompt 不可要求
    `git push origin main` / 合并到 main，交付留在 worktree 分支由
    merge gate 合并；升级版本号与 CHANGELOG 照做但只提交不推 main。
  - 新增 `lint_push_main()`：合同落库前强制 lint，命中直推 main 指令
    即 `raise ValueError` 拒绝入账。覆盖 `git push [opts] origin main`、
    `HEAD:main`、`checkout main && git merge`、中文「合并到 main」等变体；
    重叠区间先合并再判否定词，避免把「严禁 push origin main」这类正确
    警示误判为违规，也不误伤 `{"target_branch": "main"}` 正常配置。
- `ledger/merge_gate.py`：终态推送改为 `git push -o cotyk-merge-gate
  origin <target>`，作为中央仓钩子的唯一放行标记（服务端钩子不继承
  客户端环境变量，只能用 push option 证明来源）。
- 中央仓 `task-ledger-scrubbed.git` / `cotyk-bridge.git` 新增
  `pre-receive`：推保护分支（main/master）仅放行带 `cotyk-merge-gate`
  或人工 `cotyk-allow-main=<reason>` push option 的推送，其余拒绝并
  提示走 worktree → MR → candidate → 门禁 → 合并。已开
  `receive.advertisePushOptions`。

验证：钩子在临时裸仓与真实 `cotyk-bridge.git` 上端到端实测——普通分支
可推、直推 main 被拒（rc=1）、`-o cotyk-merge-gate` 与人工放行 option
均成功；SSH 传输下 push option 同样生效。`lint_push_main` 13 个用例
（含事故原文 2 条、罕见变体 5 条、正常口径 5 条、混合 1 条）全过。

## [v0.12.19] - 2026-12-21

**RUNNER-SCOPED-POOL：模型池按目标桥 runner_id 过滤 + 凭证模板能力标记。**

- `ledger/model_pool.py`：`available_models` 新增可选 `runner_id`；
  该桥无能力行时宽松回落 realm 全量视图（旧桥兼容），有行但全部
  stale/不可用则返回空列表。每条模型附 `template_available`，仅统计
  enabled 且显式 allow 该桥的 `llm_credentials.models` 覆盖；不返回
  凭证内容或 token 元数据。
- `ledger/model_pool_api.py`：`GET /model-pool` 新增可选 `runner_id`
  查询参数；响应 data 与顶层信封回显 `runner_id` /
  `runner_capability_known`，models/model_keys 同步附
  `template_available`（`has_active_capability` 仅在新格式中输出）。
  不传 `runner_id` 保持旧响应结构与旧过滤行为完全不变。
- 测试：新增 `RunnerScopedPoolTest`，覆盖目标桥命中、无能力行回落、
  stale/不可用空列表、不传参兼容、模板 fail-closed 与 API 元数据。

## [v0.12.18] - 2026-12-19

**FIX-REASSIGN-REPO-TOLERANCE：跨机改派路由容错——同仓匹配 / 无同仓明确拒绝，
禁止静默换仓（事故档 disp-8a8050ae，客户端只传 assigned_route 时服务端误取
repos[host][0] 把仓库改到 Android 仓）。**

- `ledger/plan_ops.py`：新增纯函数 `resolve_repo_for_route`——同主机改派保留原
  repo（`same_host_kept`）；跨主机改派按仓库身份（basename / `kimi-mobile-app/
  bridge` 子目录 / 归一化 origin remote）匹配目标机同仓（`matched_basename` /
  `matched_remote`），零命中或多义命中抛 409 并列出候选，绝不回退
  `repos[host][0]`；显式不同项目 repo 默认 409，`allow_repo_change=true` 放行
  （`explicit_forced`）。废弃 `_default_repo_for_host` 静默默认逻辑。
- `reassign_node` / `reassign_node_runtime`：仓库身份校验移至 `BEGIN IMMEDIATE`
  前，失败时 `plan_nodes` / `tasks.contract` / `contract_hash` 零改动（原子回滚）；
  `plan_node_reassigned` 审计事件补 `old_repo` / `new_repo` / `repo_resolution`。
- `ledger/api.py`：`PlanReassignBody` 增 `allow_repo_change`（默认 False），
  `/reassign` 与 `/reassign-runtime` 端点透传。
- `ledger/plan_read.py`：已物化且带 `task_id` 的节点优先展示 `tasks.contract`
  实际生效的 `repo` / `host` / `backend`（修复改派后界面仍显示旧仓库的漂移）。
- `configure_run`（`/plans/{prefix}/schedule`）：`plans.assigned_route` 仅作展示
  标签不影响派发，传 `assigned_route` 直接 400 引导使用节点改派接口，杜绝静默失效。
- 测试：重写 `tests/test_reassign_repo.py`，覆盖同机保 repo、跨机无同仓 409 原子
  回滚、basename / bridge 子目录映射、显式跨项目 repo 默认 409 与
  `allow_repo_change` 放行审计、`plan_read` 改派后返回实际 repo、`/schedule` 防误导；
  同步修正 `ledger/tests/test_plan_ops.py` 改派 / `configure_run` 用例。

## [v0.12.17] - 2026-12-19

**TRUSTED-ACCEPT：可信 Acceptance 门禁（G-accept），验收测试不受 worker worktree 篡改。**

- 新模块 `ledger/trusted_acceptance.py`：控制面 `trusted_acceptance/` 测试文件
  `normalize_tests` / `verify_pinned`（sha256 校验）/ `prepare_commands` /
  `inject_ssh` / `cleanup_ssh`。
- `ledger/gates.py`：新增 `G-accept` 门禁（未配置 auto-pass；控制面篡改报
  `TRUSTED_TEST_TAMPERED`；测试失败归 `acceptance_failed / WORKER`，不混入环境豁免）；
  `validations.gate` CHECK 与 `migrate_up` 幂等纳入 `G-accept`；`_g1` 跳过
  `.trusted_acceptance/` 注入目录。
- `ledger/contract_preflight.py`：入口校验 `acceptance_tests` 格式与 pin sha256。
- 测试：新增 `tests/test_trusted_acceptance.py`。
- 来源任务 df664e8f（MR a614466f，merge commit 03274d4）。

## [v0.12.16] - 2026-12-18

**PRECHECK-WRITEPATHS：结构化 write_paths / forbidden_paths + Prompt 路径只读告警。**

- `ledger/contract_preflight.py`：新增 `write_paths` / `read_paths` / `forbidden_paths`
  规范化、`effective_write_paths()`（write_paths 优先，否则 allowed_paths）、
  `path_scope_hashes()` 与 `extract_prompt_path_candidates()`；`run_preflight` 对
  未授权 modify / 禁改冲突发 warning（不自动扩权、不拒单），hash 落 `checks["path_scope"]`。
- `ledger/gates.py::_g1`：allowed 改用 `effective_write_paths`；先判 `forbidden_paths`
  （仅配 forbidden_paths 也不会 fail-open），命中返回「禁止改动: [...]」并归
  `forbidden_path_violation / CONTRACT` 域。
- 测试：新增 `tests/test_path_scope.py`。
- 来源任务 5464591d（MR 8728cee2，merge commit d772c58）。

## [v0.12.15] - 2026-12-18

**预算追加（budget amendment）：人工重派禁止隐式清零总预算。**

- `ledger/api.py::task_action`：`blocked` 原因为 `dispatch_budget_exhausted` /
  `attempts_exhausted` / `reworks_exhausted` 时，`redispatch` / `takeover` 必须显式传
  `budget_amendment=true` 且 `amend_reason >= 10` 字（否则 409/400）；达 `max_budget_amendments`
  （默认 2）上限拒绝；追加写幂等事件 `task.budget_amended`（绑定当前 `contract_hash`）。
- `ledger/retry.py::_maybe_rework`：有效总预算改为 `base + 有效追加次数 * step`（默认 +4），
  `task.budget_exhausted` 事件附带 `effective_max`；`attempts` 永不清零/删改。
- 测试：新增 `tests/test_budget_amendment.py`（5 例）。
- 来源任务 0b06732f（MR 2595b460，merge commit 94c4a67）。

## [v0.12.14] - 2026-12-18

**重派准入门 + 同指纹熔断 + task 级总预算（防无限自愈，复盘 1831755f 521 attempts 事故）。**

- `ledger/retry.py::_maybe_rework`：
  - 删除 `if self._infra_exempt(task_id): reworks = max(0, reworks - 1)`——
    环境失败不再先计一次 rework 再减一（该行让 reworks 永远到不了 `max_reworks`，1831755f 循环 515 次）；
  - 新增 task 级总预算闸：`max_dispatches`（默认 8），统计全部 `status != 'stale'` 的
    attempts（含 infra/exec_dir 豁免）→ 超限 `blocked / dispatch_budget_exhausted` +
    幂等事件 `task.budget_exhausted`；
  - 新增同指纹熔断：历史 validations 的 `failure_fingerprint` 与最新 attempt 出现重复 →
    `blocked / repeated_failure_fingerprint` + 事件 `task.repeated_failure_blocked`
    （infra 豁免 attempt 不参与；指纹缺失退化为 `(gate, failure_class)` 键）。
- `ledger/gates.py::_run_gate`：failed/error 时写规范化 `evidence["failure_fingerprint"]`——
  G0 取失败用例集合（或去噪输出）sha256 前 16 位，G1 取排序后 invalid_paths 的 sha256 前 16 位。
- 测试：`tests/test_retry_e2_5.py` 新增 infra 豁免不回退 reworks / 同指纹熔断 / 总预算耗尽三例；
  `tests/test_g0_baseline.py` 新增指纹稳定性与 G1 排序无关用例；`ledger/tests/test_fix19b_preflight_v11.py`
  适配。
- 来源任务 d15b01b9（MR f50a6da2，merge commit a44a591）。

## [v0.12.13] - 2026-12-18

**G15 一审预审接入合同验收判据（消除「预审 APPROVE / 人工 REJECT」落差）。**

- `ledger/g15_llm_review.py`：新增 `extract_acceptance_criteria(contract)`
  （优先 contract.acceptance_criteria，否则从 prompt 的「验收 / 验收标准 /
  Acceptance」markdown 小节提取，上限 2000 字并标注截断）；
  `build_review_prompt` 注入【合同验收判据】小节（缺省显式标注「（未提供）」）。
- 一审 system prompt（`ledger/prompts/g15_first_pass_system.txt`）：在四类红线
  之外，要求按验收判据逐条判断覆盖；静态可判缺口必须 REJECT +
  REJECTION_CLASS: OBJECTIVE_GAP 并在 REASON 指明对应验收项；新增
  `ACCEPTANCE:` JSON 行输出逐项 covered/partial/missing。
- 解析/透出：`parse_verdict` 扩展解析 rejection_class 与 acceptance_coverage
  （容错，解析失败不影响 verdict）；`run_llm_judge` 返回与 merge_gate 审计
  evidence 增加 acceptance_coverage；`llm_review_card` 透出到审批卡 llm_review。
- 二审同步：`merge_gate._run_g15` 透传 acceptance，`_enqueue_g15_job` 的
  prompt_json 带 acceptance，`g15_jobs.build_second_pass_prompt` 重建 prompt
  时同样带【合同验收判据】（缺省标注未提供）。
- 不改变 critical 永不自动批准、fail-closed 等红线行为。
- 测试：ledger/tests/test_g15_llm_review.py 新增提取/注入/缺口 REJECT/
  card 透出/二审带判据等 187 行用例；test_g15_llm_review + test_g15_llm_inbox
  48 passed。

## [v0.12.12] - 2026-12-18

**P3：Attempt 生命周期状态机 + 结构化进度输出（Devin 式）。**

- `ledger/attempt_lifecycle.py`：8 个生命周期主态（RUNNABLE / AGENT_RUNNING /
  WAITING_MACHINE / WAITING_HUMAN / WAITING_EXTERNAL / RECOVERY_PENDING /
  ACCEPTANCE_PENDING / COMPLETED）+ 独立异常终态（CANCELLED / FAILED / LOST），
  完整迁移矩阵与 `migrate_status(status, wait_kind)` 向后兼容投影。
- attempts 新增 `lifecycle_state` 与结构化进度列 `current_task / completed_tasks /
  next_task / waiting_for`；老库幂等 ALTER + 按本次新增列全量回填（不依赖 NULL/''）。
- 自愈触发器 `attempts_lifecycle_state_sync`：任何直改 `attempts.status` 的写路径
  （core._transition / session_repository.bind / plan_ops / migrate_session_bindings）
  都自动重算 `lifecycle_state`，持久化投影与读端实时投影一致（对账零漂移）。
- 读端 `GET /attempts/{attempt_id}/progress`（`Ledger.get_attempt_progress`）返回
  status / lifecycle_state / 四个结构化进度字段；`Ledger.set_attempt_progress`
  在 dispatch 派发与交付路径接线写入。
- `scripts/audit_lifecycle_parity.py`：对账（--fix）/ 幂等 up（--migrate）/ 回滚（--rollback）。
  生产库迁移后 attempts=1917 漂移=0。
- 测试：tests/test_attempt_lifecycle.py 23 项；全量 753 passed（既有基线
  tests/test_dispatch_e2_2.py::test_dir_drift 除外）。

## [v0.12.11] - 2026-12-17

**管理台「模型池」页加 Realm 选择器（跨 realm 查看与授权）。**

此前模型池页（Policy / Catalog / Capabilities / Grants）只作用于服务器默认库
（default realm），family 等其他 realm 的模型策略与授权只能靠 API 手工操作。

- 页面顶部新增 `mp-realm` 下拉：选项来自 `GET /api/v1/admin/realms`，默认选中
  default；切换后整页按所选 realm 重载（四个视图的请求都带 `?realm_id=`）。
- 写操作同步跟随所选 realm：策略切换（已有）、Grants 三态（已有）、目录
  添加/移出（`POST /admin/model-catalog` 带 `realm_id` 字段，
  `DELETE /admin/model-catalog/{key}?realm_id=`）。
- 后端补齐跨 realm：`GET /admin/model-capabilities?realm_id=` 按库返回并附
  `realm_id`；`POST/PATCH/DELETE /admin/model-catalog` 接受 realm（POST
  体字段 / PATCH、DELETE 查询参数），未注册 realm 仍 404。
- 测试：test_model_pool.py 新增 realm 目录写入隔离与 capabilities realm 参数
  用例；test_cp_web_verifier.py 新增 realm 下拉默认值/切换重载/写操作带 realm
  三例。91 passed。

## [v0.12.10] - 2026-12-16

**管理台「提供方 → 授权主机」面板改账本规范桥清单（修裸名/幽灵桥 + 生效提示）。**

授权主机清单原取注册表 `/api/v1/admin/registry/bridges` 的原始 bridge_id，
出现 `146`/`mac` 裸名与陈旧测试桥 `t:idem`，与账本规范 route
（`146:claude`/`mac:kimi`…）不一致——勾选写入的 llm_cred_grants.bridge_id
对不上桥拉取凭证时用的 route，勾了也不生效。

- 面板清单改调 `/api/v1/admin/bridges-lifecycle?include_retired=false`，
  过滤 retired；可勾项只来自账本 bridge_registry 规范桥。
- 标签改为 `主机 · CLI（bridge_id）`（如 `mac · kimi（mac:kimi）`）。
- 勾选保存成功后面板内持久提示「已保存…该桥下一次轮询（≤5 分钟）且空闲后生效」。
- 测试：test_cp_web_verifier.py / test_cp_web_admin.py 35 passed（含 retired
  过滤与标签/提示新增用例）。

## [v0.12.9] - 2026-12-15

**dir_drift 诊断链两处根治：路径解析吃字符 + 不实扣 attempt 预算。**

`_detect_dir_drift` 把部署前既有热修误当本轮漂移、`dir_drift` 每轮实扣 attempt
预算导致「返工→又扣满→blocked」死循环（E2 三单连灭 8 轮实证）。

- 路径解析吃字符（`out.strip()` 剥掉首行前导空格后 `line[3:]` 多切一字符，
  `bridge/api_sessions.py` 被解析成 `ridge/api_sessions.py`）：-z NUL 分隔解析
  精确切 `XY path`，首字符不丢，未跟踪 `??` / 已修改 ` M` / 重命名 `R` 双段全覆盖。
- 判定区分「部署前既有」与「本轮产出」：基线比对排除既有文件；对「新增/改写」
  候选再按 mtime >= attempt.started_at-60s 过滤（容差覆盖时钟抖动与 worker 启动前
  auto-commit 窗口）；stat 拿不到 mtime 时保守计入并在 meta 标 `mtime_unknown: true`。
- 归因修正：新增 `EXECUTION_DIRECTION_CLASSES = ("dir_drift", "origin_drift")`，
  retry `_maybe_rework` 的 `n_attempts` 计数排除这两类（不实扣 attempt 预算），
  但 reworks 返工次数上限照常封顶防死循环；`dir_drift`/`origin_drift` 写进
  `failure_records.failure_class`（不再恒 `unknown_failure`），归类可见。
- 新增 `ledger/tests/test_dir_drift.py` 20 用例，覆盖 porcelain 解析 / mtime 过滤 /
  方向错返工预算豁免与 reworks 封顶。

## [v0.12.8] - 2026-12-13

**preflight 工具链探测根治**（146:codex / 146:claude 任务反复 fatal 的根因）。

`probe_backend_smoke` 用裸 `command -v <backend>` 解析可执行文件，而 146 非登录
shell 的 PATH 只有 `/usr/local/bin:/usr/bin:/bin`——codex 装在
`/mnt/存储/codex/npm-global/bin`、claude 装在 `/usr/local/node22/bin`。systemd
单元里一直有 `CODEX_BIN` / `CLAUDE_BIN`，但探测代码从未读过，后果是任何
`146:codex` / `146:claude` 任务在入账和改合同时 preflight 直接 fatal。

- 新增统一解析顺序：`<BACKEND>_BIN` → `command -v` → 常见安装位兜底；
  解析不到回显 `__NO_<BACKEND>_BIN__` 并给出明确文案（不再伪装成"无输出"）。
- codex initialize 请求补 `clientInfo`（0.170.0 缺则回 -32600），stdin 保持
  打开到回包（读到 EOF 进程直接退出，来不及回应答）。
- 回包判据不再要求 `"jsonrpc"` 回显（0.170.0 的 result 只有
  `{"id":0,"result":{...}}`，旧判据把健康后端误判为失败）。
- 新增 `tests/test_preflight_bin_resolve.py`（7 passed），覆盖解析优先级、
  clientInfo/stdin 保持、三种失败文案。实测 `146:codex`、`146:claude`、
  `146:kimi` 均返回 ok。

## [v0.12.7] - 2026-12-12

**模型池下发链路两处断点修复**（客户端「模型池里没有 Auto Kimi、选什么都被拒」根因）。

1. `GET /api/v1/model-pool` 桥短 token 鉴权（服务端）。桥每次发 turn 前要用本
   realm 白名单做 `check_model_allowed`，而该端点此前只挂 `_authenticate`
   （账本 audience）——桥短 token（aud=cotyk-bridge）一律 401。后果：桥侧
   策略缓存永远为空，每次都走「无缓存且账本不可达，过渡期放行」，**授予与
   Deny 在发送路径上形同虚设**。改为桥感知依赖 `_pool_read_auth`（复用
   `bridge_capability_auth`，先走通用认证再回落桥短 token）：dispatcher /
   账本 capability token 行为不变，无 token 仍 401。
   - 新增 `tests/test_model_capabilities_bridge_auth.py` 三条用例（桥 token
     可读且 Deny 项不下发 / 无 token 401 / dispatcher token 仍 200）。

2. 桥侧 `grants[]` 解析（`cotyk-bridge/bridge/model_pool_cache.py`）。账本下发
   的授权行是 `{realm_id, model_key, decision, enabled}`，**没有 `model_id`
   字段**；桥侧此前只读 `model_id`/`model` → 每行都被丢弃 → ALLOWLIST 读到
   空 allow 集 → 池里明确授权的模型全被判 `MODEL_NOT_ALLOWED`。改为
   `_grant_model_id()` 归一：`model_id` → `model` → `model_key` 去 backend
   前缀。新增 3 条回归用例（含 deny 半边与旧格式优先级）。

3. 运维面：`kimi:unwalled/auto:kimi` 补进 realm 白名单并加展示名「Auto Kimi」
   （Mac CLI config.toml 的真实键是 `unwalled/auto:kimi`，旧的
   `kimi:auto:kimi` 是淘汰别名、能力行已 stale）。

## [v0.12.6] - 2026-12-12

- P2 统一 Recovery Controller 补强（backlog/p2-recovery-controller.md）：
  1) steer 仅用于进行中 turn：RecoveryController.recover 对 steering_wake 触发
     增加 turn 状态闸（`_turn_is_terminal`）——当前 turn 已 COMPLETED/ABANDONED
     时不再直接 re-steer 注入同一会话，返回 `turn_completed`；续接必须走
     turn/start 新开（dispatch._nudge_continue 经 submit_turn 建新 turn），防把
     唤醒 prompt 注入已完成交付的会话造成双重恢复/重复劳动。monitor._try_recovery
     对 `turn_completed` 让行（不判死、不唤醒，交给 _watch/_complete_attempt 收卷）。
  2) 反向验收：残留 dev server（会话忙但不产交付）不得阻止完成——补
     `takeover_and_rehydrate` 在 busy+已交付下接管重建结果转 completed 的用例，
     及 monitor 对已完成 turn 让行的用例（+6 单测）。

## [v0.12.5] - 2026-12-11

- **G1 门禁支持 glob（G1-GLOB）**。实证：TASK `2729fbcb`（P2 统一 Recovery
  Controller）合同写的 `allowed_paths` 是 `ledger/recovery*.py`，工人产出
  `ledger/recovery_controller.py` 被判「改动越界」，任务永久 `blocked`——
  重派多少次都以同样方式失败。根因是 `_g1` 用裸 `p.startswith(a)`，把 `*`
  当成了文件名字符，glob 从来没生效过。
  - 新增 `gates.path_allowed(path, allowed)`，两种语义分开：
    目录/前缀（`tests/`、`ledger/dispatch.py`）仍按前缀匹配；含 `*?[` 的条目
    走 `fnmatch.fnmatchcase`，**并限制 `*` 不跨目录**——fnmatch 的 `*` 会吃掉
    `/`，`ledger/*.py` 本不该放行 `ledger/tests/x.py`。
  - `./` / `.` 仍表示仓库根，放行一切。
  - 新增 `tests/test_g1_glob.py`（6 passed），覆盖实证场景、跨目录越界、
    前缀语义回归、`?` 与字符类。既有 gate/contract 用例 307 passed，
    2 条失败为 `test_contract_preflight` 的既有失败（与改动无关）。

## [v0.12.4] - 2026-12-11

- **无会话的僵尸 attempt 不再永久占用活跃位（ZOMBIE-CREATED）**。实证：
  TASK `39c40fe1`（Backlog 波次二 allocator-hang）attempt `c719f11b` 从
  2026-12-08 起卡在 `created`，而 monitor 主循环只扫
  `status='running' AND session_key != ''`——create 阶段崩掉的 attempt 落在
  **所有**清扫路径之外：不走硬截止、不走静默超时，永久占着
  `uq_task_active_attempt` 活跃位。retry 见 `latest_attempt` 非终态即
  `return`，任务于是永远 `blocked`，而桥侧探活早已 `busy: false`。
  - `monitor._reap_sessionless_attempts`：每 tick 先回收 `created`/`launching`
    且 `session_key` 为空的行——`lease_until` 过期，或 `updated_at` 超过
    `ZOMBIE_CREATED_GRACE`(600s)，即转 `stale`（attempt 终态，不计 attempts
    预算），让 reclaim/重派继续推进。
  - 只动无会话的行；有 `session_key` 的仍交主循环按 `busy` 判定，不误杀。
  - 新增 `tests/test_monitor_zombie_created.py`（4 passed）。

## [v0.12.2] - 2026-12-11

- **未确认 turn 不再无限占槽 + 租约接管事件归一到 heads 轨道**（从 146 worktree
  `bridge/06471d7f` 自 2026-12-07 起未提交的改动抢救而来；源仓历史剥离时该
  worktree 被清空，改动先全量导出到 `scrub-20261210/worktree-drift/` 再重放到
  新历史 main）。
  - `session_allocator._settle_unconfirmed_turn` + `turn_confirm_deadline`：
    未确认 turn 占槽合法性有两个判据——owner attempt 仍在 `launching`/`running`，
    且未过确认时限 `max(turn.updated_at + 兜底, attempt.deadline_at) + 宽限`。
    任一不成立即判孤儿，复用 `_terminate` 幂等回收。**这是"对话卡在运行中"的
    真实根因之一**：UNKNOWN 探活留下的 turn 永久占着执行槽。
  - `realm._record_lease_takeover`：租约接管事件改走 `event_writer.insert_event`，
    与全库同一 heads 版本轨道。原实现拿 realm epoch 当 `aggregate_version` 直写
    `events`，与 heads 轨道互不知情，漂移后同聚合下一个事件撞 UNIQUE。
  - `dispatch` stale 复活写入阶段：R3 每任务互斥的复检与状态迁移改为只开一次
    `BEGIN IMMEDIATE`。原写法把 `_sa()`（内部自带事务）套在外层事务里，抛
    "cannot start a transaction within a transaction" 后静默 return False，
    stale attempt 永远停在 stale。

## [v0.12.1] - 2026-12-10

- **owner 返工理由全文投递，取消字数压缩**（owner 明确要求："不要非作 1200 字
  的限制"）。v0.12.0 改为头尾保留 + 4000 上限后仍会切掉中段；实测 MR 8557eb5b
  的 3195 字打回理由结构仍受损。
  - `owner_reject` / `task_reject`：**逐字全文**注入工人 prompt。仅保留
    `REASON_HARD_LIMIT=60000` 病态输入护栏（挡程序误写整段日志），触发时
    显式标注"已截断"，工人不会误以为是全文。
  - `llm_g15_judge`：维持 `LLM_JUDGE_REASON_LIMIT=1200`（模型输出无固定结构，
    省 token）。
  - 已核实桥侧投递走 stdin / JSON，无长度限制；`retry.py` / `dispatch.py` /
    `delivery_protocol.py` 的 prompt 链路无其他截断点。

## [v0.12.0] - 2026-12-10

- **G1.5 二审链三处口径缺陷根治**（MR 8557eb5b 实证：high/critical 二审
  **100%** 判 stale_binding 拒收，MR 永久卡 approved+blocked）：
  1. `diff_hash` 口径分裂：入队存的是 `change_risk.collect_full_diff()` 的
     产物（排除二进制/锁文件 + 80KB 截断），`g15_jobs.revalidate_job` 现场
     却跑裸 `git diff` 取全文——两套口径永不相等，绑定校验形同虚设。改为
     重验走同一函数、同一参数口径（G15-DIFF-CANON）。
  2. 调度器进程没注入 ssh 通道：`g15_jobs._SSH_FN` 只有独立 worker
     （g15_worker.py）赋值，而**收结果 / 七元组重验 / review_state 重采
     发生在调度器进程的 merge_gate 里**，于是 diff 采集恒失败、
     `review_state_json` 恒空、授权门第 4 条恒不过。`attach_merge_gate`
     现在与 merge gate 一并注入同一通道（G15-SSH-INJECT）。
  3. stale 拒收后无复位路径：`_execute_approved` 见 `g15_status='blocked'`
     直接 continue，而通知写着"下一 tick 按新证据重审"——那条路径不存在。
     新增 `MergeGate._reset_stale_review`：stale 后把 `g15_status` 清 NULL
     让下一 tick 重走 `_run_g15` 全管道（G15-STALE-RESET）。
- 复位的三条护栏（缺一即回归）：**有界**（同一 MR 同一 head 最多
  `G15_STALE_RESET_MAX=3` 次，耗尽落 `g15_stale_reset_exhausted` 转人工）、
  **节流**（两次复位间隔 >= 300s）、**不误伤等人工的卡**（批2 卡仍有效时
  不复位——复位会换 token 把 owner 手上正在看的卡作废）。复位次数与节流
  时刻全部从 `merge_decisions` 反查，进程重启不丢。
- 单测 `tests/test_g15_stale_reset.py`（7 条）：首复位、达上限转人工、节流、
  有效批2 卡不误伤、过期批2 卡照常复位、head 已换不复位、重启后节流仍生效。
- 同一缺陷的第三处口径：`risk_scan_hash` 重验时用空 `binary_sizes` 重跑
  `analyze`，入队时用的是真实 `binary_sizes` —— 即便 `diff_hash` 修好，
  high/critical 仍会因这项判 stale。现改为整条链复用
  `change_risk.collect_diff_via_ssh`（与 `_run_g15` 同一函数，cwd 也走同一
  `resolve_wt_path`），未注入 ssh 通道时显式 `ssh_channel_missing` 拒绝而非
  静默假通过。单测 `ledger/tests/test_g15_diff_canon.py`（3 条）：含二进制
  文件时入队与重验哈希一致、通道缺失显式 stale、证据真变仍 stale。
- 残留 MR 收单脚本 `scripts/close_residual_mrs.py`（默认 dry-run）：按逐文件
  核验结论把内容已在 main 的 MR 置 merged + 落 `mr_closed_content_in_main`
  决策与事件 + 任务推进到 merged。
- **第四处缺口（G15-CARD-EXPIRED）**：`_execute_approved` 见
  `g15_status='blocked'` 无条件 `continue`——批2 卡过期后就再没人能批，MR
  永久停在 approved+blocked（8557eb5b 卡已于 12-09 02:07 过期即此形态）。
  现改为：卡仍有效才等人工；卡一过期即重走 `_run_g15` 重采证据、发新卡，
  同样受 `G15_STALE_RESET_MAX` 约束（耗尽落
  `g15_card_reissued_exhausted` 转人工，且该决策幂等只记一次）。
- **第五处缺口（重发落空）**：`_g15_llm_review` 的一审幂等
  （`judge_recorded` 命中即 `return False`）把整条重发路径堵死——8557eb5b
  三次重发全部只跑完 G1.5 扫描、一张新卡都没发出。现在幂等分支若发现批2
  卡已过期/不存在，按已有一审结论补发卡；卡仍有效则不动（不覆盖 owner
  手中正在看的卡）。
- 回归 `pytest tests/ ledger/tests/`：全绿。
- **人工打回理由被截断（REWORK-REASON-HEAD）**：`retry._record_rework_feedback`
  原用 `reason[-1200:]` 只留尾部——owner 写的详细打回理由里，"结论"在开头、
  "返工路径"在中段，全被切掉，工人只看到半截命令文本（MR 8557eb5b 实证：
  3195 字理由只剩 1200 字尾段）。现在头尾都保留并标注中段省略，
  owner_reject 上限提到 4000；`llm_g15_judge` 维持 1200（模型输出无固定结构）。
  单测 `tests/test_rework_reason_head.py`（3 条）。

## [v0.11.6] - 2026-12-08

### Fixed
- **主克隆脏工作区被误判成 merge 冲突**（MRG-LOOP-20261208-1，线上实证）：
  v0.11.5 上线后 MR 47845877 仍每 5 分钟标 `merge_conflict`，日志真实原因
  是 `git merge` 被工作区脏挡下——`Your local changes to the following
  files would be overwritten by merge` / `The following untracked working
  tree files would be overwritten by merge`（主克隆里的 memos-sync hook 与
  一个未跟踪测试文件）。这是**环境态**不是内容冲突，原实现一律标
  merge_conflict → 重验解除 → 再撞，形成新的无限循环。现在识别这两条
  git 原文：先 `git stash push --include-untracked` 保住本地改动（绝不丢），
  再重试合并一次；仍失败才转人工，并落 `dirty_worktree_stashed` 决策记录。
  删测试冲突路径行为不变（`_is_dirty_worktree_block` 只匹配上述两条原文）。

## [v0.11.5] - 2026-12-08

### Fixed
- **candidate 快照 ref 覆盖语义**（MRG-LOOP-20261208-1 收尾，线上实证）：
  v0.11.4 把 `_recheck_merge_conflicts` 的触发条件修好后，146 立刻有 4 条
  积压 `merge_conflict` 被重验解除（11:30 日志），但随即暴露下一个缺陷——
  `candidate/*` 是**管道自有的派生快照 ref**，每次管道起点都应指向当前
  工人分支 tip。工人分支被 rebase 后新 tip 不再是旧 candidate tip 的后代，
  普通 `git push` 被 `non-fast-forward` 拒绝 → MR 又被误标 `merge_conflict`
  （ec51edb2 实证）。push 与本地 fetch 同步都改为 `+` 强制 refspec：源头
  真相在工人分支，快照本身必须可覆盖；fetch 不带 `+` 时本地残留旧 tip 会
  让 S0 验旧快照、合新快照。

## [v0.11.4] - 2026-12-08

### Fixed
- **合并门禁 head 口径统一 + candidate 分支感知**（MRG-LOOP-20261208-1）：
  DEP-GATE-01（bf501895）实证门禁建 MR 时 head 只取 attempt worktree tip，
  工人把 rebase 成果推到分支而 worktree 未同步 → MR 拿旧 head 反复撞新
  main，`merge_conflict` 循环三次（事件流 17:47/18:14 双实证）；主控手动改
  MR head 又会被 `_revoke_stale_approvals` 判漂移撤销（防篡机制正确，人工
  抢修路不通）。三处根治：
  1. 新增 `gates.resolve_delivery_head()` 统一「交付声明 / worktree tip /
     分支 tip」三源口径：worktree 可读以它为准、worktree 已回收退分支 tip、
     都读不到退声明（不误判漂移）；三源不一致时建 MR 落
     `delivery_head_mismatch` 审计事件并在通知里列出三个 sha。
  2. `_recheck_merge_conflicts` 的触发条件原本比 `merge-base(head, main)`
     与记录 base——分支未 rebase 时两者恒等，**main 明明前进过却永远判
     「基线未变化」，重验一次都不跑**。改为看 `origin/{tgt}` tip 是否离开
     记录 base。这是死循环真正没人破的隐藏原因。
  3. 旧 head 真冲突时先试「采用分支上已 rebase 的成果」
     （`_adopt_rebased_head`）：分支 tip 已基于当前 main 且能干净合入才采用，
     采用时清空 `g15_status`/`risk_*` 让 MR 回 approved **重走 G1.5+S0 全管道**
     ——rebase 时解决的冲突内容会进新 base 的 diff 被重新审查，不是借道绕过。
  测试 `tests/test_head_unification.py`（6 条）：三源判定、worktree 回收后
  用分支 tip 建 MR、采用 rebase 成果、tree 不等价（内容有变）拒绝借道。
- **短 attempt 携旧 head 复活 MR 拦截**（MRG-LOOP-20261208-3 交付部分）：
  DEP-GATE-01 实证 attempt a8ef1bf5（65 秒 running）由 recovery 自动
  redispatch 出来，看到活已干完便直接交付**与上一 attempt 相同的 head**，
  门禁据此建新 MR，同一个旧 head 在 main 上反复撞、死循环续命。现在
  `_process` 在跑门禁前先查本 task 上条 `merge_conflict`/`s0_failed`/
  `revoked` MR 的 head，新交付 head 与之相同即判「无新进展」→ 转 blocked
  + 落 `delivery_stale_head_blocked` 审计，要求 worker rebase 出新 head 或
  明确声明无新进展（不再静默建第 2 条 MR）。

### Tests
- `tests/test_head_unification.py` 7 条全过（含旧 head 拦截）；管道相关
  回归 `test_gates_e2_4` / `test_merge_gate_e2_6` /
  `test_merge_conflict_recheck` / `test_dag` 全过。
- `ledger/tests/test_merge_gate_plain_reuse.py` 的 head 断言随口径统一
  更新：原锁「`sha|工作区指纹` 复合串」正是本次废除的旧口径，改为直接核验
  「MR head 是纯 commit sha 且其 tree 非空树」——守卫的真实意图（DESK-5/6
  「head 树为空 → 全删式假冲突」）不变，表达不再绑死已废弃的拼接格式。

## [v0.11.3] - 2026-12-08

### Added
- DEP-GATE-01：派单入口同仓依赖强制闸门（服务端正典化，不再靠"人眼辨别"
  依赖关系）。新增 ledger/dep_gate.py：入账前（建任务/plan 前置）检测同仓在途
  任务（status 非 completed/cancelled/rejected/merged/superseded），命中必须
  二选一否则拒收并回显任务清单：--deps 内容依赖（调度器阻塞至前序 merged）
  或 --parallel-confirm 并行确认（events 表落 dep_gate.parallel_confirm 审计，
  payload 记录豁免任务对+时间+操作者，支持事后按 aggregate_type='dep_gate'
  查询）。dispatch_cli（--direct 与默认计划层两条路径）与 dispatch_nl 全挂闸门；
  系统内部创建（plan_compiler 物化/G2 会话/桥 canary）标注 DEP-GATE-EXEMPT
  不挂闸门。仓库根新增 AGENTS.md 派工 SOP 正典（任何 clone 出本仓的主机/agent
  在仓目录工作时自动加载）。

### Fixed
- **人工重派附言不再丢失**（FIX-NOTE-REPLAY，MRG-LOOP-20261208-3 的 note 部分）：
  `POST /api/v1/tasks/{prefix}/action` 的 `ActionBody` 原本只有 `action`
  字段，app 端填的「请先 rebase 到当前 main」这类指令**根本没有通道**——
  bf501895 连续三次 redispatch 都没能把这句话带给工人，于是反复交同一个
  旧 head。现在 `note` 落 `task.redispatched`/`task.takeover` 的
  `payload.note`，工人 prompt 由 `retry.rework_prompt_extra()` 以
  「【人工重派指令·优先执行】」段注入（只取最近一条：旧附言描述的现场
  可能早已不成立，堆叠会误导）。与既有 rework_feedback 返工意见并存，
  互不覆盖。
  新增测试 `RedispatchNoteReplayTest`（5 条）覆盖：往返、无附言不产生噪音、
  最新一条胜出、takeover 同样生效、与 rework_feedback 共存。

## [v0.11.2] - 2026-12-08

### Fixed
- **G15 二审链路整条打通**（原状：21 条 job 从 2026-11-25 起全部 PENDING，
  二审实际从未运行）：
  - worker 从未部署：新增 `deploy/task-ledger-g15-worker.service` 与安装文档。
  - **二审看不见 diff**：`enqueue` 原先把 `diff_text` 只哈希后丢弃，worker
    把 `prompt_json` 原样送模型 —— 二审只能复读一审结论，红线形同虚设。
    现在送审材料（diff 正文 + 文件清单）随 job 持久化，worker 侧新增
    `build_second_pass_prompt` 重建含真实 diff 的复核 prompt。
  - **二审与一审同模型**：新增 `SECOND_PASS_MODEL=auto:review01` /
    `SECOND_PASS_FALLBACK=auto:review02` 与 `second_pass_ladder()`，
    无条件剔除一审模型；环境变量覆盖也不能让它退回自审。
  - **授权门第 4 条恒不过**：`_write_review_state` 依赖的 `_SSH_FN` 从未
    被赋值，`review_state_json` 永远为空。新增 `configure_ssh()` 显式注入
    点，worker 自备 `ssh -o BatchMode=yes` 缺省实现。
  - **过期 PENDING 僵尸**：`claim_job` 只认 `deadline_at >= now` 而清扫只扫
    `REVIEWING`，过期条目既不执行也不终结。新增 `sweep_expired_pending()`，
    worker 每轮执行；另加 `scripts/sweep_stale_g15_jobs.py` 清理存量。
  - **二审无 diff 仍可能自动批**：授权门新增 `reviewed_with_diff`，历史
    job 无 diff 正文时一律转人工，不因 APPROVE 放行。
  - **文件清单渲染错位**：`build_review_prompt` 把 `(status, path)` 的
    status 当路径渲染，一审 prompt 一直显示 `- A / - M`；已按两种来源口径
    归一化（一审、二审同时修好）。
  - **写锁自杀**：`claim_job` 的写事务与 `RetryBudget.record_cost` 的
    INSERT 在 LLM 调用（可达 90s+）期间不提交，堵死全库写者并让写回自己
    失败（job 卡 REVIEWING）。两处均在旁路动作后立即提交。
  - 超时口径对齐：软超时 25s→90s、硬期限 60s→180s，与 router 自身
    `timeout_s=120` 不再打架（原状是网关稍慢必被判迟到结论作废）。
  - `per_thread_connection` 缺 `row_factory` 导致 `verifier_config.resolve`
    抛 TypeError 被吞成 ABSTAIN，已显式设置。

## [v0.11.1] - 2026-12-07

### Fixed
- REL 门禁 CHECK 迁移增强（补齐 18b1928 两处短板）：
  1) migrate_up 重建 validations 的判据由固定字符串 replace 改为正则
     `CHECK (gate IN (...))` 整体替换，兼容 FIX-18 前 CHECK 仅含
     G0/G1/G2（无 G-test）的老库形态，避免此类库启动时 RuntimeError；
  2) 重建后重装 realm 戳触发器由整表 migrate_up 改为 _install_stamping_
     triggers：对无 realm_id 列的表自动跳过，且不再依赖调用方连接设置
     row_factory（裸 sqlite3 连接也能安全迁移）。二者均含回归测试覆盖
     （tests/test_rel_gate_check.py + ledger/tests/test_fix18_gtest_gate.py）。

## [v0.11.0] - 2026-12-07

### Added
- 车道并发闸（owner 2026-12-07 指令落地：mac:codex 并发对话上限 7）：
  账本代码此前无任何按 host:backend 的并发配置（2026-11-26 排障会议
  结论），mac:codex 并发实际被 provider 侧账号额度（zcode "user
  concurrency limit exceeded" 429）卡住且无人数闸——超发即吃 429 烧
  attempt。新闸：上限存 dispatcher_meta.route_concurrency_limits
  （JSON，如 {"mac:codex": 7}，支持 "*" 通配默认），_dispatch 按
  host:backend 计数其它任务在跑 attempt（launching/running/
  suspected）达上限即缓派下 tick 重试；本任务自身在跑 attempt 不计
  （续派/返工不得被自己的车位闸死）；未配置路由不限、meta 值损坏按
  不限处理——纯增量读+前置 return，不碰 attempts/allocator 状态机。

## [v0.10.14] - 2026-12-07

### Fixed
- REL-CHECK-CRASH 根治（3feb4e6a 事故，scheduler 15:47/16:18 两轮
  crash-loop）：合同 gates 含 REL-release-assets/REL-endpoint-wiring
  时 _run_gate runner 能跑完，但 record_validation 落库撞
  validations.gate 的 CHECK（'G0','G1','G2','G-test'）→ IntegrityError
  → gates.tick 崩 → systemd 拉起再崩。两手修复：① schema.sql CHECK
  收录 REL 两门（其 runner 早已在代码 dispatch 里实装）；②
  gates.migrate_up 判据从「DDL 含 G-test 即返回」改为「live CHECK
  集合 == schema CHECK 集合，不等即重建」——G-test 时代判据遇到含
  G-test 缺 REL 的存量表误判已迁移，炸弹残留半月；重建 INSERT 改
  显式 15 公共列（老表已被 realm 迁移追加 realm 列，SELECT * 列数
  不匹配必炸），realm 戳由 realm.migrate_up 按真源重盖，数据零改动。
  ③ 真正无 runner 的未知 gate：_process 前置白名单（白名单=schema
  CHECK 集合，自动跟随 schema），转 blocked 可解除（不执行、不崩、
  hold 文案直指错名），不再走 ValueError→落库→CHECK 崩的老路。
  ④ 顺带修复 REL 门禁 failure_class 永死的归责顺序 bug：通用
  ENVIRONMENT 兜底先于 REL 专属判定执行且抢占 not failure_class，
  导致 REL 失败全被误标 environment_infra_error——现已先于兜底判定，
  REL 失败正确标 release_requirement_missing（CONTRACT 域，retry
  预算豁免口径恢复设计本意）。G15（g15_* 表）管道零接触；看板 gate
  过滤只增不减。
## [v0.10.13] - 2026-12-07

### Added
- 模型池 catalog 加「适用范围」routable_scope 字段（2026-12-07
  auto:kimi 事故产品层闭环第一环）：gateway=仅网关/SDK 路径可路由
  （auto:kimi/auto:claude/auto:codex 等池别名——原生 CLI config.toml
  只认真名，转发原生服务被拒 50202）；native=仅 CLI 原生可用真名；
  both=皆可（默认，向后兼容）。model_catalog 迁移幂等：存量 auto:
  前缀行置 gateway、其余保持 both，重复迁移不重置人工设置；桥能力
  上报回流 catalog 的 auto: 行自动 gateway。GET /model-pool 的
  models/model_keys 每项带 routable_scope；admin catalog POST/PATCH
  支持读写该字段（非法值 400）。

## [v0.10.12] - 2026-12-07

### Fixed
- FIX-PROXY-QUERY：bridge-proxy 转发丢失 query string（FastAPI
  {path:path} 不含 query，未显式拼接）——/prompts?status=queued 变裸
  /prompts，桥返回空 active，手机端（代理档案）对话页轮询永远看不到
  外部启动的 turn：目录显示「运行中」但对话页无「工作中」标识、无
  实时注入入口（owner 实证 session_75a4a89e）；/messages 分页参数
  同样受害。现转发保留完整 query。

## [v0.10.11] - 2026-12-06

### Fixed
- FD 泄漏根治（P0 事故：inbox 服务 2 小时耗尽 1024 fd 崩溃，
  客户端报「账本服务不可达」）：v0.10.9 给 inbox 挂可选认证时编辑
  失误引入重复 `conn = _connect_rw(_db_path())` 行——第一行连接被
  立即覆盖、从未进入 try/finally，每个 inbox 请求泄漏 1 个 SQLite
  连接。TestClient 进程内复现（5 请求 Δ=5）定位，修复后 Δ=0；
  tests 43 绿。

## [v0.10.10] - 2026-12-06

### Fixed
- REALM-INBOX-01 根因修复：配对 redeem 此前从不登记
  realm_token_bindings，设备 grant 只落在 default 库——所有配对设备
  （含 family 配对码）认证后都选中 default 库，inbox/ideas/plans 串
  default realm 内容的真正来源。现非 default realm 兑换同事务登记
  token→realm 绑定 + 复制 grant 进目标 realm 库（realm 戳=realm
  名）；realm 未在路由注册表登记时维持 legacy 行为（单库旧部署/
  测试兼容）。

## [v0.10.9] - 2026-12-06

### Fixed
- REALM-INBOX-01：inbox/ideas/plans 三个读端点挂可选认证
  （`_try_authenticate`）——带 Bearer 时按 token→realm 绑定选库，配对
  设备（family realm）不再看到 default realm 的待处理/创意/计划；
  不带 token 维持 default 库，兼容存量免 token 客户端。
- 模型策略服务端真边界接线：`validate_model_request` 此前零调用方，
  bridge-proxy 的 prompts 转发路径现按调用方 realm 库策略校验
  （open=仅显式 deny；allowlist=白名单，model 空以桥注册
  default_model 解析 CLI 默认），违规 403 MODEL_NOT_ALLOWED。

## [v0.10.8] - 2026-12-06

### Fixed
- bridge-proxy 转发显式设 `Host: localhost`：本代理是控制面内部转发（已做
  桥 token 认证 + realm 可见性 + 路径白名单），非外部客户端——各桥
  host_origin 校验对 POST 的 Host 白名单（_DEFAULT_HOSTS 必含 localhost）
  恒过，避免桥 extra_hosts 未配自身 tailscale/LAN IP 时 POST 被 403
  （x1:kimi extra_hosts 缺 100.107.27.96，bridge-proxy POST 403 实证，
  修复后 Host=localhost 200）。

## [v0.10.7] - 2026-12-06

### Fixed
- 配对 ledger_url 派生拒绝 loopback Host：客户端经本地转发/隧道
  （adb forward、ssh -L、tailscale 转发）连入时 Host 为 127.0.0.1/
  localhost，此前 `_request_base` 直接派生给客户端，bridge-proxy 会
  打向客户端本机即死（mi-9 配对 family realm 实证：bridge-proxy
  Failed to connect /127.0.0.1:9300）。现 loopback Host 一律回落
  LEDGER_PUBLIC_URL；manifest 端点补 `or _ledger_base_url()` 兜底
  （与 redeem 一致）。新增 _request_base loopback 拒绝测试。

## [v0.10.6] - 2026-12-05

### Fixed
- 运行期改派带 `repo` 时不再被"同路由幂等 no-op"吞掉：路由不变、仅纠正
  仓库的改派此前直接返回，合同不重写。

## [v0.10.5] - 2026-12-05

### Fixed
- 节点改派（`POST /plans/{prefix}/nodes/{node}/reassign[-runtime]`）新增可选
  `repo`：显式给定时刻意覆盖目标主机注册表默认路径。此前改派一律把 repo
  改写成注册表首个仓库，跨主机改派多仓库任务会被派到错误仓库（2026-12-05
  三单 task-ledger / kimi-mobile-app/bridge 改派 mac 后被改成 kimi-mobile-app
  实证）。校验：须为绝对路径、无空白、不以 `/` 结尾。

### Added（补记 v0.10.3–v0.10.4 未入档变更，详见 git log）
- v0.10.4：infra 故障 attempt 不计入 max_attempts 上限；凭证控制面 B 期
  账本侧 v0.10.8（LLM 凭证 Fernet 加密存储 + 按桥授权 + 桥拉取下发 + probe）。

## [v0.10.2] - 2026-11-30

### Added
- 管理台模型池四视图（ChatGPT 评审：目录/能力/授权三视图 + 策略模式；
  单页无构建链风格不变，`ledger/admin_static/index.html` 新增「模型池」页）：
  - **Policy 视图**：当前 realm 的 mode（open/allowlist）切换（切
    ALLOWLIST 二次确认"零授权=全拒"）+ policy_version 展示；ALLOWLIST
    且零授权时页面常驻全拒告警条。
  - **Catalog 视图**：model_key/backend/model_id/display_name/source
    （declared/discovered/manual/legacy-migrated）列表 + 自定义添加表单
    （注明"填后端 CLI 认识的模型名，如 kimi-for-coding / gpt-5-codex /
    claude-sonnet-4-5"，backend 下拉 kimi/claude/codex）；入池不自动授权。
  - **Capabilities 视图**：各桥上报能力（bridge×backend×model、source、
    status active/stale、last_seen）只读列表，读前惰性 reconcile；30s
    自动刷新。
  - **Grants 视图**：realm×model 决策矩阵三态 toggle（允许/拒绝/未设置），
    显式 Deny 优先级文案；ALLOWLIST 下"一键允许全部 declared/discovered"
    （Deny 行不覆盖）。
  - 空态文案产品化（"桥接入后自动上报可用模型，或手动添加"）。
- 管理端点补齐（全部 `global_admin_only`，realm_id 可选——指定时按
  注册表选库，默认服务当前库）：
  - `GET /api/v1/admin/model-policy`：policy mode+version 读；
  - `GET /api/v1/admin/model-grants/matrix`：catalog 全量 × 三态决策
    （allow/deny/null）+ policy，Grants 矩阵数据源；
  - `GET /api/v1/admin/model-capabilities`：全部桥上报能力行（读前
    reconcile，附 runner_id 推导 backend 段）；
  - `DELETE /api/v1/admin/model-grant-decision/{realm}/{key}`：三态
    toggle 的"未设置"档（幂等清除决策行；路径独立于 revoke 端点是因
    `{model_key:path}` 通配会吞掉 `/decision` 后缀）；
  - `GET /api/v1/admin/model-catalog` 增加 realm_id 参数。
  - `model_pool.clear_grant`（决策行删除+MODEL_REVOKED 审计）与
    `list_all_capabilities`（全量能力视图）两个核心函数。
- 单测新增 10 用例（`AdminPoolViewsTest`）：policy 默认读/版本自增/
  未注册 realm 404/跨 realm 库读写隔离、catalog realm 参数、capabilities
  全量多桥+stale reconcile、grants 矩阵三态/清除幂等+审计事件/跨 realm
  隔离、realm 绑定 token 访问四视图一律 403（M5 fence 抽查）。
### Removed
- FEISHU-RETIRE 代码残根清剿（owner 指令：飞书退役退干净，不留根；
  运行侧退役已于 2026-11-30 完成，本段清代码残根）：
  - 删除 `ledger/feishu_dispatch.py`（飞书群派工监听服务）及其专属测试
    `tests/test_feishu_dispatch_lock.py`；删除 `docs/feishu-dispatch.service`。
  - `ledger/merge_gate.py`：删除 `FeishuBot` 类、`_poll_approvals` /
    `_poll_g15_approvals` 飞书轮询；`MergeGate` 构造去掉 `bot` 参数；
    审批卡/二次批准卡不再发飞书，改为 stdout 通知 + app 待审核区操作指引；
    `_notify_pending` 凭证判据从 `feishu_message_id IS NULL` 改为
    `approval_token_hash IS NULL`。
  - `ledger/runner.py`：移除 FeishuBot 构造/feishu 配置解析/
    `attach_feishu` 调用，notify 仅落 stdout；`dispatch.py` 的
    `attach_feishu` 改名 `attach_merge_gate`（去 bot 参数）。
  - `ledger/plan_flow.py`：`_default_notify` 去 FeishuBot 发群改 stdout；
    审批卡文案「回复：批计划…」改「请在 app 待审核区批准/拒绝/要求修改」。
  - `ledger/batch_merge.py`：批组就绪通知「回复：批组…」改 app 引导。
  - `scripts/registry_reconcile.py`：告警去 FeishuBot 改 stdout。
  - `scripts/install-server.sh`：删除飞书凭证问答与 cotyk-feishu 单元安装；
    `data/runner.json.example` 删除 feishu 段；`ledger/realm_scheduler.py`
    runner.json 骨架不再写 feishu 段。
  - `ledger/schema.sql` / `ledger/change_risk.py`：merge_requests 建表
    剔除 `feishu_chat_id`/`feishu_message_id` 历史列（迁移时丢弃旧列）。
  - `scripts/dispatch_nl.py`：内联原 feishu_dispatch 的 GLM 扩合同工具
    （build_contract/call_gateway 等），不再 import 已删模块。
  - 文案改 app 引导：dispatch_cli / plan_flow / batch_merge / api 等
    面向用户的「回复 批/批计划/批组/批2」飞书指令全改 app 待审核区操作。

### Changed
- 审批唯一入口为 app（FEISHU-RETIRE 后）：MR 批准 `POST /api/v1/approve`
  补写 `decision_record`（原飞书轮询路径在 merge_gate 写入，现 API 侧
  同口径补写，供 `GET /decisions/{mr_prefix}` 查询）。

## [v0.10.1] - 2026-11-30

### Added
- 能力可信度生命周期（ChatGPT 评审 P1-2 + 最终数据模型；能力只喂
  Catalog/执行目标筛选，永不授权）：
  - `runner_model_capabilities` 生命周期四列：`source`
    （declared/probed/verified，verified 源保留给未来实测探针，本版
    只留字段不实现探针）+ `status`（active/stale）+ `reported_at`
    （首次上报时刻）+ `last_seen_at`（每次上报刷新）。存量表幂等
    ALTER 补列，旧行以 `updated_at` 回填时间戳。
  - **TTL stale 迁移**：`reconcile_capability_statuses` 惰性迁移——
    超 TTL（默认 24h，`LEDGER_CAPABILITY_TTL_SECONDS` 可调；合同建议
    3×上报间隔或 24h 取简单者，24h 是不依赖部署上报频率的保守上限）
    未见上报 → status='stale'（选择器/执行目标筛选不显示为可用，
    注释"桥下线不显示可用"）；恢复上报经 `record_runner_capabilities`
    自动回 active。读路径（GET /model-pool、GET .../model-capabilities）
    内联惰性 reconcile（纯 DB 快操作，无网络/慢 IO）。
  - **桥健康检查失败 → stale**：`bridge_admin.bridge_snapshot` 探测
    离线时 `mark_runner_offline` 把该桥全部 active 能力行置 stale
    （best-effort，DB 不可达不阻断健康检查主流程）。
  - **不变量**：上报任意模型后 grants 表零变化（能力发现 ≠ 权限授予）；
    Deny 行存在时 catalog 可进但执行校验仍拒（
    `test_invariant_report_never_touches_grants` /
    `test_invariant_deny_row_blocks_despite_catalog_and_capability`）。
  - **并发幂等**：PRIMARY KEY (runner_id, model_id) + UPSERT——多桥
    同时报同模型不炸不重（`test_concurrent_upsert_idempotent`）。
  - **catalog 回流来源标记**：declared 上报 INSERT OR IGNORE 进
    model_catalog（model_key=backend:model_id，source='declared'），
    只进目录永不写 grants。
  - **model-routes/sync 标注**：端点 docstring 固化"仅网关部署适用"
    ——非网关部署（直连 CLI）无路由表可拉会 502；发现项同样只进
    catalog 标 discovered，永不写 grants。
  - 能力查询端点：GET /api/v1/runners/{runner_id}/model-capabilities
    返回含生命周期状态的能力列表（读前 reconcile）。
  - `available_models(include_stale=False)`：有能力行但全部
    stale/不可用 → 选择器滤掉；无能力行（未知）保留（宽松期
    未知 ≠ 不可用）。执行校验 `bridge_capability_allows` 对 stale
    不加严（stale 语义是展示层过滤，真边界由 Policy/Deny 承担）。
  - 单测新增 15 用例（`CapabilityLifecycleTest` 14 + 桥离线集成 1）：
    TTL stale 迁移/恢复、env TTL 覆盖、桥下线选择器过滤、未知能力
    保留、健康检查失败 stale、上报→grants 零变化不变量、Deny 行
    执行仍拒、并发 UPSERT 幂等、catalog 回流来源标记、verified 字段
    保留、能力端点生命周期返回。
### Fixed
- LOCK-CRASH-WAVE3（任务书 v0.9.3 口径；2026-11-30 第三波 crash-loop
  根治，17:23/17:29/17:35 NRestarts 3→6；v0.9.1+v0.9.2 后仍复发）：
  - **根因**：调度器主连接在 SSH 慢操作（门禁 G0/G1/G-test 在 mac 上跑
    gradle/pytest 数分钟，TICK-HB elapsed_s=216.75 实证）前 SELECT 建立
    WAL 读快照；SSH 期间进程内另一连接（g15 线程经 per_thread_connection
    写 g15_jobs 等）写推进 WAL 把快照顶过期；SSH 后第一笔写
    （touch_lease/record_validation）立即 BUSY_SNAPSHOT（busy_timeout
    不适用），v0.9.1 的单语句兜底重试不传 conn 无法 ROLLBACK 重置快照，
    同连接重试永不成功 → 40s+ 写不进 → tick error → exit42。
    feishu_dispatch 停摆对照实验（17:37 停止后崩溃继续）排除外部持锁者，
    病灶在调度器进程内部。
  - **修复**：
    - `Ledger.touch_lease` 改走 `_tx` 统一入口（重试前先 ROLLBACK 重置
      读快照）——崩溃签名点 core.py:695 单语句 UPDATE 根治；
    - `Monitor._record_snapshot`（每 tick 每 busy attempt 高频写
      artifacts）同改走 `_tx`；
    - `Ledger.reset_stale_tx()`：慢操作前复位残留事务/读快照——
      `GateRunner._run_gate`（ssh 跑测试前）与 `MergeGate._execute_approved`
      （候选管道 ssh 前）调用，先算后写彻底化；
    - runner exit42 前最后自救：`reset_stale_tx` 复位后仍中毒才退出。
  - **观测补强**：
    - `db.py` 进程级连接登记簿（创建即登记/关闭即注销）+
      `dump_conn_states()`——锁错误时 dump 进程内全部连接的
      in_transaction（lsof 看不见进程内事务态，三波'外部 FREE 但写不进'
      悖论的答案在这里）；
    - `exec_with_lock_retry` 每次重试打 `[lock-retry]` 行（waited_ms/
      attempt/in_transaction/连接标识）；
    - runner tick 各阶段耗时日志（`[tick-stage]`，>30s 打 SLOW 行）+
      dispatcher.tick 内部分段计时（recover/dispatch/monitor/gates/
      retry/merge_gate 等），216s 长 tick 时间花在哪直接可读；
    - runner tick 末尾 `close_thread_connections()` 回收主线程
      per-thread 连接，零跨 tick 残留；
    - `Ledger.lock_diag()` 四件套（本连接事务态/进程内连接态/lsof/
      外部写锁试探），runner 与 feishu_dispatch 共用。
  - **回归测试** `tests/test_lock_crash_wave3.py`（7 用例）：持快照+
    慢操作+并发高频写下 touch_lease 最终成功不 exit42、reset_stale_tx
    复位/零成本 no-op、连接登记簿 dump、锁重试观测行、端到端
    '连接 A 持快照+慢操作，连接 B 高频写'场景。有效性实证：旧代码路径
    跑核心用例必现 `database is locked`。
  - 兼容性：无 schema 变更；v0.9.1/v0.9.2 全部成果保留（feishu_dispatch
    锁卫生/复位不变）；不改 feishu 发送语义。

## [v0.9.2] - 2026-11-30

### Fixed
- LOCK-SNAP-HEAL v0.9.2（2026-11-30 午后 14:13/14:18/14:26 exit42
  crash-loop 复发根治，v0.9.1 后第二波）：
  - **feishu_dispatch 持锁审计与修复**（lsof 实证崩溃瞬间 default 库仅
    调度器 + feishu_dispatch 两连接；重启本进程后崩溃停止）：
    - `FeishuDispatch._reset_stale_tx()`：长驻 Ledger 连接在 init/tick/
      派工（expand 慢 HTTP 前）检查 `in_transaction`，上一轮异常残留的
      打开事务先 ROLLBACK 复位——残留写事务持 RESERVED 锁会把调度器
      touch_lease 等写堵到 busy 超时（40s+ 写不进、外部试探 FREE 的
      悖论形态之一：持锁者是本进程自己残留的事务）。
    - `_dispatch_sentence` 注释固化"先算后写"：expand（GLM 网关 curl
      -m 170 --retry 2，生产最长 ~170s×模型数）必须在任何 DB 写之前
      完成，LLM 窗口内本进程不得持有任何事务/读快照。
    - 锁错误路径接 `_lock_diag()`（与 runner.py LOCK-DIAG 同款三件套：
      本连接事务态/lsof 同库进程/外部写锁试探），并复位连接后返回
      错误回复，进程不自杀、下一轮自愈。
  - **悖论求证结论**（交付报告详录）："外部试探 FREE 但写者 40s+ 不得"
    非单一形态，实测复现三种——①持锁者高频抢放（计划提交+派发波
    密集写，间隙 < busy_timeout 重试窗口，试探恰好落入间隙）；
    ②WAL BUSY_SNAPSHOT（持旧读快照写入立即 BUSY，busy_timeout 不适用，
    同连接不回滚重试永不成功——v0.9.1 已根治调度器侧，本版补
    feishu_dispatch 侧）；③macOS 上 LOCKED 库单语句 C 层死等远超
    busy_timeout（实测 30s 配置阻塞 180s+），放大①②的表观时长。
  - 回归测试 `tests/test_feishu_dispatch_lock.py`（5 用例）：GLM 慢 HTTP
    期间不持锁且调度器写不受阻、BUSY_SNAPSHOT 中毒经复位自愈（无需
    重启进程）、残留事务 tick/派工前自动 ROLLBACK、锁错误触发
    lock-diag 且锁释放后恢复。
  - 兼容性：无 schema 变更；feishu 发送语义不变（notify/bot.send 本就在
    事务外，仅固化顺序与观测）；v0.9.1 全部成果保留。
## [v0.10.0] - 2026-11-30

### Changed
- 模型池产品化三层分离（owner+ChatGPT 评审 2026-11-30 设计定稿；Rev1
  自动授权方案废弃——能力发现 ≠ 权限授予）：
  - **三层分离**：Catalog（`model_catalog`，系统认识哪些模型，
    model_key=backend+":"+model_id 为内部稳定身份不暴露客户端）/
    Capability（`runner_model_capabilities`，哪台桥哪个后端能跑哪些）
    / Policy（`realm_model_policies`+`realm_model_grants`，realm 允许
    哪些）。`model_key` 组合只发生在服务端，backend 只信任务合同。
  - **策略语义取代 Rev1 三态**：`realm_model_policies.mode` =
    open（新装默认：不做白名单限制，Backend/桥能力/合同/显式 Deny
    照常）/ allowlist（仅 enabled=1 且 decision='allow' 可执行；零
    enabled=拒绝一切显式模型请求）。grants 改决策型
    （decision=allow/deny）：Explicit Deny > Explicit Allow > Realm
    Default；自动发现/上报永不覆盖 Explicit Deny，管理员再授权可
    覆盖 Deny；granted_by 仅审计不承担状态机。
  - **model=null（CLI Default）**：任何模式允许但 resolved_model 须
    记录；ALLOWLIST 下 CLI 默认可解析且不在白名单 → 拒绝，解析不出
    视为 UNKNOWN 不默认放行（评审 P1-3）。
  - **服务端真边界**（评审 P1-1）：`model_pool.validate_model_request`
    统一校验（Realm Policy → 合同 backend → 目标桥能力（未知=放行
    宽松期保留）→ 显式 Deny）。调用点：dispatch 派单、plan 物化
    （plan_compiler）、session_allocator 建会话、submit_turn 转发前
    二次校验、recovery_controller 直发 prompt。能力上报只写能力表+
    catalog（source='declared'），**永不写 grants**。
  - **GET /model-pool 双格式信封保留**：旧 `models` 字段不动，新增
    `policy_mode`/`policy_version`/`grants`（含 decision）/`model_keys`。
  - **存量迁移**（显式映射不盲目字符串转换）：CATALOG_SEED/
    FAMILY_SEED_MODELS 清空（新库零种子）；4 条 unwalled 路由显式
    映射（auto:codex→codex:auto:codex、auto:claude→claude:auto:claude、
    glm-5.3-flash→codex:glm-5.3-flash、kimi-for-coding→
    kimi:kimi-for-coding，source='legacy-migrated'），grants 平移到新
    model_key（family 两条同步）；无法确定语义的旧行标 source='legacy'
    不自动转授权；迁移幂等可重跑；历史任务/attempts 不重写。
  - **requested/resolved 记录**：attempts 新增 requested_model（用户
    请求原样）+ resolved_model（实际执行目标）两列（幂等 ALTER），
    防 CLI 默认漂移致追溯失真。
  - 管理端点：POST /admin/model-policy 切 open/allowlist（version
    自增）；grants 支持 decision=allow/deny；catalog CRUD 按
    model_key。审计事件 MODEL_POLICY_MODE/MODEL_GRANTED/MODEL_REVOKED/
    MODEL_ENABLED/MODEL_DISABLED/MODEL_CATALOG_UPSERT 全进 events。
  - 单测 `tests/test_model_pool.py` 重写（23 用例：三层 schema/策略
    三态/Deny 不复活/统一校验全参数/迁移幂等+legacy 标记/requested/
    resolved 记录/双格式信封/管理端点/family 隔离）。

## [v0.9.1] - 2026-11-30

### Fixed
- LOCK-SNAP-HEAL（146 调度器 exit42 crash-loop 根治，2026-11-30 晨实证）：
  - **BUSY_SNAPSHOT 可恢复**：`db.exec_with_lock_retry` 新增 `conn` 参数，
    SQLITE_BUSY 重试前先 `ROLLBACK` 重置连接读快照再退避重试（WAL 下持旧
    读快照写入立即 BUSY、busy_timeout 不适用、同连接不回滚重试永不成功——
    runner.py LOCK-HEAL v2 实证的'连接级中毒'源头）；`Ledger._tx` 与
    `GuardedConnection` 单语句写重试全部传入 conn。lock-diag 观测与
    exit42 兜底保留（真中毒仍可自杀，正常竞争不再走到）。
  - **`immediate_transaction` 预算 ~2s → ~10s**：与 exec_with_lock_retry/
    busy_timeout 30s 同量级（旧 2s 是全仓最薄引信，任何进程持写锁 >2s
    即打崩调度器状态转换），重试前同样先 ROLLBACK 重置读快照。
  - **慢 IO 移出写事务（先算后写）**：
    - `plan_flow.submit_plan`：H2/H3 ssh 探测（每探最多 15s×host/stage 数）
      移到 `BEGIN IMMEDIATE` 之前——新增 `plan_gate.precompute_host_probes`
      预算探测结果，`evaluate_plan`/`gate_h2_repo`/`gate_h3_backend_host`
      接受预算入参，事务体内只余 H7 查重 + INSERT（纯 DB）。
    - `idea_context.start_discussion`：API 进程隐式事务从首个写语句持锁
      跨 steering 轮询（最长 120s 桥 HTTP+sleep）与 context-pack 建会话
      HTTP——改为分段提交：进桥交互前必 commit 放锁（病灶 1，与 crash-loop
      时间窗吻合）。
  - 审计确认无需改动：gates.GateRunner/merge_gate candidate 管道/dispatch
    收卷与复活/session_allocator 桥调用的 ssh/HTTP 均已在事务外（既有多轮
    hotfix 成果），tick 慢阶段不持有任何 DB 事务/读快照。
  - 并发回归测试 `tests/test_lock_snapshot_recovery.py`（7 用例）：
    BUSY_SNAPSHOT 复现+回滚恢复+旧行为对照、immediate_transaction 熬过
    慢写者、并发写压下 create_task 最终成功（不抛 BUSY）、steering 轮询
    期间外部写立即可成功、submit_plan 探测期间写锁试探 FREE。
  - 兼容性：无 schema 变更、无 realm 结构改动，部署即重启生效；
    FIX-LOCKSTORM 统一连接入口 / T14 租约守卫同事务语义 / exit42 兜底
    全部保留。

## [v0.9.0] - 2026-11-30

### Added
- 模型池安全口（设计定稿 owner+ChatGPT 评审 2026-11-30；模型选择权收归
  task-ledger，桥 /models 不再作选择器数据源）：
  - 三张表（每 realm 库一套，幂等迁移+种子）：`model_catalog`（网关路由
    目录，active/deprecated/disabled）、`realm_model_grants`（根授予上限）、
    `runner_model_capabilities`（P1 只写，能力未知=放行）。
  - `ledger/model_pool.py`：可用集=catalog active ∩ grants enabled；
    `enforce_model_allowed` 唯一校验入口（model 空→realm 默认；
    MODEL_NOT_ALLOWED 明确错误码；last_model 仅偏好不授权，撤权后拒绝
    不静默降级；retry/改派/发送前二次校验不豁免）。
  - `ledger/model_pool_api.py`：GET /api/v1/model-pool（revision 供 app
    缓存比对）；runner 能力上报；realm admin toggle（只能 toggle 已授予行，
    不能新增行）；管理面（global_admin_only）catalog CRUD、grants 授予/
    撤销、GET /admin/model-routes/discovered + POST /admin/model-routes/sync
    （新路由标记 discovered 不自动入池）；MODEL_GRANTED/MODEL_REVOKED/
    MODEL_ENABLED/MODEL_DISABLED/MODEL_GLOBALLY_DISABLED 全进 events 审计。
  - 白名单接入：dispatch（contract model）、session_allocator（建会话 +
    send_prompt 转发前）；realm_db 迁移栈同步三表。
  - 种子：catalog 灌现有网关路由（auto:codex/auto:claude/glm-5.3-flash/
    kimi-for-coding）；default 全部启用、family 仅低成本款；runner 按
    runner.json default_model 写 declared。
  - 单测 `tests/test_model_pool.py`（13 用例：三表/校验/端点/发现同步/审计）。

## [v0.8.3] - 2026-11-30

### Added
- ADR-REALM 调度器自动化（第三个 realm 前落地，机制根治 family 手工补实例）：
  - `ledger/runner.py` 支持 `--config <path>` 与 `LEDGER_RUNNER_CONFIG`/`LEDGER_RUNNER_CFG`
    env 入口（默认 data/runner.json 不变）；feishu 段缺省降级为 stdout-only。
  - `deploy/task-ledger-scheduler@.service` systemd 模板单元（%i=realm）+ deploy/README 安装文档。
  - `ledger/realm_scheduler.py`：provision 后自动生成 realm runner.json 骨架
    （桥子集=归属∪共享 grant）、systemd 检测拉起（不可用降级写手工指引）、
    30s 租约 holder 健康验证 + realm.scheduler_provisioned 事件、幂等纳管
    （识别 task-ledger-scheduler-<realm> 旧形态，绝不双开）。
  - `scripts/migrate-realm-scheduler.sh`：family 旧实例→模板形态迁移（owner 择机执行）。
  - 单测 `ledger/tests/test_realm_scheduler.py`（11 用例）。

## [v0.8.2] - 2026-11-29

### Fixed
- verify_dispatcher_token 多行 grant 取首行缺陷：同一 token 持多行
  capability_grants（dispatcher:app-main 的 task.* 与 admin.ops 两行）时
  只返回首行能力——M5 撤销隐含全权后根 dispatcher 丢失 admin.ops 全线 403
  （桌面端账本写操作全灭实证）。改为全部存活行 capabilities 并集。

## [v0.8.1] - 2026-11-29

### Fixes
- G0 冒烟命令加固（2026-11-29 四起事故回归）：
  - 生成模板硬约束：'cd 绝对路径 &&' 开头、明确可执行入口
    （裸 pytest→python3 -m pytest、裸 gradlew→./gradlew）、
    结尾追加 '&& echo G0_OK' 哨兵、中文字符禁止进入命令体；
  - 落库前 lint（lint_g0_command）：哨兵缺失/CJK 区间字符/裸
    pytest|gradlew 开头任一不过即回退保守默认命令
    （pytest --co -k dummy 收集冒烟），合同标注 g0_lint_fallback=true；
  - 非代码仓任务（repo 不在代码仓清单，发版/运维类）自动打标
    delivery_kind=external，dispatch._commit_delivery 跳过分支提交
    检测，改走人工验收卡（修 rel-1.1.21 空交付连击）；
  - 回归 ledger/tests/test_g0_lint_incident_20261129.py（13 例，
    覆盖中文命令/裸 pytest/缺哨兵/非代码仓四类事故样本）。

## [v0.8.0] - 2026-11-29

### Features
- ADR-REALM-v1 D2 例外通道：bridge 跨 Realm 共享授权（bridge_realm_grants）：
  - 新表 bridge_realm_grants(bridge_id, realm_id, created_at, created_by)，
    共享授权与归属（bridge_registry.realm_id）正交，不改归属；
  - bridges_for_realm / dispatchable_routes_for_realm 过滤口径改为
    「本 realm 归属 OR 存在共享 grant」，available-hosts / manifest /
    调度路由同口径（family 任务可路由到共享桥）；
  - 派单闸 _registry_gate：realm 归属不符时 grant 放行（仅豁免归属
    这一条，状态门禁照旧）；
  - 管理端点 POST/DELETE /api/v1/admin/bridges/{route}/share
    （global_admin_only 闸）；管理台桥列表附 shared_to 共享标记；
  - 迁移 seed：mac:codex→family 初始共享（created_by=owner，桥存在
    才落，INSERT OR IGNORE 可重放幂等）；
  - 回归 ledger/tests/test_bridge_realm_share.py（14 例）。

## [v0.7.0] - 2026-11-29

### Security
- ADR-REALM-v1 M5 正式收官（fence 启用 + legacy 全权映射撤销 +
  写路径 realm 校验全覆盖）：
  - **legacy_bridge 全权映射退役**（`ledger/auth.py
    map_static_token_context`）：静态 token 不再坍缩为 legacy_bridge
    隐含全权——principal_id 保留 grant 真实身份（审计归因不再坍缩），
    capabilities 取 grant 显式授权，realm 归属取 grant 自身 realm_id；
    `require_caps` 退役 token_kind=='dispatcher' 隐含全权旁路，
    dispatcher 与短期 capability token 一视同仁按显式 capability
    判定；根 dispatcher（owner 控制面凭证）grant 显式携带 owner
    全量能力包（含 admin.ops）；
  - **family realm Owner 能力包迁移补齐**（`ledger/realm_provision.py`
    `_create_realm_grant` 幂等）：realm 管理员 grant=task.dispatch/
    task.schedule/task.cancel/task.delegate/plan.submit/plan.approve/
    task.read/write/approval.read/approval.decide/pairing.create
    （scope=realm:family）——家人的记账派单/审批/建本 realm 配对码
    无缝续跑；admin.ops 不进 realm 包（全局管理面对 realm token
    关闭是终态语义）；新增 M5 capability：task.read/write/
    approval.read/approval.decide/pairing.create（`auth.ALL_CAPABILITIES`）；
  - **P0 denylist 补偿闸退役**（`ledger/api.py global_admin_only`）：
    从「M5 前置补偿」转为 fence 终态组成——realm 绑定 token 访问
    global-admin 端点一律 403 + authz.global_admin_denied 审计
    （授权依据=显式 capability bundle 不含跨 realm 全局管理权）；
    桥 config/restart 路由级闸统一为 global_admin_only（审计事件
    不再被 capability 判定短路丢失）；
  - **Fence 默认拒绝**（`ledger/api.py _realm_fence_dep`）：
    effective_realm 一律从已验证 principal 推导（token→realm 绑定
    服务端事实），客户端 X-Realm-Id 与绑定不符=403，不带 header
    也不可能跨 realm（选库由绑定 contextvar 决定，D4：库选择绝不
    来自客户端）；匿名请求带 X-Realm-Id 声明=403；旧 epoch=409（T6）；
  - **后台/异步任务 realm 上下文**（ADR-REALM-003 异步消息条款）：
    G15 二审 job 携带 origin_realm_id/origin_realm_epoch（入队盖库
    realm_state 真源戳，`ledger/g15_jobs.py`），claim_job 执行时 +
    revalidate_job 收结果时双重重验（verify_job_realm_origin）——
    跨 realm/旧 epoch 异步消息拒执行；dispatch fenced_tasks 既有
    消费端重验（T6）；
  - **写路径 ⚠️ 项清零**（`ledger/admin_api.py`）：
    PUT /devices/{device_id} 挂 global-admin 语义（跨 realm 全局桥
    资源，realm token 403）；POST /grants 补 issuer 边界（realm
    token 签发 capability 不得超出自身 bundle，防自签 admin.ops
    提权）；DELETE /grants/{id} 补 issuer 边界（只能吊销本 realm
    库内、capability ⊆ 自身 bundle 的 grant）；
  - **T1-T6 反向测试自动化进门禁**
    （`ledger/tests/test_realm_t1_t6.py` 6 例）：跨 realm 访问桥
    Manifest/提交请求/调账本/查 Host 目录/检索记忆/旧 epoch 写——
    ADR §6 验收线六项全绿进门禁；
- 文档：docs/realm-writepath-checklist.md 逐项销号（M5 完成版）、
  docs/adr-REALM-v1.md §8 实施状态（M4/M5 完成，family realm
  合规化，「不得开通第三个 realm」gate 解除）；
- 146 部署待办：family realm 既有管理员 token 的 grant 由
  provision 幂等重开自动补齐 M5 能力包（或重跑
  `python3 -m ledger.realm provision --name family --display 家人`）；
  存量根 dispatcher token 若缺 admin.ops 需补签（见
  `auth.ensure_dispatcher_token` docstring）。

## [v0.6.0] - 2026-11-29

### Added
- ADR-REALM-v1 M4 账本侧（桥短期 capability token + realm 归属 +
  manifest 收口 + 顺手安全项）：
  - **桥短期 capability token 签发端点** `POST /api/v1/bridges/{route}/token:refresh`
    （`ledger/bridge_tokens_api.py`）：桥用当前凭证（legacy 静态 token
    或上一枚短 token）换短期 Ed25519 capability token——复用 CP-AUTH-01
    签名身份（`ledger/auth.py issue_bridge_capability_token`），TTL 15min
    （上限 900s）、jti 去重一次性轮换、账本签名；能力白名单硬闸仅
    bridge.heartbeat/session.report/artifact.submit/worker.control
    （task.dispatch/grant.manage/admin.ops 永不进桥 token，签发端+验端
    双重闸）；audience 独立 `cotyk-bridge`（账本 token 不能冒充桥凭证）。
    轮换协议：旧静态 token 与新短 token 并存窗口（签发新→桥切换→审计
    旧 token 调用归零→吊销旧），bridge_registry.token_mode /
    token_rotation_state 记轮换状态，支持逐桥灰度；
  - **桥 realm 归属**：bridge_registry 加 realm_id/token_mode/
    token_rotation_state 三列（幂等迁移）；`assign_bridge_realms` 按
    host 前缀规则（x1:*→family，其余→default）+ dry_run 人工确认清单
    回填；调度路由（dispatch._registry_gate 跨 realm 拒派）、
    available-hosts（family token 只见 x1:*）、manifest（会话 realm
    过滤）全部按 realm 过滤桥；
  - **manifest 收口（爆炸半径根治）**：manifest 不再下发任何桥长期
    token——client 角色只收 {route, name, proxy:true}；新增控制面代理
    端点 `POST /api/v1/bridge-proxy/{route}/*`（client token 鉴权 +
    realm/桥可见性校验 + 路径白名单 → 服务端持桥凭证转发），app 经此
    访问桥，桥凭证不出服务端（ChatGPT 方案A）；
  - **顺手安全项**（ChatGPT 增量）：
    - runner.json/bridge_registry 的 base_url 写入校验
      （`validate_bridge_base_url`）：仅允许 Tailscale CGNAT
      100.64.0.0/10 节点 IP + 白名单端口（9000-9999/80/443，
      LEDGER_BRIDGE_URL_PORTS/HOSTS 可覆盖），拒绝任意 URL/localhost/
      私网/公网（SSRF 防线路由劫持送 token）；
    - 配对码兑换原子化（TOCTOU 竞态修复）：BEGIN IMMEDIATE 单事务
      UPDATE...WHERE use_count<max_uses AND redeemed_at IS NULL 判
      affected rows，兑换与 client token 签发同事务（grant 内联插入
      不提前 commit），并发双兑只成功一个；
- 回归测试 `ledger/tests/test_bridge_m4_capability.py` 25 例钉死：
  桥 token 签发/白名单/aud 隔离/jti 重放/过期、refresh 全轮换流、
  realm 归属过滤、available-hosts realm 过滤、manifest 无 token、
  bridge-proxy 可见性/路径白名单、base_url SSRF、配对并发双兑、
  dispatch 跨 realm 拒派；
- 文档：docs/adr-REALM-v1-M4-部署待办清单.md（146 部署执行序：
  迁移→realm 归属 dry-run/确认→逐桥灰度切 capability→manifest 收口
  验证→SSRF 防线→回退路径）。

## [v0.5.1] - 2026-11-29

### Security
- ADR-REALM-v1 M5 前置补偿闸（2026-11-29 PoC 实证 family realm token
  被当全量 admin）：
  - 新增 `global_admin_only` denylist 依赖（`ledger/api.py`）：token 命中
    realm_token_bindings（服务端事实，不看前缀/header）→ 拒绝
    global-admin 端点，403 + `authz.global_admin_denied` 审计事件
    （落 default 库，含 principal/endpoint/realm）。挂载面：
    POST /admin/realms、/internal/config/reload、桥管理写端点
    （config/restart/register-wizard/acceptance g3/bridge-install-token/
    bridge-install-remote/生命周期 drain/retry/retire/force-isolate/
    reactivate/token rotate+revoke）；
  - GET /admin/realms 对 realm 绑定 token 只回显本 realm；
    pairing/available-hosts 对 realm 绑定 token 只回显本 realm 可见桥
    （历史配对 visible_hosts 并集，fail closed 空集）；
  - pairing is_admin 修复（V1 事故点）：realm 绑定 token（含 realm
    dispatcher）视同 realm-scoped，只能创建本 realm 配对码
    （body.realm_id != 绑定 realm → 403）；仅未绑定根 dispatcher /
    auth-disabled / admin.ops capability token 为全量 admin；
- 文档：docs/adr-REALM-v1.md §5.1 M5 gate 违规登记（family 提前上线
  事实+补偿控制指向）、docs/realm-writepath-checklist.md（全部写端点
  逐一路标：已 realm 校验/denylist 兜底/未覆盖，M5 完成输入清单）、
  docs/security-family-token-audit-20261129.md（family token 历史操作
  只读审计：时间线+操作清单+owner 待确认事项）；
- 回归测试 `ledger/tests/test_global_admin_denylist.py` 19 例钉死：
  跨 realm 建码 403/本 realm 放行/global 端点 403+审计/realms 过滤/
  available-hosts 过滤/根 dispatcher 不受影响/无 token 401 不变。

## [v0.3.4] - 2026-11-29

### Fixed
- G1.5 LLM 评判器 curl 传输改 stdin（-d @-）：大 MR 的 diff 证据塞 argv 撞 E2BIG
  （Argument list too long），curl 未发出即失败 → 复核 fail-closed 转人工、
  预审为空（dbcdcb50 实证，900+ 行 diff）。150KB 载荷 200 实测通过。

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.0] - 2026-11-29

### Added
- BRIDGE-REG-P2 撤桥对称生命周期（Drain→Retire，禁止 Delete；
  `ledger/bridge_registry.py` P2 段）：
  - 状态机收口：active→draining（start_drain 唯一入口，发布+调度器
    应用确认 fail closed）、draining→retired（finalize_retire 唯一入口，
    六项 drain 完成判定全过才放行）、draining→disabled（可选暂停）、
    disabled→retired（停用桥直退）；裸 transition_status 直达
    draining/retired 一律拒绝；
  - drain 完成判定六项（evaluate_drain）：无 running/launching 在途
    attempt 引用、无未完成结果回传（dispatched 任务无在跑 attempt）、
    无等待 worker/session 响应（wait_kind 分类）、无在途终止/恢复流程
    （recovery_decisions 开放态）、桥上无孤儿 CLI 进程（经桥 API 查
    活跃会话，不可达=fail closed）、调度器已确认应用 drain 代次
    （outbox reload done，未确认不得显示撤桥成功/不得提前吊销 token）；
  - fail closed 可恢复：draining 下可重试发布/应用
    （retry_drain_publication）；人工强制隔离（force_isolate）必须
    confirmed=true 二次确认并明确标注可能中断在途任务（审计落账）；
  - retired 终态：记 retired_at+retirement_reason，记录永久保留审计；
    bridge_id 永不复用（upsert/import_legacy_configs 对已 retired
    记录拒绝/跳过）；重新装机走新 registration 或 reactivate_bridge
    显式重新激活（retired→disabled，退役审计字段保留，需重新 G 链
    验收）；
  - token 版本化：tokens/<bridge_id>-v<N>.token 路径规范；
    issue_token_version 签发 v<N+1> 并切换 Registry 引用（旧任务持旧
    client 继续用旧版至 drain 完成）；revoke_token_version 吊销=远端
    鉴权拒绝（桥侧 token 失效），只在 retired 后允许，远端不可用时
    明示 manual_required——绝不只删本地文件冒充吊销；
- BRIDGE-REG-P2 管理台端点（`ledger/admin_api.py`，全部 admin.ops +
  realm 围栏）：GET /bridges-lifecycle（生命周期列表+drain 进度含
  在途任务数）、GET /bridges/{route}/lifecycle、POST
  /bridges/{route}/drain、/drain/retry、/retire（confirm_route 二次
  确认+reason 必填）、/force-isolate（confirm+confirm_route 双重
  确认）、/reactivate、/token/rotate、/token/revoke；
- 管理台「桥生命周期（注册表）」面板（admin_static/index.html）：
  状态徽章（可调度/验收中/撤桥中/已停用/已退役）、drain 进度六项
  判定逐项展示（含在途任务数）、撤桥/重试/退役/强制隔离/重新激活
  按钮；强制隔离与退役均需输入完整 bridge_id 二次确认；
- 单测 `tests/test_bridge_retire_p2.py` 27 例：drain 阻断新派单（门禁+
  派生视图双侧）/在途不受影响+drain 幂等/drain 完成判定六项逐项/
  强制隔离二次确认/token 轮换旧任务可用旧版+吊销远端语义/retired
  不消失/bridge_id 复用被拒（upsert+legacy import 双路）/reactivate
  显式流程。

## [0.4.0] - 2026-11-29

### Added
- BRIDGE-REG-P1 权威桥注册表（2026-11-29 设计定稿：幽灵桥/双源真相/注册
  生效必重启三病灶根治）：
  - 新模块 `ledger/bridge_registry.py`——SQLite 权威注册表
    （bridge_registry：bridge_id PK/host/backend/base_url/token_file/
    default_model/status 七态机 CHECK/capabilities JSON/retired_*；
    UNIQUE(host,backend)）+ bridge_config_generations 代次表 +
    config_outbox 事件表；注册变更与 generation 记录同一事务提交
    （BEGIN IMMEDIATE…COMMIT），outbox 解耦发布；
  - 派生视图发布协议（可恢复发布，不做文件回滚）：runner.json 与
    resource_registry.json 改由 Registry 生成（文件头
    {generation, generated_from:"bridge_registry"}），staging 生成双
    文件→校验→原子替换（tempfile+fsync+rename，父目录 fsync）→
    manifest 最后发布；失败标 publication_pending，调度器 tick 恢复
    钩子发现未发布 generation 继续发；
  - 迁移兼容：首启把现有 runner.json bridges + valid_pairs 一次性
    幂等导入 bridge_registry（status=active，已存在跳过；导入不改写
    旧文件，导入前两个旧文件保持可读）；
  - config_reconcile 新增「派生文件 vs Registry」比对
    （derived_runner_stale/derived_registry_stale/derived_not_managed），
    原有检测全部保留；
- BRIDGE-REG-P1 调度器热加载（`ledger/config_reload.py`，generation
  切换，不做裸文件 watch）：内部端点 POST /internal/config/reload
  {target_generation} 从权威存储重读全量、校验、应用，返回
  {applied, generation, previous_generation}；GET /internal/config/status
  返回 desired/applied generation + last_reload_at/error +
  pending_publications/pending_reloads；应用语义=新旧 RuntimeConfig
  并存（新任务用新配置；在跑任务持旧 RunnerClient 引用至完成，登记
  retired 无引用才释放；attempt 入账 dispatch_config_generation +
  dispatch_bridge_id）；主路径=向导调 reload API，辅助=启动读当前
  generation，恢复=tick 低频钩子消费 outbox reload 事件；reload 前
  重校验 realm_control_plane_lease 租约（围栏语义沿用）；
- BRIDGE-REG-P1 向导闭环收尾 + 验收链 G0-G3
  （`ledger/bridge_acceptance.py` + POST /api/v1/admin/bridges/
  register-wizard）：G0 安装身份（healthz 返回 bridge_id/host/backend/
  version；错误 token 必须 401/403；与向导声明身份比对防误连）→
  写 Registry(registered) → 发布 generation（G1：Registry 有记录 +
  双派生文件 generation 一致）→ 调 reload（G2：config/status
  applied=目标 generation）→ G3 canary 真实派单（桥置 validating：
  禁止普通派单、允许 canary 派单；canary 全链跑通→置 active；失败
  停留并显示「已安装未通过调度验收」）；每 Gate 落
  bridge_acceptance 表（passed/pending/failed），G3 通过且 Registry
  active 才判定「可调度」；GET /api/v1/admin/bridges/{route}/
  acceptance 查验收状态，POST …/acceptance/g3 做 canary 判定轮询；
- 调度器 validating 门禁（dispatch._registry_gate）：validating 桥
  拒普通派单（blocked_reason=bridge_validating:<route>）、放 canary
  合同；registered/pending/disabled 等非 active 状态一律拒派；
  Registry 无记录/表不存在放行（存量部署兼容）

### Notes
- 明确不做（合同划定）：撤桥生命周期（P2）；不删 runner.json/
  resource_registry.json 文件本体（派生视图保留，消费方渐进迁移）

## [0.3.3] - 2026-11-29

### Added
- CONFIG-DRIFT 配置对账例程（2026-11-29 双幽灵实证：family realm 手工建库
  未登记 realms.json 索引、146:9101 codex 桥在跑但 runner.json 漏配，两起
  均靠用户肉眼发现）：新模块 `ledger/config_reconcile.py` 三类漂移检测——
  ①realm 幽灵（data/realms/*/task-ledger.db 存在但 router 索引未登记，
  medium，指引含 realms.json 补登记 + provision_realm 幂等补全）；
  ②registry↔runner 桥漂移（valid_pairs 经 bridge_admin.route_for 语义比对
  runner.json bridges 键，有 pair 无条目 medium 含建议模板，反向 low）；
  ③桥健康（全桥 healthz 探测 3s 超时，连续 3 次跨对账周期不可达 low）。
  同一漂移项（kind+主体）未决卡去重不重复刷，漂移消失自动核销（resolved）。
  runner 启动跑一次 + tick 内每日低频钩子（绝不每 20s 跑），API inbox 投影
  config_drift 卡（kind=config_drift，detail/suggested_action 可照抄执行）。
  只发现+指引，绝不自动登记/写配置文件。
- provision_realm「realm 库文件已存在但未注册」报错文案追加修复指引
  （既有合法 realm：realms.json 补登记后重跑 provision 幂等补全；残留先归档）

## [0.3.2] - 2026-11-29

### Fixed
- 空交付护栏对 lost/stale attempt 失明（四夜实证主失效点）：`_seen_busy` 从
  内存态改 dispatcher_meta 持久化 + 调度器重启后桥侧 busy 现查回填，重启后
  busy→idle 翻转护栏不再全灭；lost/stale 后工人迟到的半提交交付（无 commit
  但 worktree 脏）由恢复路径先走与护栏相同的补交 nudge（复用
  RecoveryController 单一出口），不再直接收卷或无视
- attempt_silent 误杀（sqlite-governance 实证）：判死前加第二信号——会话
  rollout/转录 mtime（session_info.updated_at / worktree files mtime）近 10
  分钟内活跃则豁免本轮 silent 判定（读多写少的大改造任务不再被误杀）
- 半提交态检测：交付验证统一为「分支领先基线 ≥1 commit 且 worktree
  git status --porcelain 为空」；stale 复活探测改双信号（_delivery_facts），
  commit 了但新文件 untracked 的半提交态先 nudge 补交而非放行/误杀
- 交付协议有效性：派单 prompt 统一注入点新增交付四件套硬约束片段
  （DELIVERY_FOUR_DISCIPLINE_V1，add -A/commit/status 干净/交付报告），
  措辞从「建议」升级为「未完成将被自动打回」；补交 nudge 文案同步指向
  git status 干净交付标准

### Fixed
- 代跑桥安装 GBK 崩溃：`_default_probe`/`_default_runner` 的 subprocess 显式 `encoding="utf-8", errors="replace"`（Windows 目标机 ssh 输出不再炸 UnicodeDecodeError）
- `GET /static/install-bridge.sh|.ps1` 404：安装脚本纳入托管（`ledger/admin_static/` 同步副本，真源 cotyk-bridge 仓 scripts/），`create_app()` 挂白名单下载路由
- 代装命令 script_url 相对路径必败：绝对化为 `{LEDGER_PUBLIC_URL}/static/install-bridge.sh`；未配置 env 时显式 503 `missing_public_url`，不再静默传相对路径

## [0.3.1] - 2026-11-29

### Added
- 管理台配对表单「可见主机」改多选勾选框：新增只读端点 GET /api/v1/pairing/available-hosts（runner.json 全量 route，纯配置免心跳），勾选+手填补充合并去重提交；空清单提交前确认，bridge 角色提示不下发主机 token

## [0.3.0] - 2026-11-29

### Added
- 加桥向导 SSH 代装：POST /api/v1/admin/bridge-install-remote（SSH 白名单校验+异步 job+审计）+ 管理台「直接安装」按钮（bridge-ssh-push-01）

## [0.2.0] - 2026-11-28

### Added
- 设备入网（ADR-DEVICE-ENROLLMENT-001）全链：pairing sessions/redeem/manifest/revoke API + 管理台"添加设备"页（短码+二维码+倒计时+撤销）
- manifest 下发 ledger_url（LEDGER_PUBLIC_URL env）——新装机账本地址唯一下发通道
- 配对码 TTL 上限 900→3600（owner 手动分发场景）

### Fixed
- redeem 兼容 short_code 字段名（安卓 1.1.18 实际发送名，契约错位实证）
- 管理台配对二维码从未渲染：qrcode-generator 库一直没打进 admin_static（内联修复）
- scheduler：恢复扫描跳过终态任务 stale + rescued_head 幂等标记（锁风暴放大器治理，热修期人工标记 31 个）

## [Unreleased]

## [0.1.0] - 2026-11-26

首个公开版本。COTYK 服务端（task ledger + 控制面）开源并版本化，
GitHub 作为公开发布镜像（内部中央仓 146 继续当开发主线）。

### Added

- 服务端版本机制：`VERSION` / `MIN_CLIENT_VERSION` / `COMMIT` 文件 +
  `GET /api/v1/meta` 端点（无需鉴权）返回
  `{server_version, git_commit, deployed_at, min_client_version}`；
  管理台总览页顶部显示版本行；Realm Manifest 注入
  `server_version` / `min_client_version` 字段。
- 发版规程 `docs/RELEASE.md`：tag（vX.Y.Z）→ 推 GitHub → 146 部署
  （pull+restart）→ 验证 `/api/v1/meta`，含服务器端 REL 合同双件套
  模板（产物 + 指针）。
- 任务账本核心：任务/MR/尝试状态机（`ledger/core.py`）、门禁体系
  （G0/G1/G2、merge gate、plan gate）、自动合并与批量合并。
- 调度与执行：DAG 调度、桥（bridge）派发、重试/恢复编排、
  熔断与预算控制、lease/心跳监控。
- 控制面 Web 管理台（CP-WEB-01）：总览 / 主机目录 / 授权 / 验收器 /
  桥管理 / 联邦互联 / 设置，单页无构建链。
- 鉴权体系（CP-AUTH-01）：Bearer dispatcher token + 账本签发短期
  capability token + scope 闸；Realm fence（X-Realm-Id/Epoch）。
- Realm 体系（ADR-REALM-v1）：Ed25519 签署 Realm Manifest、
  多 realm 选库路由、REALM-DISC 服务端 Manifest 账本发现
  （ledger_url 入签名域，根治客户端记忆主机名漂移）。
- 部署体验（DEPLOY-UX）：`scripts/install-server.sh`（hub/worker
  systemd 安装、幂等、dry-run）、`scripts/install-bridge.sh`、
  `scripts/backup.py` / `restore_check.py`。
- 审批流：app 就地审批、审批异常检测/委派、飞书派发、
  G15 LLM 复审与校准。
- 证据链与观测：evidence chain、事件写入、监控指标、
  inbox 聚合（待审批/阻塞/失联/超时）。

### Security

- 发布前全历史泄密扫描通过：无真凭证入库（`*.token` 从未入库；
  历史命中均为 pip sha256 与测试假 key）。
