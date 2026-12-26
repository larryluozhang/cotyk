# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-27 01:00 北京时间。
> 分工：**HANDOFF.md = 现在** ｜ **MemOS = 经验/方法论** ｜ **task-ledger 账本 = 待办** ｜ **git log = 过去**。
> 每节都带「核验命令」——数字会旧，命令不会；新对话必须先跑一遍再信本文件。

## 0. 入场仪式（新对话第一件事）

1. 读本文件全文。
2. 跑下面核验命令，把输出与本文件不一致处当场改回本文件（或告诉用户）。
   ```bash
   ssh 146 "cat ~/task-ledger/VERSION"                     # ⑤ 服务端版本
   ssh 146 "sqlite3 ~/task-ledger/data/task-ledger.db \"SELECT substr(task_id,1,8),substr(title,1,40),status FROM tasks WHERE status NOT IN ('merged','cancelled','superseded');\""   # ③ 在途任务
   for d in kimi-desktop kimi-mobile-app cotyk-bridge; do echo "== $d"; git -C ~/$d log --oneline -1; git -C ~/$d status --short|head -3; done   # ② 本机 HEAD
   cat ~/cotyk/.snapshot-versions; ls ~/Library/LaunchAgents | grep -iE "cotyk|kimi|bridge"   # ④⑤
   ```
3. 需要「经验」才搜 MemOS（`search_memory`），搜不到不等于没发生过（见 §8）。

## 1. 这是什么

COTYK = **服务端 + 桥 + 客户端** 三件套，全部归 `larryluozhang`。伞仓 `~/cotyk`（GitHub `larryluozhang/cotyk`）收客户端源码 + 服务端快照。

| 组件 | 独立开发仓 | 本机位置 | 部署机 | 当前版本 |
|---|---|---|---|---|
| 服务端 task-ledger | `larryluozhang/task-ledger`（私有） | `~/task-ledger`（本地工作副本） | **146**（Tailscale `ssh 146`，:9300 admin） | **v0.12.25**（`3cd8f7d`，已部署 146 并重启 scheduler/inbox） |
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（:9100/9101/9102） | 本机 9101(codex) 已运行 **v1.7.27**；9100/9102 运行 v1.7.25；146 v1.7.21；零刻 v1.7.7 | main **v1.7.27**（`6607a3d`） |
| 客户端 桌面（macOS / Windows） | `~/kimi-desktop`（origin=100.111.255.71 `~/git-repos/kimi-mobile-macos.git`） | `~/kimi-desktop`（MSI 在零刻打包） | 用户 Mac / Windows 装机 | **v1.1.33**（`b2cf186`，DMG/MSI 已发 `app-latest` 且 sha256 回读通过，main 已推） |
| 客户端 Android | `larryluozhang/kimi-mobile-android`（私有，remote `github`） | `~/kimi-mobile-app` | 手机 | **v1.1.38(81)**（`3af5b1e` + tmpdir 修复，APK 已发 `app-latest` 且 sha256 实测一致，main 已推） |
| 伞仓快照 | `larryluozhang/cotyk` | `~/cotyk` | — | 见 `.snapshot-versions`（ledger **v0.12.25** / bridge **1.7.27** / macos **1.1.33** / android **1.1.38(81)**） |

**本机 Kimi Code CLI**：`~/.kimi-code/bin/kimi` 与 `:58627` 原生服务均已升至 **2.11.0**（17:30 经 launchd `com.cherrot.kimi-web` 重启生效；2.9.0 备份 `kimi.bak-toptype-2.9.0`）。

**其他仓索引**：正源 `~/kimi-desktop`、`~/kimi-mobile-app`、`~/kimi-ios`、`~/cotyk-bridge`；服务端部署正源在 **146** `~/task-ledger`；联邦目录 `~/cotyk-registry`（:9400）。伞仓 `macos|android|ios` 仅只读快照。

## 2. 架构一句话

- **task-ledger**：SQLite 账本 + 调度器（`task-ledger-scheduler.service`，`-family` 独立 realm）+ inbox API（:9300）+ g15 评审 worker。
- **cotyk-bridge**：统一包装各机 CLI（kimi/claude/codex）为 HTTP/WS API；E1 worktree 闭环（分支 `bridge/<wsid>`，`worktree:close` 拒拆 dirty/未汇流提交），worktree 在 `~/.kimi-bridge/worktrees/`。
- **客户端**：Android / macOS Compose / iOS SwiftUI（独立仓开发，伞仓只读快照）。

## 3. 此刻在途（账本）

