# 批2 委托审批政策（APPROVAL-DELEGATION v1）

2026-11-24 立法。政策代码实现：`ledger/approval_delegation.py`；
单测：`ledger/tests/test_approval_delegation.py`。

## 背景

owner 原话："现有的人工二审其实没啥用，因为人根本不会再去一一审查。"

产品原则（owner 认可）：**人持主权 ≠ 人点每一个按钮**。主权体现在：

1. **选择谁替他点**——委托给谁，owner 说了算；
2. **随时可撤**——一句话收回，立即生效；
3. **全程留痕**——每一次代批都有可复核的审计证据。

此前的状态是"事实委托主控 agent、制度空白"：主控 agent 实际上在看 diff、
在给意见，但制度上批2 按钮仍挂在"人工"名下，出了事说不清是谁批的、
凭什么批。本文档把事实委托落成明文政策。

## 政策

### 1. 默认二审执行者 = 主控 agent（owner 明示委托）

G1.5 批2（高风险合并二次批准）的默认执行者是主控 agent（`agent:main`），
不是 owner 本人。owner 通过本政策明示委托；agent 代批时必须满足三要件：

1. **actor 声明合法**：API 调用带 `delegated_by=owner`（委托只能来自
   owner 明示，agent 不得自封）；
2. **升级路径全空**（见下节，任一命中即转人工）；
3. **diff 亲验摘要齐备**：`diff_review`（文件清单头部 + 增删行数 +
   diff SHA-256）随决策落库。**没有亲验的委托不成立**——亲验摘要就是
   委托的合法性基础，供 owner 抽查复核。

落库形态：`merge_decisions.decision='g15_delegated_approve'`，
`evidence.approved_by='agent:main'`、`evidence.channel='agent'`、
`evidence.delegation={scope, policy_version, delegated_by:'owner'}`、
`evidence.diff_review={...}`。merge_gate 轮询与 `/api/v1/approve` 同认
该决策：`g15_status` 已置 approved 的 MR 直接进 candidate 管道，与人工
飞书「批2」完全同效。

### 2. 升级路径（必须转 owner 人工，agent 不得批）

三类，命中任一即 409 转人工（响应体列出全部命中理由，可叠加）：

| # | 路径 | 判定 |
|---|------|------|
| 1 | anomaly_flags 非空且确认理由不充分 | 交付异常启发式命中（APPROVAL-ANOMALY），但 `confirm_note` 缺失或 <10 字。带充分理由的显式确认（`confirm_anomaly=true` + 理由）属于"确认后放行"，不升级 |
| 2 | LLM 判 REJECT 且 diff 亲验发现实质红线 | agent 亲验 diff 时确认 LLM 的 REJECT 有实质依据（如硬编码凭证、绕过门禁），声明 `llm_redline` 即升级。LLM 说错了不算红线——agent 亲验后认为 LLM 误判的，可继续委托路径 |
| 3 | owner 划的单任务红线 | `agent_main_redlines` 表命中：`task:<id>` / `project:<repo>` / `*`。ledger 仓 main 直接推送、发版、凭证类操作默认应由 owner 划红线登记 |

另：**owner 已收回批2 委托**（见下节）时一切批2 转人工，等同全局升级。

### 3. 撤回机制（随时可撤，立即生效）

owner 随时可声明收回某类审批委托：

```
POST /api/v1/delegation/revoke
{"scope": "g15_batch2", "reason": "抽查发现亲验质量下降"}
```

- 记 **realm 事件**（`events` 表 `aggregate_type='realm'`，
  `event_type='approval_delegation.revoked'`，actor=owner，payload 含
  scope/reason），**立即生效**——下一次委托批2 请求即 409。
- `scope='*'` 等同 `g15_batch2`（当前唯一委托范围）。
- 恢复：`{"restore": true}`，同事件流回放，**最新事件为准**。
- 单条红线的撤回：`scope='redline:<id>'`（红线表记 `revoked_at` +
  realm 事件双留痕）。
- 人工批2（飞书「批2」/ app 不带 `delegated_by`）**永不受撤回影响**——
  收回委托只是收回 agent 的代批权，owner 自己的按钮永远在。

### 4. 审计报表（留痕是委托的合法性基础）

```
GET /api/v1/delegation/audit?days=30
```

列近 30 天委托批2 清单：MR / 任务 / **审查者**（approved_by）/
**亲验摘要**（diff_review：文件数、增删行、diff SHA-256）/
**确认耗时**（批2 落库 − g15 阻断卡，秒）/ anomaly 确认快照 /
当前 MR 状态。owner 抽查用；抽查发现亲验质量下降 → 一句话收回委托。

## 与既有机制的关系

- **APPROVAL-ANOMALY**（批2 确认闸门）：不变，仍然先生效。委托路径下
  anomaly_flags 非空同样要 `confirm_anomaly=true` + 充分理由；区别只是
  actor 从"人"变成"agent:main"。
- **G15-LLM-A**（LLM 复核）：不变。high 档 LLM APPROVE 自动合并的既有
  路径不动；本政策管的是 LLM 阻断后（blocked）谁来点批2。
- **SHA 绑定 / 撤销**：委托批2 与人工批2 一样受
  `_revoke_stale_approvals` 约束——head 漂移即撤销，无特权。
- **A 档红线**（critical 永不自动）：不动。critical 的 LLM 预审仍只是
  建议；批2 可以是 agent 代点（委托路径），但 LLM 本身永不自动批
  critical。

## 反模式（明确禁止）

- agent 在升级路径命中时"自己说服自己"放行——服务端分流是硬闸门，
  命中即 409，没有 agent 侧裁量。
- 无 diff 亲验材料的委托批2——API 直接 409。
- 事后补登记委托——委托必须先有 owner 明示（本政策），代批必须实时
  落 `g15_delegated_approve`，不允许先合并后补账。
