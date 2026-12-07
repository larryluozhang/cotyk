package com.kimi.desktop

import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Window
import androidx.compose.ui.window.application
import androidx.compose.ui.window.rememberWindowState
import java.io.File
import java.io.RandomAccessFile
import java.nio.channels.FileLock
import kotlinx.coroutines.delay

private var appLock: FileLock? = null

/** 单实例守护：~/.kimi-mobile/app.lock 文件锁。抢不到 → 已有实例在跑，
 *  唤起它（macOS activate 切到前台）并退出本进程。锁随进程退出自动释放。 */
private fun acquireSingleInstanceOrExit(): Boolean {
    return try {
        val lockFile = File(System.getProperty("user.home"), ".kimi-mobile/app.lock")
        lockFile.parentFile.mkdirs()
        val channel = RandomAccessFile(lockFile, "rw").channel
        val lock = channel.tryLock()
        if (lock == null) {
            AppLog.log("APP", "检测到已有实例在运行，唤起并退出本进程")
            // cotyk:// 深链：新进程把配对链接转发给已运行实例（Windows 点链接拉起第二进程场景）
            PairingDeepLink.fromArgs(argsSnapshot)?.let { PairingDeepLink.forwardToRunningInstance(it) }
            runCatching {
                Runtime.getRuntime().exec(
                    arrayOf("osascript", "-e", "tell application id \"com.kimi.desktop\" to activate")
                )
            }
            false
        } else {
            appLock = lock
            Runtime.getRuntime().addShutdownHook(Thread {
                runCatching { appLock?.release() }
            })
            true
        }
    } catch (e: Exception) {
        AppLog.error("APP", "单实例锁异常（放行启动，避免锁故障挡死 app）", e)
        true
    }
}

private var argsSnapshot: Array<String> = emptyArray()

fun main(args: Array<String>) {
    argsSnapshot = args
    AppLog.installCrashHandler()
    AppLog.log("APP", "启动 java=${System.getProperty("java.version")} vendor=${System.getProperty("java.vendor")} args=${args.toList()}")
    // cotyk:// 配对深链：注册 scheme（开发态兜底，安装包为主通道）+ 安装 macOS OpenURI 钩子；
    // 启动参数携带的深链先入队，UI 就绪后由 attach 冲刷进设置页
    PairingDeepLink.registerScheme()
    PairingDeepLink.installAwtHandler()
    PairingDeepLink.fromArgs(args)?.let { PairingDeepLink.dispatch(it) }
    if (args.contains("--e2e")) {
        val idle = args.firstOrNull { it.startsWith("--e2e-idle=") }
            ?.substringAfter('=')?.toIntOrNull() ?: 0
        E2e.run(idle) // 无窗口链路自检，跑完即退出
    }
    if (args.contains("--e2e-profile")) {
        E2e.runProfileTest() // 会话模式档自检（/tmp 新会话），跑完即退出
    }
    // 正常启动才抢单实例锁（e2e 自检可能与应用并行跑）
    if (!acquireSingleInstanceOrExit()) return
    application {
        val state = remember {
            // 桥归一迁移：先探测旧 Native 档案（设置页已按读过滤隐藏），再执行落盘清理，
            // 二者缺一：先清理则探测不到；只探测不清理则每次启动都弹
            val hadLegacyNative = Prefs.hasLegacyNativeProfile()
            val cleanedLegacyNative = Prefs.removeLegacyNativeProfiles()
            // direct 档案缺 url 时 serverUrl fail-fast：启动日志不崩，诊断交门控状态机 failed 态展示
            val bootServer = runCatching { Prefs.serverUrl() }.getOrElse { "<${it.message}>" }
            AppLog.log("APP", "AppState init: profiles=${Prefs.profiles().size} server=$bootServer tokenLen=${Prefs.token().length} model=${Prefs.model()}")
            AppState().also {
                if (hadLegacyNative) {
                    it.bridgeUnifiedNotice = true
                    AppLog.log("APP", "检测到旧 Native kimi-code 配置，已自动清理（cleaned=$cleanedLegacyNative），弹出一次性迁移提示")
                }
            }
        }
        val icon = painterResource("icon.png")

        // 启动自动检查更新（24h 一次；失败/无更新静默，发现新版本在主界面弹框）
        LaunchedEffect(Unit) {
            AppUpdater.autoCheckOnLaunch { info -> state.pendingUpdate = info }
        }

        // cotyk:// 配对深链 → 设置页配对框自动填入并触发兑换（含转发文件轮询）
        LaunchedEffect(Unit) {
            PairingDeepLink.attach { url ->
                AppLog.log("DEEPLINK", "深链进入 UI：$url")
                state.pendingPairingDeepLink = url
                state.settingsOpen = true
            }
            while (true) {
                for (url in PairingDeepLink.drainForwarded()) {
                    AppLog.log("DEEPLINK", "转发深链进入 UI：$url")
                    state.pendingPairingDeepLink = url
                    state.settingsOpen = true
                }
                delay(1_000)
            }
        }

    Window(
        onCloseRequest = {
            state.stopWs()
            exitApplication()
        },
        // 有待审批/待回答时窗口标题加前缀提醒（pendingAttentionCount 归零自动恢复）
        title = if (state.pendingAttentionCount > 0) "🔔 COTYK" else "COTYK",
        icon = icon,
        state = rememberWindowState(width = 1080.dp, height = 720.dp)
    ) {
        KimiTheme {
            when (state.screen) {
                Screen.Gate -> GateScreen(state)
                Screen.Main, Screen.Inbox, Screen.Ideas, Screen.Plans -> MainScreen(state)
            }
            state.pendingUpdate?.let { info ->
                UpdateDialog(info, onDismiss = { state.pendingUpdate = null })
            }
        }
    }

    if (state.settingsOpen) {
        Window(
            onCloseRequest = {
                state.settingsOpen = false
                state.authError = null
            },
            title = "设置 - COTYK",
            icon = icon,
            state = rememberWindowState(width = 900.dp, height = 760.dp)
        ) {
            KimiTheme {
                SettingsScreen(state)
            }
        }
    }
}
}