- **`plan-driver-core-20261226`**：W1-A merged；W2-A(`9a9ad4bd`) Attempt #9 在原会话 `01a2b281` 返工交付新 **MR `f4bb26c0`**（head `429348a`，v1.7.29，G0/G1 passed），任务 `awaiting_merge`。**二审亲验发现新缺陷（§4-1f），未代批、未打回，等 owner 裁决**（合同预算上限已为 12，当前非 stale attempts=9）。W2-B(`47fa76e1`) `pending`（`codex`，依赖 W2-A）。
- **网关 unwalled-api**：**v1.4.5**（`5014034` 合 `che` `3351d15` 已推 origin）已构建本地镜像并在 146 compose 上线（healthy）——修 keepalive 预提交后上游超时不 failover；**profile 16 配置未改**。回滚：`docker-compose.yml` 指回 `:1.4.4`（备份 `docker-compose.yml.bak-1.4.5-a1-*`）后 `docker compose up -d`。
- **`plan-driver-ext-clients-20261226` 4 任务全为 `draft`**：计划一 merged → 0 running 重启三桥冒烟通过 → `start_plan`（须 owner 确认）。客户端不发版，iOS 不动。
- **二审授权边界**：仅限对已交付 MR 亲验后批/报，**严禁**借此重派 blocked/failed、改合同 `backend/model/max_attempts` 或换 harness。

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 0c | **G0「假红」**：`_ssh_exec` 超时/INTERNALERROR 判 environment 却计失败；`1831755f` g0 指全量 pytest | 未修 | `ledger/gates.py:_ssh_exec`、`_g0` |
| 1f | **W2-A 新 MR `f4bb26c0`（`429348a`，v1.7.29，未合 main）亲验缺陷（未批）**：旧 3+1 处已基本修好（kimi-bridge 261 存量 meta 0 串台、native compact 已回 OperationManager），但新发现：① **假成功信封**：`api_sessions._turn_result`（`api_sessions.py:393`）只读 `resp.content` 漏读 Starlette `JSONResponse.body`，实测模型池拒绝时 `send_prompt` 回 HTTP 400 但 body `{"code":0,"msg":"ok","data":{}}`（`adopt_legacy` 50001 同病；`_compat.result_from_response` 是对的却没复用）；② **SDK 会话错绑 kimi-native**：显式传 `driver:"kimi-native"` 且带 `dispatch_id` 或 `worktree=True` 时，`api_sessions.py:770` 提前以 `allow_native=True` 定 `create_driver_id`，随后跳过原生走 SDK 建会话却冻结绑成 `kimi-native`（834 行 `allow_native=False` 被绕过）；③ 未注册的 `body["driver"]` 未按规格书 §2.3 返回 400 `code=40001` 而是静默回落默认；④ Claude/Codex `steer` 传了 `queued_hint=True` 改变非 kimi 排队语义 | **未批、未打回，等 owner 裁决**（若再返工无需改合同，`max_attempts`/`max_dispatches` 已为 12，剩 3 次额度；复用会话 `01a2b281`） | MR `f4bb26c0`；`bridge/api_sessions.py:764,770,834,393`、`bridge/driver_router.py:195` |
| 1d | **所有 harness 新建 502 / 模型标识不通**：`check_model_allowed` 裸名/前缀错位、claude/codex `POST /sessions` 忽略 `metadata.model`、bridge-proxy 把 400 改 502、安卓裸名猜测写死 | 未修（红线：校验层精确匹配；model_id→CLI 原生名由各 Driver 解析，不在 `api_sessions` 加 `backend.is_kimi()`） | 桥 `model_pool_cache.py`/`drivers`；账本 `bridge_tokens_api.py`；安卓 `SessionsActivity.kt` |
| 1 | 桌面端新建会话误落到「调度任务区」（请求带 `__agent_dispatch__`） | 未修 | `~/kimi-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID` |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
| 3e | 账本 `BridgeClient.send_prompt` 未传合同 `model` 给桥（resume 丢模型） | 待修 | `task-ledger/ledger/bridge_client.py:73` |
| 3c | 桥重启致孤儿 turn 静默中断：**Android `WsClient.kt` 未处理 `llm.failed`**，桥启动扫孤儿 turn 补发事件未做 | 待修 | `bridge/kimi_sdk_backend.py`；安卓 `WsClient.kt` |
| 1e | Mac 自更新写死 `Kimi Mobile` 致启动失败：已修并推 `main` `e5b2554`（本机已 1.1.33） | **owner 定暂不发版**；旧版拉起失败手动重开 | `kimi-desktop/.../AppUpdater.kt` |
| 3j | **146 桥未升 compact 修复**：本机三桥已 v1.7.25；146 `/mnt/存储/cotyk-bridge` 三服务仍 v1.7.21；iOS 不动 | 待 146 升级窗口 | 146 `/mnt/存储/cotyk-bridge` |
| 6 | 146 `cotyk-bridge-t-{key,idem}-heartbeat.service` + 本机 `ai.cotyk.*` 两枚（`/tmp` 测试残留，脚本已不在） | 待确认后清理 | `systemctl --user disable --now`；`launchctl bootout` |

## 5. 工作规矩（must-know）

