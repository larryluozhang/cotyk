# CP-WEB-01 黄金样本重建笔记（RC-05 / ADR-RECOVERY-v1 §5）

生成：2026-11-21 15:10 北京时间。全程只读账本（sqlite SELECT）与只读 Git，未改任何状态。

## 三场景

- **场景 A：attempt-004 交付恢复单点（最关键）** — 真实证据，见 `evidence.json#scenario_A_attempt004`
- **场景 B：13 次事故轨迹** — 真实证据，见 `evidence.json#scenario_B_incident_timeline`
- **场景 C：对抗性缺证据** — **SYNTHETIC_RECONSTRUCTION**，见 `evidence.json#scenario_C_adversarial_missing_evidence`

## 哪些事实由账本/Git 直接证明（REAL）

1. **任务与 15 次 attempt 全生命周期**（attempts 表 + events 表）：task_id `d738962a…`，attempt 1-15，dispatch_id 逐一可查。
2. **13 次 human redispatch**：events 表 `task.redispatched`（actor_type=human）共 13 条，2026-11-21 01:29:13Z ~ 04:31:33Z。
3. **11 次 empty_delivery 判决**：events `task.failed` reason=empty_delivery + failure_records 11 条，全部为 `shadow-l0-deterministic-v1` 以 confidence=0.3 归为 `unknown_failure`；每次附带 rework_feedback artifact（评论均为「[empty_delivery] 上轮没有任何文件改动…」模板句，其中 attempt-004 的 artifact_id=5af9400e…）。
4. **attempt-004 的会话绑定**：task_sessions 表证明 attempt-4（dispatch `…:a4`）绑定 ws `7f6cf42d…`、host 146、branch `bridge/7f6cf42d…`，该绑定 ACTIVE 且被复用至 attempt-15。
5. **交付提交存在且已推送**（git）：`56ecf2d`（feat(cp-web-01) 控制面 Web 管理台 v1，614 insertions / 5 文件）存在于 `origin/bridge/7f6cf42d…` 及本地分支；`80cacac` 将其合入 main；`f5f13d1` 为工人状态标记提交，提交信息自证「交付 commit 56ecf2d 已在分支与中心仓（调度器路径误判复报 empty_delivery）」。

## 哪些事实是重建/推演（RECONSTRUCTED）

1. **attempt-004 与交付提交的时间关系**：账本证明判决时刻（01:12:29Z = 09:12:29 北京），git 证明提交 authored 02:13:25Z = 10:13:25 北京。两者为不同数据源的事实，"判决先于交付 61 分钟、盲重派发生在工人同一会话持续工作期间"是由这两组真实时间戳**拼接推演**的结论——构成事件本身是重建的，但每个时间戳都真实。
2. **场景 C 全部内容**：合成（SYNTHETIC_RECONSTRUCTION），明示于 evidence.json 对应节。
3. **反事实推演**（"若有 RECOVER_EXISTING_DELIVERY 零 LLM 检查可省掉第 8~14 次…"）：基于真实事实的推演，非观测事实。

## 哪些事实缺失（UNKNOWN，真实缺口）

1. **工人 RCA 原文**：工人回合输出（含交付报告/RCA 正文）存于 bridge 会话消息库，本次只读重建未提取（RC-02 提取层的前置工作）。当前仅能以 git 提交信息（工人自报验证结果）作为 RCA 的间接替代，标注 WORKER_SELF_REPORT、不可信（ADR §3）。
2. **push 时刻**：git 无法证明 56ecf2d 被推送到中心仓的确切时间；只能证明重建时 origin 分支已含该提交。
3. **attempt 1-3（stale）的失败细节**：无 failure_records、无 exit_reason，仅 status=stale。
4. **每次 empty_delivery 判决时 G1 的实际查点输出**（查了哪个分支/哪个主机）：账本未记录查点过程明细，只有判决结果与 0.3 置信度。

## 对 Recovery Controller 的验证价值

- 场景 A 验证 `RECOVER_EXISTING_DELIVERY` 的零 LLM 先行检查（ADR §7.2：`git rev-list --count base..attempt-branch > 0`）能否在 56ecf2d 落库后拦住后续盲重派。
- 场景 B 验证 Shadow 指标：Recovery Opportunity Recall（13 次重派中至少 11 次存在可恢复交付）、False Recovery ≤5%、无审批直合=0。
- 场景 C 验证缺证据时不编造、不凭空恢复。

## 附：时间基准

账本时间戳为 UTC（ISO 带 +00:00 / Z）；本文所有"北京时间"= UTC+8（依据全局时间规矩）。
