# 任务：Prompt 路径只读告警 + 结构化 write_paths / forbidden_paths 确认

## 背景

2026-12-18 已合并 `d15b01b9`（commit a44a591）。账本实证的教训：
- G1 的 `allowed_paths` 漏写 prompt 点名的文件 → 工人正常改文件被判「改动越界」，任务反复 blocked；
- 但**禁止**根据 prompt 或 invalid_paths 自动扩权——授权只能来自合同。第一版只做「只读告警」+
  结构化写路径字段，系统**绝不自动修改** write_paths/allowed_paths。

## 目标（第一版最小可用，不做审批 UI）

### 1. 合同结构化路径字段（ledger/contract_preflight.py）
新增三个可选字段的规范化（L0，纯确定性，不改语义）：
- `write_paths`: 显式授权的可写路径列表（目录/前缀/glob 语义与 allowed_paths 完全一致）；
- `read_paths`: 仅读取路径（**不进入 G1 写检查**，只做记录/展示）；
- `forbidden_paths`: 明确禁止改动的路径列表。
规范化规则（`normalize_contract_l0` 内）：
- 若给出了 `write_paths` 且 `allowed_paths` 缺失 → 不强写 allowed_paths（保持字段各自独立）；
- 若两者都给出 → 不去重合并、不互相覆盖（保留作者原样），但新函数
  `effective_write_paths(contract) -> list[str]` 返回：`write_paths` 非空时用它，否则用 `allowed_paths`；
- `forbidden_paths`/`read_paths`/`write_paths` 里的绝对路径若在 repo_root 下 → 相对化（同 allowed_paths 现有 L0）。
- 新增 `path_scope_hashes(contract) -> dict`：返回
  `{"write_paths_hash": sha256(排序后的 effective_write_paths), "forbidden_paths_hash": ..., "contract_hash": sha256(contract 规范 JSON)}`
  供确认绑定；**只算不算权**。

### 2. Prompt 路径只读告警（ledger/contract_preflight.py::run_preflight）
新增纯函数 `extract_prompt_path_candidates(prompt: str) -> list[dict]`：
- 从 prompt 文本提取形如 `ledger/retry.py`、`tests/test_x.py`、`requirements.txt` 等路径 token
  （正则 + 去重，排除 URL/`~`/绝对路径/带 `://` 的串；相对路径只保留看起来在仓库内的）。
- 逐条判断**意图**（最小四类，保守）：
  - 若同一行/邻句出现禁止词（不要修改/禁止/勿动/只读/forbidden/do not modify/read-only）→ `forbid`；
  - 若出现执行类（运行/执行/run/pytest/编译/compile/build）且无修改词 → `execute`；
  - 若出现检查/查看/阅读/确认/read/inspect/verify 且无修改词 → `inspect`；
  - 若出现修改/新增/创建/编辑/实现/更新/添加/modify/edit/add/implement/create/update/change → `modify`；
  - 都不匹配 → `unknown`（**不告警**，避免误报）。
- 返回 `[{"path": ..., "intent": "modify"|"inspect"|"execute"|"forbid"|"unknown", "line": ...}]`。

在 `run_preflight` 增加告警（**severity="warning"，不得导致 ok=False / 拒单**）：
- 取 `effective = effective_write_paths(fixed)` 与 `forbidden = fixed.get("forbidden_paths") or []`；
- `modify` 意图的路径既不匹配 effective（用与 G1 相同的匹配语义：前缀/glob，`./`=全放行）也不匹配
  forbidden → 发告警 `field="prompt_path_warnings"`，message 列出
  「已授权 write_paths / prompt 提及可能修改但未授权 / 建议（仅建议，不授权）：确认是否属于任务范围」；
- `modify` 路径命中 forbidden → 告警 `field="prompt_forbidden_conflict"`（同一文件 prompt 要求改 + 合同禁止改，
  要求人工确认合同）；
- 把告警明细写入 `checks["prompt_path_warnings"] = {"unauthorized": [...], "forbidden_conflict": [...],
  "warnings_hash": sha256(JSON 规范化告警明细)}`（即使为空也写结构，便于确认绑定）。
- **禁止**在 run_preflight 里改 `fixed["allowed_paths"]` 或 `fixed["write_paths"]`。
- `PreflightReport.summary()` 里已有 `[warning] field: message` 行格式，复用即可（severity 为 warning 的 issue
  不影响 `ok`——请确认 `ok = not fatal and not l1`，warning 不进入 l1）。

