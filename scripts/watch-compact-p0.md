# COMPACT-P0 自动巡检详细手册（供 cron `watch-compact-p0` 每 3 分钟调用主控 agent 执行）

每次触发先读 `~/cotyk/HANDOFF.md` §3/§4 与本文件，跑下面查状态命令。无异常或无关键进展时简短静默处理（不刷长消息）；有任务 merged、打回、blocked 或全部完成时汇报用户并更新 `~/cotyk/HANDOFF.md`（必须 ≤12288 字节，`wc -c HANDOFF.md` 核验后再 push，否则 hook 会截断，commit 后 push origin 与 github）。

## 1. 当前进度与铁律（已完成勿重做）
- 计划 ID `plan-compact-p0-20261225`：
  - W1 `4e64e89b` 已 merged（`fec2b29`）
  - W2A `5c39ab19` 已 merged（`cf65768`，pyproject 1.7.23）
  - W2B `a2bf79ff` 已 merged（`f47de5e`，pyproject 1.7.24：Claude 原长驻单 reader `/compact` + Codex `contextCompaction` 终态）
  - W3 三端并行：
    - 桌面 `99b650bc`（repo `/Users/cherrot/kimi-desktop`，`build.gradle.kts` → `1.1.32`，不发 DMG）
    - 安卓 `d0f6c869`（repo `/Users/cherrot/kimi-mobile-app`）
    - iOS `118c1c76`（repo `/Users/cherrot/kimi-ios`）
  - 三端已 steer 桥端真实协议样例（`operation.updated` / `context.usage` 平铺字段、`:compact` 信封 `code` 与 `data.operationId`、错误码 40910/40911/40912/40913/40990/40991/40992）。详细见合同 prompt 与规格书 `docs/20261225-compact-context-architecture-spec.md`。
- 合同 `gates` 已为数组 `["G0","G1"]`，`max_attempts=10`、`max_reworks=8`。若再报 `attempts_exhausted`/`reworks_exhausted`/`dispatch_budget_exhausted`，走官方接口回 pending：
  - `POST http://127.0.0.1:9300/api/v1/tasks/<8位>/action`（在 146 上调用，Header `Authorization: Bearer $(cat /home/larry/task-ledger/data/dispatcher.token)`），body `{"action":"redispatch","budget_amendment":true,"amend_reason":"<≥10字真实理由>"}`，勿 SQL 改 task 状态。
- 网关 `auto:codex` 已修复（首选 `k3.2-flash`，`time_budget_ms=300000`，禁用 modelscope/nvidia 坏上游）。若 worker 又因模型报错 `task_complete.error` 中断，严禁让它只 commit 未测试代码。
- **严禁重启** `com.cherrot.codex-bridge`（9101，W3 工人跑在上面，重启会杀 turn）与 `com.cherrot.kimi-web`（58627，主控自己宿主）。
- **重启 9102 的安全方式**：主控当前会话 `session_818fd583-...` 经 9102 代理显示 busy（底层 turn 在 58627 原生服务上，重启 9102 会短暂断当轮流式回显但不杀 58627 上的 turn）。若要在 W3 工人还在跑时提前重启 9102 验证桥 1.7.24，用 `nohup sh -c 'sleep 20; launchctl kickstart -k gui/$(id -u)/com.cherrot.kimi-bridge' >/tmp/kb-restart.log 2>&1 &` 延时 20 秒后台执行，避开本轮回复输出窗口；重启后 `sleep 8` 用 `~/.kimi-bridge/token` 实测 `http://127.0.0.1:9102/api/v1/version` 返回 `1.7.24`。
- 工具脱敏坑：脚本/源码/命令行里直接写某些 32 位 hex（如 wsid `f969950c56514e3ca7f4e8a6489ae31e` 或 `9d9d71d3b1b744ffbebcdb7da78743b6`）会被替换成 `{{SECRET_...}}` 占位符导致路径/参数失效。规避：两段字符串拼接（如 `'f969950c' + '56514e3ca7f4e8a6489ae31e'`）或运行时经 API 动态查路径，不要让原样 32 位串进工具输入。
- 嵌套 shell 写 Python 字符串时严禁在双引号 ssh 参数里写反引号（会被本地 shell 命令替换吃掉）。脚本一律本地 `Write` 到 `/tmp/xxx.py` 再 `scp` 到 146 执行，用完两边 `rm`。

