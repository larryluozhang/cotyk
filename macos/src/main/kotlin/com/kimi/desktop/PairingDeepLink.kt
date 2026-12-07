package com.kimi.desktop

import java.io.File
import java.util.concurrent.ConcurrentLinkedQueue

/**
 * ADR-DEVICE-ENROLLMENT-001：cotyk:// 深链接入。
 *
 * 入口三来源（全部汇到 [handler]，UI 自动填入配对框并触发兑换）：
 * 1. 启动参数：Windows 注册表/安装包把 cotyk:// 注册到本 exe，点击链接以 URL 为参数拉起进程；
 * 2. macOS Apple Event：Info.plist CFBundleURLTypes 注册后系统经 kAEGetURL 投递（Desktop.setOpenURIHandler）；
 * 3. 单实例转发：已有实例持锁时，新进程把深链写入 ~/.cotyk/pairing-deeplink.pending 后退出，
 *    主实例轮询消费（macOS 唤起走 Apple Event 不经 argv，此通道保证 Windows 双进程场景可用）。
 */
object PairingDeepLink {

    @Volatile
    var handler: ((String) -> Unit)? = null

    private val pending = ConcurrentLinkedQueue<String>()
    private val queueFile: File get() = File(System.getProperty("user.home"), ".cotyk/pairing-deeplink.pending")

    /** 从命令行参数提取配对深链（无则 null）。 */
    fun fromArgs(args: Array<String>): String? =
        args.firstOrNull { it.trim().lowercase().startsWith("${PairingEnrollment.DEEP_LINK_SCHEME}://") }?.trim()

    /** 安装期注册（应用内兜底）：macOS 经 Desktop API；Windows 写 HKCU（无需管理员）。
     *  失败静默——安装包（MSI/DMG）是主注册通道，这里只保证开发态可用。 */
    fun registerScheme() {
        val os = System.getProperty("os.name").lowercase()
        runCatching {
            when {
                os.contains("mac") -> {
                    // macOS：URL scheme 由 app bundle Info.plist 声明，运行时无需注册；
                    // 开发态（gradlew run）无 bundle，不处理。
                }
                os.contains("win") -> registerWindows()
                else -> registerLinux()
            }
        }.onFailure { AppLog.error("DEEPLINK", "注册 cotyk:// scheme 失败（安装包通道不受影响）", it) }
    }

    /** Windows：HKCU\Software\Classes\cotyk → URL Protocol + shell\open\command。 */
    private fun registerWindows() {
        val exe = ProcessHandle.current().info().command().orElse("")
        if (exe.isEmpty()) return
        val base = "HKCU\\Software\\Classes\\${PairingEnrollment.DEEP_LINK_SCHEME}"
        fun reg(vararg args: String) {
            val p = ProcessBuilder(listOf("reg", "add", *args, "/f")).redirectErrorStream(true).start()
            p.waitFor()
        }
        reg(base, "/ve", "/d", "URL:COTYK Pairing Protocol")
        reg(base, "/v", "URL Protocol", "/t", "REG_SZ", "/d", "")
        reg("$base\\shell\\open\\command", "/ve", "/d", "\"$exe\" \"%1\"")
        AppLog.log("DEEPLINK", "Windows cotyk:// scheme 已注册到 $exe")
    }

    private fun registerLinux() {
        // Linux 桌面（desktop file 通道）：开发态写 ~/.local/share/applications，尽力而为
        val exe = ProcessHandle.current().info().command().orElse("") ?: return
        if (exe.isEmpty()) return
        val apps = File(System.getProperty("user.home"), ".local/share/applications").apply { mkdirs() }
        File(apps, "cotyk-url-handler.desktop").writeText(
            """
            [Desktop Entry]
            Type=Application
            Name=COTYK Pairing Handler
            Exec=$exe %u
            NoDisplay=true
            MimeType=x-scheme-handler/${PairingEnrollment.DEEP_LINK_SCHEME};
            """.trimIndent() + "\n"
        )
        runCatching {
            ProcessBuilder("xdg-mime", "default", "cotyk-url-handler.desktop",
                "x-scheme-handler/${PairingEnrollment.DEEP_LINK_SCHEME}").start().waitFor()
        }
        AppLog.log("DEEPLINK", "Linux cotyk:// scheme 已注册（desktop file）")
    }

    /** 安装 macOS OpenURI 钩子（AWT Desktop API；非 mac 平台无此事件）。 */
    fun installAwtHandler() {
        runCatching {
            val desktop = java.awt.Desktop.getDesktop()
            if (desktop.isSupported(java.awt.Desktop.Action.APP_OPEN_URI)) {
                desktop.setOpenURIHandler { e ->
                    val uri = e.uri.toString()
                    AppLog.log("DEEPLINK", "收到系统深链：$uri")
                    dispatch(uri)
                }
                AppLog.log("DEEPLINK", "OpenURI handler 已安装")
            }
        }.onFailure { AppLog.error("DEEPLINK", "安装 OpenURI handler 失败", it) }
    }

    /** 统一派发：有 UI handler 直接给；否则入队等 UI 就绪。 */
    fun dispatch(url: String) {
        val parsed = PairingEnrollment.parseDeepLink(url)
        if (parsed == null) {
            AppLog.log("DEEPLINK", "非配对深链，忽略：$url")
            return
        }
        val h = handler
        if (h != null) h(url) else pending.add(url)
    }

    /** UI 就绪后调用：冲刷队列并接管后续深链。 */
    fun attach(h: (String) -> Unit) {
        handler = h
        while (true) {
            val url = pending.poll() ?: break
            h(url)
        }
    }

    /** 单实例转发：抢不到锁的进程把深链落盘，主实例轮询消费。 */
    fun forwardToRunningInstance(url: String) {
        runCatching {
            queueFile.parentFile.mkdirs()
            queueFile.appendText(url.trim() + "\n")
            AppLog.log("DEEPLINK", "已有实例在运行，深链已转发：$url")
        }.onFailure { AppLog.error("DEEPLINK", "深链转发失败", it) }
    }

    /** 主实例轮询：消费转发文件里的深链（每行一条）。 */
    fun drainForwarded(): List<String> {
        if (!queueFile.isFile) return emptyList()
        return runCatching {
            val lines = queueFile.readLines().map { it.trim() }.filter { it.isNotEmpty() }
            queueFile.delete()
            lines
        }.getOrElse { emptyList() }
    }
}
