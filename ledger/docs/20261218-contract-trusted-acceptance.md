# 任务：可信 Acceptance 门禁（G-accept）——验收测试不受 worker worktree 篡改

## 背景

2026-12-18 已合并 `d15b01b9`（commit a44a591）。架构评审的结论：
G0（既有测试新失败）与 G1（改动路径）都过，仍可能「任务没真正完成」——因为工人可以改自己
worktree 里的测试让断言消失。需要一种**控制面持有**的验收测试：测试文件存放在账本控制面仓库
（`/home/larry/task-ledger/trusted_acceptance/`），不在 worker 可写的 worktree 里；门禁把它注入到
worktree 的受控位置后执行、再清理，并且用合同里**固定的 sha256** 校验控制面测试文件本身未被篡改。

第一版只做「合同级可信测试文件」：不做 LLM 生成测试、不做自动推断。

## 要做的改动（全部必须）

### 1. 新模块 `ledger/trusted_acceptance.py`
纯函数 + 可注入 ssh，便于单测：
- `ledger_root() -> Path`：控制面仓库根（`Path(__file__).resolve().parent.parent`）。
- `def normalize_tests(contract: dict) -> list[dict]`：
  读 `contract.get("acceptance_tests")`（list[dict]），每项必须有：
  `name`（`[a-z0-9_]+`）、`file`（相对 `ledger_root()` 的 `trusted_acceptance/...` 路径，禁止 `..`/绝对路径）、
  `sha256`（64 hex）、`command`（非空字符串，必须包含占位符 `{test_path}`）。
  不合法 → 抛 `ValueError`（gate 侧转成失败证据；preflight 侧可作 fatal 或忽略）。
- `def verify_pinned(ledger_root_path: Path, tests: list[dict]) -> list[dict]`：
  逐个算控制面文件的 sha256；与 pin 不一致或文件不存在 → 返回错误列表
  `[{"name","file","reason"}]`；空列表=全过。
- `def prepare_commands(tests: list[dict]) -> list[dict]`：为每个测试生成
  `{"name","file","command"}`，其中 `command` 已把 `{test_path}` 替换为 worktree 内的注入路径
  `.trusted_acceptance/<name>/<basename>`（相对路径）。
- `def inject_ssh(ssh, host, ledger_path, wt_path, tests) -> list[str]`：
  通过 ssh 把每个控制面测试文件复制到 `wt_path/.trusted_acceptance/<name>/<basename>`（先 `mkdir -p`），
  读取做法用 `ssh(host, cmd)` 返回 `(rc, out)`；返回注入的相对路径列表。复制失败 → 抛 RuntimeError。
- `def cleanup_ssh(ssh, host, wt_path)`：
  `rm -rf <wt_path>/.trusted_acceptance`（尽力而为，清理失败不覆盖主结果）。

注意：注入目录 `.trusted_acceptance/` 必须加进 G1 的白名单豁免——否则 G1 会把我们自己注入的文件判成
「改动越界」。实现方式：`ledger/gates.py::_g1` 在计算 `bad` 时跳过以 `.trusted_acceptance/` 开头的路径
（并在 `_diff_cmd` 之外引入的 untracked 文件同样跳过）。**不要**改 `path_allowed` 的通用语义。

### 2. 新门禁 `G-accept`（ledger/gates.py）
- `schema.sql` 的 `validations.gate` CHECK 列表加入 `'G-accept'`
  （顺序：`'G0','G1','G2','G-test','G-accept','REL-release-assets','REL-endpoint-wiring'`）。
- `gates.migrate_up`：目前只在缺 `'REL-release-assets'` 时重建。改为：若 DDL 缺 `'G-accept'` 也触发同样
  重建逻辑，目标 CHECK 列表写全 7 个；已含 `'G-accept'` 直接 return（幂等）。
- `GateRunner._run_gate` 增加分支 `elif gate == "G-accept": rc, out = self._g_accept(att, wt_path, contract)`。
- 新增 `GateRunner._g_accept(self, att, wt_path, contract) -> tuple[int, str]`：
  - `tests = normalize_tests(contract)`；为空/未配置 → `return 0, "no acceptance_tests configured: auto-pass"`；
  - `wt_path` 为空 → `return 2, "infra_error: worktree path unavailable; refuse to run G-accept in main clone"`；
  - `verify_pinned(ledger_root(), tests)` 有错 → `return 1, "TRUSTED_TEST_TAMPERED: ..."`（失败，证据列出坏项）；
  - `inject_ssh(self.ssh, host, ledger_root(), wt_path, tests)` → 失败 → `return 2, "infra_error(trusted_inject_failed): ..."`；
  - 对每个测试执行 `ssh(host, f"cd {wt_path} && {cmd}")`（cmd 来自 prepare_commands；先 `_sanitize_g0` 剥 cd 前缀）；
    任一 rc!=0 → 记录输出并最终 `return 1, "G-accept 失败: <name>\n..."`（汇总所有失败项输出尾部 ≤2000 字）；
  - 全部通过 → `return 0, "G-accept 通过: <names>"`；finally 调 `cleanup_ssh`。
