# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-19 06:36 北京时间。
> 分工：**HANDOFF.md = 现在** ｜ **MemOS = 经验/方法论** ｜ **task-ledger 账本 = 待办** ｜ **git log = 过去**。
> 每节都带「核验命令」——数字会旧，命令不会；新对话必须先跑一遍再信本文件。

## 0. 入场仪式（新对话第一件事）

1. 读本文件全文。
2. 跑下面 4 条核验命令，把输出与本文件不一致之处当场改回本文件（或告诉用户）。
   ```bash
   ssh 146 "cat ~/task-ledger/VERSION"                                # ⑤ 服务端版本
   ssh 146 "sqlite3 ~/task-ledger/data/task-ledger.db \"SELECT substr(task_id,1,8), substr(title,1,50), status, substr(updated_at,1,16) FROM tasks WHERE status NOT IN ('completed','cancelled','rejected','merged') ORDER BY updated_at DESC LIMIT 20;\""   # ③ 在途任务
   for d in kimi-desktop kimi-mobile-app cotyk-bridge; do echo "== $d"; git -C ~/$d log --oneline -1; git -C ~/$d status --short | head -5; done   # ② 本机仓 HEAD
   cat ~/cotyk/.snapshot-versions; ls ~/Library/LaunchAgents | grep -i -E "cotyk|kimi|bridge|memos"   # ④⑤
   ```
3. 需要「经验」时才搜 MemOS（`search_memory`），搜不到不等于没发生过（见 §8）。

## 1. 这是什么

COTYK = **服务端 + 桥 + 客户端** 三件套，全部归 `larryluozhang`。伞仓 `~/cotyk`（GitHub `larryluozhang/cotyk`）收客户端源码 + 服务端快照。

| 组件 | 独立开发仓 | 本机位置 | 部署机 | 当前版本 |
|---|---|---|---|---|
| 服务端 task-ledger | `larryluozhang/task-ledger`（私有） | `~/task-ledger`（本地工作副本） | **146**（Tailscale `ssh 146`，:9300 admin） | **v0.12.17**（553b0d6） |
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（uvicorn :9102） | 本机 launchd `com.cherrot.kimi-bridge`；146 systemd-user 多实例；零刻/beelink 亦有 | **v1.7.12**（`88efee8`，B1 版本号已修并推 GitHub；`/api/v1/version`=1.7.12 实测生效） |
| 客户端 桌面 | 同一仓 `kimi-desktop`（origin=100.111.255.71 `~/git-repos/kimi-mobile-macos.git`） | `~/kimi-desktop` | 用户 Mac 装机 | **v1.1.27**（`da115c5`，子代理面板已合并，待打 DMG） |
| 客户端 Android | `larryluozhang/kimi-mobile-android`（私有，remote `github`） | `~/kimi-mobile-app` | 手机 | **v1.1.33(76)**（dc59ed9） |
| 伞仓快照 | `larryluozhang/cotyk` | `~/cotyk` | — | 见 `.snapshot-versions`（ledger **v0.12.17**） |

**其他仓 HANDOFF 索引**（各自独立会话 cwd 时，向上找不到本文件，看这里）：
- `~/kimi-desktop`（macOS 客户端开发仓，origin=100.111.255.71 `git-repos/kimi-mobile-macos.git`，HEAD 1.1.27）：**开发正源**，无自行 HANDOFF，参考本文件 §1/§4。
- `~/kimi-mobile-app`（Android 客户端开发仓，github `kimi-mobile-android`，HEAD 1.1.33(76)）：**开发正源**，无自行 HANDOFF，参考本文件。
- `~/kimi-ios`（iOS 客户端开发仓，origin=100.111.255.71 `git-repos/kimi-mobile-ios.git`，1.1.10）：独立，参考本文件。
- `~/cotyk-bridge`（桥开发仓，github `cotyk-bridge`，1.7.13）：**开发正源**，无 HANDOFF，坑见本文件 §7。
- `~/cotyk-registry`（联邦目录服务，github `cotyk-registry`）。
- `~/task-ledger`（服务端本机工作副本；**部署正源在 146** 的 `~/task-ledger`，本机 HEAD 可能落后）。
- `~/design-system`（UI 视觉规范，`~/design-system/UI-视觉规范-v1.0.md`）。
- **伞仓 `~/cotyk/macos|android|ios` 是旧快照**（macos 1.1.24 / android 1.1.27 / ios 旧），落后于三个客户端仓，别当开发源——客户端改动在独立仓做，伞仓只按发版同步。其他项目（browserd、dianxiaoxia-dev、kblite、merchant-desktop、pptm 等）与 COTYK 无关，不在此索引。

## 2. 架构一句话

