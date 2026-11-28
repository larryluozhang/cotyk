# HOTFIX-SOP：热修快车道（2026-11-23 立法）

> 背景：2026-11-22/23 主对话直接热修生产仓 17 个 commit 全部绕过任务管道
> （无 MR/无审批/无登记），期间发生 `&&` 命令链断链致半提交
> （FIX-REGISTRY-PROXY 页面补丁漏提交事故）、curl 端点 200≠页面工作等
> 验证盲区。本文把"热修三件套"从口头要求固化为工具 + 流程。

## 热修三件套（动手前后都要查）

### ① 动手前登记
- 在 `backlog/hotfix-direct-<YYYYMMDD>.md` 追加一条：
  - 问题（现象/影响面）
  - 修法（根因 + 改动点）
  - **两侧重验方式**（服务端一条命令 + 客户端一条命令/操作）
- 不登记不动手。**已发生的存量补登**见 `backlog/hotfix-direct-20261123.md`。

### ② 单 commit 单修复，禁止 `&&` 长链
- 一个 commit 只做一件事；commit message 用 `FIX-<名>：摘要` 格式。
- **禁止** `cmd1 && cmd2 && cmd3` 串链提交——链中任一步失败，后面的
  `git add`/`git commit` 不会执行，留下"代码改了但没提交"的半提交
  （2026-11-23 FIX-REGISTRY-PROXY 事故：proxy 代码提交后页面静态文件
  漏提交，下一 commit FIX-REGISTRY-PROXY-2 才补上）。
- 每步独立提交，失败即停——失败的那一步本身就是待修复的新问题。

### ③ 双侧验证并记录
- **服务端**：curl/API 层验证（例：`curl -sf localhost:8000/admin/registry/bridges`）。
- **客户端**：浏览器真实渲染验证（开发者工具看 DOM / 看页面截图）。
- **curl 端点 200 ≠ 页面工作**：端点返回 200 只说明 HTTP 通了，
  不说明 HTML/JS 渲染正确、不说明数据在页面上真的出现了。
- 把两侧验证的命令与结果记进 backlog 登记，并同步登记到
  `data/hotfixes.log`（见下方工具）。

## 工具：`scripts/hotfix_register.py`

### register — 追加一条登记（JSONL）
```bash
python3 scripts/hotfix_register.py register task-ledger <commit-sha|前缀> \
  --verify-server "curl -sf localhost:8000/admin/registry/bridges 返回桥列表 JSON" \
  --verify-client "浏览器打开 /admin/registry/bridges 渲染出桥列表表格"
```
- 写入 `data/hotfixes.log`（JSONL：ts/repo/commit/verify_server/verify_client）。
- 同一 (repo, commit) 重复 register 视为更新（幂等，标 `re_registered`）。
- 短 sha 会自动 resolve 为完整 sha。

### check — 检出未登记的直推热修
```bash
python3 scripts/hotfix_register.py check              # 近 7 天（默认窗口）
python3 scripts/hotfix_register.py check --repo task-ledger --days 14
```

> `--days` 按 commit 作者时间过滤；7 天窗口会带进更早的历史直推存量，
> 历史存量要么补登记要么用 `--days` 缩小窗口。
- 比对 `git log origin/main --first-parent --no-merges`（近 N 天）与
  `data/hotfixes.log`。
- **排除规则**：仍被 `candidate/*` 分支包含的 commit 视为任务管道内交付，
  不算直推热修。
- 退出码：`0`=全部已登记；`1`=有未登记（清单打到 stdout）；`2`=用法/环境错。
- CI / 定时巡检直接吃退出码。

### list — 看最近登记
```bash
python3 scripts/hotfix_register.py list --n 20
```

## git hook 提醒（只提醒不阻断）

`scripts/git-hooks/pre-push`：pre-push 时对非 `candidate/*`/`bridge/*` 分支的
直接 push 打印三件套提醒。安装：

```bash
cp scripts/git-hooks/pre-push .git/hooks/pre-push
chmod +x .git/hooks/pre-push
# 若 .git/hooks/pre-push 已存在，先备份合并，别直接覆盖
```

## 正反案例

### ✅ 正面：登记 + 双侧验证 + 单 commit 单修复
`backlog/hotfix-direct-20261123.md` 中登记了 2026-11-23 的 17 个直推热修，
每条含问题/修法/双侧重验方式；配套 `data/hotfixes.log` 有登记记录，
`check` 能正确区分"已登记"与"未走工具登记的存量"。

### ❌ 反面：&& 长链 + curl 200 盲区（2026-11-23 事故）
- 主对话用 `... && git add ... && git commit ...` 链提交
  FIX-REGISTRY-PROXY，链中某步失败导致页面静态文件漏提交，
  下一个 commit 才发现补 FIX-REGISTRY-PROXY-2。
- 用 `curl -I localhost:8000/...` 验证返回 200 就以为修好了，
  实际页面白屏（JS 静态资源没生效）。

## 验收自查

- [ ] `pytest tests/test_hotfix_register.py` 全绿（register/check 两路径）
- [ ] `python3 scripts/hotfix_register.py check` 对当前 main 跑一遍，
      存量清单与 `backlog/hotfix-direct-20261123.md` 对得上
- [ ] `data/hotfixes.log` 不含密钥/凭证（敏感文件自查铁律同样适用）
