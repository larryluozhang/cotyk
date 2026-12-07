# 发版协调机制（release coordination）

> 本仓库为 `larryluozhang/cotyk` 的 Android 客户端（`kimi-mobile-app`）。发版目标是 GitHub
> release，tag `app-latest`：安卓 APK 传两份（`kimi-mobile.apk` + `cotyk-<版本>.apk`），
> 版本清单 `latest.json`（android/macos/windows 三段）。

## 为什么需要协调

多个 agent 会话可能并发发版，事故风险有两类：

1. **撞 versionCode**：后到的会话基于旧主线 bump 到和先到的同一个号，互相覆盖。
2. **写覆盖**：`gh release upload --clobber` 后，后到的会话把先到的 `latest.json` 覆盖掉，
   产物 url 指向后到的 APK，先到的版本名/校验值错乱。

## 规则

- **发版必须走 `scripts/release-upload.sh`**（内含硬闸 `release-gate.sh`）。
- **禁止直接 `gh release upload`** 手工发版或手工覆盖 `latest.json`。
- 多会话并发时，`release-gate.sh` 会挡住后到的（本地 versionCode 必须**严格大于**远端），
  被挡的一方先 `git pull` 最新主线，重新 bump 版本再发。

## 用法

```bash
# 1. 发版前核对（可选，upload 内含此步）
scripts/release-gate.sh            # 硬闸：远端不可达也退出 1（宁挡不盲发）
scripts/release-gate.sh --skip-remote   # 显式旁路远端核对（应急/测试）

# 2. 安全发版
scripts/release-upload.sh app/build/outputs/apk/release/app-release.apk --notes "说明"
scripts/release-upload.sh <apk> --dry-run   # 演练：只核对+算 sha256+打印将执行的命令/将写入的 android 段

# 3. 发版前版本一致性核对（三处版本号）
scripts/pre-release.sh
scripts/pre-release.sh --remote
```

### release-gate.sh（硬闸）

- 拉远端 `latest.json`：优先 `gh release download`（已认证），失败回落
  `curl -x http://127.0.0.1:7890`（GitHub 需代理）。
- 硬闸：本地 `app/build.gradle.kts` 的 `versionCode` 必须严格大于远端 `version_code`，
  否则退出 1 并提示「远端已发布 versionCode=N…请 git pull 后重新 bump」。
- versionName 与远端相同仅提醒（不拦）。
- 网络不可达 → 退出 1（宁挡不盲发）；`--skip-remote` 显式旁路并打警告。
- 通过时打印远端/本地版本对照，退出 0。

### release-upload.sh（安全上传）

1. 调 `release-gate.sh`，失败即中止。
2. 算 APK sha256。
3. 上传 `kimi-mobile.apk` + `cotyk-<versionName>.apk`（`--clobber`）。
4. **读-改-写 `latest.json`**：只替换 android 段（version_name/version_code/url/sha256/notes；
   notes 默认取 CHANGELOG.md 首条标题后第一行，或 `--notes`），macos/windows 段原样保留，重新上传。
5. **发布后校验**：重下 latest.json，断言 `android.version_code==本地 versionCode` 且
   `sha256` 匹配，不符则退出 1 并警告「发版被并发覆盖，请立即人工核查」。
6. 打印 hotfix 登记提示。
- `--dry-run`：只跑 ①② 和打印将执行的 gh 命令与将写入的 android 段，不上传。

## 网络说明

- `gh` CLI 已认证，不需要代理。
- `curl` 访问 GitHub 需代理 `-x http://127.0.0.1:7890`。

## 发版流程建议

1. 在最新主线上，改 `app/build.gradle.kts` 的 `versionCode`（+1）与 `versionName`。
2. 在 `CHANGELOG.md` 顶部登记本次变更。
3. 构建 release APK。
4. `scripts/release-upload.sh <apk> --notes "…"` 发版（内含 gate + 校验）。
5. hotfix 按惯例在 CHANGELOG.md 顶部登记，随提交入库。
