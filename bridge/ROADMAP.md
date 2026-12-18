# Bridge 演进清单（2026-11-10 起）

> 决策背景：T3 Code 实测对 CC-Switch/FreeLLMAPI 定制环境接入成本过高（app-server 托管不兼容），
> 按回退条款放弃其作为产品，不 fork、不自造框架。以下是从 T3 源码调研中沉淀的、值得在我们自己
> bridge 上落地的小件，按价值排序。

## E1 · git worktree 闭环（T3 唯一不可替代能力的吸收）
- **做什么**：agent 派任务时自动 `git worktree add <branch>`，每个会话/子任务在隔离分支干活；
  完成后生成 diff 供人审，一键开 PR
- **落点**：bridge 增加 worktree 模块（派任务时建、settle 时清）
- **工作量**：几百行，先做最小版（建/拆/diff 三个操作）
- **前提**：无；可独立做

### E1 设计冻结（2026-11-12，两轮 ChatGPT 评审；全文在 memos "E1 git worktree 闭环设计冻结"）
- **锚点模型**：会话 cwd 所在仓库即 anchor；cwd 为 bare 仓时自动 hub clone 作 anchor
  （中心 bare 仓保持纯推送端点，worktree/分支元数据零污染——实测 refs 集合前后一致）
- **状态机**：creating/ready/failed/removing/removed/orphaned；JSON 原子写（tmp+os.replace），
  ops.jsonl 放 bridge 管理域（不放 worktree 目录内），启动三方对账（meta×git×fs），
  恢复以 git 真实状态为准；分支 bridge/<wsid>（完整 uuid），base SHA 创建时固化
- **安全红线**：close 默认拒绝销毁"有改动/untracked/未汇流提交"的工作区（git 原生 dirty
  保护拦不住"干净但有新提交"，由本模块判定）；force 强拆；分支是业务成果，仅已 push 才删；
  CLI busy 时 API 层拒拆；仓库级 fcntl 短锁只包 git 元数据操作
- **ledger 预留**：ws_id 独立于 session_id + task_id/parent_ws_id/host_id/owner_agent_id
- **端点**：`metadata.worktree=true` 建会话即开；`GET /sessions/{id}/worktree`（inspect+diff，
  patch 超 200KB 不回半截、truncated 后按 file 单取）；`POST .../worktree:close {force,push}`
- **多 CLI**：cwd 级透明（claude ensure_proc 与 codex create_session 都已接入）；
  后端特有坑（claude 原生 worktree 双重隔离/codex sandbox .git 只读/kimi --add-dir
  跨 worktree 突破）见 E1c 任务，待实测
- **本期不做**：PR 自动化（gh 留 push 之后）、GC cron（E1b 另立项）、危险 git 命令审批

## E2 · provider 微内核化
- **做什么**：`claude_proc` / `codex_backend` 抽成统一 `provider-*` 接口（T3 的 packages/provider-* 模式）；
  接新 CLI 只加一个 provider 文件 + 能力声明（fork/rollback/steering/subagent 支持度）
- **落点**：bridge 重构（claude_proc.py、codex_backend.py、codex_rpc.py 归拢到 provider/ 下）
- **工作量**：中；等确有接新 CLI 的需求再动（不要为不存在的扩展性提前付架构税）
- **前提**：OpenClaw acpx 冒烟验证结果出来后定优先级

## E3 · 结构化交接件（跨 CLI 接续）
- **做什么**：`handoff` 工具：从源会话提取"原始任务/已完成步骤/git diff/下一步/坑"打包成固定格式
  落盘（可回查），派给目标 CLI 时作为首条上下文注入
- **落点**：凯云 wrapper（delegate-to-claude.sh）升级，或 OpenClaw 技能
- **工作量**：小（几十行脚本 + 模板）
- **前提**：无；可与 E1 联用（接续靠 git 现场而非对话历史）

## E4 · 原生 CLI 会话导入（向 T3 “Projects and conversation import” 学）
- **做什么**：`POST /api/v1/sessions:import`——扫描原生 CLI 会话目录（claude `~/.claude/projects`、
  codex `~/.codex/sessions`、kimi `~/.kimi-code/sessions` 中 `origin=native` 且未入桥列表的会话），
  建桥会话条目并按原生 id 接续。T3 口径：近 30 天活跃优先、只保留首条 user prompt +
  最近 ≤200 条 user/assistant（丢工具活动/附件）、跳过超大/损坏文件，注明“导入为截断副本”。
- **落点**：`bridge/api_sessions.py` 新端点 + 新文件 `bridge/native_import.py`；需要每后端
  “能否按原生 id resume”能力声明（kimi 已原生支持，claude/codex 已有 resume 路径）。
