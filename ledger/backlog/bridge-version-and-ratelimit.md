# bridge 发版待办两件（2026-12-04 登记，下次发版一起处理）

出处：修复 kimi SDK「kimi turn 失败: LLM not set」复发（cotyk-bridge v1.6.1，
commit ac9ff16）过程中顺带发现，与本次修复无因果关系，故不在补丁中夹带。

## B1 · /api/v1/version 版本号与 pyproject 脱节（低风险，易修）
现象：9102 桥 `GET /api/v1/version` 返回 `{"version":"1.0.0"}`，而
`pyproject.toml` 已是 1.6.1。
根因：`bridge/api_misc.py:31-38` 的 version 端点 `from . import __version__`
读的是 `bridge/__init__.py:2` 的静态常量 `__version__ = "1.0.0"`——
自 2026-11-28 SPLIT-1 骨架以来从未随 pyproject 更新（全量发版都只改
pyproject.toml + CHANGELOG）。
影响：任何靠 /version 判断桥版本的客户端/部署脚本/排障动作都会误判为
1.0.0（本次排查中一度干扰判断——先用静态值排除了「是不是没重启」）。
修复方向（择一）：
a. 运行时读包元数据 `importlib.metadata.version("cotyk-bridge")`（安装态
   与 pyproject 天然一致；源码直跑未安装时兜底 __version__）；
b. 发版脚本/CI 同步写 __version__（需双处维护，不推荐）。
建议 a + 单测断言 /version 等于 pyproject 值，并在 CHANGELOG 提示口径变更。

## B2 · auto:kimi 链网关侧限流（外部依赖，非桥 bug）
现象：2026-12-04 实测，auto:kimi 路由到网关（100.111.255.71:3001）返回
429 `All models exhausted: 2 routes checked (2 rate-limited or on cooldown).
Soonest reset ~84s`；早前同类 429 消息还出现「1 route rate-limited,
2 model lacks tool-calling」。
性质：Unwalled/FreeLLMAPI 网关侧 key 容量与模型能力问题，桥无法本地修复；
模型名修复后仍会间歇 429。
桥侧可做的缓解（可选，需评估）：
a. 429 的 turn 失败对用户提示更明确（当前 UI 只见 turn failed，原因埋在
   wire/audit），至少把 error.message 透传到 turn.upsert 的 error 文案；
b. 对 auto:* 链的 429 做桥侧短退避重试（避免一次 429 就整 turn 失败）；
c. 网关侧加 key / 调整 auto:kimi 候选路由（不含 tool-calling 的模型应剔出
   候选，否则必然 400/不可用）——属网关运维项，需与网关 owner 确认。

## 关联参考
- 修复与根因链详见 memos「kimi 桥 SDK 路径 LLMNotSet 复发根治」（2026-12-04）。
- 排查要点：桥 log 只记 HTTP 访问，turn 失败原因查 ~/.kimi-bridge/data/audit.jsonl
  与会话 wire/context.jsonl。
