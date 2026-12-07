# family realm token（rtk_76bda600…）历史操作审计报告

> 日期：2026-11-29。性质：**只读分析**（ADR-REALM-v1 M5 前置补偿控制任务 §3）。
> 数据源：146 生产库（realms/default + realms/family 的 events /
> pairing_sessions / capability_grants / bridge_config_generations /
> realm_token_bindings）+ task-ledger-inbox 服务 journal 访问日志。
> 审计对象：family realm 管理员 token（`realm_token_bindings` 在册，
> 绑定 realm=family，principal=dispatcher:family-admin，绑定建立于
> 2026-11-26T13:27:22Z，token_hash sha256:ba46ac15…70faa9）。

## 0. 结论（TL;DR）

- family token 历史上被当作**全量 admin** 使用（V1 事故面实证）：
  可跨 realm 建配对码、列全部 realm、查全部桥、调 config reload。
- **发现 1 笔 owner 操作清单之外的写操作**：`pair-5ea9c1fdf440`
  （2026-11-29T05:23:32Z，为 family realm 建 client 配对码，可见主机含
  beelink:kimi，**至今未兑换、未吊销**）。owner 已知情并吊销的
  `pair-05e505aef1a5` 之外，此码需要 owner 确认是否本人所建；
  若非本人操作应立即吊销（`POST /api/v1/pairing/revoke`）。
- 未发现 config reload、桥配置变更、realm 开通、任务派发由 family
  token 发起的直接证据（这些端点的访问日志源 IP 均为 127.0.0.1，
  即本机调度器/部署脚本，或 token 归属无法与 family token 区分——
  见 §3 归因限制）。

## 1. family token 能力面（事故前）

`realm_token_bindings` 绑定 family realm 的 token（rtk_ 前缀）在
补偿闸落地前享有：

| 能力 | 端点 | 事故前行为 |
|---|---|---|
| 跨 realm 建配对码 | POST /api/v1/pairing/sessions | `is_admin` 只看 token_kind=='dispatcher' → realm dispatcher 被当全量 admin，body.realm_id 任意 |
| 列全部 realm | GET /api/v1/admin/realms | require_caps 对 dispatcher 放行 → 全量清单 |
| 开通新 realm | POST /api/v1/admin/realms | 同上 |
| 桥管理写 | PUT /bridges/{route}/config、POST /bridges/{route}/restart、register-wizard、生命周期写 | 同上 |
| config reload | POST /internal/config/reload | 同上 |
| 全部桥清单 | GET /api/v1/pairing/available-hosts、GET /api/v1/admin/bridges | 同上 |

静态 token 经 `map_static_token_context` 统一映射为 legacy_bridge
principal（auth.py 已标 transitional），审计事件 actor 一律落
`legacy_bridge`——**无法在事件流中区分根 dispatcher 与 family token**，
这是本次归因的核心限制（§3）。

## 2. 操作时间线（2026-11-26 → 2026-11-29，UTC）

### 2.1 配对码创建（default 库 pairing_sessions，actor=legacy_bridge）

| 时间 (UTC) | session_id | realm_id | 兑换 | 备注 |
|---|---|---|---|---|
| 11-28 02:30:23 | pair-a9bfd2261994 | family | 未兑换 | |
| 11-28 02:32:41 | pair-4de15dd8b0c6 | family | 未兑换 | |
| 11-28 02:37:44 | pair-96773db82c3f | family | **兑换×2** | 02:38:14 / 02:38:32 两台 client 入网 |
| 11-28 02:38:38 | pair-b9565e232733 | family | 未兑换 | |
| 11-28 02:45:06 | pair-84cc8168a123 | family | 兑换×1 | visible_hosts 仅 mac:kimi |
| 11-28 03:06:54 | pair-42d0e111414a | family | 未兑换 | |
| 11-28 03:18:03 | pair-5cc32f00fe32 | family | 未兑换 | |
| 11-28 03:46:21 | pair-c43bbd637024 | family | 兑换×1 | |
| 11-28 23:21:38 | pair-0cd139fc2d27 | **default** | 兑换×1 | 跨 realm 建码实证（V1 面①） |
| 11-28 23:27:41 | pair-8b6b3f48e748 | **default** | 兑换×1 | 跨 realm 建码实证 |
| **11-29 05:23:32** | **pair-5ea9c1fdf440** | family | **未兑换、未吊销** | **owner 清单外操作，待确认** |
| 11-29 04:42:43 | pair-05e505aef1a5 | default（落在 family 库） | 未兑换，**已吊销**（04:42:51） | owner 已知的 PoC 测试码 |

family realm 配对码的 visible_hosts 多为
`[mac:kimi, mac:claude, mac:codex, 146:claude]`（11-29 起含
beelink:kimi）——即 family token 持卡人对**全部桥主机**可见可选
（V1 面③的 available-hosts 全量泄露实证）。