- **工作量**：中；**前提**：先统一原生会话锁边界（kimi 有 `kimi_native_lock`，claude/codex 无），
  否则导入会和原生进程抢同一会话。

## E5 · fork / 分支对话（向 T3 Claude `forkSession` + `resumeSessionAt` 学）
- **做什么**：把 `:fork` 从“仅 claude/codex 支持、kimi 40911”补齐到 kimi SDK 后端：在指定
  message 边界复制出独立 session_id（写桥侧新 session + 原生 context 截断副本），父会话不动。
- **落点**：`bridge/kimi_sdk_backend.py`（`KimiSdkSession` 新增 fork 语义）+ `api_sessions.py` fork 路由
  （去掉 kimi 40911 拒绝，见 `docs/audit-bridge-api-matrix-20261121.md`）。
- **工作量**：中；**前提**：SDK 需支持从指定 message 重新 resume——否则先降级为“复制到新会话全量重放”。
- 同时评估 compact：T3 是“fork 出独立 query + resume 副本跑 /compact”，kimi 现 40911 可同路径实现。

## E6 · ACP provider 通用层（向 T3 `packages/provider-acp*` 学）
- **做什么**：把 E2“接新 CLI = 写一个 provider 文件”扩展成“ACP 协议适配器”：任意实现
  Agent Client Protocol 的 agent（含 kimi `kimi acp`）都能作为后端挂进桥，不每家写死一个 `*_backend.py`。
- **落点**：`bridge/provider/`（参考即将 DEPRECATED 的 `kimi_backend.py` ACP 实现）抽通用 ACP driver，
  能力声明表（spawn/resume/steer/fork/subagent）决定端点暴露。
- **工作量**：中-大；**前提**：E2 微内核先落地。

## E7 · 原生会话并发守卫补全（T3 缺、cotyk 只有 kimi 有）
- **做什么**：把 kimi 的 native_holder 锁检测 + 代理路由推广到 claude / codex：
  claude 查 `~/.claude/projects/<cwd>/<sid>.jsonl` 活跃状态，codex 查
  `~/.codex/sessions/**/rollout-*<tid>.jsonl` mtime 活性（`codex_backend.py:74-99` 已有辅助），
  原生活跃时拒绝或代理，而不是盲目 `--resume` / `thread.resume`。
- **落点**：`bridge/jsonl_store.py`（claude）、`bridge/codex_backend.py`；复用 `kimi_native_lock.py` 模式。
- **工作量**：小-中；**前提**：无（T3 也没做，属两边共同缺口）。

## 明确不做
- fork/克隆 T3 Code
- 引入 LangGraph / Temporal
- 自研 Memory Engine / 项目管理 SaaS / 计费平台

## 状态
- [x] E1 立项（2026-11-10）
- [x] E1 最小版实施（2026-11-12）：worktree.py 全流程落地——8 项单元测试通过
      （建/幂等/dirty diff/拒拆/强拆/bare+hub 零污染/recover/并发 8 会话零碰撞），
      Mac bridge 重启后 API 冒烟实测通过（建→ready→dirty 拒拆 40911→force 拆+分支保留）；
      部署：Mac + 146 均已生效（146 经 central commit 72e62ae + systemd drop-in 落存储盘）
- [x] E1b GC cron（2026-11-12）：bridge/gc_worktree.py 五道门槛+两阶段宽限（7 天），
      分支一律保留；7 项单测全过；commit 5839268 推送 146；Mac/146 crontab 每日 03:17 --apply；
      存量测试残留已清，dry-run 全静默
- [x] E1c 多 CLI 后端适配实测（2026-11-12）：claude/codex 双后端写文件+git 操作实测通过
      （修复 codex tid meta 迁移 + turn 级 sandboxPolicy 两 bug）；kimi 走 acpx 层不在 bridge 范围
- [x] 附带战果：Mac 审批卡死根因修复（settings env 加 ANTHROPIC_SMALL_FAST_MODEL=
      gemini-3.5-flash-lite，CLI 自读 settings 全进程生效，端到端 2/2）
- [ ] E2 待 acpx 验证后评估
- [ ] E4 原生会话导入（2026-12-18 立项，来自 T3 对比调研）
- [ ] E5 fork/分支 + compact（kimi 现 40911）
- [ ] E6 ACP provider 通用层
- [ ] E7 原生会话并发守卫补全（claude/codex）
- [ ] 待办小件见 `BACKLOG.md`（B1 /version 版本号脱节、B2 auto:kimi 网关 429）
- [x] E3 立项 + 实施（2026-11-11）：`deck:/home/deck/.openclaw/workspace-yunxia-technician/scripts/handoff.py`，
      实测 create 生成含 git diff_stat 的交接件落盘 `~/.openclaw/handoffs/`
