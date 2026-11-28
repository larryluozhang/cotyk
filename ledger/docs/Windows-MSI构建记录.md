# COTYK 1.0.0 Windows MSI 构建记录（2026-11-17）

- 构建机：beelink-ser7（Windows，用户 15689）远程 gradlew.bat packageMsi
- JDK：OpenJDK 21（winget）
- 产物：COTYK-1.0.0.msi（64,032,313 字节，/tmp/COTYK-1.0.0.msi 已回传 Mac）
- upgradeUuid 未变：Windows 覆盖升级链有效
- 工程传递：tar.gz（排除 build/.gradle/.git）→ beelink 解压构建 → MSI scp 回 Mac
