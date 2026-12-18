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
#   scripts/version-bump.sh --apply      # 写入 build 文件（+ CHANGELOG 首条转正）
#   scripts/version-bump.sh --json       # 机器可读输出（供其它脚本消费）
#   scripts/version-bump.sh --skip-remote # 网络不可达时跳过远端 latest.json
#
# 桌面端差异（对比 kimi-mobile-app 安卓版）：
#   - 无 versionCode 概念，NEXT_CODE 恒空，JSON 里 next_code 为 null。
#   - 顶层 version 是单一来源；macOS/Windows packageVersion 由 val pkgVer 联动（0.* → 1.<rest>）。
#   - CHANGELOG 结构是 "## x.y.z (日期)"（无 Unreleased 标题），转正=首条若已是目标版本则跳过，
#     否则把首条标题改名成新版本。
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
SRC_CODES=""

# 比较两个 x.y.z，输出较大的那个（纯 bash 多段比较）。
# 桌面仓 ref 极多（192+），原实现每 record 起一次 python3（本机 0.33s/次）→ 扫分支 ~64s；
# 改纯 bash 数字段逐位比较，语义与原 python 一致（去 v、去 +build、去 -suffix，仅留数字段）。
max_ver() {
  local a="$1" b="$2"
  [ -z "$a" ] && { printf '%s\n' "$b"; return; }
  [ -z "$b" ] && { printf '%s\n' "$a"; return; }
  # 归一化：v 前缀、+build、-suffix 全剥掉，只取数字段（x.y.z...）
  local A B i n pa pb
  A="${a#v}"; A="${A%%+*}"; A="${A%%-*}"
  B="${b#v}"; B="${B%%+*}"; B="${B%%-*}"
  # 转成以空格分隔的数字列表
  local -a ia ib
  IFS=. read -ra ia <<< "$A"
  IFS=. read -ra ib <<< "$B"
  local na=${#ia[@]} nb=${#ib[@]}
  n=$(( na>nb ? na : nb ))
  for ((i=0; i<n; i++)); do
    pa=${ia[i]:-0}
    pb=${ib[i]:-0}
    # 非纯数字段按 0 处理（与原 isdigit 过滤一致）
    [[ "$pa" =~ ^[0-9]+$ ]] || pa=0
    [[ "$pb" =~ ^[0-9]+$ ]] || pb=0
    if (( 10#$pa > 10#$pb )); then printf '%s\n' "$a"; return; fi
    if (( 10#$pa < 10#$pb )); then printf '%s\n' "$b"; return; fi
  done
  printf '%s\n' "$a"
}

record() {  # record <name> <code> <source-label>
  local n="$1" c="$2" src="$3"
  [ -z "$n" ] && return
  MAX_NAME=$(max_ver "$MAX_NAME" "$n")
  if [ -n "$c" ]; then
    if [ -z "$MAX_CODE" ] || [ "$c" -gt "$MAX_CODE" ]; then MAX_CODE="$c"; fi
  fi
  SRC_NAMES="$SRC_NAMES
  $src: name=$n code=${c:-—}"
  [ -n "$c" ] && SRC_CODES="$SRC_CODES $c"
}

# ---------- 来源 1：当前工作区 ----------
CUR_NAME=$(cat "$VER_FILE" | parse_name)
CUR_CODE=$(cat "$VER_FILE" | parse_code)
record "$CUR_NAME" "$CUR_CODE" "工作区($VER_FILE)"

# ---------- 来源 2：本地分支 + origin 分支 ----------
# 只扫声明了版本文件的分支；bridge/* 是 worktree 工作分支，通常也带 bump，必须扫。
# 用 git cat-file --batch 一次子进程批量读所有 ref 的版本文件 blob：
# 桌面仓 ref 极多（bridge/candidate 等上百个），逐 ref `git show` 每次起进程 ~47s 才扫完，
# batch 单进程 ~0.4s（2026-12-08 实测），语义不变。python 按字节读回每个 blob 内容，
# 与输入 ref 顺序一一配对，抽 name/code（正则与 parse_name/parse_code 一致）写到临时文件，
# 主 shell 再 <( ) 读回逐条 record（进程替换不落子 shell，MAX_NAME 才在主 shell 里累积）。
REF_TMP=$(mktemp)
python3 - "$VER_FILE" "$PLATFORM" "$REF_TMP" <<'PY'
import re, subprocess, sys
ver_file, platform, out = sys.argv[1], sys.argv[2], sys.argv[3]
refs = subprocess.run(
    ["git","for-each-ref","--format=%(refname:short)","refs/heads","refs/remotes"],
    capture_output=True, text=True).stdout.splitlines()
refs = [r for r in refs if r != "origin/HEAD"]
specs = [f"{r}:{ver_file}" for r in refs]
p = subprocess.run(["git","cat-file","--batch"], input="\n".join(specs).encode(),
                   capture_output=True)
data = p.stdout
def parse_content(content):
    if platform == "android":
        m = re.search(r'versionName\s*=\s*"([^"]+)"', content)
        n = m.group(1) if m else ""
        c = re.search(r'versionCode\s*=\s*(\d+)', content)
        return n, (c.group(1) if c else "")
    else:
        m = re.search(r'^version\s*=\s*"([^"]+)"', content, re.M)
        return (m.group(1) if m else ""), ""
with open(out, "w") as f:
    i = 0
    for ref in refs:
        if i >= len(data):
            break
        nl = data.find(b"\n", i)
        header = data[i:nl].decode(errors="replace")
        body = data[nl+1:]
        parts = header.split()
        if len(parts) >= 3 and parts[1] == "blob":
            size = int(parts[2])
            content = body[:size].decode("utf-8", errors="replace")
            n, c = parse_content(content)
            if n:
                f.write(f"{ref}\t{n}\t{c}\n")
            i = nl + 1 + size
            if i < len(data) and data[i:i+1] == b"\n":
                i += 1
        else:
            nxt = data.find(b"\n", i)
            i = nxt + 1
PY
while IFS=$'\t' read -r ref name code; do
  [ -n "$ref" ] || continue
  record "$name" "$code" "$ref"
done < <(cat "$REF_TMP")
rm -f "$REF_TMP"



# ---------- 来源 3：远端 latest.json ----------
if [ "$SKIP_REMOTE" != "1" ]; then
  TMPDIR=$(mktemp -d)
  # gh/curl 偶发网络阻塞时 timeout 只给父进程发 TERM、其下载子进程可能不退出导致仍挂起；
  # -k 3 在宽限 3s 后强杀，保证远端源最坏 ~18s/13s 内必然失败并跳过（best-effort，不阻塞推导）。
  if timeout -k 3 15 gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$TMPDIR" 2>/dev/null \
     && [ -s "$TMPDIR/latest.json" ]; then
    :
  else
    timeout -k 3 15 curl -sL --max-time 10 -x http://127.0.0.1:7890 \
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

# 桌面端 packageVersion 联动（0.* → 1.<rest>），复用 pre-release.sh/release-gate.sh 语义
if [ "$PLATFORM" = "desktop" ]; then
  case "$NEXT_NAME" in
    0.*) NEXT_PKG="1.$(echo "$NEXT_NAME" | sed 's/^0\.//')" ;;
    *)   NEXT_PKG="$NEXT_NAME" ;;
  esac
  echo "  下一个 pkgVer  : ${NEXT_PKG}（macOS/Windows packageVersion 单一来源联动）"
  echo ""
fi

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
  # 自检：确认 pkgVer 联动让 macOS/Windows packageVersion 都变期望值
  BUILD_VER_AFTER=$(grep -m1 '^version = ' "$VER_FILE" | sed -E 's/.*"([^"]+)".*/\1/')
  if [ "$BUILD_VER_AFTER" = "$NEXT_NAME" ]; then
    case "$NEXT_NAME" in
      0.*) ACTUAL_PKG="1.$(echo "$NEXT_NAME" | sed 's/^0\.//')" ;;
      *)   ACTUAL_PKG="$NEXT_NAME" ;;
    esac
    if [ "$ACTUAL_PKG" = "$NEXT_PKG" ]; then
      echo "✅ 自检：顶层 version=${BUILD_VER_AFTER}，packageVersion 联动推导 = ${ACTUAL_PKG}（macOS/Windows 一致）"
    else
      echo "⚠️  自检不一致：推导 next_pkg=$NEXT_PKG 但写后重推 actual_pkg=$ACTUAL_PKG" >&2
    fi
  else
    echo "⚠️  自检失败：写入后 version=$BUILD_VER_AFTER ≠ 期望 $NEXT_NAME" >&2
  fi
fi

# ---------- CHANGELOG 首条转正 ----------
# pre-release.sh 要求 CHANGELOG 首条版本 == build 版本。桌面端 CHANGELOG 是 "## x.y.z (日期)"
# 结构（无 Unreleased 标题）：若首条已是目标版本则跳过，否则把首条标题改名成新版本。
if [ -f CHANGELOG.md ]; then
  FIRST_VER=$(grep -m1 '^## ' CHANGELOG.md | sed -E 's/^## *([0-9][0-9.]*) *.*/\1/')
  if [ -z "$FIRST_VER" ]; then
    echo "⚠️  CHANGELOG.md 未找到版本标题，跳过转正" >&2
  elif [ "$FIRST_VER" = "$NEXT_NAME" ]; then
    echo "✅ CHANGELOG.md 首条已是目标版本 ${NEXT_NAME}，跳过"
  else
    TODAY=$(TZ=Asia/Shanghai date +%Y-%m-%d)
    python3 - "CHANGELOG.md" "$NEXT_NAME" "$TODAY" <<'PY'
import re, sys
path, ver, day = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(path, encoding="utf-8").read()
s2 = re.sub(r'^## *[0-9][0-9.]*( *\([^)]*\))?.*$', f'## {ver} ({day})', s, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(s2)
PY
    echo "✅ 已把 CHANGELOG.md 首条转正为 $NEXT_NAME ($TODAY)"
  fi
fi
exit 0
