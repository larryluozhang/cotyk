# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.1] - 2026-11-29

### Added
- 管理台配对表单「可见主机」改多选勾选框：新增只读端点 GET /api/v1/pairing/available-hosts（runner.json 全量 route，纯配置免心跳），勾选+手填补充合并去重提交；空清单提交前确认，bridge 角色提示不下发主机 token

## [0.3.0] - 2026-11-29

### Added
- 加桥向导 SSH 代装：POST /api/v1/admin/bridge-install-remote（SSH 白名单校验+异步 job+审计）+ 管理台「直接安装」按钮（bridge-ssh-push-01）

## [0.2.0] - 2026-11-28

### Added
- 设备入网（ADR-DEVICE-ENROLLMENT-001）全链：pairing sessions/redeem/manifest/revoke API + 管理台"添加设备"页（短码+二维码+倒计时+撤销）
- manifest 下发 ledger_url（LEDGER_PUBLIC_URL env）——新装机账本地址唯一下发通道
- 配对码 TTL 上限 900→3600（owner 手动分发场景）

### Fixed
- redeem 兼容 short_code 字段名（安卓 1.1.18 实际发送名，契约错位实证）
- 管理台配对二维码从未渲染：qrcode-generator 库一直没打进 admin_static（内联修复）
- scheduler：恢复扫描跳过终态任务 stale + rescued_head 幂等标记（锁风暴放大器治理，热修期人工标记 31 个）

## [Unreleased]

## [0.1.0] - 2026-11-26

首个公开版本。COTYK 服务端（task ledger + 控制面）开源并版本化，
GitHub 作为公开发布镜像（内部中央仓 146 继续当开发主线）。

### Added

- 服务端版本机制：`VERSION` / `MIN_CLIENT_VERSION` / `COMMIT` 文件 +
  `GET /api/v1/meta` 端点（无需鉴权）返回
  `{server_version, git_commit, deployed_at, min_client_version}`；
  管理台总览页顶部显示版本行；Realm Manifest 注入
  `server_version` / `min_client_version` 字段。
- 发版规程 `docs/RELEASE.md`：tag（vX.Y.Z）→ 推 GitHub → 146 部署
  （pull+restart）→ 验证 `/api/v1/meta`，含服务器端 REL 合同双件套
  模板（产物 + 指针）。
- 任务账本核心：任务/MR/尝试状态机（`ledger/core.py`）、门禁体系
  （G0/G1/G2、merge gate、plan gate）、自动合并与批量合并。
- 调度与执行：DAG 调度、桥（bridge）派发、重试/恢复编排、
  熔断与预算控制、lease/心跳监控。
- 控制面 Web 管理台（CP-WEB-01）：总览 / 主机目录 / 授权 / 验收器 /
  桥管理 / 联邦互联 / 设置，单页无构建链。
- 鉴权体系（CP-AUTH-01）：Bearer dispatcher token + 账本签发短期
  capability token + scope 闸；Realm fence（X-Realm-Id/Epoch）。
- Realm 体系（ADR-REALM-v1）：Ed25519 签署 Realm Manifest、
  多 realm 选库路由、REALM-DISC 服务端 Manifest 账本发现
  （ledger_url 入签名域，根治客户端记忆主机名漂移）。
- 部署体验（DEPLOY-UX）：`scripts/install-server.sh`（hub/worker
  systemd 安装、幂等、dry-run）、`scripts/install-bridge.sh`、
  `scripts/backup.py` / `restore_check.py`。
- 审批流：app 就地审批、审批异常检测/委派、飞书派发、
  G15 LLM 复审与校准。
- 证据链与观测：evidence chain、事件写入、监控指标、
  inbox 聚合（待审批/阻塞/失联/超时）。

### Security

- 发布前全历史泄密扫描通过：无真凭证入库（`*.token` 从未入库；
  历史命中均为 pip sha256 与测试假 key）。
