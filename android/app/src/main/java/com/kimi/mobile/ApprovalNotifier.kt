package com.kimi.mobile

import android.Manifest
import android.app.Activity
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat

/** 审批/问答系统通知（渠道 approvals，HIGH 重要性，声音+震动，由渠道默认行为决定）。
 *  由会话列表刷新与聊天页审批/问答轮询驱动，仅在 app 运行期间送达（无后台服务）。
 *  去重：内存集合按 "会话 key|kind|id" 记录已通知项；id 消失即从集合移除，再次出现会重新通知。
 *  Android 13+ 的 POST_NOTIFICATIONS 只在首次要发通知时申请一次，被拒绝后静默不再打扰。 */
object ApprovalNotifier {

    private const val CHANNEL_ID = "approvals"
    private const val REQ_POST_NOTIFICATIONS = 43

    /** 已通知 key："notificationSessionId|approval|id" / "notificationSessionId|question|id" */
    private val notified = HashSet<String>()
    @Volatile private var permissionAsked = false

    /** 同步某会话当前待审批/待回答的 id 列表：新出现的 id 发系统通知，消失的 id 从去重集合移除。
     *  可在任意线程调用；权限申请切主线程。聚合列表传 profileId，避免跨主机会话 id 冲突并正确路由通知。 */
    fun sync(
        context: Context,
        sessionId: String,
        sessionTitle: String,
        approvalIds: List<String>,
        questionIds: List<String>,
        profileId: String = ""
    ) {
        // AND-RT-03：有待审批/待回答 → 前台服务通知切"需介入"（无服务在跑时为 no-op）
        ConversationForegroundService.setNeedInput(sessionId, approvalIds.isNotEmpty() || questionIds.isNotEmpty())
        val notificationSessionId = if (profileId.isEmpty()) sessionId else "$profileId:$sessionId"
        val fresh = ArrayList<Pair<String, String>>() // (kind, id)，本轮新出现
        synchronized(notified) {
            val current = HashSet<String>()
            approvalIds.forEach { current.add("$notificationSessionId|approval|$it") }
            questionIds.forEach { current.add("$notificationSessionId|question|$it") }
            // 本会话已消失的 id 移出集合：再次出现时重新通知
            notified.removeAll { it.startsWith("$notificationSessionId|") && !current.contains(it) }
            approvalIds.forEach {
                if (notified.add("$notificationSessionId|approval|$it")) fresh.add("approval" to it)
            }
            questionIds.forEach {
                if (notified.add("$notificationSessionId|question|$it")) fresh.add("question" to it)
            }
        }
        if (fresh.isEmpty()) return

        ensureChannel(context.applicationContext)

        // Android 13+ 运行时权限：首次发通知时申请一次；未授权（含被拒绝）静默跳过
        if (Build.VERSION.SDK_INT >= 33 &&
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            if (context is Activity && !permissionAsked) {
                permissionAsked = true
                context.runOnUiThread {
                    context.requestPermissions(
                        arrayOf(Manifest.permission.POST_NOTIFICATIONS),
                        REQ_POST_NOTIFICATIONS
                    )
                }
            }
            return
        }

        val appContext = context.applicationContext
        val nm = NotificationManagerCompat.from(appContext)
        for ((kind, id) in fresh) {
            val intent = Intent(appContext, ChatActivity::class.java).apply {
                putExtra(ChatActivity.EXTRA_SESSION_ID, sessionId)
                putExtra(ChatActivity.EXTRA_SESSION_TITLE, sessionTitle)
                putExtra(ChatActivity.EXTRA_PROFILE_ID, profileId)
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
            }
            val pendingIntent = PendingIntent.getActivity(
                appContext, (notificationSessionId + id).hashCode(), intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            val notification = NotificationCompat.Builder(appContext, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_launcher_foreground)
                .setContentTitle((if (kind == "approval") "需要审批：" else "待回答：") + sessionTitle)
                .setContentText(if (kind == "approval") "有工具调用等待你的审批" else "agent 正在等待你的回答")
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setAutoCancel(true)
                .setContentIntent(pendingIntent)
                .build()
            try {
                nm.notify("$notificationSessionId|$kind|$id".hashCode(), notification)
            } catch (e: SecurityException) {
                // 权限在检查后又被撤回：静默忽略
            }
        }
    }

    private fun ensureChannel(context: Context) {
        if (Build.VERSION.SDK_INT >= 26) {
            val channel = NotificationChannel(
                CHANNEL_ID, "审批与问答", NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "会话中的工具审批与问答请求"
                enableVibration(true)
            }
            context.getSystemService(NotificationManager::class.java)?.createNotificationChannel(channel)
        }
    }
}
