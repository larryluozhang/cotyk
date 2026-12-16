# COTYK 单仓化：伞仓升格唯一真相 monorepo + 部署流程改造

## 背景

COTYK 系统四条线分散在各自 git 仓，GitHub 上"不像一个项目"。owner 已拍板
方案 1（真单仓）：`larryluozhang/cotyk`（现为手工快照伞仓）升格为唯一真相
monorepo，用 git subtree 迁入各组件保留全部历史，旧仓 README 置顶指新。

各源仓现状（迁移前逐个核实 HEAD）：
- 服务端 task-ledger：146 部署即仓 `/home/larry/task-ledger`（remote：
  `ssh://larry@100.111.255.71/~/task-ledger`），github
  `larryluozhang/task-ledger`。当前 v0.11.1（885b612）。
- 桥 cotyk-bridge：mac `/Users/cherrot/cotyk-bridge`，origin=
  `ssh://larry@100.111.255.71/~/git-repos/cotyk-bridge.git`，github
  `larryluozhang/cotyk-bridge`。当前 85a496a（v1.7.3）。
- 联邦目录服务 cotyk-registry：mac `~/cotyk-registry`，10 文件 580 行，
  origin=146 `~/git-repos/cotyk-registry.git`，github 已有。
- 客户端：安卓 mac `~/kimi-mobile-app`（origin=146
  `~/git-repos/kimi-mobile-android.git`，HEAD cea0726）；桌面 mac
  `~/kimi-desktop`（HEAD 0bc1113，先核实其 canonical remote）；iOS 源码
  仅在伞仓 `~/cotyk/ios/`（无独立仓）。
- 伞仓 `~/cotyk`：github PUBLIC，现有 `bridge/ ledger/ android/ macos/ ios/`
  是 `git archive` 手工快照（SOP 在 scripts/SNAPSHOT-SYNC.txt），
  `.snapshot-versions` 记录版本。快照机制本次迁移后退役。

## 目标结构

```
cotyk/
  server/           ← task-ledger 全历史（subtree）
  bridge/           ← cotyk-bridge 全历史（subtree）
  registry/         ← cotyk-registry 全历史（subtree）
  clients/android/  ← kimi-mobile-app（subtree）
  clients/desktop/  ← kimi-desktop（subtree）
  clients/ios/      ← 现有 ~/cotyk/ios 内容平移
  docs/  scripts/  README.md（重写为产品首页）
```

注意：伞仓现有快照目录（bridge/ ledger/ android/ macos/）须先移除再
subtree add，否则文件冲突；`.snapshot-versions`、`scripts/SNAPSHOT-SYNC.txt`
随快照机制一并退役。

## 执行阶段（严格按序，每阶段验证后才进下一阶段）

1. **盘点+计划**：核实各源仓 HEAD 与干净状态，写迁移清单到
   `docs/migration-monorepo.md`。本阶段不做任何 push。
2. **subtree 迁入**：`git subtree add --prefix=<path> <repo> main` 逐个迁入
   server/ bridge/ registry/ clients/android/ clients/desktop/，ios 用
   `git mv` 平移进 clients/ios/。验证：每个 prefix 文件树与源仓
   `git archive main` 一致（diff -rq 抽查关键路径）；`git log -- <prefix>`
   能看到原仓库历史。
3. **代码验证**：bridge 在 monorepo 路径跑通 pytest（mac venv）；
   server 侧至少 py_compile + 关键测试。
4. **推 GitHub**：push 后浏览器/curl 核实 github 结构。
5. **旧仓指新**：task-ledger / cotyk-bridge / cotyk-registry 的 GitHub 仓
   README 顶部加大字横幅"已迁入 monorepo → larryluozhang/cotyk"（只动
   README 提交，不 archive——146 部署仍用旧仓一段时间）。kimi-mobile-android
   若将来有 GitHub 镜像同此处理。
6. **部署流程改造（最高风险，单独每步验证+可回滚）**：
   a. mac 桥：launchd（com.cherrot.kimi-bridge / claude-bridge /
      codex-bridge）的取码路径改到 monorepo sparse checkout 的
      bridge/ 目录；切前备份原 plist 与目录，切后验证各桥 API 应答
      （带 Host: localhost 头 curl），失败立即回滚。
   b. 146 服务端：/home/larry/task-ledger "部署即仓"改为独立克隆
      monorepo + sparse checkout server/ + 同步脚本（先并行跑、验证
      调度器三服务正常后再切正式链接）。切换有调度器重启窗口，记录
      到迁移文档。
   c. 客户端构建：146 安卓构建流水线改从 monorepo 拉 clients/android，
      出一次 release APK 验证。
   每步在 docs/migration-monorepo.md 回写实际命令、输出摘要、验证结果。
7. **收尾**：删快照机制残留；README.md 重写为产品首页（一句话定位、
   架构图、组件表、快速开始、链接到各 prefix 的详细 README）。

## 红线

- 迁移全程不得中断 owner 在用的服务（mac 桥 9100/9101/9102、146 调度器）。
  部署切换必须可回滚：旧仓、旧部署路径保留到验证通过后至少 24h。
- 严禁把机密迁入 monorepo：146 的 data/*.db、token、.env、dispatcher token
  等绝不进 git；各源仓 .gitignore 纪律沿用到对应 prefix（检查
  `git ls-files` 无 *.db/token 类文件）。
- 调度器/账本在迁移期间仍要向 146 旧仓提交——迁移期允许双仓短暂并存，
  阶段 6b 切换前 task-ledger 的新提交照旧推 146 旧仓，切换时做一次最终
  同步。
- 每阶段在账本回执进展；阻塞/异常立即上报，不蛮干。
- git subtree 操作在伞仓本地完成，push 前确认 github remote 正确
  （origin=https://github.com/larryluozhang/cotyk.git，推送走
  https_proxy=http://127.0.0.1:7890）。

## 交付物

monorepo 目标结构落地 + GitHub 可见 + 旧仓 README 指新 + 部署切换到
monorepo 且三类服务（桥/调度器/安卓构建）实测通过 +
docs/migration-monorepo.md 全程记录。
