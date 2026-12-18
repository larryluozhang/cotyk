# 发版协调机制（COOTK 桌面端 / kimi-desktop）

> 目的：防止多个 agent 会话并发发版互相覆盖。发版必须走 `scripts/release-upload.sh`（内含硬闸），**禁止直接 `gh release upload`**。

## 事故风险（为什么需要协调）

多会话并发发版时有三个覆盖点：

1. **版本号撞车**：A、B 两个会话各自 bump 到同一版本，后发的覆盖先发的。
2. **`gh upload --clobber` 后写覆盖**：同版本/不同版本资产被后写的会话 `--clobber` 覆盖。
3. **更新 latest.json 整文件覆写**：某个会话下载 latest.json → 只改自己平台段 → 整文件上传，会把另一会话刚写的平台段写丢。

## 机制总览

| 环节 | 谁负责 | 作用 |
|---|---|---|
| 硬闸 | `scripts/release-gate.sh` | 本地版本必须**严格大于**远端该平台版本，否则退出 1 |
| 安全上传 | `scripts/release-upload.sh` | 先跑硬闸 → 上传资产 → 读-改-写 latest.json（只替换本平台段）→ 发布后回读校验 |
| 文档 | 本文件 | 发版流程入口与约定 |

## 0. `scripts/version-bump.sh`（版本号自动推导，发版前先跑）

```bash
scripts/version-bump.sh              # 只推导并打印建议版本（人类可读，含版本来源清单）
scripts/version-bump.sh --json       # 机器可读 JSON（next_version / next_code）
scripts/version-bump.sh --apply      # 确认后写入 build.gradle.kts + CHANGELOG 首条转正
scripts/version-bump.sh --skip-remote # 网络不可达时跳过远端 latest.json
```

发版前**先跑** `scripts/version-bump.sh`：它自动推导下一个版本号，打印建议版本，确认后加 `--apply` 写入。**不要手填版本号。**

- 真相同时扫多个来源取最大值 +1：① 当前工作区 `build.gradle.kts` 顶层 `version`；② 所有本地/remote 分支上同一文件的版本（排除 `origin/HEAD`）；③ 远端 latest.json 的 macOS/windows 两段取大者。只看单一来源会撞号。
- 桌面端**无 versionCode**，JSON 输出里 `next_code` 为 `null`。
- macOS/Windows 的 `packageVersion` 由 `val pkgVer` 单一来源联动（`0.*` → `1.<rest>`），`--apply` 后脚本自检 pkgVer 与顶层 version 是否一致。
- CHANGELOG 是 `## x.y.z (日期)` 结构（无 Unreleased 标题），`--apply` 把首条转正为新版本；首条已是目标版本则跳过。

## 发版标准流程（唯一允许通道）

```bash
# 0. 自动推导并确认版本号（打印建议版本 → 确认后 --apply）
scripts/version-bump.sh
scripts/version-bump.sh --apply
# 1. 预检：本地三处版本一致性
scripts/pre-release.sh
# 2. 发版（macos 例）
scripts/release-upload.sh macos <path>/COTYK-<version>.dmg [--notes "..."]
# 3. 发版（windows 例）
scripts/release-upload.sh windows <path>/COTYK-<version>.msi [--notes "..."]
```

发布后脚本自动回读校验；**若回读失败（version/sha256 不匹配）说明发版被并发覆盖，需人工核查 latest.json 与 release 资产**。

## 1. `scripts/release-gate.sh`（发版硬闸）

```bash
scripts/release-gate.sh [macos|windows]      # 缺省 macos
scripts/release-gate.sh <platform> --skip-remote   # 网络不可达时显式旁路
```

- 从 GitHub release `app-latest`（`larryluozhang/cotyk`）拉 latest.json：优先 `gh`，失败回落 `curl -x http://127.0.0.1:7890`。
- 解析对应平台段 version。
- **硬闸**：本地版本（build.gradle.kts 顶层 `version`；dmg/msi packageVersion 经 `pkgVer` 单一来源联动）必须**严格大于**远端该平台 version（语义化版本逐段比较）。本地 ≤ 远端（含相等）→ 退出 1，提示「远端已发布 <platform>=X.Y.Z（可能其他会话已发版），请 git pull 后重新 bump」。
- 网络不可达（gh 与 curl 均失败）→ 退出 1；确需离线旁路用 `--skip-remote`（打印警告）。
- 通过 → 打印版本对照，退出 0。

> 网络命令均加了 timeout（gh 15s / curl 10s），死网络会快速失败而非无限挂起。

## 2. `scripts/release-upload.sh`（安全上传）

```bash
scripts/release-upload.sh <macos|windows> <安装包路径> [--notes "..."] [--dry-run]
```

流程：

1. `release-gate.sh <platform>`（失败即中止）
2. 算 sha256
3. 上传安装包资产：`gh release upload app-latest --repo larryluozhang/cotyk --clobber`
4. **读-改-写 latest.json**：下载远端 latest.json → 只替换本平台段（`version/url/sha256/notes`；notes 缺省取 CHANGELOG.md 首条标题）→ 其他段（android/另一平台）原样保留 → 重新上传
5. **发布后校验**：重新下载，断言该平台 version 与 sha256 匹配；不符退出 1 并警告「发版被并发覆盖，请人工核查」
6. 打印 hotfix 登记提示

`--dry-run`：只跑①②并打印将执行的命令与将写入的段内容，**不上传**（可用于验收发版与查看其他段保留情况）。

## 约定

- Release 仓/tag：`larryluozhang/cotyk` `app-latest`。
- latest.json 资产 `url` 沿用既有路径约定 `https://github.com/larryluozhang/kimi-mobile/releases/download/app-latest/COTYK-<version>.dmg`（三端一致）。
- **禁止直接 `gh release upload`**：绕过硬闸与 latest.json 读-改-写，会触发事故风险。

## 测试记录（2026-12-07 北京时间）

- gate 拦截：本地 `1.1.23` vs 远端 `1.1.23` → 退出 1（不大于）。✅
- gate 放行：临时 bump 到 `1.1.24` vs 远端 `1.1.23` → 退出 0（macos/windows 均通过）。✅
- gate 旁路：`--skip-remote` 打印警告并退出 0。✅
- 读-改-写保留：临时把 macos 段替换后，windows/android 段与替换前字节一致，仅 macos 段变更。✅
- `release-upload.sh --dry-run`：只跑硬闸 + sha256，打印将执行命令与将写入段，未上传。✅