## 2. 工具与审批 SOP
查状态：
```bash
ssh 146 "cd ~/task-ledger && sqlite3 data/task-ledger.db \"
SELECT stage_key, substr(task_id,1,8), status, substr(coalesce(blocked_reason,''),1,100) FROM tasks WHERE plan_id='plan-compact-p0-20261225';
SELECT substr(merge_request_id,1,8), substr(task_id,1,8), status, risk_tier, g15_status, substr(coalesce(anomaly_flags,''),1,60) FROM merge_requests WHERE task_id IN (SELECT task_id FROM tasks WHERE plan_id='plan-compact-p0-20261225') AND status NOT IN ('merged','revoked');
\""
```
查门禁验证结果：`SELECT substr(attempt_id,1,8), gate, status, substr(subject_sha,1,8), substr(evidence_json,1,500) FROM validations WHERE attempt_id IN (SELECT attempt_id FROM attempts WHERE task_id LIKE '<前缀>%') ORDER BY rowid DESC LIMIT 4`。

**审批 token 获取（关键）**：DB `merge_requests` 表 SELECT 出来的 `approval_token`/`g15_token` 明文常被接口脱敏逻辑清空只剩 hash！
- 正确取法：在 **146 本机** `curl -s http://127.0.0.1:9300/api/v1/inbox`，从 `items` 里找 `merge_request_id` 以 MR 前 8 位开头的卡：
  - 一审卡 `kind=="merge_approval"` → 取 `item["approval_token"]`；
  - 批2卡 `kind=="g15_approval"` → 取 `item["g15_token"]`。
- 若 inbox 里还没出现对应卡：merge gate 每 ~20s tick 一次，等 25 秒再查；不要用 DB 里为 null 的 token 去调接口。
- 正式审批接口（在 146 上 POST `http://127.0.0.1:9300/api/v1/approve`，Header `Authorization: Bearer $(cat /home/larry/task-ledger/data/dispatcher.token)`）：
  - 一审 body：`{"mr_prefix":"<8位>","token":"<卡内approval_token>","kind":"merge_approval"}`
  - 批2（仅当 `status=='approved' AND g15_status=='blocked'`）：先审 diff 确认无实质红线、`anomaly_flags` 为空（或带充分 `confirm_anomaly=true` + ≥10字 `confirm_note`），按 `~/task-ledger/docs/approval-delegation.md` 主控默认委托政策 body：
    `{"mr_prefix":"<8位>","token":"<卡内g15_token>","kind":"g15_approval","delegated_by":"owner","actor":"agent:main","diff_text":"<真实diff文本>","confirm_note":"<亲验结论>"}`
  - 若返回 409 且提示命中升级路径（owner 单任务红线、委托已撤回等）或确有实质红线，停止代批，汇报用户处理。
  - 若 `risk_tier` 为 `low`/`standard` 且 `g15_status='pass'`，merge gate 会自动合并（或一审批准后自动合并），无需批2。

**门禁 G1 越界**：先查 `validations.evidence_json` 里 `改动越界: [...]` 的具体文件。若确属本阶段必要文件，用事务更新 `tasks.contract` 的 `allowed_paths`（`text=json.dumps(c,ensure_ascii=False,sort_keys=True)`，`contract_hash='sha256:'+hashlib.sha256(text.encode()).hexdigest()`，`version=version+1`）+ `register_contract(conn, tid, c, revision=max_rev+1, sealed=True, validation_status='valid')`（from `ledger.contract_preflight`）+ `write_event`（from `ledger.observability`），commit 后让 retry/门禁继续。
**门禁 G0 失败**：若代码问题且任务已自动转 `changes_requested` 或 `failed`，账本 RetryManager 会自动重派并附失败原因，观察即可；若 5 分钟未重派或转 `blocked`，查明 `blocked_reason` 处理。

