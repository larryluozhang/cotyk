# [CLOSED 已修关闭 2026-11-25] 对应修复已 merged 并实战验证，归档。

# BACKLOG：LLM 证据采集降级无可观测性（2026-11-24 07:44 实证）

现象：MR 6a334d50（tick 心跳，diff 实际 22KB 且干净）被 LLM 以"diff 全量未提供"拒。
复现：同一 worktree 同一 range 手动调 collect_full_diff 成功（21978 字符、4 文件、
0 排除）。判定为调度器采集时 5 连 ssh 中一次瞬断 → full_diff 降级为 "" →
prompt 标注"未提供" → LLM 按纪律保守 REJECT。

JUDGE-EVPACK 的尾巴：采集降级只体现在 prompt 标注，服务端无日志、无重试、
无指标——一次网络抖动就等额于"证据永远缺失"，且无人知晓。

修法：
1. collect_full_diff 失败重试 1 次（间隔 2s），仍失败则 notify 告警
   "证据采集降级：MR <id> 将按无 diff 评审"
2. merge_decisions 的 judge evidence 落 full_diff_meta（空/降级原因可查）
3. 降级事件计入 shadow 统计，防"0 wrong"成绩被采集抖动污染

## 修复落地（2026-11-24，commit dc7cedf，分支 bridge/2cabdad40deb4ba381c5779de8344213）
1. collect_diff_via_ssh：cheap ssh 探针（git rev-parse HEAD）失败等 2s 重试；
   name-status/full_diff 步失败整体重试一次（COLLECT_MAX_ATTEMPTS=2）；
   collect_full_diff rc!=0 返回 error meta，不再静默当空。
2. merge_gate._run_g15：critical/high 缺全量 diff（非真实空）→ 不送 LLM，
   落 g15_status='evidence_degraded'，下一 tick 自动重采（60s 限流）；
   真实空 diff 照常送审。LLM 永远不见"未提供"案。
3. 可观测：notify+飞书卡+inbox kind=evidence_degraded；
   merge_decisions 落 evidence_degraded 决策含 full_diff_meta.empty_reason。
4. 降级期间不产出 llm_g15_judge 决策，shadow 池不受抖动污染。
