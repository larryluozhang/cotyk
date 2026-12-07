# Windows MSI 构建 Runbook（COTYK / kimi-desktop）

> 实操验证记录：2026-11-20（北京时间），任务 WIN-REL「Windows 安装包版本号对齐」。
> 本次按此流程实机跑通：COTYK-1.1.5.msi 构建成功且包内 ProductVersion=1.1.5。

## 发版协调（必读）

多 agent 会话并发发版会互相覆盖（版本撞车 / `gh upload --clobber` 覆盖 / latest.json 整文件覆写写丢其他平台段）。**发版必须走 `scripts/release-upload.sh`（内含硬闸），禁止直接 `gh release upload`**。详见 `scripts/README-release.md`。构建产出的 msi 交主控按该流程发布。

## 背景与版本源

- MSI 包内版本来源：`build.gradle.kts` → `compose.desktop.application.nativeDistributions.windows.packageVersion = pkgVer`。
- `pkgVer` 由 `version = "x.y.z"`（build.gradle.kts:12）单一来源联动：0.x 时代映射 `1.`+去0前缀；≥1.0 直接同值（build.gradle.kts:94-96）。0.9.0 起根治了 msi/dmg 与 app 版本漂移（2026-11-14 事故：包内 version.properties 停留旧版，已通过 `inputs.property("appVersion")` 修复任务缓存失效）。
- **改版本号只需改一处** `build.gradle.kts` 的 `version`，改完跑 `scripts/pre-release.sh` 核对（注意：当前 CHANGELOG.md 首条仍是 1.0.0，与 1.1.5 不一致会触发拒绝——发版前需补 CHANGELOG 首条，本任务未动 CHANGELOG，属发布流程事项）。
- 历史"msi 内 1.0.31 / latest.json 标 1.0.0"的漂移即旧双字面量时代遗留，单一来源后不再复现。

## 为什么本机/146 不能构建

- jpackage 不跨平台：MSI 只能在 Windows 上产出。146 是 Linux（只出 APK）；Mac 只出 DMG。
- Windows 构建先例机 = **零刻 beelink**（`ssh beelink-ts`，Tailscale 名 desktop-kp0ko10）。

## 构建步骤（Mac 侧驱动零刻执行）

前提：零刻已有 Temurin 21（`C:\Users\15689\jdk-21`）、gradle 8.14.4 本地包（`C:\Users\15689\gradle-8.14.4-bin.zip`）、WiX311（`C:\Users\15689\wix311`，jpackage 打 MSI 依赖）。

1. **同步源码**（零刻无 rsync，走 tar+scp）：
   ```bash
   git archive --format=tar.gz -o /tmp/src.tar.gz HEAD
   scp /tmp/src.tar.gz beelink-ts:C:/Users/15689/sync-src.tar.gz
   # 零刻上：清空 E:\projects\kimi-desktop 后 tar -xzf 解压进去
   ```
2. **剔除 Mac 专属配置**（留在零刻会导致 Maven/Gradle 全挂）：
   - `gradle.properties` 删掉 `org.gradle.java.home` 和所有 `systemProp.http(s).*` 代理行
   - `gradle/wrapper/gradle-wrapper.properties` 的 `distributionUrl` 改为 `file:///C:/Users/15689/gradle-8.14.4-bin.zip`
3. **构建**（脚本 `C:\Users\15689\build-msi.cmd`）：
   ```
   cd /d E:\projects\kimi-desktop
   set "JAVA_HOME=C:\Users\15689\jdk-21"
   call gradlew.bat packageMsi > C:\Users\15689\msi-build.log 2>&1
   ```
   首次构建约 3-4 分钟；产物在 `E:\projects\kimi-desktop\build\compose\binaries\main\msi\COTYK-<版本>.msi`。
   注意长构建用 ssh 同步跑（零刻上 Start-Process 挂后台会静默失败）。
4. **版本实证 + 归档**（PowerShell 读 MSI 属性表）：
   ```powershell
   $i = New-Object -ComObject WindowsInstaller.Installer
   $db = $i.OpenDatabase($msi, 0)
   $v = $db.OpenView("SELECT Value FROM Property WHERE Property='ProductVersion'")
   # ProductVersion 应等于 build.gradle.kts 的 version；零刻上无 certutil 问题可直接 Get-FileHash -Algorithm SHA256
   ```
   归档：复制到零刻桌面 `C:\Users\15689\Desktop\COTYK-<版本>.msi`。

## 本次产出（2026-11-20，1.1.7 统发）

