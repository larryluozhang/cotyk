# FIX-PROXY-BLOCK（重派第三次）：bridge-proxy 异步化，只改一个函数

## 铁律（前两次都因越界被打回，务必遵守）

**只允许改动两个文件**：
- `ledger/bridge_tokens_api.py`
- `tests/` 目录下的**新增**测试文件（不要删改任何既有测试）

**绝对禁止改动**：CHANGELOG.md、VERSION、AGENTS.md、任何其他 ledger/*.py。
版本号与变更记录由主控统一处理。g0 必须包含下面的越界自检：

```bash
cd <你的 worktree> && git status --porcelain | grep -vE '^\?\? ' | grep -vE '(ledger/bridge_tokens_api.py|tests/)' && exit 1 || true
```

## 问题（owner 2026-12-08 实测）

手机重新配对后走 bridge-proxy 中转，加载明显变慢。服务端复测（146 本机 curl）：
- 直连 146:9100 `/api/v1/sessions`：30ms
- proxy→146:claude（上游=本机）：11~15s（两次 15s 超时）
- proxy→mac:kimi：0.4~6.8s 剧烈波动

根因：`bridge_proxy()`（约 342 行起）在 `async def` 里用
`urllib.request.urlopen` **同步阻塞**转发，堵死账本 API 事件循环；每个请求还重读
token 文件、新建库连接、无连接池。

## 修法

1. `bridge_proxy` 改用 `httpx.AsyncClient`（模块级懒加载单例，keep-alive 连接池，
   超时 30s）。若 requirements 无 httpx，**不要改 requirements**——检查 146 生产
   venv `/home/larry/task-ledger/.venv` 是否已有 httpx；没有就用
   `aiohttp`（若有）；两者都无则在报告中停下来说明，不要硬改依赖。
2. bridge 记录与静态 token 加 30s TTL 内存缓存（key=route），消掉每请求磁盘读。
   注意：token 轮换后最多 30s 生效，可接受。
3. **语义零变化**：路径白名单、realm 可见集、prompts 模型策略校验、query 透传、
   `Host: localhost` 头、响应剥离 token/authorization、502 错误形态，全部保持。
4. 新增一个测试（`tests/` 下新文件）：mock 上游延迟 1s，并发两个代理请求，
   断言总耗时 < 1.6s（证明不阻塞事件循环）。

## 验收（报告里贴输出）

```bash
python3 -m pytest tests/ -q -k "proxy or bridge_tokens or contract" 2>&1 | tail -5
```

外加：146 本机复测 `bridge-proxy/146:claude/api/v1/sessions?limit=5` 连续 5 次，
p50 < 300ms（用 `for i in 1..5; do curl -o /dev/null -w '%{time_total}\n' ...; done`）。

## 报告

按 `git diff --stat` 截图说明改动范围，逐项对照上面的验收输出。
