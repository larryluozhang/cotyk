# REL-1.1.30 安卓发版核验（2026-12-13）

## 背景：1.1.28 / 1.1.29 从未发版

发版前线上 `latest.json` 的 android 段为 **1.1.27(70)**，与手机实际安装版本一致。
两个"幽灵版本"：

| 版本 | versionCode | 状态 |
|---|---|---|
| 1.1.27 | 70 | 线上（发版前） |
| 1.1.28 | 71 | **从未使用**——`versionCode` 从 70 直接跳到 72 |
| 1.1.29 | 72 | 只提交进仓（`fb28917`/`3c2595b`），未走 release-upload |

`git log -S 'versionName = "1.1.28"'` 全历史无命中；`fb28917` 的 diff 是
`70 → 72`。CHANGELOG 里"线上安卓 1.1.28(71)"的表述已在本版改正。

## 版本推导

`scripts/version-bump.sh`（扫工作区 / 本地与远端分支 / 远端 latest.json，取最大值 +1）：

```
当前最大: version=1.1.29 code=72
下一个  : version=1.1.30 code=73
```

`--apply` 写入 `versionCode=73 / versionName=1.1.30`，并把 CHANGELOG 的
`## Unreleased` 转正为 `## 1.1.30 (2026-12-13)`。

## 构建与测试

- `./gradlew :app:assembleRelease` → `app/build/outputs/apk/release/app-release.apk`（10,434,591 B）
- 单测 54 项全绿：ModelPoolTest 30 / ChatModelPoolUiTest 17 / AutoFollowScrollTest 5 /
  AutoFollowActivityTest 2，0 failures / 0 errors

## 发版

`scripts/release-upload.sh <apk> --notes "…"`（内含 release-gate 硬闸 + 发布后校验）

```
✅ 通过：versionCode 73 > 70，可以发版
sha256=c369676f143630f12f6a86da19e837e9f6e9a17ec56e9e9748fbfb535a4db37a
✅ 校验通过：远端 android.version_code=73 sha256 匹配
```

## 发布后核验（三个独立来源）

| 来源 | 结果 |
|---|---|
| GitHub API `releases/tags/app-latest` assets | `kimi-mobile.apk` / `cotyk-1.1.30.apk` 均 10,434,591 B，`latest.json` 1,062 B，`updated_at=2026-12-12T19:36:3xZ` |
| API asset 直读 `latest.json` | android `1.1.30 / 73`，sha256 `c369676f…` |
| `curl -x 127.0.0.1:7890` + cache-buster | android `1.1.30 / 73`，sha256 `c369676f…` |

**注意**：不带 cache-buster 的 `curl .../latest.json` 仍可能返回旧的 1.1.27(70)——
GitHub 下载链路 CDN 缓存未过期。核验版本一律走 GitHub API 或带 cache-buster 参数。

## 本版包含的改动

- 1.1.28：模型池按会话来源过滤（`routable_scope`）、`hostBackend` 由 `by lazy` 改计算属性
- 1.1.29：FIX-SCROLL-FOLLOW 上滑阅读不再被闲时刷新拽底
- 本版新增：模型池 `grants[]` 解析补 `model_key` 形态——账本下发
  `{realm_id, model_key, decision, enabled}` 没有 `model_id`，原解析逐行丢弃导致
  显式 Deny 在选择器上完全失效。配套服务端 v0.12.7 / 桥 v1.7.5。

## 入库

- commit `4d79908`（本仓）已推 `origin/main` 与 `github/main`
