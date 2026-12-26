# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-26 07:02 北京时间。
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
| 服务端 task-ledger | `larryluozhang/task-ledger`（私有） | `~/task-ledger`（本地工作副本） | **146**（Tailscale `ssh 146`，:9300 admin） | **v0.12.24**（`57402e8`，已部署 146 并重启 inbox/scheduler；已删 `codex_zcode` 免费窗与 `free_window` 别名，仅留 ISO `run_at`；修 `run_mode` 落库与探针 `BatchMode=yes`） |
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（uvicorn :9100/9101/9102） | 本机 launchd 三服务（**v1.7.25** 均已重启生效）；146 `/mnt/存储/cotyk-bridge` 三服务（**v1.7.21**，尚未拉取 compact 修复）；零刻 `C:\Users\15689\cotyk-bridge`（v1.7.7） | 本机 **v1.7.25**（`072b362`）；146 仍 v1.7.21 |
| 客户端 桌面（macOS / Windows） | `~/kimi-desktop`（origin=100.111.255.71 `~/git-repos/kimi-mobile-macos.git`） | `~/kimi-desktop`（MSI 在零刻打包） | 用户 Mac / Windows 装机 | **v1.1.33**（`b2cf186`，DMG 与 MSI 均已发 `app-latest`，`latest.json` 回读 sha256 通过；远端源码 main 已推） |
| 客户端 Android | `larryluozhang/kimi-mobile-android`（私有，remote `github`） | `~/kimi-mobile-app` | 手机 | **v1.1.38(81)**（`3af5b1e` + 发版脚本 tmpdir 修复，APK 已发 `app-latest` 并实测下载 sha256 一致；远端源码 main 已推） |
| 伞仓快照 | `larryluozhang/cotyk` | `~/cotyk` | — | 见 `.snapshot-versions`（ledger **v0.12.24** / bridge **1.7.25** / macos **1.1.33** / android **1.1.38(81)**） |

**本机 Kimi Code CLI**：`~/.kimi-code/bin/kimi` 与 `:58627` 原生服务均已升至 **2.11.0**（17:30 经 launchd `com.cherrot.kimi-web` 重启生效；2.9.0 备份 `kimi.bak-toptype-2.9.0`）。

**其他仓索引**：正源 `~/kimi-desktop`、`~/kimi-mobile-app`、`~/kimi-ios`、`~/cotyk-bridge`；服务端部署正源在 **146** `~/task-ledger`；联邦目录 `~/cotyk-registry`（:9400）。伞仓 `macos|android|ios` 仅只读快照。

## 2. 架构一句话

- **task-ledger**：SQLite 账本 + 调度器（`task-ledger-scheduler.service`，`-family` 独立 realm）+ inbox API（:9300）+ g15 评审 worker。
- **cotyk-bridge**：统一包装各机 CLI（kimi/claude/codex）为 HTTP/WS API；E1 worktree 闭环（分支 `bridge/<wsid>`，`worktree:close` 拒拆 dirty/未汇流提交），worktree 在 `~/.kimi-bridge/worktrees/`。
- **客户端**：Android / macOS Compose / iOS SwiftUI（独立仓开发，伞仓只读快照）。

## 3. 此刻在途（账本）

- **多 Harness 接入已建两个 `manual` 计划，`awaiting_approval` 待 owner 审批启动（0 任务、inbox 可见）**：规格书 `cotyk-bridge/docs/20261226-driver-capability-extension-spec.md`（`0c4b258`）。
  1. `plan-driver-core-20261226`：W1-A（冻结 `session_meta.driver`+`driver_router`）→ W2-A（5 Driver 收编+写端点与 compact 切 `get_driver`）→ W2-B（`capabilities.py`+三态 `session.status`+新建绑 driver+读端点收口）。**先只启动这个**。
  2. `plan-driver-ext-clients-20261226`：W3-A（未知事件 SQLite 归档）→ W4-A（Native Extension+权限复核）桥内串行，跨仓并行 W5-Desktop / W5-Android（按能力控 `/compact` 等；**不 bump 不发版，iOS 不动**）。**须在计划一全 merged 且主控重启三桥冒烟通过后再启动**。
