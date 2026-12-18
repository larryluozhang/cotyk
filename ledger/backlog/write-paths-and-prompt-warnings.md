# write_paths / forbidden_paths 结构化 + prompt 路径只读告警（v1，最小可用）

## 背景（2026-12-18 账本实证教训）

`d15b01b9`（commit `a44a591`）已合并。账本反复出现的事故：G1 的 `allowed_paths`
漏写 prompt 点名的文件 → 工人正常改文件被判「改动越界」→ 任务反复 blocked。

但**禁止**根据 prompt 或 `invalid_paths` 自动扩权——授权只能来自合同。第一版只做：
1. 合同新增结构化写路径字段（`write_paths` / `read_paths` / `forbidden_paths`）；
2. prompt 路径只读告警（未授权 / 与 forbidden 冲突 → warning，不拒单、不扩权）；
3. G1 读取结构化字段（`effective_write_paths` + `forbidden_paths` 强制）。

## 确认绑定对象（本单只留 hash 与字段，审批 UI 后续做）

一次确认的有效性绑定在三项：

- **合同版本**（`contract_hash`）：合同规范 JSON 的 sha256，任何字段变化都变；
- **`write_paths_hash`**：sha256(排序后的 `effective_write_paths`)；
- **`prompt_path_warnings_hash`**（`warnings_hash`）：sha256(JSON 规范化告警明细)。

任一项变化 → 旧确认失效，需重新确认。三项指纹由 `contract_preflight.path_scope_hashes`
与 `run_preflight` 写进 `checks["path_scope"]` / `checks["prompt_path_warnings"]`
（`register_contract` 落库 `contract_json` 已含全部字段）。

**只算不算权**：指纹与 hash 只用于确认绑定与变更检测，不授权、不修改任何合同字段。

## 合同结构化路径字段（`ledger/contract_preflight.py`）

新增三个可选字段的规范化（L0，纯确定性，不改语义）：

- `write_paths`：显式授权的可写路径列表（目录/前缀/glob 语义与 `allowed_paths` 完全一致）；
- `read_paths`：仅读取路径（**不进入 G1 写检查**，只做记录/展示）；
- `forbidden_paths`：明确禁止改动的路径列表。

规范化规则（`normalize_contract_l0` 内）：

- 若给出了 `write_paths` 且 `allowed_paths` 缺失 → 不强写 `allowed_paths`
  （保持字段各自独立）；
- 若两者都给出 → 不去重合并、不互相覆盖（保留作者原样），但
  `effective_write_paths(contract) -> list[str]` 返回：`write_paths` 非空时用它，
  否则用 `allowed_paths`；
- `forbidden_paths` / `read_paths` / `write_paths` 里的绝对路径若在 `repo_root` 下 →
  相对化（同 `allowed_paths` 现有 L0）。

## Prompt 路径只读告警（`run_preflight`）

- `extract_prompt_path_candidates(prompt) -> list[dict]`：从 prompt 文本提取路径 token
  并判意图（modify/inspect/execute/forbid/unknown，保守，宁少勿滥）；都不匹配 → unknown
  （不告警，避免误报）。排除 URL / `~` / 绝对路径 / 带 `://` 的串。
- 在 `run_preflight` 增加告警（`severity="warning"`，**不影响 `ok` / 不拒单**）：
  - `modify` 意图的路径既不在 `effective write_paths` 也不在 `forbidden_paths` →
    告警 `field="prompt_path_warnings"`（可能漏授权，建议人工确认，**仅建议不授权**）；
  - `modify` 路径命中 `forbidden_paths` → 告警 `field="prompt_forbidden_conflict"`
    （prompt 要改 + 合同禁止改，要求人工确认合同）；
  - 告警明细写进 `checks["prompt_path_warnings"] = {unauthorized, forbidden_conflict,
    warnings_hash}`（即使为空也写结构，便于确认绑定）。
- **禁止**在 `run_preflight` 里改 `fixed["allowed_paths"]` 或 `fixed["write_paths"]`。

## G1 门禁读取结构化字段（`ledger/gates.py`）

- `_g1` 的 allowed 集合改为 `effective_write_paths(contract)`（`write_paths` 优先，否则
  `allowed_paths`，保持全部既有合同行为不变）；
- `_g1` 增加 forbidden 检查：`forbidden_paths` 非空且变更路径命中任一 → 输出
  「禁止改动: [...]」；
- `_run_gate` 对含「禁止改动:」的 G1 失败归 `failure_class="forbidden_path_violation"`、
  `failure_domain="CONTRACT"`，命中路径写入 `evidence["invalid_paths"]`（复用既有字段）；
- `path_allowed` 本身语义保持不变（`tests/test_g1_glob.py` 继续绿）。

## 范围与限制（v1）

- 不做审批 UI：只留 hash 与字段，UI 后续做；
- 不自动扩权：`effective_write_paths` 只读既有合同字段，prompt/invalid_paths 永不写入合同；
- `read_paths` 仅记录/展示，不参与任何写检查；
- `prompt_path_warnings` 是 warning，不进 `ok` 判据（`ok = not fatal and not l1`）。

## 测试

`tests/test_path_scope.py`（pytest）覆盖：normalize 相对化、effective_write_paths 优先级、
五类意图识别、run_preflight 只告警不拒单不扩权、forbidden 冲突告警、G1 用 write_paths
+ 强制 forbidden。
