# NATIVE-FIRST-CREATE：kimi 用户手建会话优先原生 :58627，worker/存量留 SDK（cotyk-bridge v1.7.12）

**前置依赖**：本任务依赖 `30c1d3bd`（v1.7.11 子代理 turns）merged 后才开始。开工先 `cd ~/cotyk-bridge && git pull --rebase`（以 origin/main 最新 HEAD 为基线），版本号从 1.7.11 升至 **1.7.12**。不 push、不重启 9102。

## 目标与边界（方案 A，owner 2026-12-18 拍板）
- **用户手动新建会话**（`POST /api/v1/sessions` 且无 `metadata.dispatch_id`）：优先通过原生 kimi server（`:58627`）创建会话，获得原生 2.9.0 的 `fork`/`undo`/`compact`/`agents/{agent_id}/turns`/浏览器等能力；原生连接层不可达时回落 SDK。
- **账本派工 worker 会话**（`metadata.dispatch_id` 非空或 `metadata.worktree=true`）：**保持现状走 SDK**（不依赖外部进程、保留 600s 看门狗与 `turn_end_audit`）。
- **存量 SDK 会话**（24 个 `context.jsonl` 布局）：**保持 `origin="bridge_owned"` 走 SDK**——实测原生 2.9.0 对其返回 `40401 has no recoverable cwd`，绝不可改标 native。

## 代码落点（已定位，先读再改）
- `bridge/api_sessions.py`
  - `POST /sessions`：约 `:535`；kimi/claude 分支约 `:594-625`（现生成裸 uuid，`session_meta.put(..., origin="bridge_owned")`）。
  - `_origin_of`：约 `:279`；`list_sessions` 约 `:365`、`:421`、`:500`、`:527`。
  - `_route_native_prompt`：约 `:816-927`（现只在 `_origin_of(meta, sid) == "native"` 或活跃锁命中时转发；注意 `:988-998` 的 auto-name 断言和 `:1071` 的 `is_native_session`）。
  - undo / fork / compact / archive / restore：约 `:1215`、`:1259`、`:1299`、`:1358`、`:1401`、`:1446`（检查是否仅认 `_origin_of == "native"` 才走原生代理，需要让新标会话同样走原生）。
  - `bridge/kimi_sdk_backend.py`：约 `:475` 的 `NativeSessionBusyError` 空壳防御（确认新标会话在原生不可达时不会被误建 7 行 SDK 空壳）。
- `bridge/kimi_native_proxy.py`
  - 现无 `create_session`。新增 `create_session(*, workspace_root: str, title: str | None = None, model: str | None = None, permission_mode: str | None = None) -> dict`：
    - 调原生 `POST /api/v1/sessions`，body：`{"workspace_root": workspace_root, ...}`（可选 `title`、`agent_config: {"model": ..., "permission_mode": ...}`）。
    - **不要传桥自己的 `workspace_id`**（桥是 sha1，原生要求 `^wd_..._[0-9a-f]{12}$|^wm_<uuid>$`）。用 `workspace_root` 让原生归入 `wd_*` implicit workspace。
    - 原生返回的 `id` 为 `session_<uuid>`；提取并返回完整原生 summary（至少 `id`、`workspace_id`、`workspace_root`、`title`）。
- 配置开关（`bridge/runtime_config.py`）：新增 `kimi_native_first_create`（默认 `True`，可在 `config.json` / env `KIMI_NATIVE_FIRST_CREATE=0` 关闭，便于灰度回退）。env 开关优先。

## 详细规则（防双 ID / 防空壳）
1. **打标**：原生创建成功 → `session_meta.put(new_id, origin="bridge_native", native_id=new_id, cwd=..., workspace_id=原生返回的 wd_..., ...)`。
   - `_origin_of`：`origin == "bridge_native"` 映射为对外 `"native"`（或在 `_is_native` / `_route_native_prompt` / `is_native_session` / `_origin_of` 中同时识别 `"bridge_native"` 为原生会话，对外 `origin` 字段仍输出 `"native"`，避免客户端把 `bridge_native` 当未知枚举）。**必须确保它不被当 SDK 会话处理**。
   - 因为原生创建时已有 `agents/main/wire.jsonl`（或原生服务列表可查到），`is_native_session` 为 True，后续 prompt / steer / cancel / abort / compact / undo / fork / archive 全部走原生代理，绝不进 SDK `_SdkHandle.ensure`。
