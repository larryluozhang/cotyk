# SPLIT-1 交付报告：cotyk-bridge 独立仓建立（RFC-001）

日期：2026-11-19（北京时间）

## 新仓

- URL：`ssh://larry@100.111.255.71/~/git-repos/cotyk-bridge.git`
- 本地克隆（worktree 外，符合 G1 allowed_paths）：`~/cotyk-bridge`
- main HEAD：`eebe397`
- commit 数：81（filter-repo 抽取 79 + SPLIT-1 骨架 2）

## 目录结构（RFC 10.1：bridge/ 包上移为仓库根包）

```
bridge/                  # 原 kimi-mobile-app/bridge/bridge/ → 根包（33 文件）
contracts/openapi.yaml   # v1 契约骨架（从 api_* 路由清单生成，标注 TODO 精化）
tests/{unit,integration,contract,smoke}/ + 既有 14 个测试文件随迁
deploy/launchd/cotyk-bridge.plist
deploy/systemd/cotyk-bridge.service
README.md                # 安装 / 配置 / 联邦接入说明
docs/filter-repo/{commit-map,ref-map}  # 新旧 SHA 对照表存档
```

## 版本

- pyproject：`cotyk-bridge 1.0.0`，requires-python >=3.11
- 新端点 `GET /api/v1/version` → `{version:"1.0.0", api_version:"v1", bridge_id}`（envelope 包裹），契约测试冻结响应形状
- 未改任何既有 API 行为（纯新增端点 + 元数据常量）

## 验证（G0）

- 独立 venv：uv + Python 3.11.18
- `pip install -e .[dev]` 后 `pytest`：**80 passed, 1 skipped**（skip 为既有设计），22.75s
- 修复项：pyproject 显式 `packages=["bridge","bridge.provider"]`（flat-layout 多顶层歧义）；dev 依赖补 httpx（TestClient 需要，合同预告的已知问题）；`tests/test_kimi_messages.py` 导入路径适配根包布局；version 契约测试带 Bearer token 并对齐真实 envelope `{code,data,msg}`

## FIX 历史核验

- FIX-10、FIX-20b 提交保留，SHA 已重映射（见 commit-map）
- FIX-12/17/19：原仓 `git log --all -- bridge/` 中本就无这三个提交（其改动不触及 bridge/ 路径），故不在抽取范围内——非丢失

## 与 RFC 偏差清单

| # | 偏差 | 理由 |
|---|---|---|
| 1 | 无 | git filter-repo 按推荐方法执行（fresh clone --no-local、--analyze 先行、bridge/: 重命名）；其余决策全部照 RFC 冻结项执行 |

## 红线确认

- 未修改 `/Users/cherrot/task-ledger` 主克隆业务代码（本报告位于 worktree docs/）
- 未触碰 kimi-mobile-app 主克隆与在用桥进程