- **stale draft（12-07/08，先判关单或重派；compact 两条部分重叠）**：`8476531d`；`d87656c7`/`c8d2d61e`；`2f178437`；`abc7939d`；`bc4fbc70`。

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 0c | **G0 门禁「假红」是 blocked 最大来源**：G0 failed 686 次/59 单，2 单占 82%（`1831755f` 515、`07af196b` 50）。根因 `_ssh_exec` 600s 超时 rc=120 无输出 + pytest INTERNALERROR；均判 environment 却计入失败。`1831755f` 的 g0 指向 146 全量 `pytest tests/` | 未修（待定：超时是否算失败/是否限相关用例） | `ledger/gates.py:_ssh_exec`、`_g0` |
| 1d | **模型名口径不一致致桥/新建 502**：① catalog 存裸 `model_id` 对 `unwalled/` 前缀 allowed 集不命中；② Android 默认模型若存 `kimi-code/kimi-for-coding`：桥 `check_model_allowed` 精确匹配拒 400，账本 `bridge-proxy` 把上游 400 转 502，而 Android `SessionsActivity.kt:1464` 用 `substringAfter("/")` 裸名 `kimi-for-coding` 误判放行；且 `SettingsActivity.kt:332` 在已有值时藏「跟随 CLI 默认」首项。实测（12-26 Mi 5X）：直连 `mac:kimi` 且默认模型为空的手机新建正常，带该旧默认模型则必现 400/502 | 待修（根修：桥 canonical 归一 + 账本透传 4xx + Android 去裸名匹配并让「跟随 CLI 默认」常驻；临时绕过：默认模型选 `unwalled/kimi-for-coding`） | `bridge/model_pool_cache.py:check_model_allowed`、`task-ledger/ledger/bridge_tokens_api.py`（bridge-proxy 502 处）、`kimi-mobile-app` 的 `SessionsActivity.kt` / `SettingsActivity.kt` |
| 1 | 桌面端新建会话误落到「调度任务区」：客户端「新建到」停留在调度任务态，请求带 `__agent_dispatch__` | **代码未修**（12-17 会话 f47efd1a） | `~/kimi-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID` |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
| 3e | 账本 `BridgeClient.send_prompt` 未把合同 `model` 传给桥（仅校验额度，resume 时丢模型）；mac codex 周末/夜间曾盲发已下线 `auto:146codex` | 桥侧已修 v1.7.13 并重启 9101；**账本 `send_prompt` 丢 model 待修** | `task-ledger/ledger/bridge_client.py:73` |
| 3c | 桥重启致孤儿 turn 静默中断（重启后内存 busy 丢失）：桌面与 iOS 已处理 `llm.failed`；**Android `WsClient.kt` 未处理 `llm.failed`**，桥启动扫孤儿 turn 补发事件也未做 | 待修 | `bridge/kimi_sdk_backend.py`；`kimi-mobile-app/WsClient.kt` |
| 1e | Mac 自更新写死 `Kimi Mobile` 致报「启动失败」：已修（按 DMG 包名暂存+原子替换+回滚，已推桌面 `main` `e5b2554`），本机已清残留旧 jar（运行已是 1.1.33） | **owner 定暂不发版，累积到下次大更新**；旧版自更新若报拉起失败，手动重开 App 即可 | `kimi-desktop/.../AppUpdater.kt` |
| 3j | **146 桥未升 compact 修复**：本机三桥已 v1.7.25；146 `/mnt/存储/cotyk-bridge` 三服务仍 v1.7.21；iOS 不动 | 待 146 升级窗口 | 146 `/mnt/存储/cotyk-bridge` |
| 6 | 146 `cotyk-bridge-t-{key,idem}-heartbeat.service` + 本机 `ai.cotyk.*` 两枚（`/tmp` 测试残留，脚本已不在） | 待确认后清理 | `systemctl --user disable --now`；`launchctl bootout` |

