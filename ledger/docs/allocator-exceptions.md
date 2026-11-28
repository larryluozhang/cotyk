# aggregate_heads / 事件版本分配——例外与旁路登记清单（R2.5）

本文档是 `INSERT INTO events` 唯一合法写入点（`ledger/event_writer.py`）之外
所有保留直写/旁路的权威登记。守护测试
`ledger/tests/test_event_writer_r25.py::R25GuardTests` 会扫全库，
发现未登记的新裸写入点即测试红。

## 协议总览

- 正版本段（`aggregate_version >= 1`）：只能由
  `event_writer.insert_event` / `allocate_event_version` 写入——
  在调用方写事务内 `INSERT INTO aggregate_heads ... ON CONFLICT
  DO UPDATE SET version=version+1 RETURNING version` 原子分配，
  同事务落 events；任一步失败整体回滚（heads 不前进而事件缺失）。
- 负版本段（`aggregate_version <= -1`）：观测/审计带外事件的旁路，
  由 `event_writer.insert_negative_version_event` 统一写入，
  版本向下生长 `min(0, 现有最小) - 1`，不推进 heads。

## 登记例外（保留直写，均已注释理由）

### 1. 负版本段旁路（经 writer 的负版本 API，不推进 heads）

| 写入点 | 文件 | 理由 |
| --- | --- | --- |
| `attempt.continue_nudge` | `ledger/session_repository.py: record_continue_nudge` | 催促次数是旁路观测信号，不参与 attempt 状态机重放；占正版本段会让纯催促改变聚合版本序列，破坏重放确定性 |
| `contract_auto_adopted` / `task.contract_revision` | `ledger/contract_preflight.py: _apply_contract_revision` | 合同采纳修正是带外审计留痕；采纳重放两次语义不同（revision 已推进），混入正版本段会污染状态序列 |
| KPI 观测流（`write_event`） | `ledger/observability.py` | KPI 事件是旁路信号（schema_version/occurred_at≠recorded_at 契约），不占状态机正版本段；FIX-19b 的消费方按 event_type 统计，不依赖正版本连续性 |

负版本段不计入高水位：`migrate_up` backfill 与 `self_check_heads`
自检只取 `MAX(aggregate_version>0)`，旁路事件再多也不影响分配。

## 已迁移写入点（R2.5 全量清单，原 MAX+1/借行版本直写）

| 聚合 | 文件 | 原方案 |
| --- | --- | --- |
| task.created | `ledger/core.py: _create_task_row` | 手写 v=1 |
| attempt.created | `ledger/core.py: create_attempt` | 手写 v=1 |
| validation.recorded | `ledger/core.py: record_validation` | 手写 v=1 |
| task.*（DAG 旁路） | `ledger/dag.py: record_event` | 借 tasks.version（CAS 列）作事件版本 |
| task.redispatched | `ledger/contract_preflight.py: _apply_contract_revision` | 借 tasks.version+1 |
| session.legacy_session_orphaned | `ledger/migrate_session_bindings.py` | 借 attempts.version+1 |
| attempt.session_terminated | `ledger/plan_ops.py`（reassign 释放路径） | 借 attempts.version+1 |
| plan.*（四条 _event 助手） | `ledger/batch_merge.py` / `plan_flow.py` / `plan_ops.py` / `plan_compiler.py` | 各自 MAX+1 |
| idea.* | `ledger/idea_context.py: _record_event` | MAX+1（FIX-42 注释旧案） |
| recovery_decision.* | `ledger/recovery_decisions.py: _insert_event` | `_next_event_version` MAX+1 |
| verifier_config.* | `ledger/verifier_config.py: write_audit_event` | MAX+1（保留稳定 event_id 语义 `evt-verifier-<hex12>`，writer 新增 event_id 参数） |
| task.title_corrected | `scripts/fix_materialized_titles.py` | MAX+1 |

## 启动自检（T15）

`Ledger.__init__`（`ledger/core.py`）每次打开库即执行：

1. `event_writer.migrate_up(conn)`：建表 + 幂等 backfill
   （`INSERT ... SELECT MAX(正版本) ... ON CONFLICT DO UPDATE`）；
2. `event_writer.self_check_heads(conn)`：per 聚合比对
   `heads` vs `MAX(aggregate_version>0)`；heads 落后（有事件但头没跟上）
   = 存在绕过 writer 的写入，自动 backfill 修复并打印告警
   （调度器侧据 `[ledger] WARN aggregate_heads 漂移` 打指标）。
   heads 安全领先（分配后未落事件/重试回滚）是协议允许的正常态，不告警。
