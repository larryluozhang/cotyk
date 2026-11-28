#!/usr/bin/env bash
# Windows 软件远程安装（免管理员，%LOCALAPPDATA% 方案）
# 原理：NSIS 安装包 /S 在远程 ssh 会话会挂死，必须 7z 解包后整目录拷贝。
# 用法：win_install_app.sh <HOST别名或IP> <Windows用户名> <本地安装目录或tar.gz> <显示名> [APP_DIR_NAME]
# 示例：win_install_app.sh 100.107.27.96 xinso /tmp/bambu-x "Bambu Studio" "Bambu Studio"
# 实测坑：Windows OpenSSH 的 scp 目标 /tmp 不可写，临时文件一律放 ~/Downloads；
#         ssh 远端命令含 `;` 时 cmd 会把分号拼进参数（如 -File 名），须拆成独立调用。
set -u

HOST="${1:?用法: win_install_app.sh <HOST> <USER> <本地目录或tar.gz> <显示名> [APP_DIR_NAME]}"
WINUSER="${2:?缺少 Windows 用户名}"
LOCAL_SRC="${3:?缺少本地安装目录或 tar.gz 路径}"
APP_NAME="${4:?缺少应用显示名}"
APP_DIR_NAME="${5:-$APP_NAME}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=5)
REMOTE_HOME="/c/Users/${WINUSER}"
REMOTE_INSTALL="${REMOTE_HOME}/AppData/Local/Programs/${APP_DIR_NAME}"
REMOTE_TGZ="Downloads/win_install_app.tar.gz"
REMOTE_PS1="Downloads/mk_shortcut.ps1"
LOCAL_TGZ="$(mktemp -t win_install_app.XXXXXX).tar.gz"
fail() { echo "FAIL: $*" >&2; exit 1; }

echo "[1/7] 连通性检查 ${HOST}"
ssh "${SSH_OPTS[@]}" "${WINUSER}@${HOST}" "echo ok" >/dev/null 2>&1 \
  || fail "无法 ssh ${WINUSER}@${HOST}（BatchMode），检查 tailnet/别名/密钥"

echo "[2/7] 准备本地 tar.gz"
if [ -d "${LOCAL_SRC}" ]; then
  tar czf "${LOCAL_TGZ}" -C "${LOCAL_SRC}" . || fail "本地打包 ${LOCAL_SRC} 失败（NSIS 必须先 7z x 解包成目录）"
elif [ -f "${LOCAL_SRC}" ] && [ "${LOCAL_SRC##*.}" = "gz" ]; then
  cp "${LOCAL_SRC}" "${LOCAL_TGZ}" || fail "复制 ${LOCAL_SRC} 失败"
else
  fail "LOCAL_SRC 必须是解包目录或 .tar.gz，收到：${LOCAL_SRC}"
fi
[ "$(stat -f%z "${LOCAL_TGZ}" 2>/dev/null || stat -c%s "${LOCAL_TGZ}")" -gt 1000000 ] \
  || fail "tar.gz 小于 1MB，疑似打包失败：${LOCAL_TGZ}"

echo "[3/7] scp 上传（可能数分钟）"
scp "${SSH_OPTS[@]}" "${LOCAL_TGZ}" "${WINUSER}@${HOST}:${REMOTE_TGZ}" \
  || fail "scp 上传失败，先查目标机 ${REMOTE_TGZ} 大小再决定是否重传（勿盲目重试）"

echo "[4/7] 目标机解压到 ${REMOTE_INSTALL}"
ssh "${SSH_OPTS[@]}" "${WINUSER}@${HOST}" \
  "mkdir -p '${REMOTE_INSTALL}' && tar xzf '${REMOTE_TGZ}' -C '${REMOTE_INSTALL}'" \
  || fail "目标机解压失败（Windows 10+ 自带 tar；目录含中文/空格需引号）"

echo "[5/7] 验证 exe 与 DLL"
ssh "${SSH_OPTS[@]}" "${WINUSER}@${HOST}" \
  "test -f '${REMOTE_INSTALL}/bambu-studio.exe' && test -f '${REMOTE_INSTALL}/BambuStudio.dll' && ls -l '${REMOTE_INSTALL}/bambu-studio.exe'" \
  || fail "安装目录缺 bambu-studio.exe 或 BambuStudio.dll，检查包内容"
# 非 bambu 系应用请按需调整上面两个校验文件名

echo "[6/7] 建桌面快捷方式（必须走 .ps1 文件，ssh 内联引号必碎）"
cat > "${LOCAL_TGZ%.tar.gz}.ps1" <<PS1
\$ws = New-Object -ComObject WScript.Shell
\$lnk = \$ws.CreateShortcut("\$env:USERPROFILE\\Desktop\\${APP_NAME}.lnk")
\$lnk.TargetPath = "\$env:LOCALAPPDATA\\Programs\\${APP_DIR_NAME}\\bambu-studio.exe"
\$lnk.Save()
PS1
scp "${SSH_OPTS[@]}" "${LOCAL_TGZ%.tar.gz}.ps1" "${WINUSER}@${HOST}:${REMOTE_PS1}" \
  || fail "scp .ps1 失败"
# 注意：powershell -File 执行与结果验证拆成两次 ssh，避免 cmd 把 `;` 拼进参数
ssh "${SSH_OPTS[@]}" "${WINUSER}@${HOST}" \
  "powershell -NoProfile -ExecutionPolicy Bypass -File C:/Users/${WINUSER}/${REMOTE_PS1}" \
  || fail "快捷方式创建失败"
ssh "${SSH_OPTS[@]}" "${WINUSER}@${HOST}" \
  "powershell -NoProfile -Command \"if (Test-Path \\\"\$env:USERPROFILE\\Desktop\\${APP_NAME}.lnk\\\") { echo SHORTCUT-OK } else { echo SHORTCUT-MISSING; exit 1 }\"" \
  || fail "桌面快捷方式不存在"

echo "[7/7] 清理两端临时文件"
rm -f "${LOCAL_TGZ}" "${LOCAL_TGZ%.tar.gz}.ps1"
ssh "${SSH_OPTS[@]}" "${WINUSER}@${HOST}" "rm -f '${REMOTE_TGZ}' '${REMOTE_PS1}'" \
  || fail "目标机临时文件清理失败（不影响安装结果，可手动删）"

echo "DONE: ${APP_NAME} 已装到 ${HOST}:${REMOTE_INSTALL}，桌面快捷方式 ${APP_NAME}.lnk"
echo "卸载 = 删除该安装目录 + .lnk，无注册表残留。"
