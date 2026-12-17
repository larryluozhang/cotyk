# COTYK 交接文档（HANDOFF）

> 本文件只写**现在**：此刻的真相 + 下一步。最近维护：2026-12-17 19:20 北京时间。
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
| 服务端 task-ledger | `larryluozhang/task-ledger`（私有） | `~/task-ledger`（本地工作副本） | **146**（Tailscale `ssh 146`，:9300 admin） | **v0.12.11**（0a9e3f9） |
| 桥 cotyk-bridge | `larryluozhang/cotyk-bridge`（公开） | `~/cotyk-bridge`（uvicorn :9102） | 本机 launchd `com.cherrot.kimi-bridge`；146 systemd-user 多实例；零刻/beelink 亦有 | **v1.7.7**（但 `/api/v1/version` 仍报 1.0.0，BACKLOG B1） |
| 客户端 桌面 | 同一仓 `kimi-desktop`（origin=100.111.255.71 `~/git-repos/kimi-mobile-macos.git`） | `~/kimi-desktop` | 用户 Mac 装机 | **v1.1.26**（ef382ba）★ 本地落后 origin 4 提交 |
| 客户端 Android | `larryluozhang/kimi-mobile-android`（私有，remote `github`） | `~/kimi-mobile-app` | 手机 | **v1.1.33(76)**（dc59ed9） |
| 伞仓快照 | `larryluozhang/cotyk` | `~/cotyk` | — | `0210fc3c`，`.snapshot-versions`：ledger v0.12.11 / bridge 1.7.7 |

## 2. 架构一句话

- **task-ledger**：账本（SQLite `~/task-ledger/data/task-ledger.db`，realms 另见 `data/realms/<realm>/`）+ 调度器（systemd-user `task-ledger-scheduler.service` 自动派单/监控/门禁/重试/合并门禁，`-family` 为 family realm）+ inbox API（:9300 admin 管理台）+ g15 异步评审 worker。
- **cotyk-bridge**：把各机 CLI（kimi/claude/codex）包装成统一 HTTP/WS API；E1 worktree 闭环：分支 `bridge/<wsid>`，`GET /sessions/{id}/worktree`、`POST .../worktree:close {force,push}`，close 默认拒拆 dirty 或未汇流提交。桥自己的 worktree 在 `~/.kimi-bridge/worktrees/<wsid>`。另有 `cotyk-registry`（:9400 联邦目录，146）。
- **客户端**：Android(Kotlin) / macOS Compose / iOS SwiftUI。`android/ macos/ ios/` 在伞仓里直接开发；`ledger/ bridge/` 只是快照。

## 3. 此刻在途（账本）

- **awaiting_merge**：`2482a0c9` Backlog 波次五 P3 Attempt 生命周期状态机（依赖 W4 + 影子期）。
- **draft 待定**：`8476531d` 派单静默悬挂零可观测；`d87656c7` compact 独立 turn 语义（**实际已在桥 1.7.6 落地，状态没更新**）；`c8d2d61e` compact 进度提示；`2f178437` 短 attempt 携旧 head 复活；`abc7939d` 批2→合并原子性。（以上均 12-07/08 生成，已 stale，入场时先判断是关单还是重派）
- 12-17 已 merged 一批：E2 收尾 B1-B3、/compact 超时误报根治、配置中心双后端实测、MEMOS-A/B/C/C2/FOLLOWUP、Unwalled P1 等（见账本）。

## 4. 已知问题 / 下一步（按优先级）

| # | 事项 | 状态 | 入口 |
|---|---|---|---|
| 1 | 桌面端新建会话误落到「调度任务区」：客户端「新建到」停留在调度任务态，请求带 `__agent_dispatch__` | **代码未修**（12-17 会话 f47efd1a） | `~/kimi-desktop` 搜 `AGENT_DISPATCH_WORKSPACE_ID`；修后发 1.1.27 |
| 2 | 桥 BACKLOG B1：`/api/v1/version` 读 `bridge/__init__.py` 静态常量 1.0.0，应读 pyproject/包元数据 | 未修，9102 实测确认 | `~/cotyk-bridge` → 改后升 1.7.8 + 推 GitHub（只能从 mac 推）+ 重启 |
| 3 | 桥 BACKLOG B2：auto:kimi 网关 429 无退避、不透传 | 未修 | `~/cotyk-bridge` docs/BACKLOG |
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
- **文件字段分工**：交接文档=现在，memos=经验，账本=待办，git=过去。不要把过程流水往本文件堆。