- `_run_gate` 的 failure 分类：`gate == "G-accept"` 且 rc!=0 且非 infra（status=='failed'）时
  不归 ENVIRONMENT（现有兜底 `if rc != 0 and not failure_class and status in ("error","failed")` 会把
  一切 failed 归 environment_infra_error——必须为 G-accept 排除：给 `failure_class="acceptance_failed"`、
  `failure_domain="WORKER"`）。
- `_record_environment_failures` 的 SQL 只看 `('G0','G1','G-test')`，无需改（G-accept 不进环境豁免）。

### 3. 入口校验（ledger/contract_preflight.py）
- `run_preflight` 增加：如果合同含 `acceptance_tests`，调用 `normalize_tests`；
  校验失败 → `issues.append({"severity": "fatal", "field": "acceptance_tests", ...})`；
  成功则写 `checks["acceptance_tests"] = {"count": n, "names": [...]}`；
  并调 `verify_pinned(ledger_root(), tests)`，有错 → fatal（控制面测试文件 pin 不符不能派单）。
- `FIELD_DOMAINS` 加 `"acceptance_tests": "CONTRACT"`。
- 不动 `REL` 逻辑与既有 fatal/L1 语义。

### 4. 测试（必须新增）
新文件 `tests/test_trusted_acceptance.py`（pytest）：
- `test_normalize_tests_rejects_traversal`：`file="../../etc/passwd"` 或缺少 `{test_path}` → ValueError。
- `test_verify_pinned_detects_mismatch`：临时目录伪造文件，sha 不匹配 → 返回错误项；匹配 → 空。
- `test_g_accept_passes_when_trusted_test_green`：fake ssh（rev-parse 回 sha；注入命令 rc=0；
  `cd <wt> && <cmd>` rc=0），`gates=["G-accept"]` + valid `acceptance_tests`（用临时 ledger_roots 覆盖
  `trusted_acceptance.ledger_root` 或注入参数，非真 ssh）→ validation 状态 passed，task→awaiting_merge。
- `test_g_accept_fails_when_test_red`：执行命令 rc=1 → validation failed，task→changes_requested，
  evidence 的 failure_class 是 `acceptance_failed`（不是 environment_infra_error）。
- `test_g_accept_detects_tampered_control_plane_test`：控制面文件内容被改 → failed 且输出含
  `TRUSTED_TEST_TAMPERED`。
- `test_g_accept_cleans_injected_dir`：注入/执行之后 ssh 命令序列中包含清理 `.trusted_acceptance` 的调用。
- `test_g1_ignores_trusted_acceptance_injected_paths`：`_g1` 的 bad 过滤跳过 `.trusted_acceptance/...`。
- 既有 `ledger/tests/test_fix18_gtest_gate.py`、`tests/test_g1_glob.py`、`ledger/tests/test_contract_preflight.py`、
  `ledger/tests/test_rel_release_preflight.py` 必须继续绿（迁移测试若断言 gate CHECK 精确集合，需同步）。

## allowed_paths（只能改这些）
ledger/trusted_acceptance.py, ledger/gates.py, ledger/schema.sql, ledger/contract_preflight.py, tests/test_trusted_acceptance.py, backlog/trusted-acceptance-gate.md

## 验证（g0 命令）
python3 -m pytest tests/test_trusted_acceptance.py ledger/tests/test_fix18_gtest_gate.py tests/test_g1_glob.py ledger/tests/test_contract_preflight.py ledger/tests/test_rel_release_preflight.py -q || { echo "FAIL: trusted acceptance gate tests failed"; exit 1; }

改完另跑 `python3 -m pytest tests/ -q`（既有基线 `tests/test_dispatch_e2_2.py::test_dir_drift` 允许红，其它不得新增红），把结果行贴进报告。

## 合同纪律
1. 产出必须写进 /home/larry/task-ledger 内；
2. 禁 /tmp 落产物；
3. 禁 git commit（走合并门禁）；
4. 禁构建/安装命令；
5. prompt 自包含；
6. 开工先 `git fetch origin main` 并基于最新 main（已含 a44a591）。
