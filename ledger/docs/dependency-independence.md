# Dependency Independence 拔插测试矩阵（D1-D8）

> 生成时间：2026-11-19 23:56 北京时间 · 套件：`tests/test_dependency_independence.py`（CP-IND-01）
> 判定基准：拔除依赖后核心闭环 Plan→Dispatch→Execute→Verify→Delivery 保持（PASS）或正确降级；**如实记录 FAIL，不过滤丑**。

**总览：8/8 PASS，0 FAIL**

| # | 场景 | 判定 | 关键证据 |
|---|---|---|---|
| D1 | 拔 OpenClaw（网关+env 文件） | PASS | 闭环无 ~/.openclaw 依赖：task=awaiting_merge attempt=completed merge_request=有 |
| D2 | 拔飞书（FEISHU-RETIRE 退役验证） | PASS | ledger 核心模块零 feishu import（飞书通道已退役，无入口层残留） |
| D3 | 拔 memos（记忆系统） | PASS | ledger/ 与 scripts/ 零 memos 引用（memos 仅是 agent 侧上下文增强层） |
| D4 | 拔 unwalled（OpenAI 兼容端点跑 G2）★最高优先 | PASS | G2 评审经 OpenAI 兼容 /v1/responses 端点（http://127.0.0.1:61498，非 unwalled）全链路 PASS：verdict=pass recommendation=proceed |
| D5 | 拔 zcode（窗口/免费窗配置） | PASS | v0.12.23 起固定时段窗口门禁已移除，registry 无 windows 配置时 evaluate_plan 正常、闭环正常 |
| D6 | 单 CLI（唯一后端） | PASS | 单后端注册表 evaluate_plan：verdict={'overall': 'warning', 'gates': [{'gate': 'H0', 'status': 'pass', 'checks': []}, {'gate': 'H1', 'status': 'pass', 'checks': []}, {'gate': 'H2', 'status': 'warning', 'checks': [{'id': 'h2.probe_skipped', 'status': 'warning', 'detail': "stage s1: host 'mac' unreachable via ssh, git probe skipped"}]}, {'gate': 'H3', 'status': 'warning', 'checks': [{'id': 'h3.pair_unreachable', 'status': 'warning', 'detail': "stage s1: pair ('mac', 'claude') configured but host temporarily unreachable"}]}, {'gate': 'H4', 'status': 'pass', 'checks': []}, {'gate': 'H5', 'status': 'pass', 'checks': [{'id': 'h5.dag_ok', 'status': 'pass', 'detail': 'dependency graph is a DAG (1 stages)'}]}, {'gate': 'H6', 'status': 'pass', 'checks': [{'id': 'h6.no_window', 'status': 'pass', 'detail': "stage s1: no window constraint for backend 'claude'"}]}]} |
| D7 | 单桥实例（唯一执行面） | PASS | 单桥双 dispatch：dispatch_id 互异=['6307d67e75f74837beff891c03bc10b5:a1', 'ef0c90f61b2a43c1a5dd836eaddee254:a1']，session_key 不串，先后完成各自聚合 awaiting_merge |
| D8 | CLI 版本升级（执行中变更） | PASS | 执行中 CLI 1.0.0→2.0.0：attempt 不重建、不重复 spawn、闭环照常聚合 |

---

## D1 拔 OpenClaw（网关+env 文件） — PASS

- 闭环无 ~/.openclaw 依赖：task=awaiting_merge attempt=completed merge_request=有
- plan_gate.evaluate_plan 无 openclaw 依赖：verdict=warning
- plan_reviewer key 可走 env，openclaw env 文件非必需（兜底）

## D2 拔飞书（FEISHU-RETIRE 退役验证） — PASS

- ledger 核心模块零 feishu import（FEISHU-RETIRE 后无残留）
- notify 静默时 dispatch→execute→verify→delivery 闭环 PASS

## D3 拔 memos（记忆系统） — PASS

- ledger/ 与 scripts/ 零 memos 引用（memos 仅是 agent 侧上下文增强层）
- 闭环（task=awaiting_merge attempt=completed）不依赖 memos

## D4 拔 unwalled（OpenAI 兼容端点跑 G2）★最高优先 — PASS

- G2 评审经 OpenAI 兼容 /v1/responses 端点（http://127.0.0.1:61498，非 unwalled）全链路 PASS：verdict=pass recommendation=proceed
- plan_validations 落库 1 行（validator=claude-sonnet-4-5）
- 端点不可达正确降级：PlanReviewError（shadow 评审不阻断主链路）
- 评审挂掉时核心闭环不受影响：task=awaiting_merge
- 【遗留】GATEWAY_MODEL 硬编码 'claude-sonnet-4-5'、默认 URL/key 路径为模块常量——换端点需代码级覆盖，建议配置化（不阻断本轮判定）

## D5 拔 zcode（窗口/免费窗配置） — PASS

- 无 codex_zcode 窗口配置 evaluate_plan 正常：verdict=warning
- 闭环不受影响：task=awaiting_merge attempt=completed

## D6 单 CLI（唯一后端） — PASS

- 单后端注册表 evaluate_plan：verdict={'overall': 'warning', 'gates': [{'gate': 'H0', 'status': 'pass', 'checks': []}, {'gate': 'H1', 'status': 'pass', 'checks': []}, {'gate': 'H2', 'status': 'warning', 'checks': [{'id': 'h2.probe_skipped', 'status': 'warning', 'detail': "stage s1: host 'mac' unreachable via ssh, git probe skipped"}]}, {'gate': 'H3', 'status': 'warning', 'checks': [{'id': 'h3.pair_unreachable', 'status': 'warning', 'detail': "stage s1: pair ('mac', 'claude') configured but host temporarily unreachable"}]}, {'gate': 'H4', 'status': 'pass', 'checks': []}, {'gate': 'H5', 'status': 'pass', 'checks': [{'id': 'h5.dag_ok', 'status': 'pass', 'detail': 'dependency graph is a DAG (1 stages)'}]}, {'gate': 'H6', 'status': 'pass', 'checks': [{'id': 'h6.no_window', 'status': 'pass', 'detail': "stage s1: no window constraint for backend 'claude'"}]}]}
- 唯一 CLI/桥：两任务串行完整闭环均达 awaiting_merge

## D7 单桥实例（唯一执行面） — PASS

- 单桥双 dispatch：dispatch_id 互异=['6307d67e75f74837beff891c03bc10b5:a1', 'ef0c90f61b2a43c1a5dd836eaddee254:a1']，session_key 不串，先后完成各自聚合 awaiting_merge

## D8 CLI 版本升级（执行中变更） — PASS

- 执行中 CLI 1.0.0→2.0.0：attempt 不重建、不重复 spawn、闭环照常聚合

---

## 存量发现（如实记录，不属 D1-D8 判定）

- 当前 main（含 FIX-38）上，旧版 e2e 测试 `test_ledger_e2_1.py / test_dispatch_e2_2.py / test_gates_e2_4.py / test_retry_e2_5.py` 失败：其 FakeBridge 仍是旧 `create_worktree_session` 桥面，未实现 session 控制平面的 `_create_session(request)` 请求式幂等 API 与 `probe_session`，probe 返回 UNKNOWN 导致任务滞留 pending。属测试资产滞后于 session 控制平面（SESSION_CONTROL_PLANE.md），非产品闭环回归；本套件已按现代桥面重写 FakeBridge。
- D4 遗留硬编码：`plan_reviewer.GATEWAY_URL/GATEWAY_MODEL` 为模块常量，换端点需代码级覆盖；key 已支持 env 优先。建议后续配置化。
