# MR reject 端点事务缺陷 + 返工竞态 + LLM 二审不复核拒因（2026-11-25 双单实证）

## 现象
- c0a5729f（bridge-incremental-parse-01）两轮二审暴露三个连环缺陷。

## 缺陷 1：/mr/{prefix}/reject 非事务（两次 500 实证）
mr_reject 先 UPDATE merge_requests SET status=revoked，再验证据链
（core.request_changes → evidence_chain.validate_evidence）。
证据三源缺失时 EvidenceChainError 抛 500，但 revoked 已落库不回滚——
MR 终结、任务却停在 awaiting_merge，二审拒绝实际丢失，需人工 task 级
reject 补救。
另外 body.force=true 不被本端点透传给 request_changes（错误提示说带
force，实际无效），人工紧急通道在 MR 级是断的。

修法：拒因校验/证据校验全部前置，状态 UPDATE 最后单事务提交
（LEDGER-DUR 同款原则）；force 透传修通。

## 缺陷 2：LLM g15 REJECT 的自动返工竞态
第一轮 LLM REJECT（10:43）后调度器在 10:49 自动派 attempt 2，
早于 owner 二审拒因写入（10:50）——工人返工未拿到拒因正文，
做了无关优化（pread/指纹尺寸），原问题原样保留。

修法：g15 REJECT 触发的返工派发应挂起等待 N 分钟（如 15min） owner
二审窗口；owner 已决（owner_reject/二审维持）则以 owner 拒因为准重派；
超时未决才按 LLM 拒因自动返工。

## 缺陷 3：LLM 二审不复核上一轮拒因
attempt 2 的 diff 完全未触碰被拒代码（护栏逻辑逐字未动、弱化断言
原样保留），LLM g15 judge 仍出 APPROVE（只扫红线+文件清单）。

修法：g15 评判证据包注入"上一轮 owner_reject/llm REJECT 的拒因原文 +
要求逐条回应"，LLM 须输出"逐条对照表"（已修/未触及），有未触及项
不得 APPROVE；影子期可先只附加对照表不拦截。

## 处置记录
- MR 024ed75d（attempt1）：LLM REJECT→owner 二审核实维持→task reject 返工
- MR 48b368ce（attempt2）：LLM APPROVE（误批）→owner 二审 REJECT（force）
  →task changes_requested，拒因含三条返工要求

## 锁风暴根因锁定（2026-11-26 晚 lock-diag 铁证链）
现象：调度器进程运行数分钟后 sqlite 连接"中毒"（写必 BUSY、进程内不可逆、
外部试探 FREE、本连接无事务），进程级自愈（exit42+systemd 重启）兜底中，
25min 内 4 次中毒。中毒点分布：tick 首笔写 guard_scheduler×8 / recover×4
——毒化发生在上一轮 tick 工作期间。
根因（高置信）：G15 异步 Worker / recovery_llm_router 的 ThreadPoolExecutor
（max_workers=2）与调度器主线程共享同一个 Ledger sqlite3 连接；CPython
sqlite3 连接非线程安全，并发写=连接内部状态不可逆损坏。违反 G15-INV-05
（Worker 不得直写 Task Ledger）。
修复方向：G15 Worker / LLM 评审线程一律自开连接（Ledger(db_path) 每线程
一个），禁止传入调度器的 L；补一条架构守卫测试（断言 worker 线程的 conn
不是主 conn）。lock-diag 探针保留至修复验证后摘除。

### lock-heal v3 待办：os._exit 不清控制面租约（2026-11-26 实证）
自愈 exit(42) 后旧进程的控制面租约（realm_control_plane_lease）残留，
新进程 plan_scheduler 被 fence 至 TTL 过期（native-resume-01 计划
materialized 后无人放行实证；session 租约同理会话分配受影响）。
修法：runner 启动时检测 cp/session 租约 holder pid 已死（/proc 不存在）
→ 直接接管（epoch+1）而非等 TTL；或 heal 退出前走 atexit 清租约
（os._exit 不触发 atexit，需改用 sys.exit+顶层捕获）。
另：submit_plan 的 run_mode=auto 被存成 manual（native-resume-01 实证）
——单 stage 计划物化时 run_mode 传递链查一遍。

### 合并管道硬编码 remote 名 origin（2026-11-27 DeepTutor 冤案定谳）
deeptutor-custom 仓的 remote 名为 center——工人交付真实推到了
center/bridge/<ws>，但合并管道按 origin 名取 head → 取不到 →
误标 merge_conflict → 无卡静默 → owner 误诊"交付丢失"打回。
三连环：①管道 fetch/核验必须按合同仓实际 remote（git -C <repo>
remote 解析，或多个 remote 逐一试）②merge_conflict 出卡（已入
pipeline-visibility-01）③remote_mismatch 异常启发式早就测到了
remote 名不符却只当警告——它是对的，该升级为准阻断提示。
DeepTutor 交付已 owner 直合（3b04475）。
