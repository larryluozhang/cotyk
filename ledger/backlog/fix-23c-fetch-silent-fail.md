# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# BACKLOG: FIX-23c git fetch origin main:main 在 checkout 分支上静默失败（2026-11-23 实证）
症状：合并管道本地克隆的 main 停在旧基线 → 合出提交 push non-fast-forward 失败 → MR 假卡 merge_conflict。
实例：MR f188a732（FIX-AUTOM-1 srv）合并成功但 push 被拒，人工 merge origin/main 后恢复。
修法方向：fetch 后显式校验 main 与 origin/main 一致（rev-parse 对比），不一致则报错或改用 git pull --rebase；失败绝不可静默。
