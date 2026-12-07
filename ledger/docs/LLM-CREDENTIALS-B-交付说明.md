# 凭证控制面 B 期 · 账本侧（2026-12-04 交付说明）

## 目标
新模型（新 url + token）只需管理台填一次，按桥精确授权，桥短 token 拉取解密后注入 CLI。本期做服务端存储与下发，不动客户端。

## 数据模型
- `llm_credentials`：`cred_id`（PK uuid）/ `name` / `backend`（CHECK IN kimi/codex/claude）/ `base_url` / `auth_token_enc`（Fernet 密文）/ `models`（JSON 数组）/ `provider_key` / `extra`（JSON 协议差异）/ `realm_id` / `enabled` / `created_at` / `updated_at`。
- `llm_cred_grants`：`cred_id` + `bridge_id`（联合 PK，精确授权到桥）。

## 加密
- env `COTYK_CRED_KEY`（base64 32 字节）优先；未设置时生成 `data/cred.key`（0600）+ 告警。
- Fernet（cryptography）：写入真加密，明文绝不落库。

## API
### 管理面（global_admin_only("admin.ops")，写操作记 audit）
- `GET /api/v1/admin/llm-credentials` — 列表（token 只回 configured:true + 末四位）
- `POST /api/v1/admin/llm-credentials` — 新建
- `PUT /api/v1/admin/llm-credentials/{cred_id}` — 更新（token 留空=不改）
- `DELETE /api/v1/admin/llm-credentials/{cred_id}` — 软删 enabled=0
- `POST /api/v1/admin/llm-credentials/{cred_id}/grants` — 授权 allow/deny
- `GET /api/v1/admin/llm-credentials/{cred_id}/grants` — 授权列表
- `POST /api/v1/admin/llm-credentials/{cred_id}/probe` — 连通性探测（mock HTTP 测试）

### 桥拉取（桥短 token 认证，scope cred.read）
- `GET /api/v1/bridges/{route}/llm-credentials` — 只返回授权给该 route 且 enabled 的凭证，解密后返回明文

## 审计
新建/更新/删除/授权/探测/桥拉取全部 audit.log_event（summary 不含 token）。

## 安全纪律
- 凭证明文只出现在桥拉取响应体；其他端点/日志/审计一律不得出现
- 不动 model_catalog/model_grants（那是选哪些模型可选，本期是凭证从哪来，两层不合并）

## 测试
tests/test_llm_credentials_b.py：28 用例覆盖加密往返/明文不落库/授权过滤/空数组/401/token 留空不改/probe 成功失败/realm fence。

## 文件清单
- `ledger/llm_credentials.py` — 数据模型 + 加密 + CRUD + 授权 + 桥拉取 + 探测 + 审计
- `ledger/llm_credentials_api.py` — 管理面 + 桥拉取 HTTP 端点
- `ledger/core.py` — migrate_up 接入 llm_credentials 迁移
- `ledger/realm_db.py` — 新 realm 库迁移接入
- `ledger/auth.py` — BRIDGE_CAPABILITY_WHITELIST 增 cred.read
- `ledger/api.py` — create_app 注册新 router
- `tests/test_llm_credentials_b.py` — 验收测试
