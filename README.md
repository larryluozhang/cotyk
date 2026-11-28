# Kimi Mobile

Unofficial multi-platform native clients for the [Kimi Code](https://github.com/MoonshotAI/kimi-code) local server (`kimi web`): Android (APK) / iOS / macOS (DMG) / Windows (portable zip, built via Compose Multiplatform `createDistributable`).

- Multi-host profiles (address + token), session/workspace switching, WS streaming chat, tool activity feed, approval/question cards, interrupt button, queued/executing/undelivered states, session mode bar, version display
- In-app update channel (GitHub Releases `app-latest`), permission modes with plain naming and danger confirmation, plan-review approvals showing the full plan text, per-session input drafts, partial text copy, slash-command completion
- Voice input: Android downloads the offline speech engine on demand (5 MB APK, model fetched in-app); iOS uses system speech recognition only


## COTYK 系统架构（三件套）

完整可用的 COTYK = **服务端 + 桥 + 客户端**，本仓全量收录（`ledger/`、`bridge/` 为对应开发仓 main 分支的发布快照，随服务端版本同步更新）：

| 组件 | 目录 | 作用 | 独立开发仓 |
|---|---|---|---|
| 服务端 task-ledger | `ledger/` | 调度/审批/配对/管理台（`http://<host>:9300/admin`） | larryluozhang/task-ledger（私有） |
| 桥 cotyk-bridge | `bridge/` | 把各机 CLI（kimi/claude/codex）包装成统一 API | larryluozhang/cotyk-bridge |
| 客户端 | `android/` `macos/` `ios/` | 手机/桌面 app | 本仓 |

### 快速开始（从零到可用）

1. **服务端**（一台常开机器，Linux/macOS）：见 `ledger/deploy/`（install-server.sh 一键安装）→ 管理台 `http://<host>:9300/admin`
2. **加桥**（每台要接入 CLI 的机器）：管理台"加桥向导"生成一键安装命令，目标机粘贴执行；或手动 `bridge/scripts/`
3. **客户端**：从 [Releases](https://github.com/larryluozhang/cotyk/releases/tag/app-latest) 下载 → 管理台"添加设备"生成配对码 → app 扫码/输短码，主机+token+账本地址自动写入

## Repository Layout

- `android/` — Android client (Kotlin)
- `macos/` — Compose Desktop client (Kotlin)
- `ios/` — iOS client (SwiftUI + XcodeGen)
- `ledger/` — COTYK 服务端（task-ledger 快照：调度/审批/配对/管理台）
- `bridge/` — COTYK 桥（cotyk-bridge 快照：CLI→统一 API）
- `server/` — one-command server-side installer (`install.sh` for macOS/Linux, `install.ps1` for Windows)
- `docs/` — Server API docs + field-tested protocol notes (`docs/PROTOCOL-NOTES.md` is a must-read)

## Server setup

One command turns a machine into a server the app can connect to (Kimi Code daemon with bearer token, autostart, firewall rule, self-check):

```bash
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/larryluozhang/kimi-mobile/main/server/install.sh | bash
```

```powershell
# Windows
irm https://raw.githubusercontent.com/larryluozhang/kimi-mobile/main/server/install.ps1 | iex
```

The installer is idempotent and handles two cases:

- **Existing kimi-code (Group A):** detected installs are left untouched — no reinstall, `config.toml` never modified; only the daemon/autostart layer is added. A model provider is offered only if none is configured.
- **Fresh machine (Group B):** runs the official kimi-code installer, then offers OAuth sign-in (recommended) or API-key model setup.

On success it prints a **connect card** — a deeplink (`kimi-mobile://connect?...`) plus the equivalent JSON. In the app, choose **Settings → Import server** and paste either one. Full details: `server/README.md`.

## Build

See each subdirectory's README for build instructions. One prerequisite is not in git: the Android build needs `sherpa-onnx-1.13.7.aar` from the [sherpa-onnx GitHub Releases](https://github.com/k2-fsa/sherpa-onnx/releases) placed in `android/app/libs/` (gitignored for size).

Protocol behavior documented here is based on real-world testing (baseline: server 0.35.0–0.37.2).
