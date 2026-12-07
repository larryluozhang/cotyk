================================================================================
E2E 验收证据：经服务端 API 代装 x1:kimi 桥（复刻 owner 验证方式）
日期: 2026-11-29 (Asia/Shanghai)   执行: codex 验收段   工作目录: worktree bridge/76e449b5
合同端点: POST http://localhost:9300/api/v1/admin/bridge-install-remote (146)
token: 146:~/task-ledger/data/dispatcher.token (dispatcher 长期凭证, 过 require_caps('admin.ops'))
================================================================================

--------------------------------------------------------------------------------
步骤 1. dry_run 探测（合同期望 reachable:true → 实际 FALSE，硬阻塞）
--------------------------------------------------------------------------------
命令（经 ssh 146 执行，全部服务端 API 调用）:
  TOKEN=$(cat ~/task-ledger/data/dispatcher.token)
  curl -sS -m 15 -X POST http://localhost:9300/api/v1/admin/bridge-install-remote \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d '{"bridge_id":"x1:kimi","ssh_host":"x1","os":"windows","cli":"kimi","port":9102,"dry_run":true}'
响应原文（2026-11-29 03:47 与 04:05 两次，一致）:
  {"ssh_host":"x1","reachable":false,"reason":"ssh: connect to host 192.168.2.141 port 22: No route to host","dry_run":true}
  HTTP:200

X1 主机状态取证（146 上）:
  tailscale status | grep thinkpad:
    100.107.27.96   thinkpad-x1   larryluozhang@   windows   idle; offline, last seen 1h ago, tx 5928 rx 0
  tailscale ping --timeout 8s 100.107.27.96  →  ping "100.107.27.96" timed out (x4, no reply)
  ping -c2 -W3 100.107.27.96  →  100% packet loss
  ssh -o BatchMode=yes -o ConnectTimeout=25 x1 hostname
    → ssh: connect to host 192.168.2.141 port 22: No route to host
  （轮询 5 分钟共 20 次 ping 均未恢复，04:04:21 STILL_OFFLINE）

根因: X1 (ThinkPad x1, 100.107.27.96 / LAN 192.168.2.141) 整机离线——tailscale
控制面 "offline, last seen 1h ago"，LAN 与 tailnet 双通道均不可达。服务端 dry_run
探测逻辑正确（白名单通过、握手失败如实上报 reachable:false + 真实原因）。
这是物理/电源层问题（疑似休眠/关机/断网），非代码缺陷；在 X1 恢复前步骤 2-4
无法真实执行，不予伪造。

--------------------------------------------------------------------------------
步骤 2. 正式代装（BLOCKED，未发起——dry_run 未通过，start_remote_install 会
         先 probe 并以 502 ssh_unreachable 拒绝，属既定契约行为）
--------------------------------------------------------------------------------
NOT_RUN（原因见步骤 1）。注意: 即便 X1 上线，当前 9300 进程还有一个必须先修的
部署层问题（见步骤 5 "重启前置项"），否则代装命令里的 ps1 URL 会 404。

--------------------------------------------------------------------------------
步骤 3. 验证（healthz / runner.json 路由 / scheduler up:N+1）— NOT_RUN
--------------------------------------------------------------------------------
- X1 离线，桥无法安装，curl http://100.107.27.96:9102/api/v1/healthz 无对象。
- runner.json 现状（146 ~/task-ledger/data/runner.json, 实读）:
  bridges = mac, mac:codex, mac:kimi, 146, x1(claude@9100), beelink:kimi
  尚无 "x1:kimi" 条目（期望新增: base=http://100.107.27.96:9102,
  token_file=data/bridge-x1-kimi.token 形态, default_model=kimi-for-coding）。
- 注册表（146 :9400, registry.db bridges 表实读）: 现有 mac/mac:codex/mac:kimi/
  146/146:codex/t:idem，realm 全部为 "default"；无 x1:kimi。
- scheduler 重启 up:N+1 验证无从谈起（NOT_RUN）。

--------------------------------------------------------------------------------
步骤 4. 派工烟测 — NOT_RUN（无桥可派）
--------------------------------------------------------------------------------

