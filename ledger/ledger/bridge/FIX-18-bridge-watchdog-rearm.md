# FIX-18 缺口1：codex 桥 watchdog 重启重挂补丁

## 问题
桥进程重启后内存里的 FIX-10 turn watchdog 任务蒸发，静默丢的 turn 永不再发
（2026-11-18 FIX-14/15 空转 6h 根因）。

## 方案
- ledger 侧（本仓库已合入）：`ledger/watchdog.py` + `GET /api/v1/session-turns/pending`
  把 `session_turns` 中未完结（state≠COMPLETED）且已陈旧（默认 >10 分钟）、
  attempt 活跃、任务处于 dispatched/running/reviewing 的 turn，组装成
  `kind=watchdog_rearm` 任务书（含可直接重发的完整 prompt：worktree 铁律
  guard + 合同 prompt + 返工评审意见）。时间展示北京时间。
- 桥侧（本补丁）：启动 15s 后拉该端点，对本地 session_meta 带派单标记
  （owner_agent_id/dispatch_id）且非 busy 的会话重发 prompt →
  `_start_turn` 自然补挂 FIX-10 看门狗。幂等兜底两端都有：ledger 陈旧度
  过滤 + 桥侧 busy 跳过；普通人工对话绝不触碰。

## 应用（bridge 仓库 = ~/kimi-mobile-app/bridge，本 worktree 禁改外部路径）
```bash
cd ~/kimi-mobile-app/bridge
patch -p1 < <worktree>/ledger/bridge/FIX-18-bridge-watchdog-rearm.patch
# 或 git apply <worktree>/ledger/bridge/FIX-18-bridge-watchdog-rearm.patch
.venv/bin/python -m py_compile bridge/codex_backend.py bridge/main.py
# 重启桥（三个端口进程）后日志应出现 "watchdog rearm" 行
```

## 环境变量
- `LEDGER_API_URL`：ledger API 基址（默认 `http://127.0.0.1:8100/api/v1`，
  与本机 task-ledger 服务部署一致；不一致时在桥的启动环境里显式设置）。

## 验收
- ledger 侧：`python3 -m unittest ledger.tests.test_fix18_watchdog_rearm -q`（3 项全过）
- 桥侧：py_compile 通过；端到端需桥重启后观察日志
  `watchdog rearm: <sid> 重发未完结 turn（SUBMITTED，task=xxx）`。
