# 创意箱与 Owner Inbox（FIX-14+15）

## 人工验收

1. 桌面侧栏的「记个创意，回车留档」始终可见。输入单行原文并按 Enter，等待「已留档」提示；失败时草稿不清空。
2. 点「创意箱」，在「收件箱」中确认原文、来源图标、北京时间和「待分诊」状态。
3. 点「批量分诊」，选择多条；底栏提供 KEEP / MERGE / PLAN / REJECT，MERGE 至少选两条。
4. 点 PLAN，可选填一句话任务名，再点「确认落计划」。看到「已落入计划」提示；条目在「已计划」可查看。草稿任务不直接派发执行。
5. 点「Owner Inbox」，按「待批准 / 待回答 / 待决策 / 异常」切换。现有 MR 卡仍提供批准、驳回及变更文件详情。
6. 看过的分组不再次通知；同一事项消失后再出现、刷新或重启，也不重复响铃。计划的不同 revision 视为新审批。

两块面板共用「设置 → 调度 → 账本地址」，默认 deck `http://100.98.174.38:9300`。普通列表为连续画布，复用冻结炭黑令牌与 `CotykTypography`；时间统一显示北京时间。

## API 约定

- `GET /api/v1/ideas` 支持裸数组、`{items: [...]}`、`{ideas: [...]}` 与 `data` 包裹。
- `POST /api/v1/ideas` 发送 `{content: 原文, source: "desktop"}`；不 trim、不改写 `content`。响应须包含创意 `id`，可直接返回或放在 `idea` / `data` 内。
- `POST /api/v1/ideas/{首个选中 id}/triage` 发送全部 `{ids, action: "keep|merge|plan|reject"}`；PLAN 可加 `task_title`。成功后重新拉取列表。
- `GET /api/v1/inbox` 保持 `{counts, items}`。按每项 `kind` 分组，计数以实际条目计算，缺少旧字段或未知 kind 不会中断渲染。
- MR 批准仍为 `POST /api/v1/approve {mr_prefix, token}`；计划批准/驳回为 `POST /api/v1/plans/{prefix}/action {action, token, reason?}`；批组批准为 `POST /api/v1/plans/{prefix}/merge-batch {action:"approve", token}`。
- 任务重派/终止继续使用 `POST /api/v1/tasks/{id}/action {action:"redispatch|takeover|cancel"}`。
- 尚在扩展的回答、MR 驳回或其它动作，可由条目提供 `action_path` / `action_url`，或 `actions: [{action, path, label?}]`。请求体带 `action`、来源 ID、`token`（如有）及 `answer` / `reason`；动作地址限定在配置账本的同源 `/api/v1/` 内。
- 未提供已知动作接口时，UI 明确提示账本暂不支持，保留事项，不伪报成功，不猜测后端 URL。

## 验证

```bash
export JAVA_HOME=/path/to/jdk-17-or-newer
./gradlew -Dorg.gradle.java.home="$JAVA_HOME" compileKotlin
./gradlew test --tests com.kimi.desktop.LedgerApiTest --tests com.kimi.desktop.LedgerStateTest --tests com.kimi.desktop.LedgerUiTest
```

新增测试通过本地模拟账本验证原文捕获、批量 PLAN 的请求和失败重试、各 Inbox kind、已读/通知持久化、刷新并发、MR 批准、回答提交及真实 Compose 交互（含 130% 字体）。界面截图输出到 `build/reports/ledger-ui/`。

2026-11-18 18:44 北京时间验证时，deck 已有 MR / 计划 / 批组 / 任务动作接口，`/api/v1/ideas` 仍返回 404；创意箱与新增 Owner 动作的真实联调须待并行后端部署。
