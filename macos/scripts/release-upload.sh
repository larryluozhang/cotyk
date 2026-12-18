#!/bin/bash
# 安全发版上传：唯一允许的发版通道。内部先跑 release-gate.sh 硬闸，再上传资产，
# 读-改-写 latest.json（只替换本平台段，其他段原样保留），发布后回读校验防并发覆盖。
#
# 用法（在仓库根目录执行）：
#   scripts/release-upload.sh <macos|windows> <安装包路径> [--notes "..."] [--dry-run]
#
# 事故背景（多会话并发发版）：
#   ①版本号撞车 → release-gate 硬闸（本地必须严格 > 远端）
#   ②gh upload --clobber 后写覆盖 → 上传即覆盖但结合闸门降低撞车概率
#   ③更新 latest.json 整文件覆写把别的平台段写丢 → 读-改-写：只替换本平台段
#
# --dry-run：只跑版本闸门 + 算 sha256，打印将执行的命令与将写入的 latest.json 段，不上传。
set -u

PLATFORM="${1:-}"
ASSET="${2:-}"
[ -z "$PLATFORM" ] && { echo "❌ 用法: scripts/release-upload.sh <macos|windows> <安装包路径> [--notes \"...\"] [--dry-run]"; exit 1; }
case "$PLATFORM" in macos|windows) ;; *) echo "❌ 平台必须是 macos 或 windows"; exit 1 ;; esac
[ -z "$ASSET" ] && { echo "❌ 缺少安装包路径"; exit 1; }
[ -f "$ASSET" ] || { echo "❌ 安装包不存在: $ASSET"; exit 1; }

NOTES=""
DRY_RUN=0
prev=""
for a in "$@"; do
  if [ "$prev" = "--notes" ]; then NOTES="$a"; prev=""; continue; fi
  case "$a" in
    --notes) prev="--notes" ;;
    --dry-run) DRY_RUN=1 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

REPO="larryluozhang/cotyk"            # gh 上传/下载 release（app-latest）所在仓
ASSET_REPO="larryluozhang/kimi-mobile" # latest.json 资产 url 的既有约定路径（三端一致）
TAG="app-latest"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

err() { echo "❌ $1"; }
ok()  { echo "✅ $1"; }
warn(){ echo "⚠️  $1"; }

# ---------- ① 版本硬闸 ----------
echo "== [1/6] 发版版本硬闸（release-gate.sh ${PLATFORM}） =="
if ! "$SCRIPT_DIR/release-gate.sh" "$PLATFORM"; then
  err "版本闸门未通过，中止发版。"
  exit 1
fi

# ---------- ② 算 sha256 ----------
echo "== [2/6] 计算 sha256 =="
SHA256=$(shasum -a 256 "$ASSET" | awk '{print $1}')
[ -z "$SHA256" ] && { err "sha256 计算失败"; exit 1; }
ok "sha256=$SHA256"

# 安装包文件名（用于 url 与 gh 资产名）
ASSET_NAME=$(basename "$ASSET")

# ---------- 本地版本 ----------
BUILD_VER=$(grep -m1 '^version = ' build.gradle.kts | sed -E 's/.*"([^"]+)".*/\1/')
[ -z "$BUILD_VER" ] && { err "build.gradle.kts 找不到顶层 version"; exit 1; }

# notes：缺省取 CHANGELOG.md 首条标题（去掉 ## 与版本号前缀；如 ## Unreleased 则取整个标题文本）
if [ -z "$NOTES" ]; then
  NOTES=$(grep -m1 '^## ' CHANGELOG.md | sed -E 's/^## *//' 2>/dev/null)
fi

URL="https://github.com/$ASSET_REPO/releases/download/$TAG/$ASSET_NAME"
export RL_VERSION="$BUILD_VER" RL_URL="$URL" RL_SHA256="$SHA256" RL_NOTES="$NOTES"
NEW_SEGMENT=$(python3 -c "import json,os;print(json.dumps({'version':os.environ['RL_VERSION'],'url':os.environ['RL_URL'],'sha256':os.environ['RL_SHA256'],'notes':os.environ['RL_NOTES']}))")

echo "== [3/6] 生成将写入的 $PLATFORM 段 =="
echo "$NEW_SEGMENT"

