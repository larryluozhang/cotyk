# BRIDGE-REG-P2 交付说明：撤桥对称生命周期（Drain→Retire，禁止 Delete）

版本：v0.5.0（2026-11-29）。前置：BRIDGE-REG-P1（v0.4.0）已 merged——
bridge_registry 表/状态机/发布协议/reload API 可用。

## 对称语义

| | 注册（P1） | 撤桥（P2） |
|---|---|---|
| 入口 | register-wizard（G0 身份） | POST /bridges/{route}/drain |
| 状态链 | registered→validating→active | active→draining→retired |
| 生效确认 | G1 发布 + G2 调度器应用 | 发布 + 调度器应用确认（fail closed） |
| 终态 | active（可调度） | retired（永久保留审计，bridge_id 永不复用） |

旁路：draining→disabled（可选暂停）；disabled→retired（停用桥直退）；
人工强制隔离 = draining 暴力入口（二次确认，明确标注可能中断在途任务）。

## 状态机铁律

- `start_drain` 是 active→draining 唯一入口（裸 transition_status 拒收
  draining）；`finalize_retire` 是 →retired 唯一入口（裸迁移拒收）。
- draining 立即阻断新派单：调度门禁 `_registry_gate` 拒
  （bridge_status_draining:*），`dispatchable_routes` 不含 draining；
  派生视图仍含 draining（在途任务继续用旧 client 跑完——reload 语义
  保证在跑 attempt 引用不被替换）。
- drain 幂等：重复 drain 返回当前进度，不重复迁移/发代次。

## drain 完成判定（六项，全过才可 retired）

1. `no_inflight_attempts`：无 running/launching（含 created/suspected）
   attempt 引用该桥（host_id 或 dispatch_bridge_id 匹配）；
2. `no_pending_result_backfill`：无「任务 dispatched 但桥侧无在跑
   attempt」的未完成结果回传；
3. `no_waiting_response`：无等待 worker/session 响应的在途 attempt
   （wait_kind ∈ WAIT_MACHINE/WAIT_EXTERNAL/UNKNOWN）；
4. `no_open_recovery`：无在途终止/恢复流程（recovery_decisions 开放态
   CREATED/EVIDENCE_READY/PENDING/PROPOSED/AWAITING_HUMAN/APPROVED/
   EXECUTING）；
5. `no_orphan_sessions`：桥上无孤儿 CLI 进程（经桥 API 查活跃会话；
   桥不可达=无法证明无孤儿 → 不算完成，fail closed）；
6. `applied_confirmed`：调度器已确认应用 drain 代次（config_outbox
   reload 事件 status=done；同进程另比对 applied_generation）。Registry
   已 draining 但调度器未确认应用时：管理台不得显示撤桥成功、不得提前
   吊销 token；可 retry_drain_publication 重试，或等恢复钩子。

## token 版本化

- 路径规范：`tokens/<bridge_id>-v<N>.token`（`token_version_path`）。
- 轮换（`issue_token_version`）：签发 v<N+1>（0o600 原子写）+ Registry
  token_file 切新版 + generation/outbox 同事务；旧任务持有的旧 client
  实例继续用旧版至 drain 完成（reload 在跑引用不替换语义保证）。
- 吊销（`revoke_token_version`）：只在 retired 后允许（提前吊销=中断
  在途，fail closed 拒）；吊销=远端鉴权拒绝（桥侧 token 失效）——
  远端吊销通道不可达/失败即抛错或返回 manual_required，绝不只删本地
  文件冒充吊销；本地文件删除只是远端吊销成功后的清扫。

## retired 终态与 bridge_id 复用

- retired 记录永久保留（retired_at + retirement_reason 落账）；
  list_bridges 默认含 retired；retired 不进任何派生视图。
- bridge_id 永不复用：upsert 拒 retired；import_legacy_configs 对已
  存在（含 retired）记录跳过不复活。
- 重新装机两条路：新 registration（新 bridge_id），或
  `reactivate_bridge` 显式重新激活（retired→disabled，退役审计字段
  保留，需重新走 G 链验收才可调度）。

## 管理台

「桥生命周期（注册表）」面板：状态徽章 + drain 进度（六项判定逐项 +
在途任务数）+ 操作按钮。撤桥（drain）/重试发布应用/退役/强制隔离/
重新激活。退役与强制隔离均需输入完整 bridge_id 二次确认；强制隔离
另需 confirm=true 且响应明确标注 may_interrupt_inflight。

## 服务端变更纪律（AGENTS.md）

- VERSION → v0.5.0；CHANGELOG [0.5.0] 段落已补。
- 双推：worktree 分支 commit 后由调度器 MR 流程双推（本仓不直接推
  主克隆）。
- 146 部署待办清单：
  1. 拉取 v0.5.0 并重启 ledger API + 调度器（systemd）；
  2. 首 tick 自动 ensure_schema（无新表，P1 表结构复用；
     bridge_registry 状态机迁移由代码收口，无 DDL 变更）；
  3. 确认 `data/tokens/` 目录存在（token 版本化签发落点；无版本化
     文件的存量桥 token_file 引用保持不变，轮换时才进入版本化）；
  4. 管理台「桥生命周期」面板核对存量桥状态（首启导入应为 active）；
  5. 如需撤桥：管理台点「撤桥(drain)」→ 看 drain 进度六项 → 全绿后
     「退役」；桥侧 token 吊销端点（POST /api/v1/admin/tokens/revoke）
     属桥仓后续任务，未上线前吊销走 manual_required 人工流程；
  6. 回归：PYTHONPATH=. python3 -m pytest tests/test_bridge_retire_p2.py
     tests/test_bridge_registry_p1.py -q 应全绿。

## 单测

`tests/test_bridge_retire_p2.py` 27 例（合同 §4 全覆盖）：
drain 阻断新派单（门禁+派生视图双侧）/在途不受影响+drain 幂等/
drain 完成判定六项逐项/强制隔离二次确认/token 轮换旧任务可用旧版+
吊销远端语义/retired 不消失/bridge_id 复用被拒（upsert+legacy
import 双路）/reactivate 显式流程/裸迁移直达 draining/retired 被拒。
