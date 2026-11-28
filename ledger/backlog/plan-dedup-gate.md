# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# H7 查重门禁登记（2026-11-23 三重复派事故根治）

## 事故
店小虾淘宝多店改造被提交三次（两笔 plan_compiler + 一笔对话补派），全部过闸，
重复卡被误批，codex/kimi 双工人并行同一仓库。

## 状态
- [x] **plan 级查重**（plan_dedup，阈值 0.85，H7 gate）：事故后已建
- [x] **任务级查重（direct 任务，本次修复）**：
  - 拦截点下沉到 `ledger/core.py create_task()`（FIX-19 同级入口硬闸，
    派工入口共用，零脚本改动）：open 状态任务 objective/title 归一化
    相似度 ≥0.85 拒单（LedgerError）并指向已有 task_id；与建单同事务
    （BEGIN IMMEDIATE），防并发穿透
  - `scripts/dispatch_cli.py --direct`：改为复用 create_task 内置查重，
    保留 `--force-dup` 旁路（审计 task.dedup_forced，actor=dispatch_cli）
  - `scripts/dispatch_nl.py`：新增 `--force-dup`，接入同一入口
  - `ledger/feishu_dispatch.py` 对话补派（「自动：」直派）：默认被查重拦，
    回复「已存在 T-xxxx…force_dup 可强制」；`force_dup：` 前缀显式旁路并留审计
  - force 旁路审计：events 表 task.dedup_forced（aggregate_type=task，
    aggregate_id=新任务 id，payload 含 duplicate + force_dup_actor），
    与 plan 级 plan_dedup_forced 对齐

## 验证
- tests/test_plan_dedup.py：
  - test_task_level_dedup_at_create_task_entry：同 objective 两次入账，
    第二次被拒并指向第一单；拒单不产生新任务行
  - test_task_level_force_dup_bypasses_and_audits：force_dup 绕过且
    task.dedup_forced 落审计（duplicate.id=第一单，force_dup_actor 正确）
  - test_feishu_dispatch_sentence_dedup_reply：对话补派近义直派被拒并
    指向已有任务，force_dup 前缀旁路并恰好一条审计
  - 原 test_direct_duplicate_force_and_audit 适配新错误文案，仍通过

## 备注
- 系统内派生任务（session_allocator 的 "G2 session for ..."）无 force_dup
  需求，走默认拦截；语义化标题不同，正常不误伤
# BACKLOG: plan_gate 缺同 objective 查重（2026-11-23 三重复实证）
事故：店小虾淘宝多店改造被提交三次（两笔 plan_compiler + 一笔对话补派，其中 actor 系抄写法），
全部通过门禁；重复卡被批卡方误批 → codex/kimi 双工人并行同一仓库。
修法：plan_gate H0-H6 增加 H7 查重——对 open 计划（proposed/awaiting_approval/materialized 未终态）
做 objective 归一化相似度比对（>0.85 拒绝并指向已有计划）；dispatch_cli/direct 任务同理对 open tasks 查重。
> 状态（2026-11-23）：已立计划 `task-dedup-01`（rev2，硬门禁全过），awaiting_approval 等 owner 批准。