if [ "$DRY_RUN" = "1" ]; then
  echo ""
  echo "== DRY-RUN：仅演示，不上传 =="
  echo "将执行："
  echo "  gh release upload $TAG --repo $REPO --clobber '$ASSET'"
  echo "  python3 读远端 latest.json → 只替换 $PLATFORM 段为："
  echo "    $NEW_SEGMENT"
  echo "  → 其他段（android/其他平台）原样保留 → 重新 gh release upload latest.json"
  echo ""
  warn "已打印待写入的 $PLATFORM 段，其余段原样保留。发版请去掉 --dry-run 执行。"
  exit 0
fi

# ---------- ③ 上传安装包资产 ----------
echo "== [4/6] 上传安装包资产（--clobber） =="
gh release upload "$TAG" --repo "$REPO" --clobber "$ASSET"
[ $? -ne 0 ] && { err "gh release upload 安装包失败"; exit 1; }
ok "已上传 $ASSET_NAME"

# ---------- ④ 读-改-写 latest.json ----------
echo "== [5/6] 读-改-写 latest.json（只替换 $PLATFORM 段） =="
TMPDIR=$(mktemp -d)
if ! timeout 15 gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$TMPDIR" 2>/dev/null; then
  timeout 15 curl -sL --max-time 10 -x http://127.0.0.1:7890 \
    "https://github.com/$REPO/releases/download/$TAG/latest.json" -o "$TMPDIR/latest.json" 2>/dev/null \
    || { err "latest.json 下载失败"; rm -rf "$TMPDIR"; exit 1; }
fi
[ -s "$TMPDIR/latest.json" ] || { err "latest.json 为空或下载失败"; rm -rf "$TMPDIR"; exit 1; }

python3 - "$PLATFORM" "$NEW_SEGMENT" "$TMPDIR/latest.json" <<'PY'
import json, sys
platform, newseg, path = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
data = json.load(open(path))
data[platform] = newseg          # 只替换本平台段，android/其他平台段原样保留
json.dump(data, open(path, 'w'), ensure_ascii=False, indent=2)
PY
[ $? -ne 0 ] && { err "latest.json 段替换失败"; rm -rf "$TMPDIR"; exit 1; }
ok "已把 $PLATFORM 段替换为 ${BUILD_VER}（sha256=${SHA256}），其他段原样保留"

gh release upload "$TAG" --repo "$REPO" --clobber "$TMPDIR/latest.json"
[ $? -ne 0 ] && { err "gh release upload latest.json 失败"; rm -rf "$TMPDIR"; exit 1; }
ok "latest.json 已重新上传"
rm -rf "$TMPDIR"

# ---------- ⑤ 发布后校验（防并发覆盖） ----------
echo "== [6/6] 发布后回读校验 =="
TMPDIR2=$(mktemp -d)
if ! timeout 15 gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$TMPDIR2" 2>/dev/null; then
  timeout 15 curl -sL --max-time 10 -x http://127.0.0.1:7890 \
    "https://github.com/$REPO/releases/download/$TAG/latest.json" -o "$TMPDIR2/latest.json" 2>/dev/null
fi
if [ -s "$TMPDIR2/latest.json" ]; then
  READBACK=$(python3 -c "import json;print(json.load(open('$TMPDIR2/latest.json')).get('$PLATFORM',{}).get('version',''))")
  READBACK_SHA=$(python3 -c "import json;print(json.load(open('$TMPDIR2/latest.json')).get('$PLATFORM',{}).get('sha256',''))")
  if [ "$READBACK" = "$BUILD_VER" ] && [ "$READBACK_SHA" = "$SHA256" ]; then
    ok "回读校验通过：远端 $PLATFORM version=$READBACK sha256=$READBACK_SHA 与本地一致"
  else
    err "回读校验失败：本地 version=$BUILD_VER sha256=${SHA256}，远端 $PLATFORM version=$READBACK sha256=$READBACK_SHA"
    err "发版被并发覆盖，请人工核查 latest.json 与 release 资产"
    rm -rf "$TMPDIR2"; exit 1
  fi
else
  warn "发布后 latest.json 回读失败，无法完成并发覆盖校验，请人工核查"
fi
rm -rf "$TMPDIR2"

# ---------- ⑥ hotfix 登记提示 ----------
echo ""
echo "== 发版完成 =="
ok "$PLATFORM $BUILD_VER 已发布（$ASSET_NAME / sha256=${SHA256}）"
echo "如本次为 hotfix 重发（版本未递增），请按既有流程登记 hotfix 记录，避免线上版本溯源混淆。"
