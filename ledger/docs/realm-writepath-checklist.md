# Realm 写路径补验清单（M5 完成销号版）

> 日期：2026-11-29（M5 收官销号）。配套：docs/adr-REALM-v1.md §5.1、
> §7（M5 实施状态）、docs/security-family-token-audit-20261129.md。
> 口径：**全部写端点逐一路标**，两态——
> - ✅ 已 realm 校验：选库由 VerifiedRealmContext（token→realm 绑定
>   contextvar）决定 + realm fence 默认拒绝 + grant 显式 capability
>   校验，realm token 写操作天然收在本 realm 库；
> - 🔒 fence 终态：global-admin 端点（跨 realm 全局资源）对 realm
>   绑定 token 一律 403 + authz.global_admin_denied 审计——这是
>   fence 终态语义（全局资源不属于任何单一 realm），非临时补偿。
>
> M5 收官变更：legacy_bridge 全权映射退役（所有 principal 走显式
> capability_grants）；P0 denylist 补偿闸退役（被真 fence 取代）；
> family realm Owner 能力包 grant 由迁移补齐（task.dispatch/
> task.read/write/approval.*/pairing.create，scope=realm:family）。

## 1. pairing（/api/v1/pairing）

| 端点 | 状态 | 说明 |
|---|---|---|
| POST /sessions | ✅ | realm 绑定 token 只能建本 realm 码（body.realm_id != 绑定 realm → 403）；已入网 client 代发限本 realm client 码；根 dispatcher 全量。family Owner 包含 pairing.create，建本 realm 码无缝续跑 |
| POST /redeem | ✅ | 无鉴权（配对码即凭证）；码 hash 落库、兑换原子化；选库由请求绑定决定 |
| GET /manifest | ✅ | 凭设备凭证拉取，绑定选库 |
| POST /revoke | ✅ | admin.ops；绑定 token 只触达本 realm 库会话 |
| GET /available-hosts | ✅ | realm token 只见本 realm 桥（bridge_registry.realm_id 服务端事实，fail closed 回退历史配对并集/空集）；未绑定 token（根 dispatcher/admin.ops capability）全量。M5：realm token 持本 realm 能力即可读本 realm 集（配对建码数据源），无需 admin.ops |
| GET /sessions | ✅ | 绑定选库，只列本 realm 库会话 |

## 2. admin API（/api/v1/admin 与 /admin 别名）

