# RC-07 Recovery LLM Router — 模块契约（RC-08/09 消费）

实现：`ledger/recovery_llm_router.py`；测试：`ledger/tests/test_recovery_llm_router.py`（16 项）。

## 配置来源（对齐 RC-07a verifier_llm_config）

- 优先级：risk_tier 覆盖 → gate（recovery_triage）覆盖 → global 覆盖 → 内置默认。
- RC-07a（`ledger/verifier_config.py`）已合并时直接复用其 `resolve_cached`；
  未合并/表缺失时回退内置默认或本地同表直读，行为一致，RC-07a 合入后无需改代码。
- 60s 解析缓存 + 层级 version 指纹即时穿透；同一版本命中带 `cache_hit=true`。
  `invalidate_config_cache()` 可手动清理本地降级缓存；正式 resolver 由
  `verifier_config.invalidate_resolve_cache()` 同步失效。

## 降级链

| 失败类 | 判定 | 行为 |
|---|---|---|
| rate_limited (429) | HTTP 429 | 同档不重试，直接换下一档（zcode → glm-5.3-flash → kimi-k2.8，env `RECOVERY_LLM_LADDER` 可覆盖） |
| server_error (5xx) | HTTP ≥500 | 同档指数退避 1s/2s/4s，最多 3 次后换档 |
| timeout | curl 超时/`-m` 触发 | 直接换档 |
| conn_error | 网络不可达/DNS | 直接换档（不退避） |

全档走完仍失败 → **fail-closed**：`ok=False, suggested_action='ESCALATE_HUMAN'`，
绝不静默重派（ADR 定稿红线：模型不可用致重派=0）。

每次尝试记入 `result.attempt_log`（model/failure_class/attempt/delay_s）；
`result.model_id` 恒为真实生效模型，写投影用 `apply_decision_model_id()`
（RC-04 recovery_decisions 表未建时 no-op）。

## 调用隔离（定稿 §4）

- LLM 调用一律走 `RecoveryLLMQueue`（独立消费线程，并发上限=配置 `concurrency_limit`），
  不在调度 tick 内联，不在任何写事务内（测试断言 `conn.in_transaction is False`）。
- 传输为 curl 子进程（unwalled 网关对 urllib 稳定 502，禁 urllib/requests）。

## 预算熔断

- `daily_budget_usd`：北京时间自然日闸，有 conn 时落 `resource_usage`（复用 budget.py）；
  超限调用前直接 fail-closed。
- `per_call_budget_usd`：按响应 usage 估算超限即拒收（estimated 档兜底）。

## 消费示例

```python
from ledger.recovery_llm_router import RecoveryLLMRouter, RecoveryLLMQueue

router = RecoveryLLMRouter()          # 可注入 transport/sleeper 供测试
queue = RecoveryLLMQueue(router, conn)
future = queue.submit(prompt="...", system="...", risk_tier="high")
res = future.result(timeout=200)      # res.ok / res.model_id / res.attempt_log
```
