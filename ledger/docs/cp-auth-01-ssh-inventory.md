# CP-AUTH-01 配套：工人运行环境 deck SSH 通道盘点清单

> 日期：2026-11-20（北京时间）。目标：切断"SSH 即派工"——SSH 只留运维，
> 派工一律走 token（dispatch_cli / Ledger API）。
> 依据：本仓代码 grep + 本机 `~/.ssh/config` + AGENTS.md SOP 文本；
> 标注【待现场核对】的项需登 mac/146 用 `sudo ls -la ~/.ssh` 逐台确认。

## 1. 代码内 SSH 通道（deck 调度器侧，service principal，保留）

| 位置 | 用途 | 处置 |
|---|---|---|
| `ledger/runner.py:45` | runner 把 ssh 注入 retry/gates/merge_gate | 保留（诊断/门禁执行，属 service 职责） |
| `ledger/monitor.py:143` | 跨主机进程/状态查询 | 保留（运维/诊断） |
| `ledger/dispatch.py:316-430` | 交付检查、worktree 漂移检测、session 探测 | 保留（诊断） |
| `ledger/gates.py` | 门禁跨主机执行 | 保留 |

以上均为 deck 上 ledger 服务账户发起，属设计文档 §1.3 的"SSH 仅用于运维、诊断和部署"合法通道。**后续 M5（P2 迁移表）应绑定到 ledger 专用 OS 账户，禁止复用 larry 通用账户。**

## 2. 需移除/收紧的通道（dispatcher/worker 侧）

| # | 通道 | 证据 | 处置 | 状态 |
|---|---|---|---|---|
| 1 | 主对话/呆虾 agent 以 `ssh deck "cd ~/task-ledger && python3 scripts/dispatch_nl.py …"` 派工 | AGENTS.md 派工 SOP（全局文件） | SOP 改为：token 就绪前禁派，`dispatch_nl` 增加与 dispatch_cli 同款 token 闸（本单已给 dispatch_cli 上闸；dispatch_nl 入账通道【待下一单】接同一闸） | 本单部分完成 |
| 2 | worker（claude/codex/kimi 执行会话）是否持有 deck ssh 凭证 | 桥派单合同未注入 ssh 信息；但 mac/146 上 agent 进程与人类共享 OS 用户 | 【待现场核对】登 mac/146 检查 `~/.ssh/authorized_keys`、agent 可读的私钥文件；原则上 worker 环境不需要任何 deck 私钥 | 清单已出，移除待现场 |
| 3 | workers 能否 `ssh deck` 反向直达账本（AGENTS.md 派工入口已写进 worker 系统提示） | AGENTS.md 派工 SOP 无权限区分，任何读到该文件的 agent 都会以为可派工 | AGENTS.md SOP 段补一句"派工须经 token 授权（CP-AUTH-01）"；本体修改属全局文件，不在本 worktree 范围 | 报告留档，主控改 |
| 4 | `ssh://larry@100.111.255.71/~/git-repos/...` git 通道 | docs/split-1-cotyk-bridge-report.md 等 | 保留（代码推送），但 worker 推送应限 worktree 分支 push 权限 | 【待现场核对】 |
| 5 | ~/.ssh/config 内 deck/daiker（192.168.2.130 / 100.98.174.38，deck 用户）等别名 | 本机 ssh config | 属人类运维别名，保留；确保 agent 私钥不在系统提示/环境变量泄露 | 保留 |

## 3. 结论

- 代码侧：deck 调度器 SSH 通道全部是 service 合法用途，无需移除，但建议随 P2 M5 迁到专用 OS 账户；
- 工人侧：本仓未发现 worker 派工代码路径直接走 SSH（派工入口只有 dispatch_cli/plan_flow），最大风险是**入口可用 + 无鉴权**——本单 P0 token 闸已把该风险关死（无 token exit 3）；
- 遗留：① dispatch_nl 通道接闸；② mac/146 现场 private key 盘点；③ AGENTS.md SOP 加鉴权说明。三项均列入报告"遗留事项"。
