package com.kimi.desktop

import java.awt.Color as AwtColor
import java.awt.EventQueue
import java.awt.Image as AwtImage
import java.awt.SystemTray
import java.awt.TrayIcon
import java.awt.image.BufferedImage
import java.util.Collections
import javax.imageio.ImageIO

/**
 * 待审批/待回答的系统级通知（Layer 3）：
 * - 发现新 pending 时经 java.awt.SystemTray TrayIcon.displayMessage 弹系统通知（macOS/Windows 均可用；
 *   SystemTray 不支持时记日志并静默跳过）；
 * - macOS 额外通过反射调 com.apple.eawt.Application 弹跳 Dock 图标（requestUserAttention）
 *   与设置 Dock 角标数字（setDockIconBadge）；Windows 无该类，Class.forName 失败静默跳过；
 * - 按 id 去重（内存集合）：同一 pending 只通知一次；id 消失后从集合驱逐，再次出现会重新通知。
 *
 * 数据源两条：聊天页 5s 审批/问答轮询（onChatPending，含工具摘要）与侧边栏会话列表刷新
 * （onSessionList，仅会话级 pending_interaction）。两路 key 前缀不同；列表刷新通知时若该会话
 * 已有聊天轮询发来的通知，跳过避免重复。
 */
object PendingNotifier {

    private val notified = Collections.synchronizedSet(LinkedHashSet<String>())
    private var trayChecked = false
    private var trayIcon: TrayIcon? = null

    /** 聊天页 5s 轮询结果：对新出现的审批/问题发系统通知；本会话已消失的 id 从去重集合驱逐 */
    fun onChatPending(
        sessionKey: String,
        sessionTitle: String,
        approvals: List<Api.ApprovalItem>,
        questions: List<Api.PendingQuestion>
    ) {
        val prefix = "chat:$sessionKey:"
        val current = HashSet<String>()
        for (a in approvals) {
            val key = prefix + "a:" + a.id
            current.add(key)
            if (notified.add(key)) {
                val summary = a.summary.ifEmpty { listOf(a.toolName, a.action).filter { it.isNotEmpty() }.joinToString(" ") }
                notify(title = "需要审批", message = if (summary.isEmpty()) sessionTitle else "$sessionTitle：$summary")
            }
        }
        for (q in questions) {
            val key = prefix + "q:" + q.id
            current.add(key)
            if (notified.add(key)) {
                val first = q.questions.firstOrNull()?.question ?: ""
                notify(title = "待回答", message = if (first.isEmpty()) sessionTitle else "$sessionTitle：$first")
            }
        }
        notified.removeAll { it.startsWith(prefix) && it !in current }
    }

    /** 侧边栏会话列表刷新：对 pending_interaction != none 的会话发系统通知；从列表消失的驱逐 */
    fun onSessionList(sessions: List<SessionItem>) {
        val current = HashSet<String>()
        for (s in sessions) {
            if (s.pendingInteraction == "none") continue
            val key = "list:${s.consoleKey}:${s.pendingInteraction}"
            current.add(key)
            if (notified.add(key)) {
                // 该会话的 pending 若已被聊天轮询通知过（chat: 前缀 key 仍在），不再重复通知
                if (notified.any { it != key && it.startsWith("chat:${s.consoleKey}:") }) continue
                val title = if (s.pendingInteraction == "approval") "需要审批" else "待回答"
                notify(title = title, message = s.title)
            }
        }
        notified.removeAll { it.startsWith("list:") && it !in current }
    }

    fun onOwnerInbox(items: List<InboxItem>) {
        if (items.isEmpty()) return
        val first = items.first()
        val suffix = if (items.size > 1) "（另有 ${items.size - 1} 项）" else ""
        notify(title = "Owner Inbox · ${first.group.label}", message = first.displayTitle + suffix)
    }

    private fun notify(title: String, message: String) {
        AppLog.log("NOTIFY", "$title: ${message.take(80)}")
        EventQueue.invokeLater {
            try {
                trayIcon()?.displayMessage(title, message, TrayIcon.MessageType.INFO)
            } catch (e: Throwable) {
                AppLog.error("NOTIFY", "系统通知失败", e)
            }
            bounceDockIcon()
        }
    }

    /** 托盘图标懒创建（仅首次通知时）；SystemTray 不支持则记日志并跳过（后续不再重试） */
    private fun trayIcon(): TrayIcon? {
        if (trayChecked) return trayIcon
        trayChecked = true
        try {
            if (!SystemTray.isSupported()) {
                AppLog.log("NOTIFY", "SystemTray 不支持，跳过系统托盘通知")
                return null
            }
            val icon = TrayIcon(loadTrayImage(), "COTYK")
            icon.isImageAutoSize = true
            SystemTray.getSystemTray().add(icon)
            trayIcon = icon
        } catch (e: Throwable) {
            AppLog.error("NOTIFY", "创建托盘图标失败，系统通知将静默跳过", e)
        }
        return trayIcon
    }

    private fun loadTrayImage(): AwtImage {
        try {
            val url = javaClass.getResource("/icon.png")
            if (url != null) return ImageIO.read(url)
        } catch (e: Throwable) {
            AppLog.error("NOTIFY", "加载托盘图标资源失败，用占位图", e)
        }
        val img = BufferedImage(16, 16, BufferedImage.TYPE_INT_ARGB)
        val g = img.createGraphics()
        g.color = AwtColor(0xE65100)
        g.fillOval(0, 0, 16, 16)
        g.dispose()
        return img
    }

    /** macOS Dock 弹跳：反射调 com.apple.eawt.Application.requestUserAttention(true)；非 macOS 静默跳过 */
    private fun bounceDockIcon() {
        try {
            val cls = Class.forName("com.apple.eawt.Application")
            val app = cls.getMethod("getApplication").invoke(null)
            cls.getMethod("requestUserAttention", Boolean::class.javaPrimitiveType!!).invoke(app, true)
        } catch (e: Throwable) {
            // 非 macOS（Windows 无 com.apple.eawt）或运行时不支持：静默
        }
    }

    /** macOS Dock 角标数字（0 时清除）；非 macOS 静默跳过。由 pending 计数变化处调用 */
    fun updateDockBadge(count: Int) {
        EventQueue.invokeLater {
            try {
                val cls = Class.forName("com.apple.eawt.Application")
                val app = cls.getMethod("getApplication").invoke(null)
                val badge: String? = if (count > 0) count.toString() else null
                cls.getMethod("setDockIconBadge", String::class.java).invoke(app, *arrayOf<Any?>(badge))
            } catch (e: Throwable) {
                // 非 macOS：静默
            }
        }
    }
}
