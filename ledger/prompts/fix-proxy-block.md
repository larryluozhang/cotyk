# FIX-PROXY-BLOCK：bridge-proxy 同步 urllib 阻塞事件循环致配对客户端秒级延迟

## 背景（owner 2026-12-08 手机重配对后实测 + 服务端复测）

手机重新配对（改走 bridge-proxy 中转）后加载明显变慢。服务端实测
（146 本机 curl 计时）：
- 直连 146:9100 `/api/v1/sessions`：30ms
- proxy→146:claude（上游=本机 localhost！）：**11~15s（两次 15s 超时）**
- proxy→mac:kimi：0.4~6.8s 剧烈波动

根因：`ledger/bridge_tokens_api.py` 的 `bridge_proxy()`（约 342 行）
用 `urllib.request.urlopen` **同步阻塞**转发，却在 `async def` 处理器里
执行——每个代理请求阻塞账本 API 整个事件循环（单 worker uvicorn 下
等于阻塞全部 API），手机端并发轮询叠加成车队效应。附带问题：
① 每次请求 `_read_bridge_static_token` 重读 token 文件（磁盘 I/O）；
② 每次 `_registry_conn()` 新建库连接；
③ 无连接池，每次新建 TCP。

## 修什么

1. **核心**：urllib → httpx.AsyncClient（async 化 + keep-alive 连接池，
   模块级单例 client，超时 30s）。若依赖里无 httpx，用已存在的异步
   HTTP 方案或加依赖（requirements.txt 同步）。
2. token 与 bridge 记录短 TTL 缓存（如 30s），消掉每请求磁盘读/建连。
3. 保持既有语义不变：路径白名单、realm 可见集校验、prompts 的
   model 策略校验、query 透传、Host: localhost、响应剥离
   token/authorization 字段、502 错误形态。
4. 回归：tests 补一例——mock 上游延迟 2s，断言代理转发不阻塞事件循环
   （并发两个代理请求总耗时 ≈2s 而非 4s）。

## 验收（写进交付报告）

146 本机复测：proxy→146:claude 与 proxy→mac:kimi 各 5 次，
p50 均 <300ms；手机端 owner 体感确认恢复正常。

## 红线

- 不改代理的鉴权/可见性/白名单语义。
- ledger API 进程不要换 worker 模型（保持单进程事实），修代码不修部署。
