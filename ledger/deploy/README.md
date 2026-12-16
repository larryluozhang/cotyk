# deploy/ — systemd 单元与部署说明

## realm 调度器（`task-ledger-scheduler@.service`，ADR-REALM §7-6）

每个非 default realm 一个调度器实例（模板单元，`%i`=realm 名）。provision_realm
成功后会自动生成 `data/realms/<realm>/runner.json` 骨架并（在 Linux+systemd
环境下）`enable --now task-ledger-scheduler@<realm>`；mac 开发机等无 systemd
环境降级为写【手工启动指引】到 `data/realms/<realm>/README`。

### 安装（一次性，146 等 Linux hub）

```bash
cp deploy/task-ledger-scheduler@.service ~/.config/systemd/user/
systemctl --user daemon-reload
```

实例随 provision 自动拉起；手工拉起/巡检：

```bash
systemctl --user enable --now task-ledger-scheduler@<realm>
journalctl --user -u task-ledger-scheduler@<realm> -f
# 健康判据：该 realm 库 realm_control_plane_lease 出现 holder 行（runner:<pid>）
```

### family 旧形态迁移（owner 择机）

family 当前以临时形态在跑（`task-ledger-scheduler-family.service` +
`python -c` 覆盖 RUNNER_CFG）。迁移到模板形态：

```bash
scripts/migrate-realm-scheduler.sh family
```

脚本幂等：停旧单元→装模板单元→`enable --now task-ledger-scheduler@family`
→轮询 realm 库租约 holder 出现即成功（控制面租约保证绝不双开，新实例接管旧
epoch 后旧实例复活即被栅栏）。

### 纪律

- default realm 既有调度器单元（cotyk-runner）不动，不走本模板。
- 绝不手动双开同一 realm 两个调度器——控制面租约会拦，但属于配置事故。
- realm 退役路径暂未实现（provision 无对应 retire API）；实现时必须对称
  `systemctl --user disable --now task-ledger-scheduler@<realm>`（见
  `ledger/realm_scheduler.py` 末尾 TODO）。

## G15 二审 Worker（异步 LLM 复核）

`task-ledger-g15-worker.service` 跑 `python3 -m ledger.g15_worker`（入口在
`ledger/g15_worker.py`）。它异步消化 G15 二审队列：取 PENDING 的复核 job、
调 LLM 做二审（自由模型阶梯 recovery）、把结论写回库，供 merge gate 放行
MR。常驻循环，每 `G15_WORKER_POLL_S`（默认 2 秒）轮询一次，单轮异常只
记日志不退出。

**为什么必须常驻**：二审是异步消费模型——调度器只负责入队，真正出结论靠
这个进程。它不在，队列就永远没人消费。

### 安装（146，systemd --user，非 root）

```bash
cp deploy/task-ledger-g15-worker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now task-ledger-g15-worker
```

单元要点：`LEDGER_DB` 显式指向 `data/realms/default/task-ledger.db`
（worker 缺省是 `~/.task-ledger/ledger.db`，不指会连错库）；
`EnvironmentFile=-%h/.openclaw/gateway.systemd.env`（`-` 前缀：文件缺失
不阻塞启动，worker 起来后在日志里报配置缺失——`FREELLMAPI_API_KEY` 缺了
二审自然失败，但服务本身能起，方便客户主机先装单元后补凭证）；
`RECOVERY_LLM_LADDER=auto:review01` 是二审默认档，客户主机可在
`~/.config/systemd/user/task-ledger-g15-worker.service.d/` drop-in 里覆盖。

### 验证

```bash
systemctl --user status task-ledger-g15-worker
journalctl --user -u task-ledger-g15-worker -n 50
# 手动跑一轮（前台、不进循环，验证 DB 连通与凭证可用）：
cd ~/task-ledger && python3 -m ledger.g15_worker --once
```

### 不装会怎样

G15 复核 job 永远停在 PENDING，没有任何进程出二审结论——对应 MR 在
merge gate 永远等不到放行信号。调度和入队不受影响，问题只表现在
「MR 卡着不动」上，排查时先查这个单元在不在、活没活。
