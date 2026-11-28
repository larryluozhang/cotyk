# GET /api/v1/search 接口契约（SEARCH-1，账本端）

> 供 app（Android/iOS/桌面）消费的统一搜索接口。UI 单后续对接，本文即契约冻结稿。
> 2026-11-19 北京时间定稿。

## 请求

```
GET /api/v1/search?q=<关键词>&kind=<task|idea|event>&limit=<1..20>
```

| 参数 | 必填 | 说明 |
|---|---|---|
| `q` | 是 | 关键词，去空白后非空；LIKE 模糊匹配（`%`/`_`/`\` 已转义） |
| `kind` | 否 | `task` / `idea` / `event`，缺省=三源全搜 |
| `limit` | 否 | 默认 20，服务端强制上限 20 |

## 搜索源

| kind | 源表 | 命中字段 | 跳转目标 target |
|---|---|---|---|
| `task` | tasks | title、contract | `task:<task_id>`（app 跳任务详情） |
| `idea` | ideas | content | `idea:<idea_id>`（app 跳创意箱条目） |
| `event` | events | payload_json | `<aggregate_type>:<aggregate_id>`（按聚合跳） |

会话标题/消息内容搜索由桥端 `/api/v1/search` 提供（scope=title 等，见
`docs/desktop-android-gap-20261119.md`）；账本端不存会话消息，不做重复覆盖。

## 响应

```json
{
  "count": 3,
  "items": [
    {
      "kind": "task",
      "id": "8cdfc8f2403447b2b27ffe53e5a3cc6b",
      "title": "修复登录超时问题",
      "snippet": "修复登录超时问题",
      "target": "task:8cdfc8f2403447b2b27ffe53e5a3cc6b",
      "score": 2,
      "updated_at": "2026-11-19T23:29:39.914229+08:00"
    },
    {
      "kind": "idea",
      "id": "idea-x",
      "title": "创意箱",
      "snippet": "创意：登录超时要给用户提示",
      "target": "idea:idea-x",
      "score": 1,
      "updated_at": "2026-11-18T10:00:00+08:00"
    },
    {
      "kind": "event",
      "id": "evt-x",
      "title": "task.updated (task)",
      "snippet": "{\"note\":\"登录超时相关\"}",
      "target": "task:8cdfc8f2403447b2b27ffe53e5a3cc6b",
      "score": 1,
      "updated_at": "2026-11-18T09:00:00+08:00"
    }
  ]
}
```

- `score`：标题/名称命中=2，内容命中=1（排序：score 降序 → 时间新在前）。
- `snippet`：命中位置附近 ≤80 字符单行摘要，截断加 `…`；task 标题命中时 snippet=标题，正文命中时为 `[状态] 合同正文命中`。
- `updated_at` / 所有时间：北京时间 ISO 串（UTC+8）。

## 错误

| 状态码 | 条件 |
|---|---|
| 400 | `q` 全空白；`kind` 非法 |
| 422 | 缺 `q`（FastAPI 校验） |
| 500 | `LEDGER_DB` 未设置或库文件不存在 |

## 实现与验收

- 实现：`ledger/api.py` `GET /api/v1/search`（只读连接）。
- 单测：`ledger/tests/test_search_api.py`（三源/排序/kind 过滤/limit 上限/非法参数），与 `test_ideas_api` 回归 10 项全过。
- curl 实证：2026-11-19 本机 uvicorn :18877，q=登录超时 返回 task(score2)>idea>event 排序如上样例。
