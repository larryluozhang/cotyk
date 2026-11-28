# SQLite 连接纪律（FIX-LOCKSTORM 2026-11-28）

## 背景

调度器 `[lock-heal] 连接中毒，进程退出待 systemd 重启`（exit42）每晚崩溃
170+ 次。根因：多写者（scheduler tick、API server、G15/LLM 评审线程池
共享 sqlite 连接、feishu_dispatch）并发写同一 sqlite，busy_timeout 不足 +
连接跨线程共享 → SQLITE_BUSY 即自杀。exit42+systemd 只是创可贴（还制造
死租约）。本段根治：统一连接 helper + 锁重试替代自杀。

## 唯一入口：`ledger/db.py`

全仓 `sqlite3.connect` 一律改走 `ledger.db.connect()`，禁止散落裸连接。

| 能力 | 落点 |
|---|---|
| PRAGMA 统一 | `connect()` 内 `apply_pragmas`：WAL + `busy_timeout=30000` + `synchronous=NORMAL`；只读连接跳过 journal 切换 |
| 跨线程守卫 | `GuardedConnection` 记录 owner 线程，跨线程用即抛 `CrossThreadConnectionError`；逃生门 `allow_cross_thread()` 仅限合法串行场景 |
| 每线程连接 | `per_thread_connection()`（threading.local）：G15/LLM 线程池 worker 各开各的，零共享 |
| 锁重试 | `exec_with_lock_retry()`：SQLITE_BUSY/LOCKED 指数退避（0.1→0.4→1.6s，3 次 ≤10s），仍失败才上抛 |
| 观测 | `db_lock_stats()`：重试/耗尽计数 + 等待 p50/p99 ms，挂 `/health` |

## 连接纪律审计清单（sqlite3.connect 调用点）

### 已改走统一 helper（生产代码）
| 文件 | 用途 | 模式 |
|---|---|---|
| `ledger/core.py` | `Ledger.__init__` 主连接 | 读写，守卫开 |
| `ledger/api.py` | `_connect`/`_connect_rw` | 只读/读写 |
| `ledger/g15_worker.py` | `_connect` worker 主循环 | 读写 |
| `ledger/g15_jobs.py` | LLM 评审线程内连接 | per_thread_connection |
| `ledger/recovery_orchestrator.py` | 路由线程池连接 | callable 工厂→per-thread |
| `ledger/recovery_llm_router.py` | conn property 惰性解析 | 支持 callable 工厂 |
| `ledger/plan_flow.py` / `plan_ops.py` | `_connect` | 读写 |
| `ledger/plan_compiler.py` | `resolve_stage_task` | 只读 |
| `ledger/plan_read.py` | 计划读模型 | 只读 |
| `ledger/dispatch_plan_wrap.py` | `existing_plan` | 只读 |
| `ledger/realm_provision.py` | realm 库×4 | 读/写 |
| `ledger/migrate_session_bindings.py` | 迁移 CLI | 读/写 |

### 已改走统一 helper（scripts）
`backup.py`、`restore_check.py`、`ledger_auth_cli.py`、`plan_review.py`、
`fix_materialized_titles.py`、`recovery_shadow_replay.py`、`dispatch_cli.py`、
`idea_discussion_demo.py`

### 保留裸连接（有意）
- `ledger/verifier_config.py::_empty_conn`：`:memory:` 内存降级库，非共享
  文件库，无锁竞争语义。

### 测试专用逃生门（`allow_cross_thread`）
以下测试确知在多线程间**串行**复用同一连接验证语义，显式关守卫：
- `ledger/tests/test_tick_heartbeat.py`（子线程驱动 `_execute_approved`
  验证 watchdog 阻塞观测）
- `ledger/tests/test_terminal_turn_abandon.py`（并发串行化只一胜）
- `ledger/tests/test_recovery_decisions.py`（并发只一胜）
- `tests/test_merge_gate_e2_6.py`（HTTP 线程只读 `get_decision`）

## 长事务纪律

`Ledger` 写事务（`_transition`/`create_task`/`create_attempt`/
`create_recovery_attempt`/`set_dependencies`）为自治短事务（BEGIN
IMMEDIATE→COMMIT），经 `_tx` 统一走锁重试；`in_transaction=True` 参与
外层事务时不整体重试（避免破坏调用方事务）。ssh/HTTP 等 IO 不进写事务
（`_recover_stale_delivery` 已是先探测后短事务的范式）。

## 重试替代自杀

`runner.py` 的 `[lock-heal] exit42` 保留为最后手段；锁冲突在
`exec_with_lock_retry` 层吸收，预期 exit42 触发率归零。观测经
`/health` 的 `db_lock_stats` 暴露。
