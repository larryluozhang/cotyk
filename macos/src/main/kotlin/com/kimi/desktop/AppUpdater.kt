package com.kimi.desktop

import javax.swing.SwingUtilities
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.ProxySelector
import java.net.URI
import java.net.URL
import java.nio.charset.Charset
import java.security.MessageDigest
import kotlin.system.exitProcess

/**
 * 应用内自更新：从 GitHub Releases 固定地址拉 latest.json（按操作系统选 macos/windows 节点），
 * 版本比 AppVersion.CURRENT 新 → 下载安装包（SHA-256 校验）后接力重装：
 * macOS 下载 DMG 退出并脚本替换 .app；Windows 下载 MSI 生成 install-and-relaunch.bat，
 * app 退出后由 bat 接力 msiexec /passive 安装并重新拉起（文件锁下进程内无法自替换）。
 */
object AppUpdater {
    private const val MANIFEST_URL =
        "https://github.com/larryluozhang/cotyk/releases/download/app-latest/latest.json"
    private const val BUNDLE_ID = "com.kimi.desktop"
    private const val LEGACY_INSTALLED_APP = "/Applications/Kimi Mobile.app"
    private const val AUTO_CHECK_INTERVAL_MS = 24L * 3600 * 1000

    /** GitHub 直连超时/失败时的镜像回退（按序尝试）；下载完整性由 SHA-256 校验保证，不信任镜像内容 */
    private val MIRROR_PREFIXES = listOf("https://ghfast.top/", "https://gh-proxy.com/")

    val isWindows: Boolean = System.getProperty("os.name").startsWith("Windows")

    /**
     * 下载代理分类器（本类是全局唯一受系统代理影响的出口：JVM 默认 ProxySelector 会把
     * LAN/tailnet 下载也塞给 ClashX 类系统代理劫持，Connection refused 实证）。
     * 私域目标（loopback / RFC1918 / link-local / CGNAT 100.64.0.0/10 / .local / MagicDNS
     * *.ts.net）一律 Proxy.NO_PROXY 直连；公网（github 等）走默认 ProxySelector，保留
     * 系统代理可用性。无法解析的 host 按公网处理（不扩大直连面）。
     *
     * 部署注记：本分类器落地后，COTYK.cfg 的 nonProxyHosts JVM 临时参数可撤（①落地后
     * 由代码接管，不再需要启动参数兜底）。
     */
    fun proxyFor(url: String): Proxy {
        val host = try {
            URI(url).host?.lowercase()
        } catch (e: Exception) {
            null
        } ?: return defaultProxy(url)
        if (isPrivateHost(host)) return Proxy.NO_PROXY
        return defaultProxy(url)
    }

    private fun defaultProxy(url: String): Proxy = runCatching {
        ProxySelector.getDefault()?.select(URI(url))?.firstOrNull()
    }.getOrNull() ?: Proxy.NO_PROXY

    /** 私域 host 判定：loopback / RFC1918 / link-local / CGNAT / .local / MagicDNS / 单标签内网名 */
    internal fun isPrivateHost(host: String): Boolean {
        if (host == "localhost" || host.endsWith(".local") || host.endsWith(".ts.net")) return true
        // IPv6 loopback / ULA / link-local（URI.host 对 v6 返回不带方括号或带方括号取决于写法，统一剥掉）
        val h = host.removePrefix("[").removeSuffix("]")
        if (h == "::1" || h.equals("0:0:0:0:0:0:0:1", ignoreCase = true)) return true
        if (h.startsWith("fe80:", ignoreCase = true) || h.startsWith("fc", ignoreCase = true) || h.startsWith("fd", ignoreCase = true)) return true
        val parts = h.split('.')
        if (parts.size != 4) {
            // 单标签主机名（如 http://deck:9300 内网短名）视为私域
            return !h.contains('.') && h.isNotEmpty()
        }
        val octets = parts.map { it.toIntOrNull() ?: return false }
        if (octets.any { it !in 0..255 }) return false
        val (a, b) = octets
        return when {
            a == 127 -> true                    // loopback 127.0.0.0/8
            a == 10 -> true                     // RFC1918 10.0.0.0/8
            a == 172 && b in 16..31 -> true     // RFC1918 172.16.0.0/12
            a == 192 && b == 168 -> true        // RFC1918 192.168.0.0/16
            a == 169 && b == 254 -> true        // link-local 169.254.0.0/16
            a == 100 && b in 64..127 -> true    // CGNAT 100.64.0.0/10（Tailscale tailnet）
            else -> false
        }
    }

