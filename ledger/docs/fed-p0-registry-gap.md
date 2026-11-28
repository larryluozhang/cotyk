# FED-P0b：联邦注册表覆盖缺口盘点与补丁方案

日期：2026-11-19 14:40 北京时间　|　基线：origin/main (d9c5f9a)　|　性质：方案单（不改代码）

## 一、实桥全量盘点（真实查询结果）

### 数据来源与查询方法

| 来源 | 方法 | 结果摘要 |
|---|---|---|
| deck 调度器桥表 | `ssh deck "cat ~/task-ledger/data/runner.json"`（bridges 段） | 5 座固定桥：mac 9100/9101/9102、146 9100/9101 |
| deck token 文件 | `ls ~/task-ledger/data/bridge-*.token` | 3 个：bridge-146 / bridge-kimi / bridge-mac（内容 32–43 字节随机 token） |
| cotyk-registry | `curl http://100.98.174.38:9400/api/v1/realms/default/bridges` 及 sqlite 只读查询 | **bridges 表 0 行（空表）**，详见附录 |
| app 端（桌面） | mac `~/.cotyk/config.properties` 的 `host_profiles` / `prefs_registry_*` 键 | 7 个 host profile，含 2 个 58627 ad-hoc 桥 |
| app 端（安卓） | kimi-mobile-app 同构 SharedPreferences（`host_profiles` JSON），本次未逐台取证 | 读取方法同桌面 |
| 原生 kimi 桥 | mac `ps aux`：`/Users/cherrot/.kimi-webbridge/bin/kimi-webbridge run`（PID 6914）；`curl http://100.73.220.23:58627/boot.js` → 200 | 存活，Kimi Code Web 界面 |

### 实例台账（全部为 2026-11-19 实测）

| # | bridge_url | 宿主设备 | 后端类型 | 注册表内? | 存活探测 | token 来源 | 风险备注 |
|---|---|---|---|---|---|---|---|
| 1 | http://100.73.220.23:9100 | mac | claude（调度器命名 mac） | ✗ | `/`→FastAPI 404（进程存活）；`/api/health`→401 | data/bridge-mac.token | 未注册 |
| 2 | http://100.73.220.23:9101 | mac | codex（mac:codex） | ✗ | 同上存活 | data/bridge-mac.token（与 9100 共用） | 未注册；token 共用无按桥隔离 |
| 3 | http://100.73.220.23:9102 | mac | kimi（mac:kimi） | ✗ | 存活 | data/bridge-kimi.token | 未注册 |
| 4 | http://100.111.255.71:9100 | 146 | claude | ✗ | 存活 | data/bridge-146.token | 未注册 |
| 5 | http://100.111.255.71:9101 | 146 | codex（146:codex） | ✗ | 存活 | data/bridge-146.token（与 9100 共用） | 未注册 |
| 6 | http://100.73.220.23:58627 | mac | native kimi code（kimi-webbridge 常驻） | ✗ | `/boot.js`→200 | app 内手输 token（Native kimi-code profile） | **P0 盲区主体**：Tailscale 动态端口、无 bridge_id 钉扎、无心跳 |
| 7 | http://100.93.61.49:58627 | beelink | native kimi code | ✗ | `/boot.js`→200 | app 内手输 token（beelink kimi code profile） | **盘点中新发现的第六座桥**，调度器与注册表均不知其存在 |

补充事实：
- app 已内置注册表客户端配置（`~/.cotyk/config.properties`）：`prefs_registry_url=http://100.98.174.38:9400`、`prefs_registry_realm=default`、`prefs_registry_token=<已配置>` ——即 app 侧"能连注册表"的管道已存在，但注册表内实际 **0 座桥**，说明注册动作从未发生或静默失败。
- 固定端口桥核验：调度器 5 座全部存活、全部不在注册表内 → 覆盖缺口是 7/7（100%），并非只有 ad-hoc 桥。
- 100.98.174.38 = deck（tailscale0 inet 实测确认）。

## 二、缺口分析

1. **注册表空转**：cotyk-registry（deck:9400，`/home/deck/cotyk-registry/registry.db`）bridges 表 0 行。P0 安全地基（bridge_id 钉扎、Host-Origin 校验、心跳监测、审计）对**全部 7 座活桥都不生效**， Federation P2 目录服务目前是空目录。
2. **未注册桥的攻击面**（以 #6、#7 为典型）：
   - 无 bridge_id 钉扎 → 任意知道 URL+token 的客户端可冒充该桥；端点漂移（动态端口重启后变化）无法察觉。
   - 无心跳 → 桥被劫持/替换（如同端口起假桥）无任何告警；watchdog 只覆盖调度器→固定桥的路径。
   - 无审计 → 连接行为不留痕，事后无法追责。
   - token 明文存在 app 配置且桌面 5 座桥中两对桥共用 token，泄露面翻倍。
