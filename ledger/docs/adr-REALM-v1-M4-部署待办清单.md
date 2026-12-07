# ADR-REALM-v1 M4 账本侧：146 部署待办清单

> 版本：v0.6.0（2026-11-29）。配套：docs/adr-REALM-v1.md §5-M4、
> docs/realm-writepath-checklist.md。本清单是 146 生产部署的执行序，
> 按序执行，每步验证后再进下一步。

## 0. 部署前确认

- [ ] 主克隆 `git pull` 到 v0.6.0（含本单全部 commit）；
- [ ] 备份 default 库：`cp data/realms/default/task-ledger.db data/backups/task-ledger-pre-m4-$(date +%s).db`；
- [ ] 确认 `data/ledger_signing.key` 存在（CP-AUTH-01 已建；桥 token 复用该签名身份）。

## 1. 迁移（自动，首次启动触发）

- [ ] 重启账本 API 服务（`systemctl restart task-ledger-api` 或对应单元）；
- [ ] 验证 bridge_registry 三列已补：
  `sqlite3 data/realms/default/task-ledger.db "PRAGMA table_info(bridge_registry)"`
  应含 `realm_id` / `token_mode` / `token_rotation_state`；
- [ ] 验证存量桥落默认值：`SELECT bridge_id, realm_id, token_mode FROM bridge_registry`
  全部 `realm_id='default'`、`token_mode='legacy_static'`。

## 2. 桥 realm 归属（x1:* → family）

- [ ] 先 dry-run 出人工确认清单：
  ```bash
  PYTHONPATH=. python3 -c "
  import sqlite3; from ledger import bridge_registry as br
  conn = sqlite3.connect('data/realms/default/task-ledger.db'); conn.row_factory=sqlite3.Row
  import json; print(json.dumps(br.assign_bridge_realms(conn, dry_run=True), indent=2, ensure_ascii=False))"
  ```
  确认清单只含 `x1:claude` / `x1:kimi` → family，无其他桥被误划；
- [ ] 人工确认后正式执行（去掉 dry_run）；
- [ ] 验证：`SELECT bridge_id, realm_id FROM bridge_registry WHERE realm_id='family'`
  应只有 x1:claude / x1:kimi 两行；
- [ ] 审计事件已落：`SELECT * FROM events WHERE event_type='bridge_admin.realm_assigned'`。

## 3. 逐桥灰度切 capability token（轮换协议）

对每台桥（先 x1:kimi 试点，再 x1:claude，最后 default 桥）：

- [ ] 桥侧配置改为启动后先调 `POST /api/v1/bridges/{route}/token:refresh`
  （Authorization: Bearer <当前静态 token>）换 15min 短 token，之后每 10min 刷新；
- [ ] 观察账本日志确认桥已用短 token 上报（bridge.heartbeat 等）；
- [ ] 确认 `bridge_registry.token_mode='capability'`、
  `token_rotation_state='issued'`：
  `SELECT bridge_id, token_mode, token_rotation_state FROM bridge_registry WHERE bridge_id='<route>'`；
- [ ] **并存窗口**：旧静态 token 仍有效（灰度回退用）；审计旧 token 调用
  归零（journal 无该桥静态 token 的 401/调用记录）后，管理台把
  `token_rotation_state` 置 `revoked` 并从 runner.json token_file 摘除旧 token
  完成轮换；
- [ ] 验收：桥短 token 调四能力外端点全 401/403（本单测试已钉死，
  生产抽查一次即可）。

## 4. manifest 收口验证

- [ ] 用 family token 建 client 配对码并兑换，拉 manifest：
  `GET /api/v1/pairing/manifest?code=<code>`（Bearer device_token）；
- [ ] 确认 `visible_hosts` 每项只有 `{route, name, proxy:true}`，
  **无 token / url 字段**；
- [ ] 确认 family 会话只见 x1:* 桥（mac/146 等 default 桥被过滤）；
- [ ] app 侧改走代理：`POST /api/v1/bridge-proxy/{route}/api/v1/sessions...`
  （client token 鉴权），验证全链可通。

## 5. base_url SSRF 防线

- [ ] 验证非法值拒写（管理台或 API 注册桥时）：
  `http://127.0.0.1:9100` / `http://192.168.x.x:9100` / 无端口 URL → 409；
- [ ] 合法值放行：`http://100.x.x.x:9xxx`（Tailscale 段+白名单端口）；
- [ ] 如有例外主机名需求，配 `LEDGER_BRIDGE_URL_HOSTS`（逗号分隔）+
  人工评审记录；端口范围用 `LEDGER_BRIDGE_URL_PORTS` 覆盖。

## 6. 配对码原子化验证

- [ ] 同一配对码并发双兑（两个设备同时 redeem）只成功一个，
  另一个 409（本单测试已钉死，生产可抽查）。

## 7. 回退

- 桥 token 轮换回退：把 `token_mode` 改回 `legacy_static`、
  `token_rotation_state` 改回 `none`，桥侧恢复用静态 token（并存窗口内
  静态 token 一直有效，回退零成本）；
- realm 归属回退：`UPDATE bridge_registry SET realm_id='default'`
  （需人工确认，会把 family 桥重新暴露给 default realm）；
- 代码回退：`git revert` 本单 merge commit，迁移列保留无害
  （旧代码不读新列）。

## 8. 不做（本单边界）

- 桥侧（cotyk-bridge 仓）的 token:refresh 客户端实现——本单只交账本侧
  端点；桥侧接入是另一单；
- M5 fence 启用 / legacy 静态 token 全量撤销（M5 完成前提，见
  realm-writepath-checklist.md §5）。