    /** latest.json 中本机对应的节点名 */
    private val manifestNode = if (isWindows) "windows" else "macos"

    /** 下载临时文件扩展名：Windows 为 MSI（接力 bat 按扩展名识别安装方式），macOS 为 DMG */
    internal fun packageExtension(windows: Boolean): String = if (windows) ".msi" else ".dmg"

    data class UpdateInfo(
        val version: String,
        val url: String,
        val sha256: String,
        val notes: String
    )

    sealed class CheckResult {
        data class Update(val info: UpdateInfo) : CheckResult()
        object None : CheckResult() // 已是最新
        data class Error(val message: String) : CheckResult()
    }

    /** 点分版本号逐段数值比较（1.0.9 < 1.0.22，字符串比较会出错）；缺段按 0，非数字段按 0 */
    fun compareVersions(a: String, b: String): Int {
        val pa = a.trim().removePrefix("v").split('.')
        val pb = b.trim().removePrefix("v").split('.')
        for (i in 0 until maxOf(pa.size, pb.size)) {
            val x = pa.getOrNull(i)?.toIntOrNull() ?: 0
            val y = pb.getOrNull(i)?.toIntOrNull() ?: 0
            if (x != y) return x.compareTo(y)
        }
        return 0
    }

    fun isNewer(remote: String, current: String): Boolean = compareVersions(remote, current) > 0

    /** 后台线程拉 latest.json；回调统一投 EDT 派发（调用方在回调里写 Compose 状态是安全的） */
    fun checkLatest(cb: (CheckResult) -> Unit) {
        Thread({
            val result = try {
                AppLog.log("UPDATE", "检查更新 $MANIFEST_URL (当前 ${AppVersion.CURRENT})")
                val body = httpGet(MANIFEST_URL, connectTimeoutMs = 15_000, readTimeoutMs = 15_000)
                val node = JSONObject(body).optJSONObject(manifestNode)
                if (node == null) {
                    CheckResult.Error("更新清单缺少 $manifestNode 节点")
                } else {
                    val info = UpdateInfo(
                        version = node.optString("version"),
                        url = node.optString("url"),
                        sha256 = node.optString("sha256"),
                        notes = node.optString("notes")
                    )
                    if (info.version.isEmpty() || info.url.isEmpty()) {
                        CheckResult.Error("更新清单字段不完整")
                    } else if (isNewer(info.version, AppVersion.CURRENT)) {
                        AppLog.log("UPDATE", "发现新版本 ${info.version}")
                        CheckResult.Update(info)
                    } else {
                        AppLog.log("UPDATE", "已是最新（远端 ${info.version}）")
                        CheckResult.None
                    }
                }
            } catch (e: Exception) {
                AppLog.error("UPDATE", "检查更新失败", e)
                CheckResult.Error("检查更新失败：${e.message ?: e.javaClass.simpleName}")
            }
            dispatch { cb(result) }
        }, "kimi-update-check").apply { isDaemon = true }.start()
    }

    /** 后台线程回调统一投到 EDT：Compose 状态只在该线程读写。
     *  曾用 Snapshot.withMutableSnapshot 在后台直接提交，apply 失效通知 invokeAndWait 跳回 AWT，
     *  与 EDT 上的状态写互等（死锁）或抢快照（SnapshotApplyConflict / "Reading a state that was
     *  created after the snapshot was taken"），2026-12-27 崩窗实证。 */
    private fun dispatch(block: () -> Unit) = SwingUtilities.invokeLater(block)

