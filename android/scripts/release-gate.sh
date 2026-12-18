#!/bin/bash
# 发版硬闸：核对远端 latest.json 的 android versionCode，防止多会话并发发版互相覆盖。
#
# 事故背景：多个 agent 会话并发发版时，
#  ① 基于旧主线撞 versionCode（两端都 bump 到同一个号 → 后写覆盖先写）
#  ② gh upload --clobber 后，后到的会话把先到的 latest.json 覆盖掉，产物指向旧 APK
# 本脚本是硬闸：本地 versionCode 必须严格大于远端 version_code，否则拒绝发版。
#
# 用法（在仓库根执行）：
#   scripts/release-gate.sh           # 常规核对（远端不可达则退出 1，宁可挡住也不盲发）
#   scripts/release-gate.sh --skip-remote   # 显式旁路远端核对（打印警告，测试/断网应急用）
#
# 覆盖仓库：kimi-mobile-app（Android）。exit 0=放行；exit 1=拦截。
set -u

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

SKIP_REMOTE=0
[ "${1:-}" = "--skip-remote" ] && SKIP_REMOTE=1

# ---------- 提取本地版本 ----------
if ! grep -q "com.android.application" app/build.gradle.kts 2>/dev/null; then
  echo "❌ 非 kimi-mobile-app（app/build.gradle.kts 无 com.android.application）"
  exit 1
fi
LOCAL_NAME=$(grep -m1 'versionName' app/build.gradle.kts | sed -E 's/.*"([^"]+)".*/\1/')
LOCAL_CODE=$(grep -m1 'versionCode' app/build.gradle.kts | sed -E 's/.*= *([0-9]+).*/\1/')
[ -z "$LOCAL_CODE" ] && { echo "❌ 解析不到 versionCode"; exit 1; }

# ---------- 远端核对 ----------
TMP_JSON=""
REMOTE_CODE=""
REMOTE_NAME=""

if [ "$SKIP_REMOTE" = "1" ]; then
  echo "⚠️  --skip-remote 已显式旁路远端核对，本地 versionCode=$LOCAL_CODE 直接放行（仅应急/测试用）"
  echo "✅ 通过（跳过远端核对）"
  exit 0
fi

fetch_remote() {
  TMP_JSON="$(mktemp)"
  if gh release download app-latest --repo larryluozhang/cotyk -p latest.json --clobber -D "$(dirname "$TMP_JSON")" 2>/dev/null \
     && mv "$(dirname "$TMP_JSON")/latest.json" "$TMP_JSON" 2>/dev/null; then
    return 0
  fi
  # gh 失败 → 回落 curl（GitHub 需走本机代理）
  if command -v curl >/dev/null 2>&1 \
     && curl -sL -x http://127.0.0.1:7890 \
            "https://github.com/larryluozhang/cotyk/releases/download/app-latest/latest.json" -o "$TMP_JSON" 2>/dev/null \
     && [ -s "$TMP_JSON" ]; then
    return 0
  fi
  rm -f "$TMP_JSON"; TMP_JSON=""
  return 1
}

if ! fetch_remote; then
  echo "❌ 远端 latest.json 拉取失败（gh 不可用且 curl 代理也不可达），拒绝盲发。"
  echo "   请先确保网络/gh 认证可用；确认要绕行时用：scripts/release-gate.sh --skip-remote"
  exit 1
fi

# 解析远端 android 段
if ! REMOTE_CODE=$(python3 -c "import json;print(json.load(open('$TMP_JSON'))['android']['version_code'])" 2>/dev/null); then
  echo "❌ 远端 latest.json 解析失败（android 段 version_code 缺失）"
  rm -f "$TMP_JSON"
  exit 1
fi
REMOTE_NAME=$(python3 -c "import json;print(json.load(open('$TMP_JSON'))['android']['version_name'])" 2>/dev/null || echo "")

rm -f "$TMP_JSON"

# ---------- 硬闸 ----------
echo "== 版本对照 =="
echo "  远端 latest.json: android version_name=$REMOTE_NAME version_code=$REMOTE_CODE"
echo "  本地 build.gradle: versionName=$LOCAL_NAME versionCode=$LOCAL_CODE"

if [ "$LOCAL_CODE" -le "$REMOTE_CODE" ]; then
  echo ""
  echo "❌ 拦截：本地 versionCode=$LOCAL_CODE 未严格大于远端 version_code=${REMOTE_CODE}。"
  echo "   远端已发布 versionCode=${REMOTE_CODE}（可能其他会话已发版）。"
  echo "   请 git pull 最新主线后重新 bump 版本再发。"
  exit 1
fi

if [ "$LOCAL_NAME" = "$REMOTE_NAME" ] && [ -n "$REMOTE_NAME" ]; then
  echo "⚠️  撞号提醒：本地 versionName=$LOCAL_NAME 与远端相同（versionCode 已大于，允许发版，但注意版本名未升）"
fi

echo "✅ 通过：versionCode $LOCAL_CODE > ${REMOTE_CODE}，可以发版"
exit 0