### 2.2 config reload（default 库 bridge_config_generations）

| generation | created | published | applied | 来源 IP |
|---|---|---|---|---|
| 1 | 11-29 01:08:30 | 01:08:30 | 01:44:01 | journal 显示 11-29 09:16/09:20（北京）两次 POST /internal/config/reload 均来自 **127.0.0.1**（本机部署/调度器） |

无 family token 触发 config reload 的证据（全部 reload 调用源 IP 为
本机回环）。

### 2.3 桥配置变更（default 库 events，aggregate_type=bridge_admin）

| 时间 (UTC) | 事件 | 对象 |
|---|---|---|
| 11-28 09:05:20 | config_updated | mac:kimi |
| 11-28 17:08:52 | config_updated | mac:codex |
| 11-28 17:09:19 | restart_manual | mac:codex |
| 11-28 18:05 → 23:54 | remote_install.failed ×12 → done ×1 | x1:kimi（SSH 代装返工任务，owner 知情） |

actor 均为 legacy_bridge；操作内容与 owner 当日的桥注册生命周期
P1/P2、SSH 代装返工任务时间线吻合，无异常对象。

### 2.4 realm 操作

- family realm 本体：2026-11-26T13:27:22Z provision（绑定表 +
  family 库 grant 同时建立），此后无新 realm 开通事件
  （default 库无 realm.provisioned 记录——该审计事件 11-29 才随
  BRIDGE-REG-P2 落地，此前开通不落事件）。
- GET /api/v1/admin/realms 在 journal 中出现频繁（11-28 14:16 起，
  源 IP 100.73.220.23 = tailnet 内 owner 设备），family token 是否
  调用无法区分（见 §3）。

### 2.5 任务派发

- family 库 tasks 表**为空**——family realm 下无任务派发。
- default 库 11-26 起任务均为 owner 既有工作流（桥注册 P1/P2、
  SSH 代装返工、配置漂移对账等），无 family realm 来源任务。

## 3. 归因限制（必须如实声明）

1. **actor 坍缩**：所有静态 token 经 map_static_token_context 映射为
   legacy_bridge，事件流无法区分根 dispatcher 与 family token。
   本报告按"端点访问日志源 IP + owner 操作时间线 + family 库副作用"
   三角归因；凡 127.0.0.1 来源的写操作（config reload、pair-05e505aef1a5
   创建/吊销）归本机部署/PoC 行为。
2. **100.73.220.23**（tailnet owner 设备）发起的 GET /admin/realms、
   GET /available-hosts 无法区分用的是根 dispatcher 还是 family token。
3. 补偿闸落地后（本任务），authz.global_admin_denied 事件将带
   realm_id + endpoint + origin_principal，归因能力恢复。

## 4. 待 owner 确认事项

| # | 事项 | 建议动作 |
|---|---|---|
| 1 | `pair-5ea9c1fdf440`（11-29 05:23:32Z，family realm client 码，visible_hosts 含 beelink:kimi，未兑换未吊销）是否本人所建 | 若非本人：`POST /api/v1/pairing/revoke {"session_id":"pair-5ea9c1fdf440"}`（根 dispatcher token） |
| 2 | 11-28 23:21/23:27 两笔 **default realm** 配对码（pair-0cd139fc2d27 / pair-8b6b3f48e748，各兑换 1 台 client）是否本人操作 | 若非本人：吊销对应 device grant（device:client:pair-0cd139fc2d27 / pair-8b6b3f48e748） |
| 3 | family token 是否曾分发给 owner 之外的人 | 若是，建议轮换：`provision_realm` 幂等重发（删 realm-family.dispatcher.token 后重跑） |

## 5. 审计方法（可复跑）

```bash
# default 库：配对/桥管理/绑定
sqlite3 -header data/realms/default/task-ledger.db \
  "SELECT * FROM pairing_sessions ORDER BY created_at"
sqlite3 -header data/realms/default/task-ledger.db \
  "SELECT event_type,aggregate_id,actor_id,occurred_at FROM events
   WHERE aggregate_type IN ('pairing','bridge_admin','authz')
      OR event_type LIKE 'realm%' ORDER BY occurred_at"
sqlite3 -header data/realms/default/task-ledger.db \
  "SELECT token_hash,realm_id,principal_id,created_at FROM realm_token_bindings"
# family 库：全部事件与任务
sqlite3 -header data/realms/family/task-ledger.db \
  "SELECT event_type,aggregate_id,actor_id,occurred_at FROM events ORDER BY occurred_at"
sqlite3 data/realms/family/task-ledger.db "SELECT COUNT(*) FROM tasks"
# 访问日志
journalctl --user -u task-ledger-inbox.service --since 2026-11-26 --no-pager \
  | grep -E "pairing/sessions|admin/realms|config/reload|available-hosts"
```