| 端点 | 状态 | 说明 |
|---|---|---|
| GET /realms | ✅ | realm token 只回显本 realm（effective_realm 从已验证 principal 推导）；根 dispatcher/admin.ops capability 全量。realm token 持本 realm 能力即可读本 realm 条目 |
| POST /realms | 🔒 | realm 开通=跨 realm 操作，realm token 403 + 审计（fence 终态） |
| PUT /bridges/{route}/config | 🔒 | 桥配置写=全局（runner.json+default 库），realm token 403 + 审计 |
| POST /bridges/{route}/restart | 🔒 | 桥重启=全局，realm token 403 + 审计 |
| POST /bridges/register-wizard | 🔒 | 注册收尾写 Registry+发布 generation，realm token 403 |
| POST /bridges/{route}/acceptance/g3 | 🔒 | G3 判定置 active，realm token 403 |
| POST /bridge-install-token | 🔒 | 一次性安装 token 签发，realm token 403 |
| POST /bridge-install-remote | 🔒 | SSH 代装，realm token 403 |
| POST /bridges/{route}/drain | 🔒 | 生命周期写，realm token 403 |
| POST /bridges/{route}/drain/retry | 🔒 | 同上 |
| POST /bridges/{route}/retire | 🔒 | 同上 |
| POST /bridges/{route}/force-isolate | 🔒 | 同上 |
| POST /bridges/{route}/reactivate | 🔒 | 同上 |
| POST /bridges/{route}/token/rotate | 🔒 | 同上 |
| POST /bridges/{route}/token/revoke | 🔒 | 同上 |
| PUT /devices/{device_id} | 🔒（M5 销号） | 写回桥改 role/allowed_hosts=跨 realm 全局桥资源，realm token 一律 403（M5 写路径收窄，原 ⚠️ 项清零） |
| POST /grants | ✅（M5 销号） | realm token 写本 realm 库 grants + **issuer 边界**：签发 capability 不得超出签发者自身 bundle（防自签 admin.ops 提权，原 ⚠️ 项清零）；根 dispatcher 不受此限 |
| DELETE /grants/{grant_id} | ✅（M5 销号） | 同上 issuer 边界：realm token 只能吊销本 realm 库内、capability ⊆ 自身 bundle 的 grant（原 ⚠️ 项清零） |
| PUT/DELETE /verifier/config/* | ✅ | verifier 配置带 realm_id 列且写本 realm 库（选库兜底） |
| POST /verifier-llm | ✅ | 同上 |

## 3. 调度器内部端点（/internal）

| 端点 | 状态 | 说明 |
|---|---|---|
| POST /internal/config/reload | 🔒 | 控制面写者专用，realm token 403 + 审计（fence 终态） |
| GET /internal/config/status | ✅ | 只读（绑定 token 读本 realm 库 outbox，无跨 realm 泄露面） |

## 4. 任务/计划/审批写端点（/api/v1，选库兜底 ✅）

以下端点全部经 `_authenticate` 绑定选库 + `_realm_fence_dep`（默认
拒绝）+ require_caps 显式 capability/对象级 token，realm token 写
操作只落本 realm 库，无跨 realm 副作用面：

POST /tasks/{prefix}/action、/tasks/{prefix}/reject、/approve、
/mr/{prefix}/reject、/plans/{prefix}/action|start|schedule|
merge-batch|nodes/*/reassign|reassign-runtime、/contracts/adopt、
/delegation/revoke、/auto-merge/canary、/recovery/decisions/*/
approve|reject、/ideas*（全部）、/push/devices|dispatch、/test。

注：family Owner 能力包显式覆盖 task.dispatch/task.schedule/
task.cancel/task.delegate/plan.submit/plan.approve/task.read/write/
approval.read/approval.decide——家人的记账派单/审批无缝续跑。

## 5. 后台/异步任务 realm 上下文（M5 落地）

- **dispatch 派单**：`fenced_tasks` 消费端重验（对象 realm 戳≠当前
  Realm Context 拒派，T6）；
- **G15 二审 job**：`g15_jobs.origin_realm_id/origin_realm_epoch`
  入队盖戳（库 realm_state 真源，绝不来自消息正文/客户端自报），
  `claim_job` 执行时 + `revalidate_job` 收结果时双重验
  （`verify_job_realm_origin`）——跨 realm/旧 epoch 异步消息拒执行
  （ADR-REALM-003 异步消息条款落地）。

## 6. M5 收官销号确认

1. ~~⚠️ 项清零~~：PUT /devices/{device_id} 挂 global-admin 语义、
   POST/DELETE /grants 补 issuer 边界——**已销号**；
2. ~~denylist → 终态授权~~：global_admin_only 从「补偿闸」转为
   fence 终态组成（realm 绑定 token 访问全局端点一律 403+审计，
   授权依据=显式 capability bundle 不含跨 realm 全局管理权）——
   **已销号**；
3. available-hosts 数据源=bridge_registry.realm_id 服务端事实
   （M4 已落地），fail closed 回退历史配对并集——**已销号**；
4. 审计归因：legacy_bridge 全权映射退役，actor 归因为 grant 真实
   principal（dispatcher:app-main / dispatcher:family-admin /
   device:client:*）——**已销号**；
5. T1-T6 反向测试自动化进门禁（ledger/tests/test_realm_t1_t6.py）——
   **已销号**；ADR-REALM-v1 §5.1 M5 完成登记、family realm 合规化、
   「不得开通第三个 realm」纪律解除（见 ADR §7）。
