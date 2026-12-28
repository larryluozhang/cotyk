# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-28 08:35 北京时间。
> 分工：**HANDOFF.md = 现在** ｜ **MemOS = 经验/方法论** ｜ **task-ledger 账本 = 待办** ｜ **git log = 过去**。
> 每节都带「核验命令」——数字会旧，命令不会；新对话必须先跑一遍再信本文件。

## 0. 入场仪式（新对话第一件事）

1. 读本文件全文。
2. 跑下面核验命令，把输出与本文件不一致处当场改回本文件（或告诉用户）。
   ```bash
   ssh 146 "cat ~/task-ledger/VERSION"
   ssh 146 "sqlite3 ~/task-ledger/data/task-ledger.db \"SELECT substr(task_id,1,8),substr(title,1,40),status FROM tasks WHERE status NOT IN ('merged','cancelled','superseded');\""
   for d in cotyk-desktop cotyk-android cotyk-ios cotyk-bridge; do git -C ~/$d log --oneline -1; done
   cat ~/cotyk/.snapshot-versions
   ```
3. 需要「经验」才搜 MemOS（`search_memory`），搜不到不等于没发生过（见 §8）。

## 1. 这是什么

COTYK = **服务端 + 桥 + 客户端** 三件套，全部归 `larryluozhang`。伞仓 `~/cotyk`（GitHub `larryluozhang/cotyk`）收客户端源码 + 服务端快照。

| 组件 | 独立开发仓 | 本机位置 | 部署机 | 当前版本 |
|---|---|---|---|---|
| 服务端 task-ledger | `larryluozhang/task-ledger`；中心仓 `task-ledger-scrubbed.git` | `~/task-ledger` | **146**（:9300） | **v0.12.29**（`c0a7a31` 已部署重启生效；bridge-proxy 放行 `/api/v1/files` POST multipart 20MB 与 GET 二进制透传；`bridge_runtime` 只读探测入库、Mac 不自动升级） |
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（:9100/9101/9102） | 9102 **v1.7.40**（PID 53125）；9100/9101 v1.7.34；146 v1.7.21；零刻 v1.7.7 | main **`a0c3ca5`（v1.7.40）** origin/github 已同步：B1 旧SDK会话误归一502修复、B2 9102 CPU优化、B3 WS设备token握手鉴权+二维码补`pairing_id` |
| 桌面端 | `larryluozhang/cotyk-desktop`；中心仓 `cotyk-desktop.git` | `~/cotyk-desktop` | 装机 | **v1.1.35**（`a060451`，DMG+MSI 已发；菜单组改 COTYK、日志锁目录迁 `~/.cotyk`） |
| Android | `larryluozhang/cotyk-android`（私有）；中心仓 `cotyk-android.git` | `~/cotyk-android` | 手机 | 线上 **v1.1.42(85)**（`ba431b6`，APK 发伞仓 `app-latest` release）；已 merged 未发版：`fc8f040`（`a5b82314`）列表刷新保留慢主机会话 |
| iOS | `larryluozhang/cotyk-ios`（私有）；中心仓 `cotyk-ios.git` | `~/cotyk-ios` | iPhone | **1.1.10(23)** 代码已改（`93d3bd8` 已推 origin/github；未发版未装机，本机无 Xcode 未跑 xcodebuild） |
| 伞仓快照 | `larryluozhang/cotyk` | `~/cotyk` | — | ledger **v0.12.29** / bridge **1.7.40** / cotyk-desktop **1.1.35** / cotyk-android **1.1.42(85)** / cotyk-ios **1.1.10** |

**本机 Kimi Code CLI**：`~/.kimi-code/bin/kimi` 与 `:58627` 原生服务均已升至 **2.11.0**（2.9.0 备份 `kimi.bak-toptype-2.9.0`）。

**本地目录已改名（2026-12-28）**：真目录 `~/cotyk-android`、`~/cotyk-desktop`、`~/cotyk-ios`；旧名 `~/kimi-mobile-app`、`~/kimi-desktop`、`~/kimi-ios` 为指向新目录的软链，服务端引用（`resource_registry.json`、`dispatch_nl.py`、桥 worktree）经软链兼容。iOS 版本真源 `project.yml`（已对齐 1.1.10(23)）。

## 2. 架构一句话

- **task-ledger**：SQLite 账本 + 调度器（`task-ledger-scheduler.service`，`-family` 独立 realm）+ inbox API（:9300）+ g15 评审 worker。
- **cotyk-bridge**：统一包装各机 CLI（kimi/claude/codex）为 HTTP/WS API；E1 worktree 闭环（分支 `bridge/<wsid>`，`worktree:close` 拒拆 dirty/未汇流提交），worktree 在 `~/.kimi-bridge/worktrees/`。
- **客户端**：Android / macOS Compose / iOS SwiftUI（独立仓开发，伞仓只读快照）。

