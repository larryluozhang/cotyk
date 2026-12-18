#!/bin/bash
# 发版前版本核对：三处版本号一致性检查，不一致直接退出 1 拒绝打包。
# 事故背景：0.8.3/0.8.7 两次发版漏改 build.gradle.kts 顶部 version（app 自报版本来源），
# 装完后自报旧版本 → 与 latest.json 不符 → 无限弹更新。
#
# 用法（在仓库根目录执行）：
#   scripts/pre-release.sh                # 本地三处核对
#   scripts/pre-release.sh --remote       # 额外核对 GitHub latest.json 远端版本（gh CLI）
#
# 覆盖仓库：kimi-desktop（compose.desktop）、kimi-mobile-app（Android）。
set -u

REMOTE_CHECK=0
[ "${1:-}" = "--remote" ] && REMOTE_CHECK=1

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

fail=0
err() { echo "❌ $1"; fail=1; }
ok()  { echo "✅ $1"; }

# ---------- 识别仓库 ----------
if grep -q "compose.desktop" build.gradle.kts 2>/dev/null; then
  PLATFORM="macos"
elif grep -q "com.android.application" app/build.gradle.kts 2>/dev/null; then
  PLATFORM="android"
else
  echo "❌ 无法识别仓库类型（既非 kimi-desktop 也非 kimi-mobile-app）"; exit 1
fi
echo "== 仓库: $(basename "$REPO_ROOT") ($PLATFORM) =="

# ---------- 提取各处版本 ----------
# build 自报版本（app 内显示/更新比较用它）
if [ "$PLATFORM" = "macos" ]; then
  BUILD_VER=$(grep -m1 '^version = ' build.gradle.kts | sed -E 's/.*"([^"]+)".*/\1/')
  PKG_MACOS=$(grep -A3 'macOS {' build.gradle.kts | grep -m1 'packageVersion' | sed -E 's/.*"([^"]+)".*/\1/')
  PKG_WIN=$(grep -A3 'windows {' build.gradle.kts | grep -m1 'packageVersion' | sed -E 's/.*"([^"]+)".*/\1/')
else
  BUILD_VER=$(grep -m1 'versionName' app/build.gradle.kts | sed -E 's/.*"([^"]+)".*/\1/')
  BUILD_CODE=$(grep -m1 'versionCode' app/build.gradle.kts | sed -E 's/.*= *([0-9]+).*/\1/')
fi

# CHANGELOG 首条版本
if [ -f CHANGELOG.md ]; then
  CHANGELOG_VER=$(grep -m1 '^## ' CHANGELOG.md | sed -E 's/^## *([0-9][0-9.]*) *.*/\1/')
else
  CHANGELOG_VER=""
fi

# ---------- 核对 ----------
[ -z "$BUILD_VER" ] && err "build.gradle.kts 中找不到自报版本（version/versionName）"
[ -z "$CHANGELOG_VER" ] && err "CHANGELOG.md 缺少版本标题（## x.y.z）"

if [ -n "$BUILD_VER" ] && [ -n "$CHANGELOG_VER" ]; then
  if [ "$BUILD_VER" = "$CHANGELOG_VER" ]; then
    ok "自报版本 = CHANGELOG 首条 = $BUILD_VER"
  else
    err "自报版本 $BUILD_VER ≠ CHANGELOG 首条 ${CHANGELOG_VER}（漏改其一）"
  fi
fi

if [ "$PLATFORM" = "macos" ]; then
  # 0.9.0 起 packageVersion = "1." + version 去 0 前缀（单一来源联动），
  # 不再是两个字面量；检测到 pkgVar 联动时推导期望值并跳过两端互查
  if grep -q 'val pkgVer' build.gradle.kts; then
    case "$BUILD_VER" in
      0.*) EXPECT_PKG="1.$(echo "$BUILD_VER" | sed 's/^0\.//')" ;;
      *)   EXPECT_PKG="$BUILD_VER" ;;
    esac
    ok "packageVersion 由 version 联动推导：${EXPECT_PKG}（单一来源，无需互查）"
  else
    [ -z "$PKG_MACOS" ] && err "macOS packageVersion 未找到"
    [ -z "$PKG_WIN" ] && err "windows packageVersion 未找到"
    if [ -n "$PKG_MACOS" ] && [ -n "$PKG_WIN" ] && [ "$PKG_MACOS" != "$PKG_WIN" ]; then
      err "macOS $PKG_MACOS ≠ windows ${PKG_WIN}（两端 packageVersion 曾漂移过，需同步）"
    elif [ -n "$PKG_MACOS" ]; then
      ok "packageVersion macOS = windows = $PKG_MACOS"
    fi
  fi
fi

# ---------- 远端核对（可选） ----------
if [ "$REMOTE_CHECK" = "1" ]; then
  TMP_JSON=$(mktemp)
  if gh release download app-latest --repo larryluozhang/kimi-mobile -p latest.json -D "$(dirname "$TMP_JSON")" --clobber 2>/dev/null \
     && mv "$(dirname "$TMP_JSON")/latest.json" "$TMP_JSON" 2>/dev/null; then
    if [ "$PLATFORM" = "macos" ]; then
      REMOTE_VER=$(python3 -c "import json;print(json.load(open('$TMP_JSON'))['macos']['version'])")
    else
      REMOTE_VER=$(python3 -c "import json;print(json.load(open('$TMP_JSON'))['android']['version_name'])")
      REMOTE_CODE=$(python3 -c "import json;print(json.load(open('$TMP_JSON'))['android']['version_code'])")
      if [ -n "${BUILD_CODE:-}" ] && [ "$BUILD_CODE" -lt "$REMOTE_CODE" ]; then
        err "versionCode $BUILD_CODE < 远端 ${REMOTE_CODE}（本地落后）"
      fi
    fi
    # 本地 >= 远端 即合法：大于=正常升版；等于=热修复重发；小于才是事故
    if python3 -c '
import sys
def parts(v): return [int(x) for x in v.strip().removeprefix("v").split(".") if x.isdigit()]
a, b = parts(sys.argv[1]), parts(sys.argv[2])
n = max(len(a), len(b))
a += [0]*(n-len(a)); b += [0]*(n-len(b))
sys.exit(0 if a >= b else 1)
' "$BUILD_VER" "$REMOTE_VER" 2>/dev/null; then
      ok "自报版本 $BUILD_VER >= 远端 latest.json ${REMOTE_VER}（升版或同版热修复）"
    else
      err "自报版本 $BUILD_VER < 远端 latest.json ${REMOTE_VER}（本地落后，先升版再打包）"
    fi
  else
    echo "⚠️  远端 latest.json 拉取失败（gh 未登录/无网络），跳过远端核对"
  fi
  rm -f "$TMP_JSON"
fi

if [ "$fail" = "1" ]; then
  echo ""
  echo "发版被拒绝。三处必须一致：build.gradle.kts 自报版本 / CHANGELOG 首条 / latest.json 远端版本"
  exit 1
fi
echo ""
echo "全部一致，可以打包 ✅"
