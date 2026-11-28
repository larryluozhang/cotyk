# ADR-REALM-v1：Realm 架构（联邦化隐私/配对/授权定案）

> 状态：已冻结（2026-11-20，与 ChatGPT 两轮评审后收敛）
> 前置阅读：docs/product-positioning.md、CP-AUTH-01-报告.md、fed-p0-registry-gap.md

## 0. 核心定义

**Realm 是管理权、账本和服务身份的边界；Project 是工作内容的边界。两者不混。**

```
Owner
 └── Realm: Personal COTYK
       ├── Project: COTYK / 店小虾客服 / 神学作业
       ├── Hosts: mac / 146 / 零刻 / deck
       ├── Ledger(:9300) / Registry(:9400) / Bridges
       └── Memos（一池多 Scope）
```

单 Owner 多项目 = 一个 Realm 内多个 Project，不需要多 Realm。

## 1. 四项决策（冻结版）

| 决策 | 冻结定义 |
|---|---|
| D1 账本地址服务端化 | 客户端不配账本地址。桥 `GET /api/v1/server-info`（旧 token 可鉴权）返回**账本签署的 Realm Manifest**（realm_id/realm_epoch/manifest_version/expires_at/signature）；客户端验签+缓存+last-known-good。**删除静默"同主机:9300推导"**（桥失联时可能推导进错误 Realm，与 D4 矛盾）。客户端覆盖项仅作逃生舱 |
| D2 每 Realm 一次配对 | Realm / Principal / Device 三层分离：配对=Device Membership，用户权限=Principal Membership，两者不混。app 的 7 个主机档案收敛为 1 个 Realm Profile；主机/CLI 列表从服务端目录发现；展示 Eligible Targets（能力∩授权∩就绪状态），非裸目录。**设备密钥按 Realm 派生**（防跨 Realm 稳定追踪标识）。**桥实例单 Realm**（一机可跑多实例，身份/session/worktree/凭证不共享） |
| D3 权限真源在服务端 | 三角色（Owner/Operator/Viewer）是 **Capability Bundle 模板**，非最终授权真相。require_caps 闸在所有写端点；客户端按 capability 显隐入口。Token 限 audience（registry token ≠ ledger token）。**持久授权事实（grant）与短期凭证分离**，异步任务执行时重建 Realm Context。Agent 执行权限（放权/逐步确认）是另一轴，由 CLI/桥按合同 enforcement |
| D4 账本每 Realm 独立 | 一 Realm 一 SQLite（单进程多库，库选择来自验证后的 Realm Context，**绝不来自客户端 realm_id**）。禁止跨 Realm DAG 依赖；跨 Realm 交付=显式导出/导入，非分布式事务。SQLite WAL 不放网络文件系统；不用 ATTACH 跨库事务 |

## 2. 三项新增机制（P0）

- **ADR-REALM-001 Realm Authority & Signed Manifest**：Realm 独立 Ed25519 签名身份（与桥日常密钥分离）；桥只传递不拥有 Manifest；realm_id 永不变，迁移/恢复时 realm_epoch 递增
- **ADR-REALM-002 Principal/Device/Membership 分离**：VerifiedRealmContext = realm_id + principal + membership + device + role_bundle + authz_epoch + policy_version，每请求服务端建立、不可被下游覆盖
- **ADR-REALM-003 Realm Fence**：realm_id+realm_epoch 贯穿所有对象（tasks/events/artifacts/grants/idempotency/scheduler_jobs/bridge_registrations/session_bindings/memos/push_subscriptions，含异步消息——消费端重验，不只信消息正文）；控制面单写者租约防备份恢复脑裂；旧 epoch 实例拒写

## 3. Memos 隔离（单 Owner 结论）

不做硬隔离（不拆库/拆索引），加元数据 + 检索层过滤：

- 每条记忆：`realm_id / knowledge_scope(principal|project|realm) / project_id`
- **过滤发生在语义检索之前**（非 prompt 层）；principal scope 单 Owner 时可跨项目用；project scope 默认限本项目，显式 related_projects 才扩
- 存量渐进分类，判不了的标 `legacy_unclassified`，不清空历史
- 第二 Owner 出现时升级：principal scope 按人隔离，worker 只读合同授权的 project scope

## 4. 明确不做（过度设计清单）

跨 Realm artifact handoff / Saga 补偿 / 每 Realm 独立账本进程 / Platform Operator / 全局 SSO·IdP / ABAC 引擎 / 完整 PKI / 跨网自动发现 / Registry 集群。保留扩展接口不实现。

## 5. 迁移路径（不重配 7 遍）

| 步 | 内容 | 兼容性 |
|---|---|---|
| M0 | 服务端建 default realm 身份（realm_id 固定 UUID、epoch=1、Realm 密钥对） | 旧客户端零感知 |
| M1 | 桥加 `GET /api/v1/server-info`，回账本签署 Manifest | 旧客户端不调用，不受影响 |
| M2 | app 静默收敛：任一旧档案可达桥→取 Manifest 验签→拉 Host Directory→按 host_id/bridge_instance_id/公钥指纹（**不按 IP**）匹配合成 Realm Profile；匹配不上的标 UNVERIFIED 保留不注册 | 无用户操作 |
| M3 | 每 Realm 生成设备密钥（Keystore/Keychain/CNG），旧身份一次性绑定后退役 | 不重新配对 |
| M4 | 桥逐台换短期 host capability token（仅 bridge.heartbeat/session.report/artifact.submit/worker.control，**不含** task.dispatch/grant.manage），审计旧 token 调用后逐台切 | 逐台灰度 |
| M5 | Fence 启用；旧 app 经适配器映射 default realm；**第二个 Realm gated** 直到所有写路径有 realm 校验 | — |

静态万能 token 退场：标 transitional+端点收缩 → 逐桥迁移 → 流量归零整体撤销。铁律：Manifest 不强制旧 app 升级；realm_id 不突然变必填。

## 6. 六个反向测试（验收线）

| # | 注入 | 通过标准 |
|---|---|---|
| T1 | Realm A 客户端访问返回 Realm B Manifest 的桥 | 拒绝 |
| T2 | Realm A 用户提交 Realm B API 请求 | 拒绝 |
| T3 | Realm A token 调 Realm B 账本 | 拒绝 |
| T4 | Realm A 查 Realm B Host 目录 | 不泄露 |
| T5 | Realm A 检索 Realm B 私有记忆 | 无法检索 |
| T6 | 旧 epoch 实例/异步任务继续写 | 被栅栏拒绝 |

另加部署测试：Realm B 迁移失败不坏 Realm A；Realm A 单库恢复不带入 Realm B 数据。

## 7. P0 实施序（5 项，严格按序）

1. Realm Identity + Signed Manifest（账本+桥）
2. Verified Realm Context + 兼容授权（账本；capability_grants 补 realm_id/audience/authz_epoch）
3. Realm Database Router（账本）
4. Registry Realm Authorization（注册表+桥）
5. Realm Epoch Fence + Memos Scope（全层）

实施四阶段（细）：固定 Realm 身份 → 客户端 Profile 收敛 → 授权模型加固 → Fence 与存储隔离。