## 6. 交班仪式（会话结束前）

1. 改了 §1-§4 任何事实（版本、在途、问题状态）→ 当场改本文件。
2. 有新教训/方法论 → `add_memory`（或 `add_messages`）进 MemOS，带日期 + 「北京时间」+ 路径/命令/验证。
3. 有新的待办 → 进账本（或先写 §4 表）；完成的事从 §3/§4 移走或改状态。
4. 未提交/未推送的改动在 §4 写明（仓 + 分支 + 一句话），别只留在对话里。
5. 本文件 `git -C ~/cotyk add HANDOFF.md && git commit`（仅此文件，顺手带上快照改动一起提交可以，但别提交别人的未跟踪文件）。

## 7. 常见陷阱

- MemOS 搜索返回全 0 分（DEGRADED）或 0 条 ≠ 没有记录；`fast` 模式大量关键词噪声、召回不到近 3 天细节。用 `search_all_memories` 或 curl `/product/search` + `readable_cube_ids:["daike-user","shared","daike"]` 直接看。
- kimi-code hooks（`~/.kimi-code/hooks/memos-sync.mjs`）：SessionEnd 不可靠，靠 `com.cherrot.memos-deliver-pending` launchd（DeliverPending，10 分钟静默、每次最多 3 条）兜底；Kimi 会话的轨迹和结论**不一定**进了 MemOS。
- `/tmp/httpx.py` 会遮蔽真 httpx，让 `import memos_mcp` 报 `TransportError` 属性错——换目录或改 `PYTHONPATH`。
- 146 上旧入口 `deck` 已废弃，一律 `ssh 146`。
- 客户端与桥的「worktree」是两套东西：Kimi Code 自带 `~/.kimi-code/worktrees/<encodeWorkDirKey(repo)>/`（会话级，managed）；桥的 `~/.kimi-bridge/worktrees/<wsid>`（任务级，分支 `bridge/<wsid>`）。
- MemOS token：`~/.claude/mcp/.memos_token`，地址 `http://192.168.2.146:8000`（备用 `100.111.255.71:8000`），cube `daike-user,shared,daike`。
- 交接文档自动注入只在 Kimi Code / Claude Code / Codex 成立（`memos-sync.mjs` 在 SessionStart/UserPromptSubmit 从 cwd 向上找 `HANDOFF.md` 注入，到 `$HOME` 或 `/` 为止，`MEMOS_HANDOFF=off` 关闭）。**T3 Code 不支持**：它没有 hook 注入，server 只注入内置模板；它的 handoff 是会话级 ContextHandoff（线程历史压缩 16k token 注入下次 provider 调用）和跨机线程迁移，跨线程要靠手动 `@file` 或 provider 自己的 AGENTS.md（2026-12-17 子代理调研，快照 `/private/tmp/t3-review-notes/t3code`）。

## 8. MemOS 现状（2026-12-17 盘点）

- **写侧偏科**：发版/修复结论（12-07 前，如 1.1.21/1.1.22/1.1.24 dmg sha、v0.12.11 部署、COTYK 1.0.0、忙闲状态协议修复）都有；12-07 之后只有零星（如「bridge 1.7.7 升到 beelink」「v0.12.11 91 测试过关」）。
- **近 3 天（12-15~12-17）高频会话结论基本缺失**：桌面 1.1.26 / 安卓 1.1.33(76) 发版、`__agent_dispatch__` 落错区、E2 收尾、MEMOS-A~FOLLOWUP 专项等，搜 `1.1.33`、`1.1.26 dmg`、`调度任务区 新建会话` 均无命中。
- **读侧问题**：`fast` 模式返回条目 `score=None`（CLI 显示 DEGRADED）、大量通用「方法论」SkillMemory 与关键词噪声淹没结果；召回的 COTYK 记忆里版本号停在 11 月（1.0.0/1.1.21/1.1.24），容易误导。
- **原因推测**：① 写入依赖会话主动 `add_memory` 或 SessionEnd hook，而 12-15~17 的会话多是 Kimi Code/桌面端对话，hook 投递链（DeliverPending 每 10 分钟 3 条、需静默）积压或未触达；且 16-17 日 MemOS 服务端本身在进行 MEMOS-A/B/C/C2 修复专项（WorkingMemory 全量拉取缺 limit 致搜索挂、SkillMemory 无向量、reranker_proxy 缺失），写入/索引可能受影响。**结论：MemOS 只能当经验库，不能当项目状态源。**
