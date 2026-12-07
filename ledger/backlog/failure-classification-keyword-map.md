# 账本侧 KEYWORD_MAP 额度关键词补全（2026-12-05 登记，源单=故障分类根治 backlog-w1 另一 stage）

## 背景
2026-12-05 P0 故障分类根治单：BUG-1 额度耗尽被误判 unknown_failure，白烧
max_attempts 后任务 blocked。桥侧证据采集已完成（cotyk-bridge v1.6.4，
嵌套 cotyk-bridge-wt 仓 commit 305b2aa：failure_evidence 模块，turn 失败
文本 + stderr 尾段随 delivery-report 带出）。

## 待做（账本仓，本单 G1 判越界，移交此处）
`ledger/recovery.py` KEYWORD_MAP 的 quota_exhausted 组补五个实证关键词：

    "no active model quota", "models exhausted", "rate-limited",
    "insufficient_quota", "shim error"

实证错误文本：
- ZCode shim：`[shim error] ZCode Start Plan has no active model quota right now...`
- 146:codex 网关：`503 Service Unavailable: ... All models exhausted: 1 route checked (1 rate-limited)`

注意：现有组内已有 "rate limit"（空格），不含 "rate-limited"（连字符）；
"shim error"/"models exhausted" 均无覆盖。

## 现成测试
tests/test_recovery_keyword_map.py（本仓已提交，commit 255ff8a 引入、
revert commit 后保留）覆盖两条实证文本 + 回归 + unknown 兜底，当前因
KEYWORD_MAP 未改会红 3 项——与本 backlog 一起落地即绿。