- **task-ledger**：账本（SQLite `~/task-ledger/data/task-ledger.db`，realms 另见 `data/realms/<realm>/`）+ 调度器（systemd-user `task-ledger-scheduler.service` 自动派单/监控/门禁/重试/合并门禁，`-family` 为 family realm）+ inbox API（:9300 admin 管理台）+ g15 异步评审 worker。
- **cotyk-bridge**：把各机 CLI（kimi/claude/codex）包装成统一 HTTP/WS API；E1 worktree 闭环：分支 `bridge/<wsid>`，`GET /sessions/{id}/worktree`、`POST .../worktree:close {force,push}`，close 默认拒拆 dirty 或未汇流提交。桥自己的 worktree 在 `~/.kimi-bridge/worktrees/<wsid>`。另有 `cotyk-registry`（:9400 联邦目录，146）。
- **客户端**：Android(Kotlin) / macOS Compose / iOS SwiftUI。`android/ macos/ ios/` 在伞仓里直接开发；`ledger/ bridge/` 只是快照。

## 3. 此刻在途（账本）

- **近期已 merged**：`0b06732f` 预算追加（v0.12.15）、`5464591d` write_paths/forbidden_paths + prompt 只读告警（v0.12.16）、`df664e8f` 可信 Acceptance 门禁 G-accept（v0.12.17）、`c970914c` 手建会话原生优先 v1.7.12、`2482a0c9` P3 Attempt 生命周期状态机。第二批三单全部闭环。
- **draft 待定**：`8476531d` 派单静默悬挂零可观测；`d87656c7` compact 独立 turn 语义（**实际已在桥 1.7.6 落地，状态没更新**）；`c8d2d61e` compact 进度提示；`2f178437` 短 attempt 携旧 head 复活；`abc7939d` 批2→合并原子性。（以上均 12-07/08 生成，已 stale，入场时先判断是关单还是重派）

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 1 | 桌面端新建会话误落到「调度任务区」：客户端「新建到」停留在调度任务态，请求带 `__agent_dispatch__` | **代码未修**（12-17 会话 f47efd1a） | `~/kimi-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID`；修后发 1.1.27 |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
| 3b | 桌面端子代理面板 `disp-8a8050ae`（S1 `18a5589e` + S2 `3846b046` → **v1.1.27 已 merged**） | 待 `clean packageDmg` 发版并实机视觉核验；Android/iOS 子代理 UI 未排期 | `~/kimi-desktop` `SubagentUi.kt` / `SubagentSessionStore.kt` |
| 3f | **产品化整改**：桥 `codex_backend.py` 的 `_offpeak_model` / `_available_offpeak_model` / `list_models` 写死了个人 `auto:146codex` 路由组、周末促销时段与 FreeLLMAPI `/models` 探测，须改为通用可配置模型策略（默认跟随 CLI/桥配置 `default_model`，环境路由规则外置配置，模型不可用走通用错误与重试，不绑私有网关） | 待立项修复（v1.7.13 为应急热修，非产品终态） | `cotyk-bridge/bridge/codex_backend.py:35-90, 216, 700` |
| 3e | 账本 `BridgeClient.send_prompt` 未把合同 `model` 传给桥（仅校验额度，resume 时丢模型）；mac codex 周末/夜间曾盲发已下线 `auto:146codex` | 桥侧已修 v1.7.13 并重启 9101；**账本 `send_prompt` 丢 model 待修** | `task-ledger/ledger/bridge_client.py:73` |
| 3d | 账本跨机改派静默换仓容错修复 `disp-30c8e2b5` Rev1（同仓匹配/无同仓 409 拒绝、废除 `repos[host][0]` 兜底、修正 `test_reassign_repo.py` 错误断言、修 `plan_read` 仓库展示漂移） | `awaiting_approval`/`manual`，固定 `mac:codex` + `/Users/cherrot/task-ledger`，待 owner 启动 | `ledger/plan_ops.py:121`、`ledger/plan_read.py:149` |
| 3c | 桥重启致孤儿 turn 静默中断（如 9557653c 在 06:35 随 9102 重启断流）：重启后内存 busy 丢失，无失败提示 | 待修：启动时扫描中断 turn 并补发 `turn.upsert failed`/审计事件；客户端同步渲染 `llm.failed`/`turn.upsert failed`（桌面 `WsClient.kt` 目前忽略） | `bridge/kimi_sdk_backend.py`；`kimi-desktop/WsClient.kt` |
| 4 | `~/kimi-desktop` 本地落后 origin 4 提交 | 待 `git pull --rebase` | — |
| 5 | 伞仓快照漂移：`~/cotyk/bridge` 残留已删的 memos_recall.py / docs/20261207-acp-memos-recall.md / tests/test_memos_recall.py；`~/cotyk/ledger` 残留 feishu_dispatch.py、docs/feishu-dispatch.service | 同步要用 `tar --delete` 等价方式（先清目录再 `git archive \| tar -x`） | `~/cotyk/scripts/SNAPSHOT-SYNC.txt` |
| 6 | 146 上 `cotyk-bridge-t-key-heartbeat.service`（ExecStart=`/tmp/tmpmaz8x0ct/d/bridge-heartbeat.py`，11-23 创建）failed/auto-restart、`cotyk-bridge-t-idem-heartbeat.service` 在跑——都是 `/tmp` 临时测试残留，脚本已不存在；本机有对应 launchd `ai.cotyk.*` 两枚 | 待用户确认后清理 | `systemctl --user disable --now cotyk-bridge-t-key-heartbeat cotyk-bridge-t-idem-heartbeat`；本机 `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/ai.cotyk.*.plist` |
| 7 | 账本 `d87656c7` 状态应更新（已落地） | 待办 | 账本 API |
| 8 | 伞仓未跟踪 `ledger/data/task-ledger.db.bak-realmfix-{wal,shm}` | 可删，勿提交 | — |
| 9 | MemOS 检索 QoR 差（见 §8） | 已选「不切 fine」，靠本文件兜底 | — |

