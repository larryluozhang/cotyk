# GIT-HYGIENE-1：三仓 stale worktree 分支清理报告

日期：2026-11-23（北京时间）
判定流程：分支名哈希 → 146 账本 `events` 表 payload_json 映射 dispatch_id → `tasks.status` 必须 merged/cancelled → `merge_requests` 无 open 卡 → 删除远端/中心仓分支。账本 DB（`~/task-ledger/data/task-ledger.db`）全程只读 sqlite3 查询；本地 worktree 目录与本地分支未动（归 gc_worktree 管）。

## 1. task-ledger.git（146 中心裸仓）— 删 14 条

| 分支 | 任务 | 状态 | 删除 |
|---|---|---|---|
| bridge/00f6a6a9dab8426f96a73d5a26f1d3b2 | （events 映射 dispatch，任务 merged） | merged | ✅ |
| bridge/14ac11ba80a441cfad72c90069da7479 | merged | merged | ✅ |
| bridge/1801bfcd136f4288a7d97ae953801f1b | REALM-P1-4 | cancelled | ✅ |
| bridge/38dc266d88d44dc0ab09f62b597d71e6 | merged | merged | ✅ |
| bridge/5ddc86997bcf465c8d8b1c65090dd411 | CP-AUTHZ-SRV | cancelled | ✅ |
| bridge/5fbf4c68c4c14cffbec79a9cac22566b | merged | merged | ✅ |
| bridge/60cc5287ac8b40f1ad7a318f3adad1b8 | merged | merged | ✅ |
| bridge/623e2d5fbef545b980400508e3ff84f2 | merged | merged | ✅ |
| bridge/6e9d3b0a3d0c4988abd333eb747e6cf1 | merged | merged | ✅ |
| bridge/ad3ee54bd5244b0a9b33105f21a8045f | REALM-P0-2：Verified Realm Context + 兼容授权 | merged | ✅ |
| bridge/c532e0d6509d461f80dd710adc4554f1 | RC-04：Recovery Ledger Schema | merged | ✅ |
| bridge/cc7604bc455b4a5fb49620224bb9dd50 | FIX-EVIDENCE-CHAIN：打回前三源证据链 | merged | ✅ |
| bridge/e5395ce0a3a04f5283c43495248e67f8 | REALM-P0-FINALE：realm 写入侧缝隙封堵 | merged | ✅ |
| candidate/5fbf4c68c4c14cffbec79a9cac22566b | 同 bridge/5fbf4c68 | merged | ✅ |

## 2. kimi-desktop（远端 146:~/git-repos/kimi-mobile-macos.git）— 删 1 条

| 分支 | 任务 | 状态 | 删除 |
|---|---|---|---|
| bridge/dab5159f3d1c41ec9c8a046dbfe489f4 | CP-SLIM-1D：mac桌面端瘦身 | cancelled | ✅ |

## 3. kimi-mobile-app（远端 146:~/git-repos/kimi-mobile-android.git）— 删 3 条

| 分支 | 任务 | 状态 | 删除 |
|---|---|---|---|
| bridge/31b4d1891e4e42758a055e109dc78106 | REALM-P1-2：app 按 capability 显隐入口 | merged | ✅ |
| bridge/3b40ee98b8124096a8551a93bdbfb9d5 | API27-A2：Android 2.7.0 API 适配 | cancelled | ✅ |
| bridge/9d9676effc8b4847ba20b6a82a296c00 | FIX-AND-1：Android 计划区详情补全 | merged | ✅ |

## 跳过清单（不确定一律跳过）

| 仓库 | 分支 | 原因 |
|---|---|---|
| kimi-desktop（远端） | candidate/22b64e9b | tasks.status=merge_conflict，不满足铁律 2 |
| kimi-desktop（远端） | candidate/2584ff2c | tasks.status=merge_conflict，不满足铁律 2 |
| kimi-mobile-app（远端） | fix-idea-save | events 无 dispatch 映射，无法确认任务归属 |

## 删除命令输出摘要

- 中心仓：`git branch -D`（bridge/xxx ×13 + candidate/5fbf4c68）— 14 条均提示已删除（含哈希 7a144b0/55ca918/c7da80e/2c58211/fbff280/de69413/b5867b9/15031b6/824606a/b169a5f/9a1f0ac/9ea0071/7bc464c/de69413）
- desktop：`git push origin --delete bridge/dab5159f…` → `[deleted] bridge/dab5159f3d1c41ec9c8a046dbfe489f4`
- mobile：`git push origin --delete` ×3 → 三条均 `[deleted]`

## 残留确认（实跑 `git branch --no-merged main`）

- task-ledger.git：未合并 bridge/candidate = 0（仓库余 74 分支，均为已合并或范围外分支）
- kimi-desktop 远端：仅剩 candidate/22b64e9b、candidate/2584ff2c（跳过项）
- kimi-mobile-app 远端：仅剩 fix-idea-save（跳过项）