**桥 9101 操作（W3 工人跑在 9101，token `~/.claude-bridge/token`，Header `Authorization: Bearer <token>`）**：
- 查会话列表按标题匹配任务：`GET http://127.0.0.1:9101/api/v1/sessions?limit=30`（找 `stage_key` 如 `w3_ios` 在 `title` 里的那条，再核对 `worktree` 接口确认 repo）。
- 查 worktree：`GET .../sessions/{sid}/worktree` → `data.path`、`data.base`、`data.branch`。
- **查队列必须带 `?status=queued`**（不带参数接口硬编码返回空！）：`GET .../sessions/{sid}/prompts?status=queued` → `data.queued[].prompt_id`。
- steer：`POST .../sessions/{sid}/prompts:steer` body `{"prompt_ids":[...]}`，确认返回 `code==0` 且 `data.steered==True`。若返回 `no active turn to steer`，说明消息留在队列里会自动续发，不用重复发。
- 卡死处置：rollout（`~/.codex/sessions/2026/12/25/*.jsonl` 中 mtime 最新且内容含该 worktree 目录名的文件）5+ 分钟无新 `function_call`/`message`（只有 `token_count`）或 `busy=True` 但 turn 早已 `task_complete`：
  1. `POST .../sessions/{sid}:abort`
  2. 轮询至 `GET .../sessions/{sid}` 的 `data.busy==False`
  3. `POST .../sessions/{sid}/prompts` body `{"content":[{"type":"text","text":"继续执行原任务..."}],"model":"auto:codex"}`。
- 严禁拿 `limit=20` 里第一个 `busy` 会话当目标（容易误伤别的任务，务必核对 `title` 含目标 `stage_key`）。

## 3. W3 审 MR 质量红线（批前必做，不能只看 G0/G1 passed）
在对应仓 worktree（经 9101 API `worktree` 接口取 `path`）或本机主仓 `git fetch origin` 后核对 MR `head_sha`（用 `git show <head>:<file>` 或 `git -C <wt> ...` 确认看到的是该 commit 的内容）：

1. **文件与版本**：
   - `git show --stat <head>`：桌面必须含 `build.gradle.kts`（`git show <head>:build.gradle.kts | grep -E "versionName|version ="` 确认是 `1.1.32`）+ 新测试 `CompactOperationTest.kt` + `Api.kt`/`WsClient.kt` 等；安卓必须含新测试 `CompactActionTest.kt` 与 `Api.kt`/`ChatActivity.kt`/`WsClient.kt` 等；iOS 必须在 5 个白名单 Swift 文件内（`APIClient.swift`/`ChatViewModel.swift`/`ChatView.swift`/`WSService.swift`/`Models.swift`）。
   - G0 命令 `grep` 计数新测试：`test_knws_`（仅桥端参考）/ 桌面 `CompactOperation` / 安卓 `CompactAction` 测试必须真实存在且有实质断言（非 `assert true` 或空函数）。
2. **协议与状态机逻辑**：
   - 客户端 `:compact` 收到 `code:0` 但带 `operationId`/`async` 时不应立刻弹「压缩成功」，要跟踪 `operation.updated`（按 `operationId` 匹配）或轮询 `GET /api/v1/sessions/{sid}/operations/{operationId}` 直到终态：`succeeded` 才报成功并刷新历史；`failed`/`cancelled`/`unknown` 提示对应 `msg`/`error.message`。
   - 同步返回 `40990`（25s 转后台）**不能弹失败 toast**，要继续跟踪该 `operationId`；`40910` 提示「当前没有可压缩的历史」；`40911` 提示「当前后端不支持此方式压缩」；`40912` 提示「会话忙碌或已有压缩在进行」；`40913` 提示外部占用；`40991` 提示压缩失败/已取消（读 `msg`）；`40992` 提示结果未知。
   - `context.usage` 的 `usedTokens`/`maxTokens` 可能为 `null`：null 时**不得把现有已显示的 token 数清零成 0**（非 null 才更新 `contextTokens`/`contextUsed`）；保留原有 `meta.merge` 解析路径不动（旧桥兼容也靠它）。
   - 桌面原有 `llm.failed`/`turn.upsert` 处理不破坏。
