# REL-1.1.21 全端发版交付说明（2026-11-29 北京时间，收口版）

## 版本收口
- 桌面端：1.1.19 → 1.1.21（跳号收口三端分叉，CHANGELOG 注明），commit 7484468，pre-release.sh 全绿
- 安卓端：1.1.20(63) → 1.1.21(64) versionCode 顺延，commit bdc651e（kimi-mobile-app main），pre-release.sh 全绿
- Windows：1.1.19 → 1.1.21 已发（X1 构建，jpackage 手动两步法，见下）

## 产物
| 产物 | 大小 | sha256 | Release 资产 |
|---|---|---|---|
| macOS COTYK-1.1.21.dmg | 78,751,268 B | 4997aa6b967c3e5f9297574acc65eb10abf05362d6ac42d8e3b46da09c19030f | COTYK-1.1.21.dmg |
| Android cotyk-1.1.21.apk | 10,423,571 B | 10adee8729e2bfe7c9eebd6dda7e72a50eed5e13f8e98a15a3fc60cae6d01cdd | cotyk.apk（+cotyk-1.1.21.apk） |
| Windows COTYK-1.1.21.msi | 65,150,549 B | 4a79d48a95f20fb294ea0204de9df7fcc36dd57d777815355f05b529391e3294 | COTYK-1.1.21.msi |

- Release URL: https://github.com/larryluozhang/cotyk/releases/tag/app-latest
- Release 标题：COTYK — latest (Android 1.1.21 · macOS 1.1.21 · Windows 1.1.21)
- latest.json：三端均 1.1.21（android version_code 64），sha256 与产物逐字节一致；已随 release 资产上传并回读验证
- 146 中转：~/cotyk-rel-1121/{COTYK-1.1.21.dmg, cotyk-1.1.21.apk, COTYK-1.1.21.msi}，sha256 全部一致
- 本版五大内容已写入 latest.json notes 与 Release body：①权限/模型会话级正典化双端 ②设置页瘦身双端 ③manifest 新契约+bridge-proxy+Keychain/Keystore（P1c/P1d）④安卓 busy 大会话渲染根治（CHAT-BUSY-RENDER）⑤配对码设备入网全链完善

## 验证（实跑）
- 挂载 dmg 读 Info.plist：CFBundleShortVersionString/CFBundleVersion 均 1.1.21
- 远端 latest.json 回读：三端 1.1.21、sha256 与产物一致
- GitHub 资产 curl HEAD：cotyk.apk / COTYK-1.1.21.dmg / COTYK-1.1.21.msi / latest.json 均 200
- 桌面端 scripts/pre-release.sh --remote 全绿

## Windows X1 构建记录（关键经验，已沉淀 memos）
- X1 克隆 kimi-desktop@7484468 到 C:\Users\xinso\kimi-desktop；gradle.properties 需剔除 Mac 专属的 org.gradle.java.home 与 systemProp 代理；gradle-8.14.4 发行包从 Mac scp 预置
- gradlew.bat packageMsi 稳定失败于 light.exe 退出码 216：根因是 X1 系统精简掉 Windows Installer 服务（msiserver），light 的 ICE 校验全部失败（LGHT0217 "Windows Installer Service could not be accessed"，error 0x643），并非安全软件拦截
- 解法：createDistributable 备好 app-image 后手动 jpackage（--temp 固定目录）让它生成 wixobj，再手动跑 light 加 `-sval` 跳过 ICE 校验直接产出 a.msi（65MB，ProductVersion 1.1.21），拷贝为 COTYK-1.1.21.msi
- 详见 docs/WINDOWS-MSI-RUNBOOK.md
