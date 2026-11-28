# 空交付现场诊断报告（REALM-P0-1 / P0-2 / P0-4）

- 日期：2026-11-21 01:00 北京时间（诊断执行时间）
- 执行者：DIAG-1（只读排查，未改任何任务状态、未重派）
- 数据源：`~/task-ledger/data/task-ledger.db`（146）、146/mac 两座 claude-bridge 会话消息 API、三个 worktree 现场 git 状态、146 中心仓 bare refs

## 总览

| 任务 | 最近失败 attempt | 会话 | host 记录 | worktree 有无提交 | 中心仓有无推送 | 根因归类 |
|---|---|---|---|---|---|---|
| REALM-P0-1 | attempt2（11-20 23:03 派）| `01a1f9a3` | mac:codex | ✅ `b5867b9`（mac ws 60cc5287）| ❌ task-ledger.git 无该分支 | 环境（429 打断 + 未推送）|
| REALM-P0-2 | attempt2（23:03）| `01a1f99d` | 146:codex | ✅ `75d67b2`（146 ws 63b7d15b）| ❌ task-ledger.git 无该分支 | 工人行为（只 commit 未 push）+ 429 |
| REALM-P0-4 | attempt4（00:12 派）| `01a1f99e` | 146:codex | ✅ `dfcf543`，但落在 **mac** ws 3a84dd6c，146 ws 无 | ✅ cotyk-registry.git 已有 dfcf543 | 环境（执行主机与记录主机不符，G1 查错点）|

共同背景：三会话都多次出现 `[shim error] user concurrency limit exceeded (HTTP 429)`，整个回合被 shim 429 吃掉，工人根本没开始干活；调度器随后发「分支无提交，继续干活」的催工消息，又撞 429。成功对照 P0-3（会话 `01a1f9a2`）也吃到过一次 429，但用户手动「继续」后恢复并最终交付——差异在于 429 次数与推送是否完成。

## 逐任务诊断

### REALM-P0-1：Realm 身份 + 签名 Manifest（task `4043923a`，ws `60cc5287`，mac）

**工人收到了什么**：完整 prompt 正常（无截断/乱码）。铁律块路径 `/Users/cherrot/.claude-bridge/worktrees/60cc5287...`（mac 模板，正确）。
**实际做了什么**：会话内多轮被 429 打断（至少 2 次「回合=纯 shim error」）；正常回合里工人读了 ADR、探索了 `ledger/api.py` 结构，且最终在 worktree 产出提交 `b5867b9`（§7-1 M0：realms 表 + Ed25519 密钥 + GET /api/v1/realm/manifest + 4 项测试，提交信息含测试结果）。
**为什么空手**：**提交只落在本地 worktree 分支 `bridge/60cc5287...`，中心仓 `ssh://larry@100.111.255.71/~/git-repos/task-ledger.git` 没有这个分支**。G1 验收取中心/主克隆分支 → 判「无新提交」。
**根因归类**：环境（429 并发限流打断了 push 前的收尾回合）+ 工人行为（未推送）。
**重派建议**：①不要立即重派——worktree 里已有完整 §7-1 提交，先让工人（或人）`git push origin bridge/60cc5287...` 即可收敛，重派成本为零；②派工合同/催工消息里显式要求「必须 push 到中心仓，commit 不算交付」。

### REALM-P0-2：Verified Realm Context + 兼容授权（task `7b286e39`，ws `63b7d15b`，146）

**工人收到了什么**：prompt 正常。注意铁律块路径 `/mnt/存储/claude-bridge-worktrees/63b7d15b...` 与 146 实际 worktree 一致（正确）。
**实际做了什么**：第一回合正常核对了 worktree 状态，第二回合开始读 ADR，随后连吃 3 次 429（回合直接以 shim error 结束，0 工具调用）。但 worktree 里最终存在提交 `75d67b2`（§7-2 VerifiedRealmContext + 幂等迁移 + T2/T3 反向测试 9 项全过；提交信息还明确写了「迁移上轮漂移到主克隆的 registry_reconcile.py 收敛改写并带 registry_heartbeat.py 进 worktree」——上一轮确实把产出漂移写进了 146 主克隆 `~/task-ledger`，本轮已收敛）。
**为什么空手**：同样是 **commit 未 push**——中心 `task-ledger.git` 无 `bridge/63b7d15b...` 分支。主克隆残留漂移（未提交的 `M scripts/registry_reconcile.py`、`?? scripts/registry_heartbeat.py`）也会干扰 G1 的主克隆基线判断。
**根因归类**：工人行为（未推送）+ 环境（429）+ 上轮目录漂移残留（主克隆脏文件）。
**重派建议**：①先 `git push origin bridge/63b7d15b...`（146 worktree 本地已有完整提交，push 即可过 G1）；②清理主克隆漂移文件（`registry_reconcile.py` 的未提交修改建议以 worktree 版为准恢复，`registry_heartbeat.py` 移入 worktree）——需人工确认，本诊断未动；③催工消息加入「push 才算交付」。

