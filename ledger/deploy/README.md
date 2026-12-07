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
