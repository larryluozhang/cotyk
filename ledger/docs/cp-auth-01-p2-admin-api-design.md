# CP-AUTH-01 P2 设计留档：Admin 应急 API + SQL 直连关闭迁移

> 状态：设计定稿，本单不实施（主控修正的分期：P2 先出方案留档）。
> 背景：2026-11-19 一日五场 SQL 手术救场——直接改库不可审计、不可重放、
> 绕过状态机 CAS，是运维债务的正规化缺口。
> 日期：2026-11-20（北京时间）

## 1. Admin 应急 API 设计

定位：替代直接 SQL 手术的正规化通道。**全审计、白名单动作、owner 专用**。

### 1.1 Principal 与授权

- 专用 Principal：`owner`（human），长期 token 存 600 文件
  （`data/owner.token`，grant capability = `admin.ops`）；
- 走 CP-AUTH-01 同一 `capability_grants` / `capability_tokens_used` 体系；
- 新增 capability `admin.ops` 进 `ledger/auth.py CAPABILITIES` 枚举；
- 每个写端点 `Depends(require_caps('admin.ops'))`，无 Bearer 一律 401。

### 1.2 端点白名单（首批）

| 动作 | 端点 | 说明 |
|---|---|---|
| 状态矫正 | `POST /api/v1/admin/tasks/{prefix}/transition` | 只允许走 `TASK_TRANSITIONS` 合法边（复用 ledger.core 校验），非法边 409 |
| attempt 矫正 | `POST /api/v1/admin/attempts/{prefix}/transition` | 同上，ATTEMPT_TRANSITIONS |
| 卡死解锁 | `POST /api/v1/admin/attempts/{prefix}/heartbeat` | 手工续租约（lease_until = now+5min） |
| 事件补账 | `POST /api/v1/admin/events/repair` | 幂等键冲突时返回已有事件，禁止改历史事件 |
| 幂等键清障 | `DELETE /api/v1/admin/idempotency/{key}` | 仅允许删"未关联聚合"的孤儿键 |
| 只读诊断 | `GET /api/v1/admin/dump/{aggregate_type}/{id}` | 聚合全事件流导出 |

**不做**的：任意 SQL 透传、UPDATE 原文、DELETE 聚合根。白名单外一律 403。

### 1.3 全审计

每次 admin 写操作写两条不可变记录：

1. `events` 表：`aggregate_type='admin'`，payload 含
   `{action, target, before_state, after_state, actor, reason}`
   —— reason 必填（body 字段），缺失 400；
2. `admin_audit` 表（新）：完整请求 JSON + response JSON + 请求源 IP，
   append-only（无 UPDATE/DELETE 权限路径）。

### 1.4 附加约束

- 危险动作（transition 到终态、heartbeat）需二次确认头
  `X-Admin-Confirm: <aggregate_id>`；
- 频控：同一 target 60s 内至多一次写（SQLite 表做去重）；
- 返回体永远带 `audit_event_id`，通知 owner（复用 push outbox / app）。

## 2. SQL 直连关闭迁移步骤（顺序不可反）

原则：**先有 admin API 且生产验证过，才能关 SQL 直连**。

| 阶段 | 动作 | 前置条件 |
|---|---|---|
| M1 | admin API 上线（上述白名单），只增不开 | 本设计评审通过 |
| M2 | 运行 2 周：真实手术需求全部走 API，记录命中/缺动作 | M1 部署 |
| M3 | 补齐 M2 暴露的缺失动作，重新跑 2 周观察窗 | M2 无未覆盖动作 |
| M4 | `data/task-ledger.db` 属主改 ledger 专用 OS 用户，`chmod 600 db/wal/shm` | M3 观察窗零 SQL 手术 |
| M5 | SSH 运维账户与 agent 执行账户分离：撤销 agents 对 ledger OS 用户的 sudo/等效权限 | M4 完成并核对 sudoers |
| M6 | 调度器/runner/app 全部经 API 或专用服务账户读写；SQLite 仅 ledger 服务账户可写 | M5 |
| M7 | 关闭直连：对外（agents）只留 API 端口；SSH 仅运维通道（不落 ledger 文件路径） | M6 全部验证 |

回滚：任一阶段发现 API 覆盖不了真实需求 → 回退到上一阶段（SQL 直连在 M7 前始终保留兜底）。

## 3. 与 CP-AUTH-01 已交付部分的关系

- P0：dispatch_cli token 闸 + 长期 dispatcher token（已实施，本单）；
- P1：capability_grants + 短期 Ed25519 token + API 写操作鉴权（已实施，本单）；
- P2：admin API + SQL 关闭（本文档，未实施）；
- admin.ops capability、owner.token、admin_audit 表为 P2 实施时的增量，不与本单代码冲突。
