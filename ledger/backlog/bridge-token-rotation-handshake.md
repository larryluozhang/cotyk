# TOKEN-ROT-01：桥静态 token 轮换握手断裂——轮换后注册表不跟随，双向 401

登记：2026-12-07（146:claude 实证事故）｜优先级：高｜类型：bug
依赖：无｜建议后端：codex/mac

## 事故
2026-12-07 08:19，146:claude 桥自行轮换静态 token（~/.claude-bridge/token
更新，旧值留 bak）。但：
1. task-ledger 注册表 token_file（data/bridge-146-claude.token）仍存旧值
   → bridge-proxy 持旧 token 转发 → 客户端全部 401「token无效或已过期」；
2. 桥持新 token 调 POST /bridges/{id}/token:refresh 登记，账本按注册表
   旧值比对 → 401，audit 刷 ledger_token_refresh_failed 两小时。
人工对齐注册表+重启桥才恢复（hotfix 见 data/hotfixes.log 2026-12-07）。

## 根因
轮换流程顺序错误：桥**先本地生效新 token，再向账本登记**；登记凭证与
注册表比对必然失败（账本只认旧值），且无回滚——三方永久分叉。

## 方案（二选一，评审定）
A. 两阶段轮换：桥生成新 token → 调 token:refresh **持旧 token** 预登记
   （账本存 pending_new）→ 账本确认后桥才切换本地生效 → 账本原子替换
   token_file；任一步失败回滚旧 token。
B. legacy_static 桥禁止自行轮换：轮换只能由账本侧发起（管理台/CLI），
   桥被动接收；桥侧检测到本地 token 与账本不符时告警而非自换。

## 验证
- 单测：模拟轮换全流程，任一环节失败三方保持一致（旧值或新值，无中间态）；
- 实测：对 146:claude 触发一次轮换，客户端无 401 窗口；
- 回归：bridge-proxy / token:refresh 既有测试全绿。
