# E2E-APPR-1：app 待处理页就地批准 → 自动合并 端到端验证报告

日期：2026-11-19（北京时间）
基线：origin/main `517e4e5`（worktree 分支 `bridge/018925e7…`）
结论：**全链 PASS**（修复 1 个真 bug 后），HTTP 实证 + git 实证齐全。

## 1. 验证方法

不动生产库、不依赖真实主机/飞书，全本地自建：

- 临时 sqlite 账本：`/tmp/ledger-e2e-approval/ledger.db`（跑完即弃）
- 中心仓模拟：bare `origin.git` + 工作克隆 `repo`（主克隆停 main）
- worker 交付：独立 worktree `wt`（分支 `bridge/e2e-appr-1`，领先 main 一个提交）
- 假 ssh = 本地 subprocess（同一机器，命令语义与远端一致）
- 假 bridge 提供 `get_worktree`（分支/worktree 解析）
- 真实 API 服务：`python3 ledger/api.py`（LEDGER_DB=临时库，端口 8811），HTTP 实证
- 真实 `MergeGate.tick()`：无 bot（飞书路径不参与），管道逻辑原封不动

驱动脚本：`scripts/e2e-approval/run_e2e.py`（本 worktree 内，可重复执行）。

## 2. 链路图

```
app 待处理区(/inbox 卡片, 含明文 approval_token)
  └─ POST /api/v1/approve {mr_prefix, token}
       ├─ token 校验(明文比对) ─ 错 token → 403
       └─ open → approved (approved_by=app)
            └─ merge_gate.tick()
                 ├─ G1.5 变更风险分析 (change_risk.analyze) → g15_pass (tier=low)
                 ├─ candidate 推送  git push origin <branch>:refs/heads/candidate/<mr8>
                 ├─ 本地同步        git fetch origin refs/heads/candidate/...
                 ├─ S0 编译级验证   独立 worktree /tmp/cand-<mr8> 重跑合同 g0_command
                 ├─ merge --no-ff candidate/<mr8> → main（含 add/add 冲突自救）
                 ├─ 事实核验        merge-base --is-ancestor
                 ├─ push origin main  ← 2026-11-14 事故封口：push 才算真合并
                 └─ MR → merged, task → merged, merge_decisions 留痕
```

## 3. 每步实证输出（最终一轮，日志 `/tmp/e2e-approval-final.log`）

种子：task `21c019f2…`，attempt `820e1fe6…`，MR `mrb22fa22ce8…`（open + 明文 token），
交付提交 `df8a79f`（`feat: e2e deliver`），基线 `dce2112`。

| 步骤 | 实证 | 结果 |
|---|---|---|
| 待处理卡片 | `GET /api/v1/inbox` | **HTTP 200**，items 含 `kind=merge_approval`、完整 MR、明文 `approval_token` |
| 错 token 防线 | `POST /api/v1/approve {token:"wrong-token"}` | **HTTP 403** `{"detail": "token 不匹配"}` |
| 就地批准受理 | `POST /api/v1/approve {token:真实}` | **HTTP 200** `{"ok": true}` |
| approved 落库 | sqlite 查询 | `status=approved approved_by=app approved_at=2026-11-19T15:57:20.602Z(存储UTC)=23:57 北京时间` |
| G1.5 | gate 日志 | `🛡️ MR mrb22fa2 G1.5 通过：tier=low [七项全过]，进入 candidate 管道`；merge_decisions 留痕 `g15_pass tier=low` |
| candidate | sqlite | `candidate_ref=candidate/mrb22fa2`（origin 已建 ref 并拉回本地） |
| S0 | g0_command=`test -f final.txt` 于 `/tmp/cand-mrb22fa2` worktree 执行 | 通过（rc=0；失败会阻断在 `s0_failed`，该失败路径另有单测覆盖） |
| 合并 | gate 日志 | `🎉 MR mrb22fa2 已合并入 main，任务 21c019f2 完成`；decision `merge` evidence 含 `previous_sha=dce2112` |
| push 真合并 | `git log --oneline origin/main` | `69497d3 merge candidate/mrb22fa2` → `df8a79f feat: e2e deliver` → `dce2112 base` |
| 事实核验 | `git merge-base --is-ancestor df8a79f origin/main` | **rc=0 PASS**（交付确在中心仓 main 上） |
| 终态 | sqlite | MR `merged`（g15=pass），task `merged` |

`E2E_RESULT: FULL-CHAIN-PASS`

## 4. 发现的坑与修项

### 真 bug（已修）：path_scope 根路径 `"./"` 全量误判越界

- 现象：首轮 E2E 中 G1.5 把顶层文件 `final.txt` 判为「越界路径」→ g15_blocked（critical/必批2）。
- 根因：`ledger/change_risk.py` path_scope 匹配用 `a.rstrip("/")` 拿白名单根，但 `"./".rstrip("/")` 得 `"."` 而非空串；`"final.txt" == "."` 与 `"final.txt".startswith("./")` 均不成立 → 允许整个仓库根的合同反而全拦截。现网派工（如 `e2e_final.py`）正是 `allowed_paths=["./"]`。
- 修复：`ledger/change_risk.py:222` 起，白名单根为 `""` 或 `"."` 时放行一切；子目录前缀匹配逻辑不变，越界仍拦截。
- 回归测试：`ledger/tests/test_change_risk.py::test_path_scope_root_allow`（根放行/子目录放行/越界仍拦）。13/13 绿。
- 全量 `ledger/tests`：200 passed + 2 failed；2 个失败（`test_dispatch_plan_wrap`、`test_plan_read`）在未改动基线上同样失败，与本修复无关（存量为既有问题）。

### 环境/harness 坑（非产品 bug，记录备查）

- `git merge` 合进的是**当前检出分支**：E2E 初版主克隆停在 worker 分支，导致"合并成功"实际合到 worker 分支，ancestor 事实核验正确拦截转 `merge_conflict`——这是 fail-safe 设计按预期工作。生产拓扑主克隆停 main，harness 已对齐。
- worker 交付必须在独立 worktree：假 bridge 若把 worktree 指向主克隆，`_head_current` SHA 活体核对（`rev-parse HEAD` + 工作区指纹）会正确判定批准失效并 revoke——同样是防线按预期工作，harness 已对齐。

## 5. 验收对照

G0 = 文档存在且含全链 200/状态流转实证 → 本文档 §3 表格逐项给出 HTTP 码、状态流转与 git 实证，满足。

复跑方式：

```bash
cd <worktree> && PYTHONPATH=. python3 scripts/e2e-approval/run_e2e.py
```
