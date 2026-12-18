#!/bin/bash
# 发版硬闸：本地版本必须严格大于远端 latest.json 对应平台版本，防止多会话并发发版撞车。
# 事故背景：多 agent 会话并发发版时 ①版本号撞车 ②gh upload --clobber 后写覆盖
# ③更新 latest.json 整文件覆写把别的平台段写丢。本脚本在发版上传前强制先比对远端版本。
#
# 用法（在仓库根目录执行）：
#   scripts/release-gate.sh [macos|windows]   # 缺省 macos
#   scripts/release-gate.sh <platform> --skip-remote   # 网络不可达时显式旁路（打印警告）
#
# 只读：从 GitHub release app-latest 拉 latest.json 并比对，不改仓库、不上传任何东西。
# 覆盖仓库：kimi-desktop（compose.desktop，macos/windows 共用顶层 version）。
set -u

PLATFORM="${1:-macos}"
case "$PLATFORM" in
  macos|windows) ;;
  *) echo "❌ 平台参数必须是 macos 或 windows（缺省 macos），收到: $PLATFORM"; exit 1 ;;
esac

SKIP_REMOTE=0
for a in "$@"; do
  [ "$a" = "--skip-remote" ] && SKIP_REMOTE=1
done

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

REPO="larryluozhang/cotyk"
TAG="app-latest"

err() { echo "❌ $1"; }
ok()  { echo "✅ $1"; }
warn(){ echo "⚠️  $1"; }

# ---------- 识别仓库 ----------
if grep -q "compose.desktop" build.gradle.kts 2>/dev/null; then
  :  # compose.desktop 仓库：macos/windows 都是本仓库，继续
else
  echo "❌ 无法识别 compose.desktop 仓库（本脚本仅适用于 kimi-desktop）；未找到 build.gradle.kts 的 compose.desktop" ; exit 1
fi

# ---------- 本地版本（build.gradle.kts 顶层 version，单一来源） ----------
BUILD_VER=$(grep -m1 '^version = ' build.gradle.kts | sed -E 's/.*"([^"]+)".*/\1/')
[ -z "$BUILD_VER" ] && { err "build.gradle.kts 找不到顶层 version"; exit 1; }

# packageVersion 一致性核对（复用 pre-release.sh 逻辑）：
# 0.9.0 起 packageVersion = "1."+version 去 0 前缀（单一来源联动），不再两个字面量。
# 若存在 val pkgVer 联动 → 推导期望值即可；否则需逐段核对 macos/windows 字面量。
if grep -q 'val pkgVer' build.gradle.kts; then
  case "$BUILD_VER" in
    0.*) EXPECT_PKG="1.$(echo "$BUILD_VER" | sed 's/^0\.//')" ;;
    *)   EXPECT_PKG="$BUILD_VER" ;;
  esac
  PKG_OK=1
else
  PKG_MACOS=$(grep -A3 'macOS {' build.gradle.kts | grep -m1 'packageVersion' | sed -E 's/.*"([^"]+)".*/\1/')
  PKG_WIN=$(grep -A3 'windows {' build.gradle.kts | grep -m1 'packageVersion' | sed -E 's/.*"([^"]+)".*/\1/')
  PKG_OK=0
  [ -n "$PKG_MACOS" ] && [ -n "$PKG_WIN" ] && [ "$PKG_MACOS" = "$PKG_WIN" ] && PKG_OK=1
  if [ "$PKG_OK" != "1" ]; then
    err "packageVersion 一致性核对失败（macOS=$PKG_MACOS windows=$PKG_WIN 未对齐或缺失）"
    exit 1
  fi
fi

# ---------- 远端 latest.json ----------
if [ "$SKIP_REMOTE" = "1" ]; then
  warn "已显式 --skip-remote 旁路远端比对（网络不可达场景）；本地 $PLATFORM=$BUILD_VER"
  exit 0
fi

TMPDIR=$(mktemp -d)
REMOTE_JSON=""
# 优先 gh CLI；失败回落 curl（curl 走 github 需要本地代理 127.0.0.1:7890，gh 不需要）。
# 两者都加 timeout 上限，避免网络不可达时无限挂起（实测死网络 curl 无参可挂 ~2 分钟）。
if timeout 15 gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$TMPDIR" 2>/dev/null \
   && [ -f "$TMPDIR/latest.json" ] && [ -s "$TMPDIR/latest.json" ]; then
  REMOTE_JSON="$TMPDIR/latest.json"
else
  timeout 15 curl -sL --max-time 10 -x http://127.0.0.1:7890 \
    "https://github.com/$REPO/releases/download/$TAG/latest.json" -o "$TMPDIR/latest.json" 2>/dev/null \
    && [ -f "$TMPDIR/latest.json" ] && [ -s "$TMPDIR/latest.json" ] \
    && REMOTE_JSON="$TMPDIR/latest.json"
fi

if [ -z "$REMOTE_JSON" ]; then
  rm -rf "$TMPDIR"
  err "远端 latest.json 拉取失败（gh 与 curl 均不可达）。网络不可达视为硬失败；确认网络后重试，或显式 --skip-remote 旁路"
  exit 1
fi

REMOTE_VER=$(python3 -c "import json,sys;print(json.load(open('$REMOTE_JSON')).get('$PLATFORM',{}).get('version',''))")
rm -rf "$TMPDIR"

if [ -z "$REMOTE_VER" ]; then
  err "latest.json 中找不到 $PLATFORM 段或该段缺 version"
  exit 1
fi

# ---------- 硬闸：本地必须严格大于远端 ----------
# 语义化版本逐段比较（python3）；本地 == 远端视为不通过（多会话已发同版本）。
if python3 -c '
import sys
def parts(v):
    v = v.strip()
    if v.startswith("v"): v = v[1:]
    return [int(x) for x in v.split(".")]
def gt(a, b):
    n = max(len(a), len(b)); a += [0]*(n-len(a)); b += [0]*(n-len(b))
    return a > b
sys.exit(0 if gt(parts(sys.argv[1]), parts(sys.argv[2])) else 1)
' "$BUILD_VER" "$REMOTE_VER" 2>/dev/null; then
  echo "== $PLATFORM 发版闸门通过 =="
  ok "本地 $PLATFORM=${BUILD_VER}（packageVersion=${EXPECT_PKG}）> 远端 $PLATFORM=$REMOTE_VER"
  exit 0
else
  err "本地 $PLATFORM=$BUILD_VER 未严格大于远端 $PLATFORM=$REMOTE_VER"
  err "远端已发布 $PLATFORM=${REMOTE_VER}（可能其他会话已发版），请 git pull 后重新 bump"
  exit 1
fi
