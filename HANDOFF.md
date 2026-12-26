# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-27 02:42 北京时间。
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
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（:9100/9101/9102） | 本机 9101(codex) 已运行 **v1.7.27**；9100/9102 运行 v1.7.25；146 v1.7.21；零刻 v1.7.7 | main **v1.7.30**（`1680ab7`，origin/github 均已推） |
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

- **`plan-driver-core-20261226`**：W1-A(`1be21f71`)、W2-A(`9a9ad4bd`) **均已 merged**（W2-A 二次返工 MR `fed2e9ec` head `09c13ac` v1.7.30，owner app 批一审 + agent 代批二审后已合入 `origin/main` 与 `github/main`，merge commit `1680ab7`）；**W2-B(`47fa76e1`) `running`**（`codex@mac`，会话 `01a2b393...`，桥目标版本递增，依赖 W2-A 已满足自动拉起）。
- **网关 unwalled-api**：**v1.4.5**（`5014034` 合 `che`）已在 146 compose 上线（healthy）——修 keepalive 后上游超时不 failover；profile 16 未改。回滚：`docker-compose.yml` 指回 `:1.4.4`（备份 `docker-compose.yml.bak-1.4.5-a1-*`）后 `docker compose up -d`。
- **`plan-driver-ext-clients-20261226`**：owner 02:08 在 app 启动后，经 owner 批准**选项 A 精细暂停桥侧任务**：W3-A(`1fc56fb4`) 已单会话 steer 停手（Codex `task_complete`，attempt/task 均落 `cancelled`，未提交的 `native_event_log.py`/`api_native_events.py` 保留在原 worktree `7c26a376...` 并备份于 `/tmp/w3a-hold-backup-023521`）；W4-A(`5d5f899d`) 也已落 `cancelled` 挂起（防 W3-A 不在时误派）。**恢复方式（须 owner 确认计划一全 merged+三桥冒烟后）**：官方 `POST /api/v1/tasks/{prefix}/action` `action="redispatch"`（`cancelled→pending` 法定，W3-A 复用 ACTIVE binding 续现场；**注意检查合同 `prompt` 指定的目标版本号需大于届时 `origin/main` 版本，且先核依赖**）。**保留在跑**：W5-Desktop(`23d4deca`)、W5-Android(`dd148db3`) 独立仓继续跑，均 `codex@mac`，不发版/bump。
- **二审授权边界**：仅限对已交付 MR 亲验后批/报，**严禁**擅自重派 blocked/failed、改合同 `backend/model` 或换 harness；计划一全 merged 后重启三桥/冒烟仍须先报 owner 确认。

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 1d | **所有 harness 新建 502 / 模型标识不通**：`check_model_allowed` 裸名/前缀错位、claude/codex `POST /sessions` 忽略 `metadata.model`、bridge-proxy 把 400 改 502、安卓裸名猜测写死 | 未修（红线：校验层精确匹配；model_id→CLI 原生名由各 Driver 解析，不在 `api_sessions` 加 `backend.is_kimi()`） | 桥 `model_pool_cache.py`/`drivers`；账本 `bridge_tokens_api.py`；安卓 `SessionsActivity.kt` |
| 1 | 桌面端新建会话误落到「调度任务区」（请求带 `__agent_dispatch__`） | 未修 | `~/kimi-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID` |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
| 3e | 账本 `BridgeClient.send_prompt` 未传合同 `model` 给桥（resume 丢模型） | 待修 | `task-ledger/ledger/bridge_client.py:73` |
| 3c | 桥重启致孤儿 turn 静默中断：**Android `WsClient.kt` 未处理 `llm.failed`**，桥启动扫孤儿 turn 补发事件未做 | 待修 | `bridge/kimi_sdk_backend.py`；安卓 `WsClient.kt` |
| 1e | Mac 自更新写死 `Kimi Mobile` 致启动失败：已修并推 `main` `e5b2554`（本机已 1.1.33） | **owner 定暂不发版**；旧版拉起失败手动重开 | `kimi-desktop/.../AppUpdater.kt` |
| 3j | **146 桥未升 compact 修复**：本机三桥已 v1.7.25；146 `/mnt/存储/cotyk-bridge` 三服务仍 v1.7.21；iOS 不动 | 待 146 升级窗口 | 146 `/mnt/存储/cotyk-bridge` |
| 6 | 146 `cotyk-bridge-t-{key,idem}-heartbeat.service` + 本机 `ai.cotyk.*` 两枚（`/tmp` 测试残留，脚本已不在） | 待确认后清理 | `systemctl --user disable --now`；`launchctl bootout` |