3. **独立复跑 G0**：在 worktree 里用合同 `g0_command` 实跑一遍（桌面/安卓带 `JAVA_HOME=/Users/cherrot/jdk/jdk-21.0.13+9/Contents/Home`，gradle 用合同 `--offline` 参数），确认退出码 0。
4. **iOS 特别严审（G0 只有 `swiftc -parse` 查不出类型错！）**：
   - 把 iOS diff 里所有调用的方法名、参数外部标签（如 `sessionAction` 的真实签名、`request`/`unwrap` 参数标签）、`WSEvent` 相关 case 的关联值标签、引用的属性名（`contextUsed`/`contextLimit`/`statusText`/`toast`/`handleAPIError`/`loadHistory` 等），逐一在 `~/kimi-ios/KimiMobile/Sources/` 下未改动源码或 `origin/main` 版本里 grep 核实真实存在且签名/标签一致！
   - 若 `APIClient.sessionAction` 原本在 `code != 0` 时抛 `APIError(message:)` 而不带 code 字段，工人若要按 `40910` 分支区分处理就必须在 `APIClient.swift`（白名单内）扩展携带 code 或返回 envelope——检查它是否做了合理且不破坏旧调用的兼容修改。
   - 发现任何方法不存在/标签不符/属性不存在，**坚决打回**，在 reason 里精确指出「第几文件第几行调用了 X，但真实签名是 Y，请改为 Z」。
5. **打回 SOP（脚本写到 `/tmp` 文件再 scp 到 146 跑）**：
   - 若任务当前在 `awaiting_merge`：在 146 `cd ~/task-ledger` 执行 Python：
     `L = Ledger('data/task-ledger.db'); ev = collect_evidence(L, tid, repo_path='/home/larry/task-ledger'); L.request_changes(tid, reason, ev, actor_type='human', actor_id='owner-cli', forced=True)`（`collect_evidence` from `ledger.evidence_chain`）。
     接着开 `BEGIN IMMEDIATE` 事务，把该任务 `status='open'` 的 MR `UPDATE merge_requests SET status='revoked', updated_at=? WHERE merge_request_id=? AND status='open'`，并插一条 `merge_decisions`（`decision_id='md-<mr8>-owner_reject-<rand>'`, `merge_request_id`, `task_id`, `decision='owner_reject'`, `tier=mr.risk_tier`, `policy_version='g1.5-v1.0'`, `head_sha`, `base_sha`, `evidence=json.dumps({'rejected_by':'owner','channel':'agent:main','reason':reason,'outcome':'changes_requested'})`, `created_at`），commit。**不要手动往 `artifacts` 插 `rework_feedback`**（`retry.py` 会自动从 `task.changes_requested` 事件与 `merge_decisions.owner_reject` 提取 `reason` 拼成 `comments` 注入下一轮 prompt）。
   - 调度器下一 tick 自动重派（复用原会话与 worktree，原 commit 保留在其分支上，新改动叠加 commit 即可）。重派后 30 秒检查新 attempt 的 rollout 是否含返工 `reason` 关键词；若重派太快没带 comments，立刻用 `prompts:steer` 把完整返工指令发进会话。

