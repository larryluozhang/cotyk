# BACKLOG：可信 Acceptance 门禁（G-accept）——验收测试不受 worker worktree 篡改

## 背景（2026-12-19 架构评审结论，d15b01b9/a44a591）
G0（既有测试新失败）与 G1（改动路径）都只能证明"测试断言还在"。工人仍可改
自己 worktree 里的测试让断言消失，任务"没真正完成"。需要控制面持有的验收测试：
测试文件存放在账本控制面仓库 `trusted_acceptance/`（worker 不可写），门禁注入到
worktree 受控位置执行后再清理，用合同固定 sha256 校验控制面文件未被篡改。

第一版只做"合同级可信测试文件"：不做 LLM 生成测试、不做自动推断。

## 设计
- 新模块 `ledger/trusted_acceptance.py`：纯函数 + 可注入 ssh。
  - `ledger_root()` 控制面仓库根；
  - `normalize_tests(contract)` 校验 acceptance_tests 项（name/file/sha256/command）；
  - `verify_pinned(ledger_root_path, tests)` 校验控制面文件 sha256；
  - `prepare_commands(tests)` 把 `{test_path}` 替换为 `.trusted_acceptance/<name>/<basename>`；
  - `inject_ssh` / `cleanup_ssh` 经 ssh 注入/清理。
- 新门禁 `G-accept`（`ledger/gates.py`）：`schema.sql` CHECK 加 `'G-accept'`，
  `migrate_up` 幂等升级；`_g_accept` 先 verify_pinned 再注入执行再清理；
  failed 归 WORKER 域 `acceptance_failed`。
- 入口校验（`ledger/contract_preflight.py`）：`run_preflight` 对 acceptance_tests
  做 normalize + verify_pinned，失败记 fatal 拒单；`FIELD_DOMAINS` 加 CONTRACT。
- G1 白名单豁免：`_g1` 的 bad 过滤跳过 `.trusted_acceptance/` 前缀（不改
  `path_allowed` 通用语义）。

## 合同写法
```json
"gates": ["G-accept"],
"acceptance_tests": [
  {"name": "acc1", "file": "trusted_acceptance/accept_test.py",
   "sha256": "<64-hex>", "command": "python3 -m pytest {test_path} -q"}
]
```

## 测试
- `tests/test_trusted_acceptance.py`：normalize/verify/G-accept 整链/G1 豁免。

## 状态
已实现待门禁验收。
