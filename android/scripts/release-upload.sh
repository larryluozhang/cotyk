#!/bin/bash
# 安全发版上传：唯一被允许的发版入口。内含发版硬闸（release-gate.sh），禁止直接 gh release upload。
#
# 流程：
#   ① 调用 scripts/release-gate.sh（失败即中止）
#   ② 计算 APK sha256
#   ③ 上传 kimi-mobile.apk 和 cotyk-<versionName>.apk 到 GitHub release（gh release upload --clobber）
#   ④ 读-改-写 latest.json：只替换 android 段（macos/windows 段原样保留），重新上传
#   ⑤ 发布后校验：重新下载 latest.json，断言 android.version_code==本地 versionCode 且 sha256 匹配，否则退出 1
#   ⑥ 打印 hotfix 登记提示
#
# 用法（在仓库根执行）：
#   scripts/release-upload.sh <apk路径> [--notes "说明"]
#   scripts/release-upload.sh <apk路径> --dry-run   # 只跑 ①② 和打印将要执行的命令/将写入的 android 段，不上传
#
# 仓库：kimi-mobile-app（Android），release=larryluozhang/cotyk，tag=app-latest。
set -u

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT" || exit 1

REPO="larryluozhang/cotyk"
TAG="app-latest"

APK=""
DRY_RUN=0
NOTES=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --notes) NOTES="$2"; shift ;;
    -*) echo "❌ 未知参数：$1"; exit 1 ;;
    *) [ -z "$APK" ] && APK="$1" || { echo "❌ 多余位置参数：$1"; exit 1; } ;;
  esac
  shift
done

[ -z "$APK" ] && { echo "用法：$0 <apk路径> [--dry-run] [--notes \"说明\"]"; exit 1; }
[ -f "$APK" ] || { echo "❌ APK 不存在：$APK"; exit 1; }

# ---------- 本地版本 ----------
LOCAL_NAME=$(grep -m1 'versionName' app/build.gradle.kts | sed -E 's/.*"([^"]+)".*/\1/')
LOCAL_CODE=$(grep -m1 'versionCode' app/build.gradle.kts | sed -E 's/.*= *([0-9]+).*/\1/')
[ -z "$LOCAL_NAME" ] || [ -z "$LOCAL_CODE" ] && { echo "❌ 解析不到 versionName/versionCode"; exit 1; }

# ---------- ① 发版硬闸 ----------
echo "== ① 发版硬闸 release-gate.sh =="
if ! scripts/release-gate.sh; then
  echo "❌ 发版被硬闸拦截，中止。"
  exit 1
fi

# ---------- ② sha256 ----------
echo "== ② 计算 APK sha256 =="
SHA=$(shasum -a 256 "$APK" | awk '{print $1}')
echo "  sha256=$SHA"

# ---------- 上传文件名 ----------
APK_BASE="kimi-mobile.apk"
APK_NAMED="cotyk-$LOCAL_NAME.apk"

# ---------- ③ notes ----------
if [ -z "$NOTES" ]; then
  # 从 CHANGELOG.md 首条版本标题行后第一行提取
  NOTES=$(awk 'prev ~ /^## / && NF { print; exit } { prev=$0 }' CHANGELOG.md 2>/dev/null | sed -E 's/^[-•*] *//')
fi
[ -z "$NOTES" ] && NOTES="（无 notes，见 CHANGELOG）"

# ---------- ④ 组装 android 段（读-改-写） ----------
TMP_JSON="$(mktemp)"
if ! gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$(dirname "$TMP_JSON")" 2>/dev/null \
   && ! curl -sL -x http://127.0.0.1:7890 \
        "https://github.com/$REPO/releases/download/$TAG/latest.json" -o "$TMP_JSON" 2>/dev/null; then
  echo "❌ 拉取远端 latest.json 失败（gh/curl 均不可达），中止。"
  rm -f "$TMP_JSON"; exit 1
fi
# gh 成功时文件名为 latest.json 在 tmpdir；mv 到 TMP_JSON 统一路径
[ -f "$(dirname "$TMP_JSON")/latest.json" ] && mv "$(dirname "$TMP_JSON")/latest.json" "$TMP_JSON"

python3 - "$TMP_JSON" "$LOCAL_NAME" "$LOCAL_CODE" "$APK_BASE" "$SHA" "$NOTES" <<'PYEOF'
import json, sys
json_path, name, code, apk_base, sha, notes = sys.argv[1:7]
data = json.load(open(json_path))
data["android"] = {
    "version_name": name,
    "version_code": int(code),
    "url": f"https://github.com/larryluozhang/cotyk/releases/download/app-latest/{apk_base}",
    "sha256": sha,
    "notes": notes,
}
json.dump(data, open(json_path, "w"), ensure_ascii=False, indent=2)
print("  android 段已就绪：")
print(f"    version_name={name} version_code={code}")
print(f"    url=https://github.com/larryluozhang/cotyk/releases/download/app-latest/{apk_base}")
print(f"    sha256={sha}")
print(f"    notes={notes}")
print("  macos/windows 段原样保留 ✔")
PYEOF
[ $? -ne 0 ] && { echo "❌ 组装 latest.json 失败"; rm -f "$TMP_JSON"; exit 1; }

