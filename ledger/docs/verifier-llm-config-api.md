# RC-07a 验收器 LLM 显式配置面 — API 契约（CP-WEB-01 验收器页签数据源）

服务端实现：`ledger/verifier_config.py`（配置模型/解析/缓存）+ `ledger/admin_api.py`
（路由，prefix `/api/v1/admin`）。鉴权：写操作需 `admin.ops` capability
（Bearer token，CP-AUTH-01）；GET 历史同样要求 `admin.ops`。

## 数据模型

`verifier_llm_config` 表（`ledger/schema.sql`，realm_id 归属，version 递增，
变更即插新版本不覆盖，可回滚）。三级覆盖，优先级：
**tier 覆盖 > gate 覆盖 > 全局默认 > 内置默认**。

- gates：`g15_recovery_judge` / `recovery_triage` / `g2_judge`
- risk_tiers：`low` / `high`
- 每层字段：`model_id`（网关模型名）、`gateway_url`、`concurrency_limit`、
  `timeout_s`、`per_call_budget_usd`、`daily_budget_usd`

内置默认（=现有行为，无任何配置行时完全一致）：
`model_id=claude-sonnet-4-5`，`gateway_url=http://100.111.255.71:3001`，
`timeout_s=170`。

## RC-13 兼容端点

新增 `GET/POST /api/v1/admin/verifier-llm`（以及既有 `/admin` 运维别名），
body/解析链契约见 `docs/recovery-llm-triage-rc13.md`。旧端点保留。
消费缓存按连接隔离，并以三层 version 指纹穿透 TTL；不再因 TTL 继续消费旧版。

## 端点

### GET /api/v1/admin/verifier/config（需 admin.ops）

当前生效配置三级展开：

```json
{
  "realm_id": "default",
  "layers": {
    "global": {"model_id": "...", "gateway_url": "...", "concurrency_limit": 4,
               "timeout_s": 170, "per_call_budget_usd": 0.5,
               "daily_budget_usd": 20.0, "source": "global|builtin",
               "version": 3, "updated_by": "...", "updated_at": "..."},
    "gates": {"g15_recovery_judge": {"source": "gate|builtin", "...": "..."},
              "recovery_triage": {...}, "g2_judge": {...}},
    "tiers": {"g2_judge": {"low": {...}, "high": {...}}, "...": {...}}
  }
}
```

### PUT /api/v1/admin/verifier/config/{scope_path}（需 admin.ops）

`scope_path` ∈ `global` | `gate/{gate}` | `tier/{gate}/{risk_tier}`。
Body 为上述层字段子集（至少一项）。校验：
- gate/tier 非法 → 400
- `daily_budget_usd` < `per_call_budget_usd`（超预算档位）→ 400 拒绝保存
成功后插新 version 并写 events 审计（`aggregate_type='verifier_config'`，
payload 含新旧值 diff），返回新版本完整层记录。

### DELETE /api/v1/admin/verifier/config/{scope_path}（需 admin.ops）

清除该层覆盖，回退下层/内置默认；同样写审计事件。

### GET /api/v1/admin/verifier/models（需 admin.ops）

模型目录：从网关（`GET {gateway_url}/v1/models`，默认
`100.111.255.71:3001`）拉可用模型清单，缓存 300s；拉取失败降级为上次
缓存（响应含 `degraded: true` + `error`）。管理台验收器页签下拉框消费。

### GET /api/v1/admin/verifier/history（需 admin.ops）

变更历史（events 中 `aggregate_type='verifier_config'`），每条含
`changed_at / updated_by / scope_path / action / old / new`。

## 消费端

`ledger/verifier_config.complete_for_verifier(gate, prompt, risk_tier=None,
system=None)`：读配置（进程内缓存 60s 刷新）→ 有显式配置行按
`gateway_url + model_id` 直调网关；builtin 回落
`model_provider.complete_for_purpose` 现有路由（行为不变）。
当前接入点：`ledger/gates.py` G2 `judge_mode=llm` 直连评判
（gate=`g2_judge`，risk_tier 取合同 `risk_tier`）。

## OpenAPI 片段

```yaml
/api/v1/admin/verifier/config:
  get:
    security: [{bearerAuth: []}]
    responses: {200: {description: 三级展开当前生效配置}}
/api/v1/admin/verifier/config/{scope_path}:
  put:
    parameters: [{name: scope_path, in: path, required: true,
                  schema: {type: string, example: tier/g2_judge/high}}]
    requestBody: {content: {application/json: {schema: VerifierLayerPatch}}}
    responses: {200: 新版本层记录, 400: 非法gate/tier或超预算, 401: 无token, 403: 缺admin.ops}
  delete:
    responses: {200: 已清除, 401: 无token, 403: 缺admin.ops}
/api/v1/admin/verifier/models:
  get: {responses: {200: {description: 模型目录（可能degraded降级）}}}
/api/v1/admin/verifier/history:
  get: {responses: {200: {description: 变更审计历史}}}
```
