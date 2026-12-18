#!/bin/bash
# 版本号自动推导：不再手填版本号。收集所有"可能已领先"的版本来源，取最大值 +1。
#
# 为什么要扫多个来源（owner 2026-12-08 立）：
#   ① 远端 latest.json 是"已发布"真相，但工人发版后未必马上发布 → 不能只看它；
#   ② 远端 git（origin/main）是"已推送"真相，但工人只在本机 commit 未 push；
#   ③ 本机其他分支（candidate/*、bridge/*）是"工人已 bump 未合并"真相；
#   ④ 当前工作区文件是"我正在改"真相。
#   只看任何单一来源都会撞号：撞了之后 release-gate 拦下，或者更糟——gh --clobber 覆盖别人产物。
#
# 用法（仓库根目录）：
#   scripts/version-bump.sh              # 只推导并打印建议版本（不发版、不改文件）
#   scripts/version-bump.sh --apply      # 写入 build 文件（+ CHANGELOG 的 Unreleased 转正）
#   scripts/version-bump.sh --json       # 机器可读输出（供其它脚本消费）
#   scripts/version-bump.sh --skip-remote # 网络不可达时跳过远端 latest.json
#
# 退出码：0 成功；1 解析失败。
set -u

APPLY=0
JSON_OUT=0
SKIP_REMOTE=0
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;;
    --json) JSON_OUT=1 ;;
    --skip-remote) SKIP_REMOTE=1 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

REPO="larryluozhang/cotyk"
TAG="app-latest"

# ---------- 识别仓库与版本文件 ----------
if grep -q "com.android.application" app/build.gradle.kts 2>/dev/null; then
  PLATFORM="android"
  VER_FILE="app/build.gradle.kts"
elif grep -q "compose.desktop" build.gradle.kts 2>/dev/null; then
  PLATFORM="desktop"
  VER_FILE="build.gradle.kts"
else
  echo "❌ 无法识别仓库类型（既非 Android 也非 compose.desktop）" >&2
  exit 1
fi

# 从任意 build 文件文本里抽 (name, code)
# android: versionName="x.y.z" versionCode=N ; desktop: 顶层 version = "x.y.z"（无 code）
parse_name() {
  if [ "$PLATFORM" = "android" ]; then
    grep -m1 'versionName' | sed -E 's/.*"([^"]+)".*/\1/'
  else
    grep -m1 '^version = ' | sed -E 's/.*"([^"]+)".*/\1/'
  fi
}
parse_code() {
  if [ "$PLATFORM" = "android" ]; then
    grep -m1 'versionCode' | sed -E 's/.*= *([0-9]+).*/\1/'
  else
    echo ""
  fi
}

MAX_NAME=""
MAX_CODE=""
SRC_NAMES=""
ALL_NAMES=""

record() {  # record <name> <code> <source-label>
  local n="$1" c="$2" src="$3"
  [ -z "$n" ] && return
  ALL_NAMES="$ALL_NAMES
$n"
  if [ -n "$c" ]; then
    if [ -z "$MAX_CODE" ] || [ "$c" -gt "$MAX_CODE" ]; then MAX_CODE="$c"; fi
  fi
  SRC_NAMES="$SRC_NAMES
  $src: name=$n code=${c:-—}"
}

# ---------- 来源 1：当前工作区 ----------
CUR_NAME=$(cat "$VER_FILE" | parse_name)
CUR_CODE=$(cat "$VER_FILE" | parse_code)
record "$CUR_NAME" "$CUR_CODE" "工作区($VER_FILE)"

# ---------- 来源 2：本地分支 + origin 分支 ----------
# 只扫声明了版本文件的分支；bridge/* 是 worktree 工作分支，通常也带 bump，必须扫。
for ref in $(git for-each-ref --format='%(refname:short)' refs/heads refs/remotes 2>/dev/null | grep -v '^origin/HEAD$'); do
  blob=$(git show "$ref:$VER_FILE" 2>/dev/null) || continue
  n=$(printf '%s\n' "$blob" | parse_name)
  c=$(printf '%s\n' "$blob" | parse_code)
  record "$n" "$c" "$ref"
done

