# BRIDGE-REG-P1 交付说明（v0.4.0，2026-11-29）

设计定稿：owner+ChatGPT 评审（2026-11-29，/tmp/chatgpt-bridge-reg.txt）。
合同范围 P1：权威注册表 + 派生视图发布 + 调度器热加载 + 向导 G0-G3 闭环 + 单测。
明确不做：撤桥生命周期（P2）；不删 runner.json/resource_registry.json 本体。

## 架构落点

| 模块 | 职责 |
| --- | --- |
| `ledger/bridge_registry.py` | SQLite 权威注册表（bridge_registry 七态机 + bridge_config_generations + config_outbox）；注册变更与 generation 同一事务（BEGIN IMMEDIATE…COMMIT）；派生视图渲染/校验/原子发布（tempfile+fsync+rename+父目录 fsync，manifest 最后）；首启幂等导入；派生文件 vs Registry 对账 diff |
| `ledger/config_reload.py` | 调度器热加载：apply_generation（in-place 切换共享 bridges dict，新任务用新配置；在跑任务旧 client 登记 retired，无引用才释放）；reload_from_request（沿用 realm_control_plane_lease 围栏）；recovery_tick（未发布续发 + 未应用补应用）；record_attempt_config（attempt 入账 dispatch_config_generation+dispatch_bridge_id） |
| `ledger/bridge_acceptance.py` | 验收链 G0-G3 + bridge_acceptance 表（每 Gate passed/pending/failed）；wizard_close_loop 总装；is_dispatchable = overall passed ∧ Registry active |
| `ledger/dispatch.py` | `_registry_gate` validating 门禁（validating 拒普通派单/放 canary；非 active 拒派；无记录放行存量兼容）；attempt 创建后入账 dispatch 配置代次 |
| `ledger/runner.py` | 启动序列：首启幂等导入 legacy 配置 → 发布 → apply 当前 generation；tick 恢复钩子 recovery_tick |
| `ledger/admin_api.py` + `ledger/api.py` | POST /api/v1/admin/bridges/register-wizard（向导闭环）；GET /api/v1/admin/bridges/{route}/acceptance；POST …/acceptance/g3；POST /internal/config/reload；GET /internal/config/status（/internal 挂 app 级，避开 /admin 静态挂载遮蔽） |
| `ledger/config_reconcile.py` | 第 4 类检测：派生文件 vs Registry（derived_runner_stale/derived_registry_stale/derived_not_managed），原有检测保留 |
| `tests/test_bridge_registry_p1.py` | 20 项：表迁移幂等/发布失败可恢复/半发布检测/reload 在跑旧 client 保留/validating 门禁/G0 假 token 401+误连拒收/幂等导入/同事务回滚/Gate 记录 |

## 状态机（bridge_registry.status）

pending → registered → validating → active → draining（P2 撤桥预留）；
任一态 → disabled → registered（重新启用）；retired 终态（P2 才用，upsert 拒绝复活）。
派生视图只收 active/validating/draining；普通派单只放 active；canary 放 validating。

## 发布协议时序

注册变更+generation+outbox 同事务 → publish_generation（staging 双文件 →
_validate_derived 一致性校验 → 原子替换 → generation 标 published=manifest 最后）；
失败标 publication_pending + outbox publish 事件 failed；调度器 tick
recovery_tick 发现 pending_publications 续发（只发最新代次，中间代次补齐语义）。

## 146 部署待办（交付后运维清单）

1. `cd /srv/task-ledger && git pull`（双推后从 origin 拉 v0.4.0）；
2. `systemctl --user restart task-ledger-runner`（调度器）与 API 服务；
3. **清 lease**：重启前确认旧 runner 进程已死（runner:<pid> 租约按 pid 探测自动接管；
   跨机 holder 残留需等 lease_until 过期或手工清 realm_control_plane_lease 行）；
4. **首启导入验证**：看日志 `[bridge-registry] 首启导入 N 桥` +
   `[config-reload] 启动应用 generation=1`；然后：
   - `sqlite3 data/task-ledger.db "SELECT bridge_id,status FROM bridge_registry"`
     应有全部存量桥 active；
   - `head -5 data/runner.json` 应有 `"generated_from": "bridge_registry"` +
     `"generation": 1`（resource_registry.json 同）；
   - `curl -H "Authorization: Bearer <dispatcher>" localhost:8801/internal/config/status`
     应见 desired=applied=1，pending 两列空；
5. 对账验证：次日 config_drift 卡不应出现 derived_* 类（出现即发布未收敛，按
   suggested_action 处理）；
6. 向导验证：管理台「+ 添加桥」走 register-wizard 端点，G0-G2 应即时 passed，
   G3 canary 跑通后桥转 active。

## 回滚

代码回滚即恢复 runner.json 手工时代：两个派生文件含 generation 头但旧代码忽略
多余字段，bridges 段语义不变；bridge_registry 等四表留存无害（旧代码不读）。