## 5. 工作规矩（must-know）

- **派工**：`ssh 146 "cd ~/task-ledger && python3 scripts/dispatch_nl.py '一句话'"`（`--host mac/146 --backend codex/claude/kimi --title --dry-run --deps <前序id>`）。派前查同仓在途：`sqlite3 ~/task-ledger/data/task-ledger.db "SELECT substr(task_id,1,8),title,status FROM tasks WHERE status NOT IN ('completed','cancelled','rejected');" | grep -i <关键词>`。**同仓并行上限 2**；有依赖必须 `--deps`；同仓无依赖要在 prompt 写「与 TASK-xxx 同仓并行，开工先 pull --rebase」。
- **服务端变更纪律**（改 task-ledger / cotyk-bridge 后必做）：① 升 `VERSION`/`pyproject.toml` + `CHANGELOG.md`；② `git push origin main`（146 中央仓=部署源），**GitHub 只能从 mac 推**（本机 `git fetch 146-main main && git merge --ff-only FETCH_HEAD && git push github main`）；③ 146 `git pull` + **重启 systemd --user 服务**（不重启不生效）；④ 伞仓快照 `ledger/` `bridge/` + `.snapshot-versions`。
- **发版（客户端）**：自 12-07 起必须走 `scripts/release-upload.sh`（本地版本须严格大于远端 latest）；三处版本号齐跳（gradle versionName/versionCode、packageVersion、CHANGELOG）；UI 改动先读 `ui-design-system` skill（`~/design-system/UI-视觉规范-v1.0.md`，§10 九阶段清单是发版门槛）。
- **修复写完不重启服务 ≠ 生效**；版本号/哈希必须实测回读。
- **产品化意识（owner 2026-12-19 立）**：桥/账本/客户端的**默认代码路径必须是通用产品逻辑，严禁写死个人环境**（个人网关地址/别名如 `auto:146codex`、FreeLLMAPI 专有 profile 探测、个人促销时段窗、本机绝对路径、特定 provider 私有假设）。环境差异一律走**显式配置 + 标准能力协商 + 清晰报错/通用重试**；个人路由策略放本地配置（如 `config.json` / `resource_registry`），不放产品源码。写热修前先问：换一个没有这套网关/促销/目录的普通用户，这段代码是否依然成立？
- **文件字段分工**：交接文档=现在，memos=经验，账本=待办，git=过去。不要把过程流水往本文件堆。

## 6. 交班仪式（会话结束前）

1. 改了 §1-§4 任何事实（版本、在途、问题状态）→ 当场改本文件。
2. **条目解决即删行**：§3/§4 已完成/已修的条目直接从表里删掉或改状态，**不要留历史**——历史归 git log 和账本，不归本文件。
3. 有新教训/方法论 → `add_memory`（或 `add_messages`）进 MemOS，带日期 + 「北京时间」+ 路径/命令/验证；**通用工具/环境知识（MemOS、hook、httpx 之类）一律不进本文件**，只进 MemOS 或全局 AGENTS.md。
4. 有新的待办 → 进账本（或先写 §4 表）。
5. 未提交/未推送的改动在 §4 写明（仓 + 分支 + 一句话），别只留在对话里。
6. 本文件 `git -C ~/cotyk add HANDOFF.md && git commit`（仅此文件，顺手带上快照改动一起提交可以，但别提交别人的未跟踪文件）。

## 7. 常见陷阱（只写 cotyk 专属、反复踩的）

- 146 上旧入口 `deck` 已废弃，一律 `ssh 146`。
- 客户端与桥的「worktree」是两套东西：Kimi Code 自带 `~/.kimi-code/worktrees/<encodeWorkDirKey(repo)>/`（会话级，managed）；桥的 `~/.kimi-bridge/worktrees/<wsid>`（任务级，分支 `bridge/<wsid>`）。
- 伞仓 `ledger/` `bridge/` 是只读快照，别直接改；改独立仓再重新同步（脚本见 `scripts/SNAPSHOT-SYNC.txt`）。

---

**什么不该放进本文件**：全局工具知识（MemOS 查询/写入、kimi-code hook、/tmp 下的环境坑、服务地址与 token 路径）、已完成任务的历史、大段结论/methodology。这些放 MemOS 或全局 AGENTS.md。本文件上限：≤150 行、≤12KB（hook 超限会警告，并按「先保头」§0/§1/§3/§4 + 其余降级成目录的方式截断）。
