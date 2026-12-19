# 桌面端双后端实测：B1/B2/B3 渲染与告警核对（2026-12-16）

基线：bd49011（REL-1.1.25）
范围：E2 收尾 B1/B2/B3——/models 按后端分派、cli-config 后端事实源入 provider、配置中心按后端裁剪字段。
实测对象：本机 9100（MAC-claude）与 9102（mac:kimi）双桥；对桥端只读探测，未写桥。

## 桥与认证

| 桥 | 端口 | 档案名 | 档案 route | resolveBackend |
|---|---|---|---|---|
| MAC-claude | 9100 | MAC-claude | (无 route) | claude（type=claude） |
| mac:kimi | 9102 | mac:kimi | (无 route) | kimi（type=kimi） |

Bearer token 从 Keychain 读 host_profile_token.<profileId> 取。

## 断言逐项核对

### A1. /models 后端分派：kimi 后端读 kimi-code config.toml 的 [models]，claude 后端读 claude settings

**请求 URL：** GET http://100.73.220.23:9102/api/v1/models
**响应体片段（截断）：**
```json
{"code":0,"msg":"","data":{"items":[
  {"provider":"kimi","model":"auto:codex","display_name":"auto:codex","max_context_size":1048576,"policy_mode":"ALLOWLIST","pool":"allow"},
  {"provider":"kimi","model":"kimi-code/k3.1-pro","display_name":"kimi-code/k3.1-pro","max_context_size":1048576,"policy_mode":"ALLOWLIST","pool":"allow"},
  {"provider":"kimi","model":"kimi-code/kimi-for-coding","display_name":"kimi-code/kimi-for-coding","max_context_size":1048576,"policy_mode":"ALLOWLIST","pool":"allow"},
  ...共8条,全部 provider=kimi
],"policy_mode":"ALLOWLIST","policy_version":"3"}}
```
**结果：PASS。** 9102 桥返回 8 条模型，全部 provider=kimi。无 claude/codex 条目。与池 model-pool 中 backend=kimi 的 6 条一致，另含 auto:codex 和 unwalled/auto:kimi 两条（也标注 backend=kimi，源于 ledger 池 model_keys 中的 kimi:auto:codex/kimi:unwalled/auto:kimi 条目）。

**请求 URL：** GET http://100.73.220.23:9100/api/v1/models
**响应体片段（截断）：**
```json
{"code":0,"msg":"","data":{"items":[
  {"provider":"claude","model":"auto:cc-classifier","display_name":"auto:cc-classifier","max_context_size":1048576,"policy_mode":"ALLOWLIST","pool":"allow"},
  {"provider":"claude","model":"auto:cc-main","display_name":"auto:cc-main","max_context_size":1048576,"policy_mode":"ALLOWLIST","pool":"allow"},
  {"provider":"claude","model":"auto:claude","display_name":"Claude（网关自动路由）","max_context_size":1048576,"policy_mode":"ALLOWLIST","pool":"allow"}
],"policy_mode":"ALLOWLIST","policy_version":"3"}}
```
**结果：PASS。** 9100 桥返回 3 条模型，全部 provider=claude。无 kimi/codex 条目。

**结论：** 双桥 /models 均已按后端分派，解析器 `Api.parseModelItems`（只读 model/provider/display_name/max_context_size）能正确处理响应。额外字段 policy_mode/pool 被忽略，不干扰。

### A2. 空清单时是否假警告

**数据依据：** 当 `available`（模型清单）为空时，`FederationApi.modelWarning()` 返回 null（`current.isNotEmpty() && available.isNotEmpty() && ...`），`providerMismatchWarning()` 同样返回 null（owners 为空列表不触发警告）。UI 显示中性提示「该主机的模型清单暂不可用（模型下拉仅显示当前值）」。

**验证：** CliConfigBackendTest `empty model list does not produce custom warning` 用例通过（清单空时 custom=null、modelWarning=null）。

**结果：PASS。** 空清单不触发假警告。此行为由单测覆盖且逻辑与实测一致。

### A3. cli-config 面板：backend 是否自动跟随主机只读、不出现硬编码 codex 选项

**请求 URL：** GET http://100.73.220.23:9102/api/v1/cli-config?backend=kimi
**响应体片段（截断）：**
```json
{"code":0,"msg":"","data":{"backend":"codex","config":{"model":"auto:codex","model_provider":"freellmapi",...}}}
```
**请求 URL：** GET http://100.73.220.23:9100/api/v1/cli-config?backend=claude
**响应体片段（截断）：**
```json
{"code":0,"msg":"","data":{"backend":"codex","config":{"model":"auto:codex","model_provider":"freellmapi",...}}}
```

**分析：** 双桥 `/cli-config` 返回 `backend: "codex"` 而忽略了 query 参数 backend。桌面端 CliConfigPanel 的 `backend` 变量由 `FederationApi.resolveBackend(profile)` 从档案 route/name 解析（非响应体），故面板展示的是档案实际后端（kimi 或 claude），不展示响应体中的 codex。面板字段表 `configLabels(backend)` 和 `visibleFieldsFor(backend)` 也按解析后的 backend 裁剪。

