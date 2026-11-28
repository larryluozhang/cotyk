# install-server.sh — task-ledger 服务端一键安装（DEPLOY-UX A 段）

新主机 curl|bash 装服务端：hub（独立 realm 中心，全装）或 worker（从节点，
只装桥、引导走 B 段向导）。

## 用法

```bash
# 新主机（hub）
curl -fsSL <中心仓>/scripts/install-server.sh | bash -s -- --role hub

# 本机已有脚本
./scripts/install-server.sh [--dry-run] [--yes] [--non-interactive] \
    [--dir PATH] [--repo URL] [--registry-repo URL] \
    [--role hub|worker] [--host NAME] [--no-registry]
```

## 两种角色

| 角色 | 装什么 | 说明 |
|---|---|---|
| `hub` | 账本克隆 + 裸仓镜像 + venv + SQLite + realm Ed25519 密钥 + systemd 三服务（runner/inbox/feishu）+ cotyk-registry + 防火墙提示 + 配对信息 | 独立 realm 中心 |
| `worker` | 不装服务端，打印 B 段装桥引导 | 从节点，桥由管理台向导生成命令安装 |

## hub 流程（步骤）

0. **前置探测**：python3.11+ / git / 端口 9300+9400 可用（占用即停并报错，
   可按包管理器给 apt/pacman/brew/dnf 安装提示）；22(ssh) 仅提示。
1. **最少提问**：角色、tailscale 主机名、中心仓/注册表仓确认、飞书凭证
   （缺则跳过 feishu 服务）。非交互模式全用默认/参数。
2. **克隆账本 + 裸仓镜像**（`~/git-repos/task-ledger.git`，供从节点引用）。
3. **venv + 依赖**（fastapi/uvicorn/pydantic/cryptography）。
4. **初始化 SQLite + realm 密钥对**（Ed25519 落 `data/realm_signing.key`，
   0600；realm_id 从 default 一次性迁为 UUID，幂等）。
5. **admin token（0600）+ runner.json（0600，bridges 空表）**。
6. **systemd user 三服务模板**（`Restart=always`）：cotyk-runner /
   cotyk-inbox(:9300，API+管理台) / cotyk-feishu（有凭证才装）。
7. **cotyk-registry**：独立仓 + venv + 单服务（:9400）。
8. **防火墙提示**（ufw/firewalld/iptables 按发行版）。
9. **配对信息**：管理台地址 + realm 公钥指纹（sha256 截断）+ B 段装桥引导。

INSTALL_DIR 指向本机时直接本进程执行；指向其它主机（路径前缀不同）时
经 `ssh <host> bash -s -- --phase hub-install` 重入（访谈状态写
`~/.cotyk-install-server.state` 供重入恢复，免二次提问）。

## 幂等 / 失败语义 / dry-run

- **幂等**：已装组件检测后跳过（git 仓/venv/runner.json/裸仓/registry 仓）。
  realm_id 首启生成后永不变。
- **失败即停**：`set -euo pipefail`，报错带步骤名。
- **`--dry-run`**：只打印不执行（probe 本机状态仍真跑）；不生成 token、
  不写单元/库。

## 端口 / 目录约定

| 项 | 默认 | 覆盖 |
|---|---|---|
| 账本 API + 管理台 | 9300 | `LEDGER_PORT` |
| 联邦注册表 | 9400 | `REGISTRY_PORT` |
| 安装目录 | `~/task-ledger` | `--dir` |
| systemd 单元目录 | `~/.config/systemd/user` | `SYSTEMD_USER_DIR`（测试钩子） |

## 实测记录（沙箱，2026-11-23，146 工作机）

隔离 `HOME=/tmp/instsrv-sb2.l2Hm65/home` + `SYSTEMD_USER_DIR` 覆盖 +
本仓路径作 `--repo`/假 registry 裸仓，`--non-interactive --no-registry`
全流程跑通：克隆/裸仓/venv/建库/realm UUID/密钥 0600/token 0600/
runner.json 0600/三单元落盘/registry venv/防火墙提示/配对信息全打。
幂等重跑：克隆/venv/runner.json/registry 全跳过，realm_id 不变。
真实 systemd enable/start 未在沙箱起（钩子跳过）；生产环境为 systemd
user 服务，`sudo loginctl enable-linger $USER` 保重启自启。

单测：`python3 -m pytest tests/test_install_server.py`（10 过：命令生成、
幂等检测、port_free、dry-run 行为、realm 0600/UUID）。

## 敏感文件守卫

私钥/凭证只落 `data/`（0600），绝不入库、永不出日志：
`data/realm_signing.key`、`data/admin.token`、`data/runner.json`。
