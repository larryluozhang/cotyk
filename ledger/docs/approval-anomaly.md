# 批2 审批异常启发式登记册（APPROVAL-ANOMALY）

生效日期：2026-11-24　政策版本：随 G1.5（`g1.5-v1.0`）一起演进

## 背景

2026-11-24 任务 7d593a30 实证：工人把整个 `.venv-spike`（969 文件 /
24.8 万行）当交付，G0/G1/空交付防御全漏，LLM 复核又恰遇模型链全挂
fail-closed——最后全靠人工亲验 diff 才拦住。而现实是：人根本不会逐一审
查，批2（G1.5 二次批准）必然退化为顺手点。

制度目标：让"异常单"在批2 按钮层就慢下来。`anomaly_flags` 非空的
g15_approval 卡，`/api/v1/approve` 服务端强制要求
`confirm_anomaly=true` + `confirm_note`（≥10 字理由），否则 409；每次确
认写审计事件（actor/理由/flags 快照，落 `merge_decisions.evidence` 的
`anomaly_confirmed` 键）。

## 执行链路

1. `ledger/approval_anomaly.py::compute_anomaly_flags`：五种启发式纯函数
   计算（ssh 注入可测；计算失败保守跳过，宁慢一步启发式不误伤正常卡）。
2. `ledger/merge_gate.py::_run_g15`：G1.5 扫描完成后计算并落库
   `merge_requests.anomaly_flags`（JSON 列表），同时附在 app 批2 卡文案。
3. `ledger/api.py`：`/api/v1/inbox` 的 g15_approval 卡带 `anomaly_flags`
   字段；`_approve_g15` 在 flags 非空时执行确认闸门（409/放行/审计）。
4. schema：`merge_requests.anomaly_flags TEXT`，
   `change_risk.ensure_pipeline_schema` 幂等补列（新库建表语句已含）。

## 启发式清单（登记制）

| # | flag | 触发条件 | 豁免路径 | 阈值/规则常量 |
|---|------|----------|----------|----------------|
| 1 | `burst_growth` | 交付文件数 >100 **或** diff 新增行 >10000 | 两项都不超即豁免 | `BURST_FILE_COUNT` / `BURST_ADDED_LINES` |
| 2 | `env_dir_delivery` | 路径任一分量命中环境目录集合 | 文件名碰撞不命中（`Dockerfile.dist`、`build.gradle` 不误伤）；无 `.` 的普通名（venv/dist/build）只做无 `.` 分量的前缀匹配；`.` 标记（`.venv`）对 `.` 开头分量前缀匹配 | `ENV_DIR_COMPONENTS` |
| 3 | `remote_mismatch` | 交付 worktree 内 `git ls-remote --get-url origin` ≠ 合同 repo（`origin` 漂移，push 中心仓收不到） | 合同 repo 是 URL 时直接比较；本地路径型合同 repo 且查不出 URL → 保守跳过；拿不到 worktree 路径 / cd worktree 失败 / 回显非 URL 形态（无 `/` `:`）→ 保守跳过 | 内联实现，无阈值 |
| 4 | `schema_migration` | 路径命中 `schema.sql` / `migrations/`（含 alembic、db/migrate） | **合同 objective 关键词豁免**：objective 明确提到 schema.sql/迁移/建表/DDL 即整项豁免（防 77b4a379 式误伤——合同要求的单不被自身要求绊住） | `SCHEMA_MIGRATION_FILE` / `SCHEMA_CONTRACT_EXEMPT` |
| 5 | `landmark_missing` | 合同 objective 里显式写的 `docs/*.md` 路径，交付 diff（A/M 任一）中缺失 | objective 没写 docs 路径 → 豁免；路径按仓库根后缀对齐（objective 常写绝对 worktree 路径） | `_OBJECTIVE_DOC_PATH` |

## 新增启发式流程（登记制）

1. 在 `ledger/approval_anomaly.py` 加启发式函数 + 常量，接进
   `compute_anomaly_flags`（保持纯函数、可注入 ssh、失败保守跳过）。
2. **本文件上表登记**（触发/豁免/常量三列写全）——未登记的不算数，
   验收时以本表为准核对。
3. `ledger/tests/test_approval_anomaly.py` 补触发 + 豁免双路径单测；
   涉及确认闸门行为的另补 `test_approval_anomaly_gate.py`。
4. 误伤事故 → 先补豁免/单测，再调规则；禁止静默删启发式。

## 已知误伤史

- **77b4a379**：schema/迁移类变更被 G1.5 路径旗标误升阻断，而合同
  objective 本来就要求改 schema → 启发式 4 引入合同关键词豁免。
- **FIX-23**（`change_risk` 侧）：`docs/cotyk-bridge-report.md` 文件名含
  "bridge" 被裸子串匹配误升 critical → 启发式 2 用目录分量精确匹配 +
  有约束的前缀匹配，不做裸子串。
- **FIX-24**（`change_risk` 侧）：Android `xmlns` 命名空间行被 egress 模式
  误报 → 启发式计算层不对 diff 正文做模式扫描（新增行数只用于暴涨阈值）。
- **FIX-25**（2026-11-27 全量误伤）：启发式 3 的 ls-remote 漏了 cd 进交付
  worktree，ssh 落在登录 home（非 git 仓库）时
  `git ls-remote --get-url origin <branch>` 把 `origin` 当字面 URL 原样
  回显（rc=0），`'origin'` ≠ 合同 URL → 每张批2 卡都误报 remote_mismatch。
  修复：①ls-remote 改 `cd {wt} && ...`（wt 由 merge_gate 从交付 attempt
  解析传入）；②回显不含 `/`/`:` 视为未解析出真 URL → 保守跳过；③补
  非仓库回显/cd 失败/无 wt 三条回归单测。

## 验收基线

- venv 类交付的卡带 flags 且批2 无确认参数被拒（409）；
  带 `confirm_anomaly=true` + ≥10 字 note 放行并写审计。
- 正常单（flags 空）批2 行为与改动前完全一致。
- 老库行 `anomaly_flags` 为 NULL 视同空列表（schema 幂等补列兼容）。
