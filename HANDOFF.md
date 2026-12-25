# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-25 17:45 北京时间。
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
| 服务端 task-ledger | `larryluozhang/task-ledger`（私有） | `~/task-ledger`（本地工作副本） | **146**（Tailscale `ssh 146`，:9300 admin） | **v0.12.22**（`135c75c`，已部署 146 并重启 inbox；model-pool 未指定 runner 时零能力行模型不再被误滤） |
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（uvicorn :9102） | 本机 launchd `com.cherrot.kimi-bridge`（**v1.7.21** 已重启生效）；146 `/mnt/存储/cotyk-bridge` 三服务 `kimi-bridge`/`claude-bridge`/`codex-bridge`（**v1.7.21** 已重启）；零刻 `C:\Users\15689\cotyk-bridge`（v1.7.7，计划任务 `cotyk-bridge-kimi` + 5min 看门狗 `CotykBridgeWatchdog`） | 本机/146 **v1.7.21**（`b1c84d6`）；`/api/v1/version` 实测生效 |
| 客户端 桌面 | 同一仓 `kimi-desktop`（origin=100.111.255.71 `~/git-repos/kimi-mobile-macos.git`） | `~/kimi-desktop` | 用户 Mac 装机 | **v1.1.31**（`09a1787`，代码已推 origin 未发 DMG；修预算耗尽重派 409 + hook_result 排序兜底）；装机运行 1.1.30 |
| 客户端 Android | `larryluozhang/kimi-mobile-android`（私有，remote `github`） | `~/kimi-mobile-app` | 手机 | **v1.1.36(79)**（`3e67221`，已发 APK；修新建会话默认模型 502+入口置顶） |
| 伞仓快照 | `larryluozhang/cotyk` | `~/cotyk` | — | 见 `.snapshot-versions`（ledger **v0.12.22** / bridge **1.7.21** / macos **1.1.31**） |

**本机 Kimi Code CLI**：`~/.kimi-code/bin/kimi` 与 `:58627` 原生服务均已升至 **2.11.0**（17:30 经 launchd `com.cherrot.kimi-web` 重启生效；2.9.0 备份 `kimi.bak-toptype-2.9.0`）。

**其他仓索引**：正源 `~/kimi-desktop`、`~/kimi-mobile-app`、`~/kimi-ios`、`~/cotyk-bridge`；服务端部署正源在 **146** `~/task-ledger`；联邦目录 `~/cotyk-registry`（:9400）。伞仓 `macos|android|ios` 仅只读快照。

## 2. 架构一句话

- **task-ledger**：SQLite 账本 + 调度器（`task-ledger-scheduler.service`，`-family` 独立 realm）+ inbox API（:9300）+ g15 评审 worker。
- **cotyk-bridge**：统一包装各机 CLI（kimi/claude/codex）为 HTTP/WS API；E1 worktree 闭环（分支 `bridge/<wsid>`，`worktree:close` 拒拆 dirty/未汇流提交），worktree 在 `~/.kimi-bridge/worktrees/`。
- **客户端**：Android / macOS Compose / iOS SwiftUI（独立仓开发，伞仓只读快照）。

## 3. 此刻在途（账本）

