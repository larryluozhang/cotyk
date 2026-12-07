# REL-1.1.23 安卓发版核验记录（2026-11-30）

## 版本
- versionName 1.1.23 / versionCode 66（commit 2d0b058，REL-1.1.23 version bump）
- 内容：FIX-TABLE-OVERFLOW 表格宽度叠字/右端裁切根治（ccdcefc）+ 模型选择器接账本模型池（90857f5）+ 全新 C 标图标（2939661）

## 构建与单测（146，owner 硬性要求）
- `./gradlew assembleRelease`：BUILD SUCCESSFUL in 6m 58s（exit=0）
- `./gradlew testDebugUnitTest`：BUILD SUCCESSFUL in 3m 2s（exit=0，含 MessageAdapterTableWidthTest 3 条表格宽度回归）
- aapt 核验：package name='com.kimi.mobile' versionCode='66' versionName='1.1.23'

## 发布（app-latest 通道）
- 资产：kimi-mobile.apk（滚动，10429631 B）+ cotyk-1.1.23.apk（存档）+ latest.json
- latest.json android 段：1.1.23(66)，sha256=c4c85e7afcfc7c85470b320ba3ebc1cef4664a73ed340adb74508daf5ef3c52c
- sha256 三端一致：146 构建产物 = mac 暂存 = latest.json 记录
- macos/windows 段原样保留（1.1.21）

## 特别说明
- 本次发版由 owner 主控亲自执行：原 REL 工人单（c1bde7ec）因 mac:codex 车道 ZCode 配额日桶枯竭（shim error 实证，23:00 恢复）零产出，已取消并核销（owner_executes_manually）。
- gh release view 核验资产齐备；latest.json 经 gh api 回读确认（mac→github 直连抖动，api 路径权威）。
