# DEP-GATE-01（bf501895）合并冲突外科修复：worktree 重基到当前 main

## 背景（只读参考，别重新实现功能）

DEP-GATE-01 的实现早已完成并通过全部审查：commit `58a630ab`（10 文件
+571 行：ledger/dep_gate.py、dispatch_cli/dispatch_nl 挂闸、AGENTS.md、
tests/test_dep_gate.py 等）。其 rebase 成果 `14a951b`（基于当时 main）也
已存在于 146 仓的 `candidate/1609959d` 分支。

问题是**账本的 attempt worktree 里仍是旧基线 58a630ab**，而合并门禁从
worktree tip 取 head——于是 MR 一直拿旧 head 去合当前 main，反复
merge_conflict（已循环 3 次）。

## 你做什么（外科手术，禁止重做功能）

在你的工作 worktree 里把 dep-gate 改动落到**当前 origin/main 之上**，
让 worktree tip 成为一个基于 885b612 的新提交：

```bash
cd <你的工作 worktree>
git fetch origin
git status   # 先看清楚当前状态再动手
# 路径 A（无冲突直通）：reset 到已有的 rebase 成果
git rev-parse --verify 14a951b 2>/dev/null && git reset --hard 14a951b
# 路径 B（A 不可用时）：手工 rebase
git rebase origin/main   # 预计 CHANGELOG.md / VERSION 文本冲突
# 冲突解决原则：CHANGELOG 两条目都保留（v0.11.1 在前，dep-gate 条目在后）；
# VERSION 取 0.11.1 并保留 dep-gate 的语义（如需可咨询：该 MR 不含版本发布，
# 直接沿用 0.11.1 即可）
```

然后**验证**（必须全过，缺一项即返工）：

```bash
git diff origin/main..HEAD --stat   # 必须恰为 10 文件、+571 行左右
git diff origin/main..HEAD -- ledger/dep_gate.py | head -20   # 确认是闸门实现
python3 -m pytest tests/test_dep_gate.py -q   # 16 例全过
python3 -m pytest tests/ -q --ignore=tests/test_rel_gate.py 2>&1 | tail -2
```

## 交付

最终报告第一行写明：`NEW_HEAD=<worktree 的 git rev-parse HEAD 全 sha>`，
随后附上述验证输出摘要。不需要 push 到任何远端——合并门禁只读你的
worktree tip。

## 红线

- 禁止改动 dep-gate 功能逻辑（diff 内容必须与 58a630ab 等价，仅基线不同）。
- 禁止 push --force 到 main / candidate 分支；只动你自己的 worktree。
- 若 rebase 出现预期外冲突（超出 CHANGELOG/VERSION），停下来在报告里
  说明冲突文件清单，不要蛮解。