--------------------------------------------------------------------------------
步骤 5. 过程取证中发现的两个真实服务端问题（如实报告，未修）
--------------------------------------------------------------------------------
[A] 9300 在跑进程是旧代码：/static/install-bridge.{sh,ps1} 404（部署层缺口）
  事实链:
  - systemd --user task-ledger-inbox.service (pid 4009140) 启动于 02:10:25；
  - ~/task-ledger 于 02:49:51 才 pull 到 577c1ad（含 1800b83 "SSH代装四断点
    修复"，该 MR 才新增 /static/{filename} 白名单托管路由）；
  - 进程启动早于代码落地 39 分钟 → 内存里没有该路由。
  实测（04:0x）:
    curl http://localhost:9300/static/install-bridge.ps1 → 404 {"detail":"Not Found"}
    curl http://localhost:9300/static/install-bridge.sh  → 404
    curl http://localhost:9300/admin                     → 200
    GET /api/v1/admin/bridge-install-remote/nonexistent_probe（带 token）
      → 404 {"detail":{"code":"job_not_found",...}}  ← admin 代装路由本身在，
        因为旧代码里已有该端点（416655b 引入）；缺的只是 1800b83 的 static 托管。
  影响: build_remote_install_command 拼出的 ps1 下载 URL
  (LEDGER_PUBLIC_URL=http://100.111.255.71:9300/static/install-bridge.ps1)
  在 X1 上会 iwr 404 → 代装必败。修复=重启 task-ledger-inbox.service。
  本段未重启：job 表在进程内存，重启会销毁代装 job 状态，且重启属部署层动作，
  留待 owner/部署流程执行（Restart=always，重启本身低风险）。
  验证过新代码自身无恙：同 checkout 下 python3 直起 create_app() 路由表含
  ['/admin','/admin','/static/{filename}']，/static 托管逻辑正常。

[B] 注册表 realm 错位 + 服务凭证缺口：装完也不会 bridge_online，runner 目录
    也读不到（契约层缺口，需 owner 决策，非本段可修）
  事实链:
  - _install_defaults() 注入的 realm 取 task-ledger.db realm_state:
    realm-6b1f2a5e-8c4d-4f9e-9a7b-2d3c4e5f6a7b；
  - 注册表(9400)现存 6 座桥全部 realm_id="default"（含同为 kimi 车道的
    mac:kimi/beelink 舰队惯例）；
  - 注册表 9400 的 GET /api/v1/realms/{realm}/bridges 需 realm 绑定的
    service credential（Bearer），实测 dispatcher.token 与无凭证均 401
    "service credential required"；cotyk-registry 的 systemd unit 无
    REGISTRY_REALM_TOKENS/REGISTRY_MEMBER_TOKEN EnvironmentFile（进程
    environ 亦无），即当前目录服务凭证体系未接线；
  - 连带: GET /api/v1/admin/registry/bridges（9300）实测返回
    {"detail":"注册表不可达: HTTP Error 401: Unauthorized"}——管理台
    「注册表桥列表」现在就是坏的，同一根因。
  影响: ①x1:kimi 会注册进 realm-6b1f... 而舰队在 default，目录割裂；
  ②_default_online_check 拉目录无凭证恒 401 → job.bridge_online 恒 false；
  ③scheduler 侧按注册表发现 x1:kimi 的路也不通（runner.json 需手工/既定
  通道补条目）。属「注册通道既定形态」契约问题，如实上报待 owner 定夺。

--------------------------------------------------------------------------------
结论
--------------------------------------------------------------------------------
FAIL（环境阻塞 + 两处服务端待修项）。
- 阻塞主因: X1 整机离线（tailscale offline/LAN 无路由），dry_run 无法
  reachable:true，步骤 2-4 无法真实执行。
- 恢复路径: ① X1 开机上线（tailscale 回 active）→ ② 重启 146
  task-ledger-inbox.service 使 /static 托管生效 → ③ owner 裁决 realm 归属
  （建议随舰队惯例 default）并接通目录 service credential → 重跑本验收
  （dry_run → 正式代装 → healthz/runner 路由/scheduler up:N+1 → 派工烟测）。
- 正向确认: 服务端 API 本身工作正常——鉴权通过、参数校验/白名单/dry_run
  语义/错误回报全部符合契约；ps1 真源(cotyk-bridge@bd4f96c, 474 行)已具备
  便携 python(dist 含 uv+python)+Startup vbs 自启+kimi 车道 9102/独立数据
  目录+ReleaseBaseUrl 镜像参数，v1.2.0 release 资产（win-amd64.zip 68.8MB
  + sha256）在 GitHub 可达，代装链路万事俱备，只欠 X1 开机。
================================================================================