## 3. 此刻在途（账本）

- **网关 unwalled-api v1.4.5** 已在 146 上线（healthy）；profile 16 未改。回滚：compose 指回 `:1.4.4` 后 `up -d`。
- **`plan-driver-core`/`plan-driver-ext-clients` 全 merged**；12-07/08 旧 draft 6 条仍在。当前 running 2 条：
- **`84982018`**（A2 安卓配对直连+代理兜底，`codex@mac`，计划 `plan-android-direct-bridge-link-20261228`）：首轮 G0/G1 后主控审查发现 3 个逻辑 bug（Api.kt 回退代理重复执行、multipart 白名单路径核对、markDirectUnavailable 冷却未接入），owner 批准撤销旧 MR `200a053b` 打回返工；**attempt 2 运行中**（白名单已补 CotykApp.kt/PairingManager.kt/activity_settings.xml）。
- **`ea284226`**（FIX-ANDROID-TABLE-RENDER 修复聊天气泡表格挤压与退化 markdown，`codex@mac`，计划 `plan-fix-android-table-render-20261228`）：修 `MessageAdapter.kt`（根因：异步渲染占位塞原文+tag 不匹配丢弃回填；holder 复用宽度残留 wrap_content↔MATCH_PARENT 错配）。
- **审批机制**：owner 2026-12-28 06:35 授权主控（`agent:main`）经 `POST :9300/api/v1/approve`（`kind=g15_approval, delegated_by=owner`）代做二审（批2）；一审（open MR）仍由 owner 点或按当次授权。主对话=总控与路由，不写业务代码（改代码派子代理或入账本任务）；巡查 cron `01MAWTPPRX599D4TT62NZTPNJ7`（`13,43 * * * *`）。
- **授权边界**：严禁擅改 harness/模型/网关/打回/重派；桥 9100/9101 重启前先查 busy 并经 owner 确认。

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 0c | **G0「假红」**：`_ssh_exec` 超时/INTERNALERROR 判 environment 却计失败；`1831755f` g0 指全量 pytest | 未修 | `ledger/gates.py:_ssh_exec`、`_g0` |
| 1d | **模型标识**：剩 `check_model_allowed` 裸名/前缀错位、claude/codex `POST /sessions` 忽略 `metadata.model`（4xx 透传、安卓 502 已修） | 部分修复 | 桥 `model_pool_cache.py`/`drivers` |
| 1 | 桌面端新建会话误落到「调度任务区」（请求带 `__agent_dispatch__`） | 未修 | `~/cotyk-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID` |
| 配对 | 桥 `pairing/start` 默认 `intended_role="viewer"`（桌面 `startPairing` 传 `{}`），手机只得只读；本次用 `/tmp/make_bridge_pair_qr.py` 生成 `operator` 码绕过 | 后续修桌面默认 `operator`（桌面配对码生成入口未改） | 桥 pairing；`~/cotyk-desktop` |
| 表格 | 安卓聊天气泡表格挤压/退化原文根因已查明（详见 §3），任务 `ea284226` 在修 | 修复中 | 安卓 `MessageAdapter.kt` |
| 绑定 | 手机配对后绑定入口只支持粘贴 JSON 文本，不调相机扫码（标题写扫码/配对码） | 未修 | 安卓绑定页 |
| 发版 | **1.1.43(86)**：A2（`84982018`）+ 表格修复（`ea284226`）+ 列表刷新保留会话 `fc8f040` 一起发 | 未发版，须 owner 批准 | `scripts/release-upload.sh` |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
| 3e | 账本 `BridgeClient.send_prompt` 未传合同 `model` 给桥（resume 丢模型） | 待修 | `task-ledger/ledger/bridge_client.py:73` |
| 3c | 桥重启致孤儿 turn 静默中断：**Android `WsClient.kt` 未处理 `llm.failed`**，桥启动扫孤儿 turn 补发事件未做 | 待修 | `bridge/kimi_sdk_backend.py`；安卓 `WsClient.kt` |
| 3j | **146 桥未升**：146 `/mnt/存储/cotyk-bridge` 三服务仍 v1.7.21；iOS 源码已改未装机 | 待 146 升级窗口 | 146 `/mnt/存储/cotyk-bridge` |
| 6 | 146 `cotyk-bridge-t-{key,idem}-heartbeat.service` + 本机 `ai.cotyk.*` 两枚（`/tmp` 测试残留，脚本已不在） | 待确认后清理 | `systemctl --user disable --now`；`launchctl bootout` |
| 7b | **9100/9101 尚未运行 v1.7.40**（当前 v1.7.34） | 非紧急，重启前查 busy 并经 owner 确认 | `launchctl kickstart -k gui/$(id -u)/com.cherrot.claude-bridge`（9101 同理 codex） |

