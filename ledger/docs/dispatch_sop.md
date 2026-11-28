# 派工 SOP（一页纸）

入口：`python3 scripts/dispatch_cli.py --title "..." --backend codex --host mac --repo /path --prompt "..." [--gates G0,G1] [--g0 "命令"] [--judge kimi] [--deps 前缀,前缀] [--prompt-file 文件]`

## 后端选择

- **免费窗口内一律 `codex`**（zcode/GLM 额度），别浪费 claude/kimi。
- **反复失败（重试 2 次仍 changes_requested / failed）→ 升 `kimi`**。
- **`claude` 只干两件事**：G2 验收评判（`--judge claude`），以及疑难诊断（不派产出型任务）。
- 需要构建/重环境的任务标 `--host 146`，mac 只跑轻量校验。

## 合同六条纪律（写进 --prompt 时必须遵守）

1. **产出必须写进合同 `--repo` 内的文件**，账本门禁按该 repo 的 diff 验收；落到别处视为空交付。
2. **禁 `/tmp`**：任何中间产物都放 repo 内或指定工作目录，验收只看 repo。
3. **禁 `git commit`**：交付统一走账本合并门禁（awaiting_merge → 人工/自动合并）。
4. **g0 命令必须显式失败消息**：失败时要有非空错误输出（门禁靠"rc≠0 且有输出"判定）；**禁 `cmd && echo ok` 这类静默链**——链中间失败会被吞掉，g0 假绿。
5. **禁构建命令**（pip install / npm build 等）：确需构建，任务标 `--host 146`。
6. **返工不保证上下文**：prompt 必须**自包含**——目标、路径、验收标准、禁止事项全写进去，不能假设执行者看得到历史对话。

## 常用 g0 模板

py_compile（校验语法）：

```bash
python3 -m py_compile file.py && echo PY_COMPILE_OK
```

文件 + 关键符号存在（grep，缺符号时显式报错退出）：

```bash
grep -q "def target_function" path/to/file.py || { echo "FAIL: 缺 target_function"; exit 1; } && echo G0_OK
```

多文件组合：每项失败都 `{ echo "FAIL: ..."; exit 1; }`，最后一行 echo 成功标记。

## 验收不通过速查

| 现象 | 典型原因 |
|---|---|
| 漂移（diff 里多了无关文件/改动） | prompt 没限范围；补"只改 X，禁动其他"再派，或在门禁用 allowed_paths 收紧 |
| 空交付（diff 为空） | 执行者没产出或写到了 repo 外/`/tmp`；核对 prompt 第 1、2 条纪律是否写明 |
| g0 静默通过但功能错 | g0 用了 `&&` 静默链或只 echo 无真校验；换成显式 `|| { echo FAIL; exit 1; }` 模板 |
| g0 失败且无输出 | 命令 rc≠0 但 stderr 被吞；给 g0 补 `{ echo "FAIL: ..."; exit 1; }` |

## 依赖任务

`--deps` 接任务 id 前缀（最少 8 位建议给全前缀，不唯一会报错）：依赖任务全 merged 后本任务才会进可派单集。

## 发布类合同（REL）固化检查项

派单合同标题 / objective / prompt 含 `REL`（词边界）/ `发版` / `发布` / `release`
时，派单组装处（`wrap_dispatch_plan`）自动附加双门禁，并接入 `contract_preflight`
显式预检（失败→attempt 预检打回，带缺失项清单），不再只靠 judge 事后发现：

- `REL-release-assets`：产物资产 + `latest.json` 指针双件套存在性检查。
  分发目录（`release_assets.dist_dir`，缺省 `dist`）内必须有 `latest.json`，
  且其 `version`、`sha256` 与指向产物实际复算一致（指针陈旧判失败）。
- `REL-endpoint-wiring`：交付 diff 中新增 API/功能必须有对应端点注册或接线
  代码（路由表 / 注册函数 diff 非空），否则失败并在 judge 证据链标缺。

背景：rel-1.1.16 改了打包脚本但没更新产物与 `latest.json` 指针致发布通道空转；
wire-canonical-01 合了 canonical 消息 API 但没接线到 9102 端点。