**验证：** `CliConfigBackendTest` 用例覆盖：
- `switching host reparses backend and reloads that backend cli config`：切主机 backend 重新解析并重载（PASS）
- `editable fields differ per backend`：codex 全量，kimi/claude 只含 model+model_provider（PASS）
- `claude provider is read-only but model stays editable`（PASS）

**结果：PASS。** 面板 backend 自动跟随主机档案，不硬编码 codex。响应体 backend 与请求 backend 不一致不影响 UI，因 `config.backend` 仅存储不展示。

### A4. cli-config 面板：配置中心按后端裁剪字段

**验证：** `CliConfigBackendTest` 用例覆盖：
- `load cli config only surfaces backend-scoped fields into values`：kimi 后端 values 只含 model/model_provider，codex 专有键进 nested 只读区（PASS）
- `save rejects out-of-scope codex field for kimi locally without request`：kimi 保存 sandbox_mode 本地拒绝不发请求（PASS）
- `kimi save allows only model and provider`（PASS）
- `codex field set unchanged - regression anchor`（PASS）

**实测对照：** 9102 桥返回的 config 含 codex 全量字段（sandbox_mode/approval_policy/model_context_window 等），但桌面端按 kimi 裁剪只显示 model 与 model_provider，codex 专有键进「查看其他脱敏配置（只读）」折叠区。

**结果：PASS。** 配置中心按后端正确裁剪字段，codex 专有键不污染 kimi/claude 面板。

### A5. /model-pool：模型选择器只显示当前对话后端的模型，无 backend 字段的旧条目是否保留

**请求 URL：** GET http://100.111.255.71:9300/api/v1/model-pool（Bearer: registry_token）
**响应体片段（截断）：**
```json
{"code":0,"msg":"","data":{"revision":1797191045,"default_model":"auto:claude","models":[
  {"model_id":"auto:claude","display_name":"Claude（网关自动路由）","cost_tier":"high","backend":"claude","routable_scope":"gateway"},
  {"model_id":"auto:146codex","display_name":"","cost_tier":"unknown","backend":"codex","routable_scope":"gateway"},
  {"model_id":"glm-5.3-flash","display_name":"GLM 5.3 Flash","cost_tier":"low","backend":"codex","routable_scope":"both"},
  {"model_id":"auto:codex","display_name":"","cost_tier":"unknown","backend":"kimi","routable_scope":"gateway"},
  {"model_id":"kimi-code/k3.1-pro","display_name":"","cost_tier":"unknown","backend":"kimi","routable_scope":"both"},
  ...共9条
],"policy_mode":"allowlist","policy_version":3,"grants":[...14条...]}}
```

**过滤结果推演：**
- kimi 档案：可见 auto:codex, kimi-code/k3.1-pro, kimi-code/k3.1-pro-highspeed, kimi-code/kimi-for-coding, unwalled/auto:kimi, zcode/glm-5.3-flash（6条）
- claude 档案：可见 auto:claude（1条）
- codex 档案：可见 auto:146codex, glm-5.3-flash（2条）

无 backend 字段的旧条目在 `filterModelsForBackend` 中因 `it.provider.isEmpty() || it.provider == backend` 对任何后端都保留。当前实测数据无空 backend 条目，该逻辑由单测 `kimiProfileSeesKimiAndBackendlessOnly` 覆盖（PASS）。

**结果：PASS。** 模型选择器按后端过滤正确，无 backend 旧条目保留逻辑由单测覆盖。

### A6. 模型选择器 `routable_scope` 过滤（补充核对）

当前实测数据中 gateway-only 的 auto:claude/auto:146codex/auto:codex 在 native 会话被过滤，由 `ModelRoutableScopeTest` 单测覆盖（PASS）。

## 修正点

**G0 构建门禁修复（gradlew，1 行）。** 上轮 G0 门禁报 "Unable to locate a Java Runtime"——调度器在干净环境（无 JAVA_HOME、PATH 仅 /usr/bin/java stub）执行 `./gradlew` 时，`gradlew` 的 JDK 兜底候选仅含 `$APP_HOME/../kimi-desktop-toolchain/jdk`（主仓库下解析到 `/Users/cherrot/kimi-desktop-toolchain/jdk`），但 worktree 下该相对路径解析到不存在的 `/Users/cherrot/.claude-bridge/worktrees/kimi-desktop-toolchain/jdk`。修复：候选列表补绝对路径 `/Users/cherrot/kimi-desktop-toolchain/jdk`。改动仅 gradlew 文件 1 行。

**业务代码无修正。** 实测中发现的桥端行为（`/cli-config` 返回 codex 忽略 backend 参数）属桥端现状，桌面端已通过本地 backend 解析正确展示；不在本次修复范围（不碰桥端）。

## 附件

- 桥响应原始数据已存：`/tmp/kimi-models.json`、`/tmp/claude-models.json`、`/tmp/claude-cli-config.json`、`/tmp/kimi-cli-config.json`、`/tmp/model-pool-raw.json`（限于 /tmp 仅用于本报告核对，最终报告已含必要响应体片段）
