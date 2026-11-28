# CP-AUTH-01 交付报告：Capability 授权体系，切断"SSH 即派工"

> 日期：2026-11-20（北京时间）。工作目录：bridge worktree
> `bridge/8bc762a0d9654d2194aaf6f0e802b7ed`（基线 origin/main，主克隆未动）。
> 设计依据：`~/Documents/gpt-产品化两问-20261119.md` Q1 章（capability 模型）
> + 主控修正的分期排布。

## 1. 分期对照表

| 分期 | 内容（合同） | 状态 | 落点 |
|---|---|---|---|
| P0① | dispatch_cli dispatcher token 校验，无 token 拒派 | ✅ 已实施 | `scripts/dispatch_cli.py:299`（token 闸，exit 3）；`ledger/auth.py` ensure/verify_dispatcher_token |
| P0① | owner 签发长期 token → deck 600 权限文件 | ✅ 已实施 | `scripts/ledger_auth_cli.py ensure-dispatcher-token`；`data/dispatcher.token`（0600），grant 记 sha256 |
| P0② | 工人运行环境 deck ssh 通道盘点并移除 | 📋 清单已出 | `docs/cp-auth-01-ssh-inventory.md`（代码侧确认无需移除的是 service 合法通道；worker 私钥盘点 3 项遗留待现场） |
| P1 | capability_grants 表（principal/capability/scope/constraints/parent_grant/有效期/撤销） | ✅ 已实施 | `ledger/auth.py` DDL + `ledger/schema.sql` 追加；五类 Principal 枚举 owner/dispatcher/worker/bridge_host/service |
| P1 | 账本签发短期 Ed25519 token（5-15min，jti 去重） | ✅ 已实施 | `ledger/auth.py` issue/verify_capability_token（账本独立签名身份 `data/ledger_signing.key` 0600；TTL 上限 900s；jti 去重表 `capability_tokens_used`，撤销 grant 后 token 即失效） |
| P1 | API 写操作鉴权中间件 | ✅ 已实施 | `ledger/api.py` `_authenticate` + `require_caps`：全部写端点要求 Bearer；任务流端点（task action/plan start/schedule/reassign/contract adopt）对短 token 加 scope 闸；`LEDGER_API_AUTH=0` 过渡开关 |
| P1 | `--run-at` 定时权限独立 scope | ✅ 已实施 | `task.schedule` 独立 capability；CLI 给了 --run-at/scheduled 而 token 无该 scope → exit 3 |
| 配套 | budget 双账（cash+quota）入 contract 与 capability_grants | ✅ 已实施 | CLI `--cash-budget-usd / --quota-max-requests / --quota-max-tokens` → `contract["budget"]`；grant constraints_json 同构（单测 test_budget_dual_account） |
| P2 | admin 应急 API 方案（替代 SQL 手术，全审计） | 📝 设计留档未实施 | `docs/cp-auth-01-p2-admin-api-design.md` |
| P2 | SQL 直连关闭迁移步骤（先有 admin API 再关，顺序不可反） | 📝 设计留档未实施 | 同上 M1-M7 表 |

## 2. 关键设计决定

1. **长期 dispatcher token 只存 sha256 进 grant**：600 文件泄露可单独撤销重发，账本里无明文。
2. **签名身份独立**：Ed25519 seed 是账本自己的（`LEDGER_SIGNING_KEY`），不复用任何 Bridge Host 设备私钥——符合设计 §1.2C。
3. **jti 去重分层**：API 中间件只做无状态校验（签名/过期/grant 撤销），jti 一次性消耗留给调用方 `mark_used=True`（如未来一次性审批凭证），避免每请求烧掉 token。
4. **对象级审批 token（MR/plan approval_token）不废除**：与 Bearer 鉴权叠加，是逐对象凭证；Bearer 是逐主体凭证（报告 2.4 后续收紧项：短期化）。

## 3. G0 验证（单测）

- `ledger/tests/test_cp_auth.py`：**16 passed**——token 签发/校验/过期/篡改/jti 重放/scope 缺失/grant 撤销/TTL 封顶/预算双账；dispatch_cli 无 token exit 3；API 401/403/放行/开关。
- `scripts/dispatch_cli.py --self-test`：**13 项断言通过**（原 free_window/ISO 两路径 + 新增 token 闸路径 4 项）。
- 全量回归：`ledger/tests + tests` **324 passed，15 failed**——失败集合与 origin/main 基线**逐条一致**（diff 为空，均为既有 e2/ 门禁类失败，与本单无关）。

## 4. 上线动作（deck，运维手执行）

```bash
# 首次签发（owner 在 deck 上）：
LEDGER_DB=~/task-ledger/data/task-ledger.db \
  python3 scripts/ledger_auth_cli.py ensure-dispatcher-token
# → data/dispatcher.token（600）；之后 dispatch_cli 无 token 即拒派
```

注意：token 闸生效前必须先签发，否则所有派工（含自动化）都会 exit 3——这是刻意的切断动作。

## 5. 遗留事项（不在本单）

1. `dispatch_nl`（飞书自然语言派工）通道接同一 token 闸；
2. mac/146 现场 worker 私钥盘点（清单 §2.2/2.4）；
3. AGENTS.md 派工 SOP 补鉴权说明（全局文件，主控改）；
4. app 双端接入 Bearer（长期 token 或短期 token 换发）；
5. P2 admin API 实施（设计已冻结）。