# ---------- 来源 3：远端 latest.json ----------
if [ "$SKIP_REMOTE" != "1" ]; then
  TMPDIR=$(mktemp -d)
  if timeout 15 gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$TMPDIR" 2>/dev/null \
     && [ -s "$TMPDIR/latest.json" ]; then
    :
  else
    timeout 15 curl -sL --max-time 10 -x http://127.0.0.1:7890 \
      "https://github.com/$REPO/releases/download/$TAG/latest.json" -o "$TMPDIR/latest.json" 2>/dev/null || true
  fi
  if [ -s "$TMPDIR/latest.json" ]; then
    if [ "$PLATFORM" = "android" ]; then
      R_NAME=$(python3 -c "import json;print(json.load(open('$TMPDIR/latest.json')).get('android',{}).get('version_name',''))" 2>/dev/null)
      R_CODE=$(python3 -c "import json;print(json.load(open('$TMPDIR/latest.json')).get('android',{}).get('version_code',''))" 2>/dev/null)
    else
      # 桌面端 macos / windows 两段取大者
      R_NAME=$(python3 -c "
import json
d=json.load(open('$TMPDIR/latest.json'))
print(max((d.get('macos',{}).get('version',''), d.get('windows',{}).get('version','')), key=lambda v:[int(x) for x in v.split('.') if x.isdigit()] or [0]))
" 2>/dev/null)
      R_CODE=""
    fi
    record "$R_NAME" "$R_CODE" "远端 latest.json"
  fi
  rm -rf "$TMPDIR"
else
  SRC_NAMES="$SRC_NAMES
  (远端 latest.json: 已跳过)"
fi

# ---------- 推导下一个版本 ----------
# 一次性取所有来源 versionName 的最大值（避免逐分支起 python3）
MAX_NAME=$(printf '%s\n' "$ALL_NAMES" | python3 -c '
import sys
from functools import reduce
def parts(v):
    v=(v or "").strip().removeprefix("v").split("+")[0].split("-")[0]
    return [int(x) for x in v.split(".") if x.isdigit()]
def gt(a,b):
    pa,pb=parts(a),parts(b); n=max(len(pa),len(pb))
    pa+=[0]*(n-len(pa)); pb+=[0]*(n-len(pb))
    return a if pa>=pb else b
vals=[l.strip() for l in sys.stdin if l.strip()]
print(reduce(gt, vals) if vals else "")
')
[ -z "$MAX_NAME" ] && { echo "❌ 推导失败：所有来源都读不到版本号" >&2; exit 1; }

NEXT_NAME=$(python3 - "$MAX_NAME" <<'PY'
import sys
v = sys.argv[1].strip().removeprefix("v")
core = v.split("+")[0].split("-")[0]
p = [int(x) for x in core.split(".") if x.isdigit()]
while len(p) < 3: p.append(0)
p[2] += 1
print(".".join(str(x) for x in p))
PY
)

if [ "$PLATFORM" = "android" ]; then
  # versionCode 与 versionName 独立：取所有来源 code 的最大值 +1
  # 远端 code 可能比本地所有分支都大（别人已发），故必须参与取 max
  NEXT_CODE=$(( ${MAX_CODE:-0} + 1 ))
else
  NEXT_CODE=""
fi

if [ "$JSON_OUT" = "1" ]; then
  python3 - "$PLATFORM" "$MAX_NAME" "${MAX_CODE:-}" "$NEXT_NAME" "${NEXT_CODE:-}" <<'PY'
import json, sys
platform, cur_name, cur_code, next_name, next_code = sys.argv[1:6]
print(json.dumps({
    "platform": platform,
    "current_max_version": cur_name,
    "current_max_code": int(cur_code) if cur_code else None,
    "next_version": next_name,
    "next_code": int(next_code) if next_code else None,
}, ensure_ascii=False))
PY
  exit 0
fi

echo "== $PLATFORM 版本来源（取最大值） =="
printf '%s\n' "$SRC_NAMES" | sed '/^$/d'
echo ""
echo "  当前最大: version=$MAX_NAME${MAX_CODE:+ code=$MAX_CODE}"
echo "  下一个  : version=$NEXT_NAME${NEXT_CODE:+ code=$NEXT_CODE}"
echo ""

if [ "$APPLY" != "1" ]; then
  echo "（只推导，未改文件。加 --apply 写入）"
  exit 0
fi

# ---------- 写入 ----------
if [ "$PLATFORM" = "android" ]; then
  python3 - "$VER_FILE" "$NEXT_CODE" "$NEXT_NAME" <<'PY'
import re, sys
path, code, name = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(path, encoding="utf-8").read()
s2 = re.sub(r'versionCode\s*=\s*\d+', f'versionCode = {code}', s, count=1)
s2 = re.sub(r'versionName\s*=\s*"[^"]+"', f'versionName = "{name}"', s2, count=1)
open(path, "w", encoding="utf-8").write(s2)
PY
  echo "✅ 已写入 $VER_FILE: versionCode=$NEXT_CODE versionName=$NEXT_NAME"
else
  python3 - "$VER_FILE" "$NEXT_NAME" <<'PY'
import re, sys
path, name = sys.argv[1], sys.argv[2]
s = open(path, encoding="utf-8").read()
s2 = re.sub(r'^version = "[^"]+"', f'version = "{name}"', s, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(s2)
PY
  echo "✅ 已写入 $VER_FILE: version=$NEXT_NAME"
fi

# ---------- CHANGELOG 的 Unreleased 转正 ----------
# pre-release.sh 要求 CHANGELOG 首条版本 == build 版本；这里顺手把 ## Unreleased 改名。
if [ -f CHANGELOG.md ] && grep -qE '^## *[Uu]nreleased' CHANGELOG.md; then
  TODAY=$(TZ=Asia/Shanghai date +%Y-%m-%d)
  python3 - "CHANGELOG.md" "$NEXT_NAME" "$TODAY" <<'PY'
import re, sys
path, ver, day = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(path, encoding="utf-8").read()
s2 = re.sub(r'^## *[Uu]nreleased.*$', f'## {ver} ({day})', s, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(s2)
PY
  echo "✅ 已把 CHANGELOG.md 的 Unreleased 转正为 $NEXT_NAME ($TODAY)"
fi
exit 0