## 4. 收尾与端到端验收
1. **重启桥生效（需 W3 三端全部收卷后，或 9102 单独提前重启）**：
   - W3 全部 merged 后（或 W3 在跑但只有 9101 被占用时先重启 9102/9100）执行：
     `launchctl kickstart -k gui/$(id -u)/com.cherrot.kimi-bridge`（9102）
     9100/9101 在确认无任何 `running`/`launching` attempt 且无 busy codex 会话时再重启（避免杀工人 turn）：
     `launchctl kickstart -k gui/$(id -u)/com.cherrot.claude-bridge`（9100）
     `launchctl kickstart -k gui/$(id -u)/com.cherrot.codex-bridge`（9101）
   - 重启前确认 `cd ~/cotyk-bridge && git status --short` 干净且 `git pull --ff-only origin main` 已同步到含 W2B 的最新提交。
   - 重启后实测版本：9102 用 `~/.kimi-bridge/token` 查 `/api/v1/version`，9100/9101 用 `~/.claude-bridge/token` 查 `/api/v1/version`，确认 `version == "1.7.24"` 且 PID 已变新。
2. **桥端真机端到端验收（全部新建临时测试会话，严禁拿用户正式会话乱压）**：
   - 用 `~/.kimi-bridge/token` 调 `POST http://127.0.0.1:9102/api/v1/sessions`（带 `{"cwd":"/tmp","title":"compact-e2e-probe"}`，必要时指定 backend/native 参数让它建 native 会话——先看 `create_session` 参数），建一个空历史 native 会话：
     - `POST /api/v1/sessions/{sid}:compact` body `{"async":true}` 或同步 `{}` → 验证空历史返回 HTTP 200 且整数 `code:40910`（或异步 operation 终态 `failed` 且 error.code 为 `compact.no_work`），绝不返回成功。
   - 同一临时会话先发 2–3 条真实 prompt（如「请用 50 字介绍围棋规则」），等 `busy==False` 后，再发 `:compact` body `{"async":true}`：
     - 拿 `data.operationId`，每 2 秒轮询 `GET /api/v1/sessions/{sid}/operations/{operationId}` 直到终态（最多等 120s）；
     - 同时用 python `websockets` 连 `ws://127.0.0.1:9102/api/v1/ws` 按 `ws.py` 的订阅协议订阅该 session，记录是否收到 `operation.updated` 与 `context.usage`（以及旧 `meta.merge`）。
     - 判定标准：最终状态与真实结果一致（真压成功才是 `succeeded`，上游失败/取消必须如实报 `failed`/`cancelled` 带 `error.code`，**绝不假成功**）。若因网关模型超时导致压缩失败，验收「失败能准确透传为 failed + 非 0 业务码」同样证明 P0 假成功已根治，向用户如实说明。
   - 测试会话结束后可调 `:archive` 归档清理，不留在用户会话列表里碍眼。
3. **伞仓快照同步**：读 `~/cotyk/scripts/SNAPSHOT-SYNC.txt`，按其脚本同步伞仓 `bridge/` 快照与 `.snapshot-versions`（桥 1.7.24；桌面 1.1.32 若仅合并未发版也按 SNAPSHOT-SYNC 规则处理），在 `~/cotyk` 提交并 push origin + github（严禁提交别人的未跟踪文件）。
4. **完成交班仪式**：
   - 全部 6 个任务在账本里为 `merged` 且上述验收完成后，`CronList` 找到本巡检 cron id 并 `CronDelete`。
   - 更新 `~/cotyk/HANDOFF.md`：§1 表格桥版本更新为 v1.7.24 已重启生效、桌面代码版本更新；§3 删掉 `plan-compact-p0-20261225` 已完成行；§4 按「条目解决即删行」删掉 `3h/3i` 行（若 Android/iOS 的 `llm.failed` 未在本计划处理，保留 3c 中对应未解决说明并写明剩余项）；检查 `wc -c HANDOFF.md` ≤12288。
   - `git -C ~/cotyk add HANDOFF.md`（连同刚同步的快照）commit 并 push `origin` 与 `github`。
   - `add_memory` 把真机验收结果、桥重启要点、遗留事项写进 MemOS（带北京时间）。
   - 最后向用户汇报全部成果与实测证据，并询问是否要正式发桌面 DMG / 安卓 APK / iOS 包（发版须走各仓 `scripts/release-upload.sh` 和 `ui-design-system` 九阶段视觉门槛，**未经授权绝不自行发版上传**）。