3. **拓扑盲区**：#7（beelink）连调度器都不知情，属于完全游离资产；动态端口使"按端口枚举"式清点失效，必须以 app 配置+进程清单为准。

## 三、补丁方案（三选一，推荐 ③ 为骨架、② 立即兜底）

| 候选 | 评估 |
|---|---|
| ① app 首连自动注册 | 覆盖最彻底，但改 bridge/桌面/安卓三端 + 注册表签名校验联调，周期最长；且自动注册若缺人工确认会稀释"配对即授权"语义 |
| ② 带外登记 runbook | 零代码、当天可落，但依赖人记得执行，动态端口一变就再次漂移——只配作过渡 |
| ③ 账本巡逻 cron reconciliation | 改动集中在 deck 一侧（ledger），不动桥与 app；把"发现未注册"变成自动告警，是可长期兜底的闭环 |

**推荐：③ 为主 + ② 立即兜底，① 作为二期演进。** 理由：③ 单端改动、立即止血、与现有 watchdog/dispatch 体系同构；注册动作仍走人工（②的 runbook，QR 配对式），保持授权语义；待 ① 的三端签名注册链路成熟后再替代人工步骤。

### ③ 补丁草图（reconciliation 巡逻）

- 新增 `scripts/registry_reconcile.py`：
  - 输入源：a) `data/runner.json` bridges 段；b) 可选配置文件 `data/app-bridges.json`（从 `~/.cotyk/config.properties` host_profiles 导出的脱敏清单，含 ad-hoc 桥）；c) `GET /api/v1/realms/{realm}/bridges`。
  - 对账：app/调度器清单 − 注册表 = 未注册集合；注册表 − 清单 = 幽灵注册。未注册→飞书告警（复用 `ledger/feishu_dispatch.py` 的 runner.json 凭证）；幽灵→高危告警。
  - 心跳核验：对注册表内 `last_seen` 超 90s（registry `ONLINE_WINDOW_SECONDS`）的桥标 offline 并告警。
- systemd user timer（deck，`cotyk-registry-reconcile.timer`，每 15min）。
- 涉及模块清单：
  - `scripts/registry_reconcile.py`（新增）
  - `ledger/feishu_dispatch.py`（复用告警通道，或抽公共 notify）
  - `data/runner.json`（可选加 `registry` 段：url/realm/token）
  - deck systemd：新增 timer 单元（仿 `cotyk-registry.service` 写法）
- ② runbook 草图：`docs/enrollment-runbook.md`——每座桥人工 `POST /api/v1/bridges/register`（realm/bridge_id/host_name/endpoint/public_key/capabilities + `cotyk-reg-v1` 签名，按 `registry/security.py::register_signing_bytes`），并钉扎 endpoint；动态端口桥改用 Tailscale 固定 IP+固定端口映射或 MagicDNS 名，注册表记录随之更新。

### 灰度步骤

1. D0：执行 ② runbook，先注册 7 座桥中的 5 座固定桥（token/公钥现成，风险最低）。
2. D1：注册 2 座 58627 ad-hoc 桥（先给 mac/beelink 的 kimi-webbridge 做固定端口映射，避免动态端口反复失配）。
3. D2：上线 ③ reconcile timer，先 `--dry-run` 观察一轮无误报，再启用飞书告警。
4. D7：核验注册表心跳全绿、无幽灵注册后，把"注册在表"接入 `ledger/contract_preflight.py`（桥不在表 → 合同预检警告），完成闭环。
5. 二期：① 三端自动注册（app 首连弹出配对确认 → 签名注册），替代人工 runbook。

## 附录：9400 注册表实际查询输出（2026-11-19 北京时间）

```
$ curl -s http://100.98.174.38:9400/api/v1/health
{"status":"ok","time":1795041552}

$ curl -s http://100.98.174.38:9400/api/v1/realms/default/bridges
{"realm_id":"default","bridges":[]}

$ curl -s http://100.98.174.38:9400/api/v1/realms/main/bridges
{"realm_id":"main","bridges":[]}

$ ssh deck "~/.venvs/registry/bin/python -c \"import sqlite3;c=sqlite3.connect('/home/deck/cotyk-registry/registry.db');print(c.execute('SELECT COUNT(*) FROM bridges').fetchone())\""
(0,)
```

服务：`cotyk-registry.service`（deck，WorkingDirectory=/home/deck/cotyk-registry，`python -m registry --port 9400`，pid 848777，自 11-18 运行）。