    /** 启动时自动检查：距上次检查满 24h 才发起；失败/无更新均静默，仅发现新版本时回调 */
    fun autoCheckOnLaunch(onUpdate: (UpdateInfo) -> Unit) {
        val now = System.currentTimeMillis()
        if (now - Prefs.lastUpdateCheckMs() < AUTO_CHECK_INTERVAL_MS) return
        Prefs.setLastUpdateCheckMs(now)
        checkLatest { r ->
            if (r is CheckResult.Update) onUpdate(r.info)
        }
    }

    /**
     * 下载安装包（Windows=MSI，macOS=DMG）到临时文件并校验 SHA-256（边下边算）；
     * progressCb(已下载字节, 总字节[-1 未知])。校验失败删除临时文件并走 errCb。
     */
    fun download(
        url: String,
        sha256: String,
        progressCb: (downloaded: Long, total: Long) -> Unit,
        doneCb: (File) -> Unit,
        errCb: (String) -> Unit
    ) {
        Thread({
            val tmp = File.createTempFile("kimi-update-", packageExtension(isWindows))
            try {
                AppLog.log("UPDATE", "开始下载 $url -> ${tmp.absolutePath}")
                var total = -1L
                val digest = MessageDigest.getInstance("SHA-256")
                download@ for (candidate in candidateUrls(url)) {
                    try {
                        val conn = URL(candidate).openConnection(proxyFor(candidate)) as HttpURLConnection
                        conn.connectTimeout = 15_000
                        conn.readTimeout = 60_000
                        total = conn.contentLengthLong
                        digest.reset()
                        conn.inputStream.use { ins ->
                            FileOutputStream(tmp).use { out ->
                                val buf = ByteArray(64 * 1024)
                                var downloaded = 0L
                                var lastReported = 0L
                                while (true) {
                                    val n = ins.read(buf)
                                    if (n < 0) break
                                    out.write(buf, 0, n)
                                    digest.update(buf, 0, n)
                                    downloaded += n
                                    if (downloaded - lastReported >= 256 * 1024) { // 约 0.25MB 报一次，避免刷屏
                                        lastReported = downloaded
                                        dispatch { progressCb(downloaded, total) }
                                    }
                                }
                                dispatch { progressCb(downloaded, total) }
                            }
                        }
                        AppLog.log("UPDATE", "下载通道 $candidate 成功")
                        break@download
                    } catch (e: Exception) {
                        AppLog.log("UPDATE", "下载通道 $candidate 失败（${e.message ?: e.javaClass.simpleName}），尝试下一通道")
                        tmp.delete()
                    }
                }
                val actual = digest.digest().joinToString("") { "%02x".format(it) }
                if (sha256.isNotEmpty() && !actual.equals(sha256.trim(), ignoreCase = true)) {
                    tmp.delete()
                    AppLog.log("UPDATE", "SHA-256 校验失败：期望 $sha256 实际 $actual")
                    dispatch { errCb("安装包校验失败（SHA-256 不匹配），已删除") }
                } else {
                    AppLog.log("UPDATE", "下载完成并校验通过：${tmp.absolutePath} (${total / 1024 / 1024}MB)")
                    dispatch { doneCb(tmp) }
                }
            } catch (e: Exception) {
                tmp.delete()
                AppLog.error("UPDATE", "下载失败", e)
                dispatch { errCb("下载失败：${e.message ?: e.javaClass.simpleName}") }
            }
        }, "kimi-update-download").apply { isDaemon = true }.start()
    }

    // ---- Windows：接力式静默更新（owner 2026-11-29 定稿） ----

    /** bat 双引号字面量：cmd 元字符 % ! " 一律拒绝（防环境变量展开/延迟展开/引号闭合注入） */
    internal fun batQuote(raw: String): String {
        require(!raw.contains('%') && !raw.contains('!') && !raw.contains('"')) {
            "bat 路径含不安全字符（% ! \"）：$raw"
        }
        return "\"" + raw + "\""
    }