# ---------- dry-run：到此为止 ----------
if [ "$DRY_RUN" = "1" ]; then
  echo ""
  echo "== DRY-RUN（不上传）将要执行的命令 =="
  echo "  （暂存为规范资产名后上传：$APK_BASE / $APK_NAMED / latest.json）"
  echo "  gh release upload $TAG --repo $REPO <stage>/$APK_BASE --clobber"
  echo "  gh release upload $TAG --repo $REPO <stage>/$APK_NAMED --clobber"
  echo "  gh release upload $TAG --repo $REPO <stage>/latest.json --clobber"
  echo ""
  echo "== 将写入 latest.json 的完整 android 段（其余段不变） =="
  python3 -c "import json;print(json.dumps(json.load(open('$TMP_JSON'))['android'],ensure_ascii=False,indent=2))"
  rm -f "$TMP_JSON"
  echo "DRY-RUN 结束（未上传任何内容）"
  exit 0
fi

# ---------- ④ 上传 ----------
# gh 的 file#label 语法里资产名 = 路径 basename（# 后只是显示标签），
# 必须以目标资产名暂存文件再上传（首发实测 kimi-mobile.apk#path 报
# "stat kimi-mobile.apk: no such file"——# 前被当作路径）。
STAGE="$(mktemp -d)"
cp "$APK" "$STAGE/$APK_BASE"
cp "$APK" "$STAGE/$APK_NAMED"
cp "$TMP_JSON" "$STAGE/latest.json"

echo "== ③ 上传 APK =="
gh release upload "$TAG" --repo "$REPO" "$STAGE/$APK_BASE" --clobber || { echo "❌ 上传 $APK_BASE 失败"; rm -rf "$STAGE"; rm -f "$TMP_JSON"; exit 1; }
gh release upload "$TAG" --repo "$REPO" "$STAGE/$APK_NAMED" --clobber || { echo "❌ 上传 $APK_NAMED 失败"; rm -rf "$STAGE"; rm -f "$TMP_JSON"; exit 1; }

echo "== ④ 上传 latest.json（读-改-写，只动 android 段） =="
gh release upload "$TAG" --repo "$REPO" "$STAGE/latest.json" --clobber || { echo "❌ 上传 latest.json 失败"; rm -rf "$STAGE"; rm -f "$TMP_JSON"; exit 1; }
rm -rf "$STAGE"
rm -f "$TMP_JSON"

# ---------- ⑤ 发布后校验 ----------
echo "== ⑤ 发布后校验 =="
sleep 2
VERIFY="$(mktemp)"
if ! gh release download "$TAG" --repo "$REPO" -p latest.json --clobber -D "$(dirname "$VERIFY")" 2>/dev/null \
   && ! curl -sL -x http://127.0.0.1:7890 \
        "https://github.com/$REPO/releases/download/$TAG/latest.json" -o "$VERIFY" 2>/dev/null; then
  echo "❌ 校验下载失败，无法确认（请人工核查）"
  rm -f "$VERIFY"; exit 1
fi
[ -f "$(dirname "$VERIFY")/latest.json" ] && mv "$(dirname "$VERIFY")/latest.json" "$VERIFY"

VER_CODE=$(python3 -c "import json;print(json.load(open('$VERIFY'))['android']['version_code'])" 2>/dev/null)
VER_SHA=$(python3 -c "import json;print(json.load(open('$VERIFY'))['android']['sha256'])" 2>/dev/null)
rm -f "$VERIFY"

if [ "$VER_CODE" != "$LOCAL_CODE" ] || [ "$VER_SHA" != "$SHA" ]; then
  echo "❌ 校验失败：发布后远端 android.version_code=$VER_CODE sha256=$VER_SHA"
  echo "   期望 version_code=$LOCAL_CODE sha256=$SHA"
  echo "   ⚠️  发版被并发覆盖，请立即人工核查！"
  exit 1
fi
echo "✅ 校验通过：远端 android.version_code=$VER_CODE sha256 匹配"

# ---------- ⑥ hotfix 登记提示 ----------
echo ""
echo "== ⑥ 完成 =="
echo "已发布：$APK_BASE / ${APK_NAMED}（versionName=$LOCAL_NAME versionCode=${LOCAL_CODE}）"
echo "线上最新: https://github.com/$REPO/releases/tag/$TAG"
echo "提示：若本版是 hotfix，请按惯例在 CHANGELOG.md 顶部登记，并确保 build.gradle.kts/CHANGELOG 已随提交入库。"
exit 0