- **计划 `plan-compact-p0-20261225`（Rev3 gates 修正，`mac:codex`，`merged` 链）**：`4e64e89b` W1 **已 merged**（`fec2b29`，pyproject=1.7.22，桥运行进程未重启）→ `5c39ab19` W2A **running**（20:46 起，基线 `fec2b29`）→ `a2bf79ff` W2B → 并行 `99b650bc`/`d0f6c869`/`118c1c76`（桌面/安卓/iOS）。规格书 `docs/20261225-compact-context-architecture-spec.md`。要点：版本改 `pyproject.toml`（无 `VERSION`）；业务码 40910 空/40911 不支持/40912 忙/40913 占用/40990 转后台/40991 失败取消/40992 unknown（HTTP 200）；WS 终态看 `item.kind=="compaction"`+`notice`（2s 窗口找 error）+wire。合并后需无 running 任务时重启桥生效。所有 MR 因改 `pyproject.toml` 必被 G1.5 判 high 进批2，主控按 `g15_delegated_approve`（附 diff_text）批。
- **stale draft（12-07/08，先判关单或重派；compact 两条与本计划重叠）**：`8476531d`；`d87656c7`/`c8d2d61e`；`2f178437`；`abc7939d`；`bc4fbc70`。

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 0c | **G0 门禁「假红」是 blocked 最大来源**：G0 failed 686 次/59 单，2 单占 82%（`1831755f` 515、`07af196b` 50）。根因 `_ssh_exec` 600s 超时 rc=120 无输出 + pytest INTERNALERROR；均判 environment 却计入失败。`1831755f` 的 g0 指向 146 全量 `pytest tests/` | 未修（待定：超时是否算失败/是否限相关用例） | `ledger/gates.py:_ssh_exec`、`_g0` |
| 1d | **裸 model_id 发不出去**：catalog 存裸 `model_id`，桥 `check_model_allowed` 拿它比带 `unwalled/` 前缀的 allowed 集 → 被拒。根修：`canonical_model_key` 归一或存真名 | 待修（手工改名绕过） | `bridge/model_pool_cache.py:check_model_allowed`、`ledger/model_pool.py` |
| 1 | 桌面端新建会话误落到「调度任务区」：客户端「新建到」停留在调度任务态，请求带 `__agent_dispatch__` | **代码未修**（12-17 会话 f47efd1a） | `~/kimi-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID` |
| 1b | **用户消息排尾 + 预算耗尽重派 409**：桥剥 `<hook_result>`（v1.7.16/17 已生效）；桌面 v1.1.31 补 `budget_amendment`（未发 DMG） | 待桌面发版核验 | `bridge/{wire_canonical,api_interactions}.py`；`kimi-desktop/.../InboxScreen.kt` |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
| 3e | 账本 `BridgeClient.send_prompt` 未把合同 `model` 传给桥（仅校验额度，resume 时丢模型）；mac codex 周末/夜间曾盲发已下线 `auto:146codex` | 桥侧已修 v1.7.13 并重启 9101；**账本 `send_prompt` 丢 model 待修** | `task-ledger/ledger/bridge_client.py:73` |
| 3c | 桥重启致孤儿 turn 静默中断（如 9557653c 在 06:35 随 9102 重启断流）：重启后内存 busy 丢失，无失败提示 | 待修：启动时扫描中断 turn 并补发 `turn.upsert failed`/审计事件。桌面 `WsClient.kt:797-806` 已处理 `llm.failed`/`turn.upsert`；**Android/iOS 的 WsClient 未处理 `llm.failed` op** | `bridge/kimi_sdk_backend.py`；`kimi-mobile-app/WsClient.kt`、`kimi-ios/WSService.swift` |
| 3h/3i | **`/compact` 假成功失败不透传 + 上下文 token 提示时有时无** | **P0 派工中（Rev2 合同）**（`plan-compact-p0-20261225`：W1 `4e64e89b`、W2A `5c39ab19` 桥推 `meta.merge` 旧端免升级可见、W2B `a2bf79ff` + W3 三端） | `docs/20261225-compact-context-architecture-spec.md` |
| 5 | 伞仓 `ledger/` `bridge/` 快照与此同版（v0.12.22 / 1.7.21） | 已同步（`39b87d86` + `05c85ab2`） | `~/cotyk/scripts/SNAPSHOT-SYNC.txt` |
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
- **合同 `gates` 必须是 JSON 数组**（如 `["G0","G1"]`），写字符串 `"G0,G1"` 会被逐字符判 `unknown_gate` 转 blocked。解除 `unknown_gate` blocked：先改合同，再用 `Ledger.transition_task(tid,"pending",...)`（随后清 `blocked_reason`），调度器会自动复用原会话/worktree 重派收尾。修订在途合同用 `json.dumps(c,ensure_ascii=False,sort_keys=True)` 算 `contract_hash` + `register_contract` + `write_event`。

- 146 上旧入口 `deck`（命令）已废弃，登 146 一律 `ssh 146`；注意 **「deck」作主机名指 Steam Deck**（`ssh daiker` 局域网 192.168.2.130 / `ssh deck` Tailscale 100.98.174.38，用户 `deck`），磁盘/服务问题别混到 146。
- 客户端与桥的「worktree」是两套东西：Kimi Code 自带 `~/.kimi-code/worktrees/<encodeWorkDirKey(repo)>/`（会话级，managed）；桥的 `$CLAUDE_BRIDGE_WORKTREE_DIR/worktrees/<wsid>`（本机默认 `~/.claude-bridge/worktrees/<wsid>`，任务级，分支 `bridge/<wsid>`）。
- **合同严禁写 `push origin main`**（12-21 事故）：工人 ff 直推会绕过 G0/G1/S0/G1.5/G15 全部门禁，`merge_requests` 零行而任务停 `blocked`。交付留在 `bridge/<wsid>` 分支；中央仓已有 `pre-receive` 拦截，放行只认 `-o cotyk-merge-gate`（merge_gate 专用）或人工 `-o cotyk-allow-main=<reason>`。**服务端钩子不继承客户端环境变量**，只能用 push option 传标记；且两仓须 `receive.advertisePushOptions=true`，否则 option 被静默丢弃。
- 伞仓 `ledger/` `bridge/` 是只读快照，别直接改；改独立仓再重新同步（脚本见 `scripts/SNAPSHOT-SYNC.txt`）。

---

**什么不该放进本文件**：全局工具知识（MemOS 查询/写入、kimi-code hook、/tmp 下的环境坑、服务地址与 token 路径）、已完成任务的历史、大段结论/methodology。这些放 MemOS 或全局 AGENTS.md。本文件上限：≤150 行、≤12KB（hook 超限会警告，并按「先保头」§0/§1/§3/§4 + 其余降级成目录的方式截断）。