    /** bat 中等待本进程退出的轮询行：tasklist 按 PID 轮询（无外部依赖，退出前 2s 间隔） */
    internal fun windowsWaitLine(pid: Long): String =
        "tasklist /FI \"PID eq $pid\" /NH | findstr /C:\" $pid \" >nul && (timeout /t 2 /nobreak >nul & goto :wait)"

    /**
     * 生成 Windows 接力更新 bat（%TEMP% 唯一名）：
     * 等 COTYK 进程退出 → msiexec /i <pkg> /passive /norestart → 重新启动 COTYK.exe。
     * msiexec 非零（含取消 UAC）走失败分支：不动旧安装（MSI 升级本身可回滚），只记录日志。
     * 日志追加到 ~/.kimi-mobile/app.log（AppLog 同一文件，可溯）。
     *
     * 脚本正文必须纯 ASCII：cmd 按系统代码页（中文 Windows 为 GBK）逐行解析批处理，
     * UTF-8 中文的多字节序列可能吞掉紧跟的 ASCII 字符破坏引号/括号配对。路径里的
     * 非 ASCII（中文用户名）由 [windowsBatCharset] 落盘解决。
     */
    internal fun buildWindowsInstallBat(
        msiFile: File,
        pid: Long,
        appExe: File,
        logFile: File,
        waitLine: String = windowsWaitLine(pid)
    ): String {
        return """
        @echo off
        setlocal
        rem COTYK relay silent update: the app exits, this script installs the MSI and relaunches
        set "LOG=${batQuote(logFile.absolutePath)}"
        call :log "== relay update start pkg=${msiFile.absolutePath} pid=$pid =="
        :wait
        $waitLine
        call :log "process $pid exited, installing"
        msiexec /i ${batQuote(msiFile.absolutePath)} /passive /norestart
        if errorlevel 1 (
          call :log "msiexec failed (non-zero exit code), previous install kept untouched"
          goto :eof
        )
        call :log "msiexec done, relaunching COTYK"
        start "" ${batQuote(appExe.absolutePath)}
        call :log "== relay update done =="
        goto :eof
        :log
        echo %DATE% %TIME% [update-bat] %~1 >> %LOG%
        goto :eof
        """.trimIndent().replace("\n", "\r\n") // cmd 对 LF 行尾的 goto 标签解析不可靠，必须 CRLF
    }

    /**
     * bat 落盘编码：cmd 按系统代码页解析批处理，中文 Windows 用户目录（%TEMP% 在
     * C:\Users\<中文名> 下）按 UTF-8 写会乱码，msiexec 找不到包。取 JVM 平台编码
     * （sun.jnu.encoding，中文 Windows = GBK）；取不到或非 Windows 回落 UTF-8。
     */
    internal fun windowsBatCharset(): Charset {
        val name = System.getProperty("sun.jnu.encoding")
        val platform = name?.takeIf { runCatching { Charset.isSupported(it) }.getOrDefault(false) }
        return if (isWindows && platform != null) Charset.forName(platform) else Charsets.UTF_8
    }

    /**
     * Windows 分支：MSI 已下载校验 → 生成接力 bat → 启动 bat（脱离本进程）→ 本进程立即退出。
     * bat 落 %TEMP% 唯一名；UAC 仅在写 Program Files 时由 msiexec /passive 弹一次（免交互）。
     */
    fun installWindowsAndRelaunch(msiFile: File) {
        val pid = ProcessHandle.current().pid()
        val exe = ProcessHandle.current().info().command().map { File(it) }.orElse(null)
        if (exe == null || !exe.isFile) {
            AppLog.log("UPDATE", "无法定位当前 COTYK.exe 路径，退回手动安装：${msiFile.absolutePath}")
            runCatching { java.awt.Desktop.getDesktop().open(msiFile) }
            return
        }
        val logFile = File(System.getProperty("user.home"), ".kimi-mobile/app.log")
        val bat = File(System.getProperty("java.io.tmpdir"), "cotyk-update-${pid}-${System.currentTimeMillis()}.bat")
        bat.writeText(buildWindowsInstallBat(msiFile, pid, exe, logFile), windowsBatCharset())
        AppLog.log("UPDATE", "启动接力更新脚本 ${bat.absolutePath}（MSI=${msiFile.absolutePath}），本进程 $pid 即将退出")
        ProcessBuilder("cmd", "/c", "start", "/min", "\"COTYK Update\"", bat.absolutePath).start()
        exitProcess(0)
    }