## 5. 工作规矩（must-know）

- **派工**：`ssh 146 "cd ~/task-ledger && python3 scripts/dispatch_nl.py '一句话'"`（`--host --backend --title --dry-run --deps`）。派前查同仓在途，**并行上限 2**，依赖用 `--deps`；新 worktree 无 `local.properties` 时 G0 需带 `ANDROID_HOME`。
- **服务端变更纪律**（改 task-ledger/桥必做）：① 升 `VERSION`+`CHANGELOG.md`；② `git push origin main`（须带 `-o cotyk-allow-main=<理由>` 或 `-o cotyk-merge-gate`），GitHub 只从 mac 推；③ 146 `git pull`+重启 systemd --user 服务；④ 伞仓快照。
- **发版（客户端）**：必走 `scripts/release-upload.sh`（本地版本须严格大于远端 latest）；三处版本号齐跳；UI 改动先读 `ui-design-system` skill（九阶段清单是发版门槛）。
- **修复写完不重启服务 ≠ 生效**；版本号/哈希必须实测回读。
- **产品化意识**：默认代码路径必须通用，严禁写死网关地址/别名（如 `auto:146codex`）/促销时段/本机绝对路径；环境差异走显式配置+能力协商+清晰报错。
- **不可擅改铁律（凌驾一切）**：未经 owner 当次明确许可，严禁改 harness/模型/网关配置或回退链（排障只读）、严禁改门禁或重派烧 token；遇阻塞「只读排查→报方案与成本→等许可→执行→回读」（详见 `~/AGENTS.md` §0）。
- **文件字段分工**：交接文档=现在，memos=经验，账本=待办，git=过去。

## 6. 交班仪式（会话结束前）

1. 改了 §1-§4 任何事实（版本、在途、问题状态）→ 当场改本文件。
2. **条目解决即删行**：§3/§4 已修条目删掉或改状态，**不要留历史**——历史归 git log 与账本。
3. 有新教训/方法论 → `add_memory` 进 MemOS，带日期+北京时间+路径/命令/验证；通用工具知识只进 MemOS/全局 AGENTS.md，**不进本文件**。
4. 有新的待办 → 进账本（或先写 §4 表）。
5. 未提交/未推送的改动在 §4 写明（仓 + 分支 + 一句话），别只留在对话里。
6. 本文件 `git -C ~/cotyk add HANDOFF.md && git commit`（仅此文件；可顺手带快照改动，别提交别人的未跟踪文件）。

## 7. 常见陷阱（只写 cotyk 专属、反复踩的）

- **重启 `com.cherrot.kimi-web`（58627）= 重启当前主控会话宿主**：须延时后台执行（别在工具中途杀自己进程），重启后实测 `/api/v1/meta` 的 `server_version` 与 PID。
- 合同 `gates` 必须数组 `["G0","G1"]`；解除 blocked 用 `transition_task` 后 commit 并清 `blocked_reason`。
- **网关（unwalled-api 等）配置未经 owner 明示许可不得改动**（owner 2026-12-26 明确指示）。
- 零刻打 MSI 用 `C:\gradle-8.14.4\bin\gradle.bat packageMsi --no-daemon`（源码 `git archive` 解净目录、删 `gradle.properties` 的 `java.home`/`systemProp.http*`、wrapper 用本地 zip 或 `C:\gradle-8.14.4`）。**ClashX(7890) 上传 80MB 二进制会卡死**：`release-upload.sh` 去代理直连；若 `release-assets` 直连 reset，加重试包装器。
- 桥查队列必须带 `?status=queued`；重启 `kimi-web` 或 9101 前先看在跑任务。

- 登 146 用 `ssh 146`；**`deck` 指 Steam Deck**（`daiker` 192.168.2.130 / `deck` 100.98.174.38）。
- 客户端与桥的「worktree」是两套：Kimi Code 自带 `~/.kimi-code/worktrees/`（会话级）；桥的 `$CLAUDE_BRIDGE_WORKTREE_DIR/worktrees/<wsid>`（任务级，分支 `bridge/<wsid>`）。
- **合同严禁写 `push origin main`**。交付留 `bridge/<wsid>`；中央仓 `pre-receive` 只认 `-o cotyk-merge-gate` 或 `-o cotyk-allow-main=<理由>`（须开 `receive.advertisePushOptions=true`）。
- 伞仓 `ledger/` `bridge/` 是只读快照，别直接改；改独立仓再重新同步（`scripts/SNAPSHOT-SYNC.txt`）。

---

**什么不该放进本文件**：全局工具知识（MemOS、kimi-code hook、/tmp 环境坑、服务地址与 token 路径）、已完成历史、大段 methodology——放 MemOS 或全局 AGENTS.md。本文件上限：≤150 行、≤12KB（超限 hook 会按「先保头」§0/§1/§3/§4 截断）。