### 3. G1 门禁读取结构化字段（ledger/gates.py）
- `_g1` 的 allowed 集合改为：`effective_write_paths(contract)`（即 write_paths 优先，否则 allowed_paths，
  保持全部既有合同行为不变）；
- `_g1` 增加 forbidden 检查：若 `forbidden_paths` 非空且变更路径命中任一（同 `path_allowed` 语义），
  返回 `(1, "改动越界: [...]")` 之外要有可识别的「禁止改动: [...]」输出；
- `_run_gate` 对含「禁止改动:」的 G1 失败归 `failure_class="forbidden_path_violation"`、
  `failure_domain="CONTRACT"`，并把命中路径写入 `evidence["invalid_paths"]`（复用既有 invalid_paths 字段）。
- `path_allowed` 本身语义保持不变（tests/test_g1_glob.py 必须继续绿）。

### 4. 确认绑定（不建成套审批 UI）
- `register_contract` 落库 `contract_json` 已含全部字段；在 `preflight` 之后，
  `checks` 里的 `write_paths_hash` / `prompt_path_warnings(warnings_hash)` 需要可见：
  把 `path_scope_hashes(fixed)` 写进 `checks["path_scope"]`。
- 文档 `backlog/write-paths-and-prompt-warnings.md` 说明：确认对象 = 合同版本 + write_paths_hash +
  prompt_path_warnings_hash；任一项变化旧确认失效（本单只留 hash 与字段，UI 后续做）。

### 5. 测试（必须新增）
新增 `tests/test_path_scope.py`（pytest）：
- `test_normalize_write_paths_relative`：write_paths 绝对路径相对化；allowed_paths 不被改写。
- `test_effective_write_paths_prefers_write_paths`：有 write_paths 用 write_paths，否则回退 allowed_paths。
- `test_extract_prompt_paths_intents`：覆盖 modify/inspect/execute/forbid/unknown 五类（含中文「不要修改
  build.gradle.kts」→ forbid；「检查 build.gradle.kts」→ inspect；「运行 pytest tests/test_x.py」→ execute）。
- `test_preflight_warns_but_does_not_reject`：构造 prompt 提到 `ledger/api.py` 但 effective write_paths 不含它，
  `run_preflight(...)` 返回 `ok is True` 且 `checks["prompt_path_warnings"]["unauthorized"]` 含该路径，
  且 `report.contract["allowed_paths"]` 与输入一致（没被自动扩权）。
- `test_preflight_forbidden_conflict`：prompt modify 路径命中 forbidden_paths → 告警存在。
- `test_g1_uses_write_paths_and_enforces_forbidden`：经 `_run_gate` 或 `_g1`（可参考
  `ledger/tests/test_fix18_gtest_gate.py` 的 fake ssh 方式）验证：
  write_paths 内的改动 pass；forbidden_paths 内改动 fail 且输出含「禁止改动:」并归
  `forbidden_path_violation`。
- 既有测试 `tests/test_g1_glob.py`、`ledger/tests/test_contract_preflight.py`、
  `ledger/tests/test_fix19b_preflight_v11.py`、`ledger/tests/test_rel_release_preflight.py` 必须继续绿
  （若旧测试断言 `issues` 长度严格相等，可最小修正为「不新增 fatal/L1」而不是放宽 warning 检查，
  并在报告里说明）。

## allowed_paths（只能改这些）
ledger/contract_preflight.py, ledger/gates.py, ledger/core.py, tests/test_path_scope.py, backlog/write-paths-and-prompt-warnings.md

## 验证（g0 命令）
python3 -m pytest tests/test_path_scope.py tests/test_g1_glob.py ledger/tests/test_contract_preflight.py ledger/tests/test_fix19b_preflight_v11.py ledger/tests/test_rel_release_preflight.py -q || { echo "FAIL: path scope/write_paths tests failed"; exit 1; }

改完另跑 `python3 -m pytest tests/ -q`（既有基线 `tests/test_dispatch_e2_2.py::test_dir_drift` 允许红，其它不得新增红），把结果行贴进报告。

## 合同纪律
1. 产出必须写进 /home/larry/task-ledger 内；
2. 禁 /tmp 落产物；
3. 禁 git commit（走合并门禁）；
4. 禁构建/安装命令；
5. prompt 自包含；
6. 开工先 `git fetch origin main` 并基于最新 main（已含 a44a591）。