    /** 统一入口：macOS 走 DMG 脚本重装；Windows 走 MSI 接力 bat（下载方按平台产出对应扩展名）。 */
    fun installAndRelaunch(pkgFile: File) {
        if (isWindows) installWindowsAndRelaunch(pkgFile) else installMacAndRelaunch(pkgFile)
    }

    /** POSIX 单引号字面量转义（' → '\''），路径含空格/双引号/$ 均不展开 */
    internal fun shQuote(raw: String): String = "'" + raw.replace("'", "'\\''") + "'"

    /**
     * 生成 macOS 安装脚本：
     * - 目标路径取 DMG 内实际 .app 包名（不再写死旧名 Kimi Mobile.app）；
     * - 先把新包完整拷进 /Applications 下的独立暂存目录（干净目录，杜绝往旧 Contents/app 合并残留旧 jar），
     *   校验 Info.plist 后再把旧包 mv 到暂存目录备份、新包 mv 就位；任一步失败回滚旧包，旧包不裸删；
     * - 成功后清理备份与旧名残留（/Applications/Kimi Mobile.app），用 open 完整路径重新拉起。
     */
    internal fun buildMacInstallScript(
        dmgFile: File,
        pid: Long,
        legacyAppPath: String = LEGACY_INSTALLED_APP
    ): String {
        val dmgQ = shQuote(dmgFile.absolutePath)
        val legacyQ = shQuote(legacyAppPath)
        val dlgDmg = dmgFile.absolutePath.replace("\\", "\\\\").replace("\"", "\\\"")
        return """
            |#!/bin/bash
            |exec >> "${'$'}HOME/.kimi-mobile/update.log" 2>&1
            |echo "== ${'$'}(date) 开始安装 ${dmgFile.absolutePath} =="
            |MNT=""
            |STAGE_DIR=""
            |cleanup_mount() {
            |  if [ -n "${'$'}MNT" ] && [ -d "${'$'}MNT" ]; then
            |    hdiutil detach "${'$'}MNT" -quiet || hdiutil detach "${'$'}MNT" -force -quiet
            |    rm -rf "${'$'}MNT"
            |    MNT=""
            |  fi
            |}
            |fail() {
            |  echo "== ${'$'}(date) 安装失败：${'$'}1 =="
            |  cleanup_mount
            |  [ -n "${'$'}STAGE_DIR" ] && [ -d "${'$'}STAGE_DIR" ] && rm -rf "${'$'}STAGE_DIR"
            |  osascript -e "display dialog \"COTYK 更新失败：${'$'}1\\n安装包已保留在：$dlgDmg\" buttons {\"确定\"} default button 1" >/dev/null 2>&1
            |  exit 1
            |}
            |while kill -0 $pid 2>/dev/null; do sleep 0.5; done
            |MNT="${'$'}(mktemp -d /tmp/kimi-update-mount.XXXXXX)" || fail "创建挂载点失败"
            |hdiutil attach -nobrowse -mountpoint "${'$'}MNT" $dmgQ || fail "挂载 DMG 失败"
            |SRC_APP="${'$'}(find "${'$'}MNT" -maxdepth 1 -name '*.app' -print -quit)"
            |[ -n "${'$'}SRC_APP" ] || fail "DMG 内未找到 .app"
            |APP_NAME="${'$'}(basename "${'$'}SRC_APP")"
            |TARGET_APP="/Applications/${'$'}APP_NAME"
            |STAGE_DIR="${'$'}(mktemp -d /Applications/.cotyk-stage.XXXXXX)" || fail "无法在 /Applications 创建暂存目录（权限不足？）"
            |NEW_APP="${'$'}STAGE_DIR/${'$'}APP_NAME"
            |cp -R "${'$'}SRC_APP" "${'$'}NEW_APP" || fail "拷贝新版本失败（权限不足？）"
            |[ -f "${'$'}NEW_APP/Contents/Info.plist" ] || fail "新版本包结构不完整"
            |cleanup_mount
            |BACKUP_APP=""
            |if [ -e "${'$'}TARGET_APP" ]; then
            |  BACKUP_APP="${'$'}STAGE_DIR/.previous.app"
            |  mv "${'$'}TARGET_APP" "${'$'}BACKUP_APP" || fail "移出旧版本失败（权限不足？）"
            |fi
            |if ! mv "${'$'}NEW_APP" "${'$'}TARGET_APP"; then
            |  [ -n "${'$'}BACKUP_APP" ] && mv "${'$'}BACKUP_APP" "${'$'}TARGET_APP"
            |  fail "替换应用失败（已回滚旧版本）"
            |fi
            |rm -rf "${'$'}STAGE_DIR"
            |LEGACY_APP=$legacyQ
            |if [ "${'$'}LEGACY_APP" != "${'$'}TARGET_APP" ] && [ -d "${'$'}LEGACY_APP" ]; then
            |  rm -rf "${'$'}LEGACY_APP"
            |fi
            |rm -f $dmgQ
            |open "${'$'}TARGET_APP" || open -b $BUNDLE_ID || fail "重装后启动失败，请手动打开 ${'$'}TARGET_APP"
            |echo "== ${'$'}(date) 安装完成 target=${'$'}TARGET_APP =="
            |
        """.trimMargin()
    }

