# DESK-BUSY-01：桌面端「列表运行中 vs 对话页无工作中」剩余两缺口

登记：2026-12-07（owner 追问立项）｜优先级：中｜类型：功能补缺
依赖：无（桥端 ccfd6a1 / 服务端 v0.10.12 已修部分不重复）
建议后端：缺口① codex/mac（桥仓）；缺口② codex/mac（kimi-desktop 仓）

## 背景
症状：桌面端列表显示「运行中」，进入对话顶部无「工作中」。已修：
- cotyk-bridge ccfd6a1：claude/codex list_prompts 与 registry.busy 同源
  （消除轮询误清 busy）；
- task-ledger v0.10.12：bridge-proxy query 透传（手机代理档案）。
修后遗留两缺口（agent 探查证实）：

## 缺口①：claude/codex 真外部会话无活性探测（cotyk-bridge）
kimi 有 kimi_native_proxy.list_session_states() 原生忙闲表；claude/codex
对**非桥启动**的会话（终端/VS Code 里跑的）列表 busy 恒 false、
list_prompts 恒空——客户端完全无法感知。需要外部活动探测：
claude 可扫 ~/.claude/projects/*.jsonl mtime+尾部 turn 状态，codex 扫
rollout 文件（参照 kimi native watcher 模式），合成 busy/active。
验收：终端启动一个 claude 会话发消息，桌面列表 15s 内显示运行中，
进对话顶部亮「工作中」。

## 缺口②：桌面端进入对话无即时 busy 核对（kimi-desktop）
MainScreen.kt:2038 进入时 busy 初值取侧边栏快照（60s 轮询可能陈旧），
之后只能靠 ≤15s 轮询补偿。补「进入即读」：openSession 后异步
GET /sessions/{id}（详情已带 busy 字段，Api.getSessionInfo 目前不解析
busy，需补解析）或 /prompts?status=queued 一次，立即对齐 state.busy。
验收：列表快照陈旧（模拟：直接 CLI 启动 turn 后立刻从列表进入）时
对话页 2s 内亮「工作中」，不再等 15s。

## 验证
两缺口各自验收用例 + 桌面端实测 owner 场景（kimi native 会话 +
claude 外部会话各一）。