### REALM-P0-4：Registry Realm 授权（task `5c4c0b05`，ws `3a84dd6c`）

**工人收到了什么**：prompt 正常无截断，但**铁律块写 `/mnt/存储/claude-bridge-worktrees/3a84dd6c...`，而工人实际运行在 macOS**（`/mnt` 不存在）。工人浪费多个回合在两个路径之间来回试探（`ls /mnt/...` 报 No such file），一度自己总结「这台是 macOS，实际 worktree 在 `~/.claude-bridge/worktrees/`」。期间还出现 apply_patch 改 mac 主克隆路径文件的迹象（目录漂移风险，最终主克隆 `~/cotyk-registry` 干净、无漂移提交）。
**实际做了什么**：最终在 **mac** worktree `~/.claude-bridge/worktrees/3a84dd6c...` 完成提交 `dfcf543`（§7-4 registry realm authorization），且**已推送到中心仓** `cotyk-registry.git`（refs/heads/bridge/3a84dd6c = dfcf543）。
**为什么空手**：**账本把该 attempt 记在 `host_id=146:codex`，146 的 `/mnt/存储/.../3a84dd6c` worktree 停在 17044b8（无新提交）**。G1 按 host=146 去 146 worktree/分支查 → 查错机器 → 判空交付。产出其实已交付且已推送，纯属验收查点与执行主机错位。
**根因归类**：环境（调度/会话绑定与实际执行主机不符：会话标 146，执行在 mac shim；铁律路径模板又按 146 生成）。
**重派建议**：①不要重派——产出已在中心仓 `bridge/3a84dd6c` @ dfcf543，走 merge/人工合并即可；②修 shim 派工链路：铁律块的 worktree 路径必须按实际执行 host 生成（mac 用 `~/.claude-bridge/worktrees/`），或把 host 绑定改与 shim 实际落点一致，否则每个 mac shim 上的任务都会浪费回合做路径侦探。

## 横向结论（给调度器/派工系统）

1. **429 并发限流是本批失败的第一杀手**：`user concurrency limit exceeded (HTTP 429)` 让整回合零工作被吃掉；调度器催工消息再入队，又撞 429，形成「催工→429→再催」死循环。建议：shim 层对 429 做退避重试；调度器检测到「连续 shim error 回合」时不要立刻判空交付并催工。
2. **「commit ≠ 交付，push = 交付」没有传导到工人**：P0-1/P0-2 都完成了实质实现（含测试结果写在提交信息里），只因没 push 被 G1 判死。合同/催工模板应明确写「git push 到中心仓对应 bridge 分支后才算完成」。
3. **主机绑定与路径模板错位（P0-4 独有）**：执行在 mac、账本记 146、铁律给 `/mnt/存储` 路径，导致「已交付已推送仍判失败」。这是系统性 bug，影响所有 mac shim 派工。
4. **目录漂移实锤**：P0-2 上轮确实把产出漂进了 146 主克隆 `~/task-ledger`（未提交残留至今），本轮工人已在提交信息里自证收敛。建议 G1 增加主克隆脏文件检查。
5. **P0-3 成功对照差异**：同样遇到 429，但有用户手动「继续」护航且最终完成了 push；失败三任务缺的正是这最后一步（P0-4 则是查点错位）。

## 未做任何变更的声明

本诊断全程只读：仅 sqlite SELECT、bridge messages GET、git log/status/for-each-ref。三个任务状态、worktree、主克隆、中心仓均未改动。