- 产物：`beelink-ts:C:\Users\15689\Desktop\COTYK-1.1.5.msi`（源位置 `E:\projects\kimi-desktop\build\compose\binaries\main\msi\`）
- ProductName=COTYK，ProductVersion=**1.1.5**（与 build.gradle.kts version=1.1.5、release train 对齐 ✅）
- 大小 65,146,594 字节；SHA256 `1FCF000E5DD0DB28A6BC3B67661FA0AF17DC6FAD5A81DCA31F1E0A9BBCF5BDF2`
- 按合同未上传/不发布，由主控取包发布。

## 常见错误

- 只声明 `targetFormats(Dmg)` 时 Windows 上构建显示 UP-TO-DATE 且零产出——须 `packageMsi`（或至少 `createDistributable`）。
- 零刻 cmd `set X=Y && ...` 会带尾空格，用 `set "X=Y"` 写法。
- gradle.properties 的 Mac 代理/java.home 忘删 → Maven 下载全挂。
- 零刻会睡眠离线，开工前 Tailscale 确认 desktop-kp0ko10 在线。

## 1.1.7 产出记录（2026-11-20 06:48 北京时间，REL-1.1.7W）

- 产物：`/tmp/COTYK-1.1.7.msi`（mac 侧），归档 `beelink-ts:C:\Users\15689\Desktop\COTYK-1.1.7.msi`
- ProductName=COTYK，ProductVersion=**1.1.7**（COM WindowsInstaller 读属性表；MSI 无版本资源，FileVersionInfo 读出来是空）
- 大小 65,146,593 字节；SHA256 `D6BE81CCCDE18F7CD8F04EAA678DDF834BD491B19FF640A93EA1F5403CAD6980`（零刻与 mac 两侧一致）
- bump 提交：分支 `bridge/fde1072…` `f66aa3d chore: bump version 1.1.6 -> 1.1.7`

### 新踩坑（本次追加）

- **零刻并发构建抢占**：同一时段另一会话也在 E:\projects\kimi-desktop 跑 gradle，其 `clean` 会删掉我们的 build/，甚至外部 `--stop` 杀掉 daemon。对策：用 `gradlew --no-daemon` 免疫 stop；构建成功后**立即**在同一 ssh 会话里验证+复制 MSI 到桌面归档，不要分两步。
- jpackage 写 MSI 期间文件被锁，COM OpenDatabase 会报"另一个程序正在使用此文件"——等 jpackage 结束再读。
- `gradlew.bat` 输出重定向进 cmd 脚本时，`2>$null` 这类 PS 语法会写坏文件，脚本一律写成 .cmd/.ps1 scp 过去执行，别在 ssh 命令行里堆转义。

## 1.1.14 产出记录（2026-11-23 09:04 北京时间，X-ALIGN s3 三端对齐）

- 合同原写 1.1.13，但 1.1.13 已被 REL-1.1.14（758bd66）否定（dmg 基线过旧缺 FIX-AUTOM-1D），故按现行 release train 构 **1.1.14** 对齐三端（android 1.1.14(57) / macos 1.1.14）。
- 产物：`COTYK-1.1.14.msi`（65,228,514 字节），零刻构建目录 `C:\Users\15689\xalign`（独立目录避让并发会话的 E:\projects\kimi-desktop 抢占），归档 `C:\Users\15689\Desktop\COTYK-1.1.14.msi`，Mac 侧 `/tmp/COTYK-1.1.14.msi`。
- 版本实证（COM WindowsInstaller 属性表）：ProductName=COTYK，ProductVersion=**1.1.14** ✅
- SHA256 `BDAAD11D65555903912F70AC7DD0B5B9BC606ED0EA173A135B8ABAC9F82C896B`（零刻/`Get-FileHash` 与 Mac/`shasum -a 256` 双侧一致）
- 发布：MSI 与 latest.json 已上传 GitHub release `app-latest`（larryluozhang/kimi-mobile，cotyk 仓），远端回读 latest.json windows 段核验通过：version=1.1.14、sha256 一致。三端最新均为 1.1.14。
- 流程差异：本次源码用 `git archive` 打包（干净、无 build/.gradle 残留）scp 至零刻 `C:\Users\15689\xalign`；prep.ps1 剔除 gradle.properties 的 mac java.home/代理行 + wrapper distributionUrl 指向本地 zip（replace 会顺带命中 validateDistributionUrl，两行同指本地 zip 无碍）。
- 远端临时文件清理：见提交时执行的 xalign 目录/tar/ps1/cmd 清理。

## 附：cotyk:// 深链注册 + 接力静默更新——X1 实机验证步骤（2026-11-30 起生效）

本次起 MSI 经 `appResourcesRootDir=packaging/windows` 挂接 `cotyk-deeplink.wxs`（jpackage
`--resource-dir` 自动拾取 WiX 片段）。构建机无法本机装 MSI，按以下步骤在 X1 实机验收：

1. **构建**：照常 `gradlew.bat packageMsi`；构建日志应出现 candle/light 处理
   `cotyk-deeplink.wxs`（若 light 报 ICE 校验错，按现状加 `-sval`，零刻 wix311 兼容）。
2. **注册表验证**（装前可先导出备份）：
   ```powershell
   # 安装后执行，应看到 (Default)=URL:COTYK Pairing Protocol 与 "URL Protocol"=""
   reg query HKCU\Software\Classes\cotyk /s
   # 应看到 (Default)="C:\Program Files\COTYK\COTYK.exe" "%1"
   reg query HKCU\Software\Classes\cotyk\shell\open\command
   ```
   注：jpackage 默认 per-machine 安装时 [INSTALLDIR] 展开为机器路径，但注册表写在 HKCU
   （免管理员）；多用户各自首登由应用内 registerWindows() 兜底补齐。
3. **深链唤起**：浏览器地址栏或 `start cotyk://pair?code=XXXX-XXXX`（短码以实际配对会话为准），
   应拉起/唤起 COTYK 并自动填入配对码；已运行实例场景验证第二进程转发
   （`~/.cotyk/pairing-deeplink.pending` 被消费）。
4. **接力更新**：设置页「立即更新」下载 MSI 完成后点「立即安装」——
   - app 立即退出；%TEMP% 出现 `cotyk-update-<pid>-<ts>.bat`；
   - msiexec /passive 进度条一闪（装 Program Files 时可能弹一次 UAC）；
   - 新版 COTYK 自动启动，设置页版本号为新版；
   - `~/.kimi-mobile/app.log` 可见 `[update-bat]` 接力日志（开始/进程退出/完成）。
5. **失败回滚演练**（可选）：人为取消 UAC 或断 msiexec，旧版应原样保留可正常启动，
   app.log 记「msiexec 失败」。
6. **卸载清理**：控制面板卸载后 `reg query HKCU\Software\Classes\cotyk` 应为空
   （createAndRemoveOnUninstall 随 MSI 移除）。