    /**
     * 写临时 bash 脚本并脱离本进程启动：等本进程退出 → 挂载 DMG → 暂存拷贝并原子替换 /Applications/<DMG包名>.app →
     * 卸载 → 重新打开；随后本进程立即退出。脚本输出落 ~/.kimi-mobile/update.log 便于排查。
     * 任一步失败：弹系统对话框告知并保留 DMG 与旧安装包。
     */
    fun installMacAndRelaunch(dmgFile: File) {
        val pid = ProcessHandle.current().pid()
        val script = File.createTempFile("kimi-update-install-", ".sh")
        script.writeText(buildMacInstallScript(dmgFile, pid))
        script.setExecutable(true)
        AppLog.log("UPDATE", "启动安装脚本 ${script.absolutePath}，本进程 $pid 即将退出")
        ProcessBuilder("/bin/bash", script.absolutePath).start()
        exitProcess(0)
    }

    private fun httpGet(url: String, connectTimeoutMs: Int, readTimeoutMs: Int): String {
        var lastError: Exception? = null
        for (candidate in candidateUrls(url)) {
            try {
                val conn = URL(candidate).openConnection(proxyFor(candidate)) as HttpURLConnection
                conn.connectTimeout = connectTimeoutMs
                conn.readTimeout = readTimeoutMs
                try {
                    val code = conn.responseCode
                    if (code !in 200..299) throw java.io.IOException("HTTP $code")
                    return conn.inputStream.use { it.readBytes().toString(Charsets.UTF_8) }
                } finally {
                    conn.disconnect()
                }
            } catch (e: Exception) {
                lastError = e
                AppLog.log("UPDATE", "通道 $candidate 失败（${e.message ?: e.javaClass.simpleName}），尝试下一通道")
            }
        }
        throw lastError ?: java.io.IOException("所有下载通道均失败")
    }

    /** 直连优先，超时/失败逐个回退镜像（GitHub 直连在部分网络下握手 10s+，常压过默认超时） */
    private fun candidateUrls(url: String): List<String> =
        listOf(url) + MIRROR_PREFIXES.map { it + url }
}
