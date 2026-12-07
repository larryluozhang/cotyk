# WIN-REL：Windows 安装包版本号对齐（msi 内版本与清单漂移修复）

日期：2026-11-20（北京时间）

## 结论
- COTYK-1.1.5.msi 构建完成并回传，ProductVersion=1.1.5，与 latest.json/android/macos 当前 release train（1.1.5）对齐。
- **代码零改动**：版本唯一来源 `build.gradle.kts:12` 已是 `version = "1.1.5"`（1.1.x train 早已升版）；MSI 包版本通过 `build.gradle.kts:96-103` 的 `pkgVer` 直接联动（1.x 版本直用 app 版本）。旧包 1.0.31 漂移是历史遗留，新包已根治（2026-11-14 单一来源改造覆盖）。
- latest.json 远端核对由 `scripts/pre-release.sh` 在发版门槛统一把关（三处一致：build.gradle.kts / CHANGELOG 首条 / latest.json）。

## 交付物
- 文件：`/tmp/winrel/COTYK-1.1.5.msi`（65,150,691 字节 ≈ 62MB）
- sha256：`9d9f4fc738b21c4c6dde6d2aaf29049537c3b3ce7778ced521b2636476cf7cb2`
- 版本实证（MSI Property 表读取）：ProductName=COTYK，ProductVersion=1.1.5，ProductCode={20EFDDF5-CF91-32FC-8ADD-C9E613FCEAD5}
- 不上传：发布由主控执行。

## 构建路径说明（本机不可构建，走 beelink-ts 先例）
MSI（jpackage/WiX）只能在 Windows 上构建，Mac 本机不可行。本次复用 2026-11-17 OPS-2 建立的 beelink-ts 构建线：
1. Mac tar 排除 build/.gradle/.git/.kotlin 打包源码（约 2.4MB）。
2. `scp -O` 上传至 beelink-ts `C:/Users/15689/jdesk-src.tar.gz`（中性名避让机器上的未知清理任务）。
3. cmd 解包到 `C:\Users\15689\jdesk`。
4. 上传 `run-winrel.bat`（CRLF）执行：gradle 8.14.4 缺失时从腾讯镜像下载解压到 `C:\gradle-8.14.4`；显式 `set JAVA_HOME=C:\Program Files\Microsoft\jdk-21.0.13.21-hotspot`（系统 JAVA_HOME 有尾空格坑）；`gradle.bat packageMsi --console=plain --no-daemon`。
5. 产物 `build\compose\binaries\main\msi\COTYK-1.1.5.msi` → `scp -O` 回传 Mac。

### beelink-ts 复跑要点（runbook）
- JDK 21 已保留在 `C:\Program Files\Microsoft\jdk-21.0.13.21-hotspot`；用户级 `C:\Users\15689\.gradle\gradle.properties` 覆盖（正斜杠写 java.home）已保留，下次构建直接复用。
- gradle 8.14.4（`C:\gradle-8.14.4`）如被清理，bat 会自动从 `https://mirrors.cloud.tencent.com/gradle/gradle-8.14.4-bin.zip` 重下。
- 坑：ssh→cmd 双层引号吞空格路径引号（用 bat/ps1 脚本执行）；Mac 生成的 bat 必须 CRLF；scp 必须带 `-O`（默认 SFTP 会损坏 2 字节）；残留 daemon 锁日志（本次用 `--no-daemon` 规避）；scp 目标路径用 `C:/` 盘符写法。
- 本次已清理远程临时文件（jdesk 目录、上传的 tar/bat/ps1）。

## 验收（G0）
- msi 存在 ✅（路径+大小+sha256 如上）
- 版本实证一致 ✅（MSI 内 ProductVersion=1.1.5 = build.gradle.kts 自报版本 = release train）
- 构建路径说明 ✅（见上节）