- **派工**：`ssh 146 "cd ~/task-ledger && python3 scripts/dispatch_nl.py '一句话'"`（`--host --backend --title --dry-run --deps`）。派前查同仓在途，**并行上限 2**，有依赖必须 `--deps`。
- **服务端变更纪律**（改 task-ledger / cotyk-bridge 必做）：① 升 `VERSION` + `CHANGELOG.md`；② `git push origin main`（146 中央仓=部署源，须带 `-o cotyk-allow-main=<理由>` 或 `-o cotyk-merge-gate`），**GitHub 只能从 mac 推**；③ 146 `git pull` + **重启 systemd --user 服务**；④ 伞仓快照 + `.snapshot-versions`。
- **发版（客户端）**：必走 `scripts/release-upload.sh`（本地版本须严格大于远端 latest）；三处版本号齐跳；UI 改动先读 `ui-design-system` skill（§10 九阶段清单是发版门槛）。
- **修复写完不重启服务 ≠ 生效**；版本号/哈希必须实测回读。
- **产品化意识**：默认代码路径必须通用，严禁写死个人网关地址、别名（如 `auto:146codex`）、促销时段、本机绝对路径；环境差异走显式配置+能力协商+清晰报错。
- **不可擅改铁律（owner 12-26 立，凌驾一切）**：严禁未经人类当次确定性许可改 harness/backend、模型、网关配置/回退链（排障只读）；严禁私改合同门禁/语义或为跑通而反复重派烧 token；遇阻塞「只读排查→报方案与成本→停下等许可→执行→回读」。模糊授权（如代审二审）绝不外推为可换 harness/改网关；cron/子代理同受此约束（详见 `~/AGENTS.md` §0）。
- **文件字段分工**：交接文档=现在，memos=经验，账本=待办，git=过去。

## 6. 交班仪式（会话结束前）

1. 改了 §1-§4 任何事实（版本、在途、问题状态）→ 当场改本文件。
2. **条目解决即删行**：§3/§4 已完成/已修的条目直接从表里删掉或改状态，**不要留历史**——历史归 git log 和账本，不归本文件。
3. 有新教训/方法论 → `add_memory` 进 MemOS，带日期 +「北京时间」+ 路径/命令/验证；通用工具知识只进 MemOS 或全局 AGENTS.md，**不进本文件**。
4. 有新的待办 → 进账本（或先写 §4 表）。
5. 未提交/未推送的改动在 §4 写明（仓 + 分支 + 一句话），别只留在对话里。
6. 本文件 `git -C ~/cotyk add HANDOFF.md && git commit`（仅此文件，顺手带上快照改动一起提交可以，但别提交别人的未跟踪文件）。

## 7. 常见陷阱（只写 cotyk 专属、反复踩的）

- **重启 `com.cherrot.kimi-web`（58627）= 重启当前主控会话宿主**：须延时后台执行（别在工具中途杀自己进程），重启后实测 `/api/v1/meta` 的 `server_version` 与 PID。
- 合同 `gates` 必须数组 `["G0","G1"]`；解除 blocked 用 `transition_task` 后 commit 并清 `blocked_reason`。
- **网关（unwalled-api 等）配置未经 owner 明示许可不得改动**（owner 2026-12-26 明确指示）。
- 零刻打 MSI 用 `C:\gradle-8.14.4\bin\gradle.bat packageMsi --no-daemon`；`release-upload.sh` 走代理需 `HTTPS_PROXY`+`https_proxy` 同带。
- 桥查队列必须带 `?status=queued`；重启 `kimi-web` 或 9101 前先看在跑任务。

- 登 146 一律 `ssh 146`；主机名 **`deck` 指 Steam Deck**（`ssh daiker` 192.168.2.130 / `ssh deck` 100.98.174.38），别混到 146。
- 客户端与桥的「worktree」是两套东西：Kimi Code 自带 `~/.kimi-code/worktrees/<encodeWorkDirKey(repo)>/`（会话级，managed）；桥的 `$CLAUDE_BRIDGE_WORKTREE_DIR/worktrees/<wsid>`（本机默认 `~/.claude-bridge/worktrees/<wsid>`，任务级，分支 `bridge/<wsid>`）。
- **合同严禁写 `push origin main`**（绕过全部门禁直推）。交付留 `bridge/<wsid>` 分支；中央仓 `pre-receive` 只认 push option `-o cotyk-merge-gate`（merge_gate）或 `-o cotyk-allow-main=<理由>`（人工，**钩子不继承客户端环境变量**，两仓须 `receive.advertisePushOptions=true`）。
- 伞仓 `ledger/` `bridge/` 是只读快照，别直接改；改独立仓再重新同步（脚本见 `scripts/SNAPSHOT-SYNC.txt`）。

---

**什么不该放进本文件**：全局工具知识（MemOS 查询/写入、kimi-code hook、/tmp 下的环境坑、服务地址与 token 路径）、已完成任务的历史、大段结论/methodology。这些放 MemOS 或全局 AGENTS.md。本文件上限：≤150 行、≤12KB（hook 超限会警告，并按「先保头」§0/§1/§3/§4 + 其余降级成目录的方式截断）。