## 5. 工作规矩（must-know）

- **派工**：`ssh 146 "cd ~/task-ledger && python3 scripts/dispatch_nl.py '一句话'"`（`--host mac/146 --backend codex/claude/kimi --title --dry-run --deps <前序id>`）。派前查同仓在途：`sqlite3 ~/task-ledger/data/task-ledger.db "SELECT substr(task_id,1,8),title,status FROM tasks WHERE status NOT IN ('completed','cancelled','rejected');" | grep -i <关键词>`。**同仓并行上限 2**；有依赖必须 `--deps`。
- **服务端变更纪律**（改 task-ledger / cotyk-bridge 必做）：① 升 `VERSION` + `CHANGELOG.md`；② `git push origin main`（146 中央仓=部署源，须带 `-o cotyk-allow-main=<理由>` 或 `-o cotyk-merge-gate`），**GitHub 只能从 mac 推**；③ 146 `git pull` + **重启 systemd --user 服务**；④ 伞仓快照 + `.snapshot-versions`。
- **发版（客户端）**：必走 `scripts/release-upload.sh`（本地版本须严格大于远端 latest）；三处版本号齐跳；UI 改动先读 `ui-design-system` skill（§10 九阶段清单是发版门槛）。
- **修复写完不重启服务 ≠ 生效**；版本号/哈希必须实测回读。
- **产品化意识（owner 2026-12-19 立）**：桥/账本/客户端默认代码路径必须是通用产品逻辑，严禁写死个人环境（网关地址、`auto:146codex` 这类别名、个人促销时段、本机绝对路径）。环境差异走显式配置 + 能力协商 + 清晰报错；个人路由放本地配置。写热修前先问：换个没有这套网关的普通用户，这段代码还成立吗？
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
- 零刻打 MSI 本机 `C:\Users\15689\gradle-8.14.4-bin.zip` 不在，用 `C:\gradle-8.14.4\bin\gradle.bat packageMsi --no-daemon`；`release-upload.sh` 走代理需 `HTTPS_PROXY`+`https_proxy` 同带。
- 桥查队列必须带 `?status=queued`；重启 `kimi-web` 或 9101 前先看在跑任务。

- 登 146 一律 `ssh 146`；主机名 **`deck` 指 Steam Deck**（`ssh daiker` 192.168.2.130 / `ssh deck` 100.98.174.38），别混到 146。
- 客户端与桥的「worktree」是两套东西：Kimi Code 自带 `~/.kimi-code/worktrees/<encodeWorkDirKey(repo)>/`（会话级，managed）；桥的 `$CLAUDE_BRIDGE_WORKTREE_DIR/worktrees/<wsid>`（本机默认 `~/.claude-bridge/worktrees/<wsid>`，任务级，分支 `bridge/<wsid>`）。
- **合同严禁写 `push origin main`**（绕过全部门禁直推）。交付留 `bridge/<wsid>` 分支；中央仓 `pre-receive` 只认 push option `-o cotyk-merge-gate`（merge_gate）或 `-o cotyk-allow-main=<理由>`（人工，**钩子不继承客户端环境变量**，两仓须 `receive.advertisePushOptions=true`）。
- 伞仓 `ledger/` `bridge/` 是只读快照，别直接改；改独立仓再重新同步（脚本见 `scripts/SNAPSHOT-SYNC.txt`）。

---

**什么不该放进本文件**：全局工具知识（MemOS 查询/写入、kimi-code hook、/tmp 下的环境坑、服务地址与 token 路径）、已完成任务的历史、大段结论/methodology。这些放 MemOS 或全局 AGENTS.md。本文件上限：≤150 行、≤12KB（hook 超限会警告，并按「先保头」§0/§1/§3/§4 + 其余降级成目录的方式截断）。