2. **回落 SDK 的条件（严格区分错误类型）**：
   - **可回落 SDK**：连接被拒绝 / 连接超时（尚未建立 HTTP 连接或请求未发出）/ `NativeProxyError.status is None`（未落盘，无原生会话产生）→ 按原逻辑生成裸 uuid，`origin="bridge_owned"`，走 SDK。
   - **不可直接回落 SDK**：HTTP 5xx / 网关超时 / 读取超时（请求可能已到达原生并建档）→ 先用 `kimi_native_proxy.list_sessions`（或 `get_session` 按 `cwd`+`created_at` 附近核对）确认是否已建；确认未建才回落 SDK；若确认已建则直接采用该原生 ID；无法确认时返回 `503/502`，**绝不静默新建第二个 SDK 会话造成双 ID**。
   - 原生返回 4xx（参数错误）：返回明确错误，不回落 SDK（属于调用方参数问题）。
3. **模型与权限透传**：原生 `agent_config` 的模型名需用原生合法模型别名（`canonical_model_key` 是 SDK 侧规则，原生侧直接用请求 `model` 或留空用原生默认）；`permission_mode` 原样透传（如 `yolo`/`manual`），`plan_mode` 透传（若原生支持）。
4. **列表与详情**：
   - `GET /sessions` 对 `origin="bridge_native"` 的会话：与 native 会话一样合并原生 `list_session_states()` 的 `activity`/`pending_interaction`/`last_turn_outcome`，但保留桥 meta 的 `title`、`worktree_*`、`dispatch_id` 等字段。
   - 确认 `list_sessions` 不会因 `origin="bridge_native"` 重复列出（原生 scan 并集 + meta 去重逻辑，见 `api_sessions.py:365`、`:421`）。

## 测试要求（新增 `tests/test_native_first_create.py` 或扩展现有测试）
1. 原生可达（mock `kimi_native_proxy.create_session` 返回 `session_<uuid>`）→ `POST /sessions` 返回原生 ID，`meta.origin="bridge_native"`，对外 `origin="native"`；随后 `POST /prompts` 走原生代理，不调用 SDK `_SdkHandle.ensure`。
2. 带 `metadata.dispatch_id` 或 `worktree=true` → 不调用原生 `create_session`，仍建 SDK 会话（`origin="bridge_owned"`）。
3. 开关关闭（env `KIMI_NATIVE_FIRST_CREATE=0`）→ 全部走 SDK 原路径。
4. 原生连接层不可达（`NativeProxyError(status=None)`）→ 回落 SDK，`origin="bridge_owned"`。
5. 原生 5xx / 超时且查不到已建档会话 → 不回落 SDK（返回错误），无双 ID；若查到已建档 → 采用原生 ID。
6. 原生 4xx → 返回错误，不回落 SDK。
7. `GET /sessions` 列表去重、`undo`/`compact` 路由对 `bridge_native` 走原生代理的回归测试。
8. 存量 `bridge_owned` SDK 会话仍判 `origin="bridge"`，不被路由到原生。

## 版本与验收
- `pyproject.toml` → `1.7.12`；`CHANGELOG.md` 顶部新增 `## [1.7.12] - 2026-12-18`。
- `contracts/openapi.yaml` 补 `origin` 行为说明（若需要）。
- G0：`python3 -m pytest tests/test_native_first_create.py tests/test_kimi_sdk_backend.py tests/test_kimi_listing.py -q`（必须通过并输出 G0_OK）。
- 交付报告写明：实测一次 `POST /sessions`（原生 :58627）→ `POST /prompts`（原生代理）→ 原生 `agents/main/wire.jsonl` 落盘的证据（在临时测试目录或隔离测试会话进行，不污染用户现有会话）。
