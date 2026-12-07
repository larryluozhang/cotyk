package com.kimi.mobile

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.util.Log
import android.widget.Toast
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import java.util.concurrent.ConcurrentHashMap

/**
 * 对话前台服务（AND-RT-03）：turn 进行期间提升进程优先级，保住 ConnectionManager 持有的连接。
 *
 * 关键认知（评审定案）：FGS 只提升进程优先级，不等于 Doze 豁免，不承诺永不断线；
 * 断线由 ConnectionManager 自动重连 + 持久化 last_applied_seq（SeqStore）恢复；
 * 桥的重放（AND-RT-01）未就绪时，补齐由 ChatActivity 的 busy 轮询 / HTTP 对账兜底。
 *
 * 连接协同：本服务持有活动会话的 ACTIVE_TURN 订阅租约。ConnectionManager 是应用级单例、
 * 同一会话同一 Channel 挂多个监听者，因此本服务与 ChatActivity 共享同一条连接（非各建一条）。
 * ChatActivity.onDestroy 释放自己的租约后，被本服务租约持有的连接继续存活。
 *
 * 通知语义：仅在状态变化时更新——执行中 / 需介入 / 已完成 / 连接异常。
 * 所有活动会话空闲 45s 后自动停止（先释放租约，连接交回 ConnectionManager 宽限期管理）。
 *
 * 停止/恢复语义：通知上的"停止实时连接"只释放租约并停服务，不取消 Agent turn。
 * START_NOT_STICKY：进程被回收不重建、不重复启动任务；恢复时 ConnectionManager
 * 按 SeqStore 持久化 seq 上报 after_seq 请求补齐（旧桥忽略该字段，降级为轮询对账）。
 *
 * 政策合规：按 dataSync 类型设计，Android 14+ 受 6h/24h 系统限额，[onTimeout] 优雅收场
 * （释放租约 + 提示），不指望无限运行；不使用 systemExempted 类型。
 */
class ConversationForegroundService : Service() {

    companion object {
        private const val TAG = "FgSvc"
        private const val CHANNEL_ID = "conversation_live"
        private const val NOTIFICATION_ID = 47
        /** 全部会话空闲后延迟自动停止（45s，落在 30-60s 要求区间） */
        private const val IDLE_STOP_DELAY_MS = 45_000L
        /** 启动后短暂探测：会话已降级（subscribe_v2 探测失败）则停服务，走轮询兜底 */
        private const val DEGRADED_PROBE_DELAY_MS = 5_000L

        const val ACTION_STOP_LIVE = "com.kimi.mobile.action.STOP_LIVE_CONNECTION"
        const val EXTRA_SESSION_ID = "session_id"
        const val EXTRA_SESSION_TITLE = "session_title"

        /** turn 启动即调用：幂等，重复 ensure 只刷新会话标题 */
        fun ensure(context: Context, sessionId: String, title: String?) {
            val intent = Intent(context, ConversationForegroundService::class.java)
                .putExtra(EXTRA_SESSION_ID, sessionId)
                .putExtra(EXTRA_SESSION_TITLE, title ?: sessionId)
            ContextCompat.startForegroundService(context, intent)
        }

        /** 审批/问答到达：通知切"需介入"（ApprovalNotifier.sync 统一转发，仅状态变化时更新） */
        fun setNeedInput(sessionId: String, needInput: Boolean) {
            val svc = runningService ?: return
            svc.sessionStates[sessionId]?.needInput = needInput
            svc.handler.post { svc.onSessionEvent(sessionId) }
        }

        /** AND-RT-06B：降级短轮询的前置条件之一——FGS 存活（turn 进行中才值得息屏轮询） */
        fun isRunning(): Boolean = runningService != null

        private class SessionState {
            @Volatile var busy = false
            @Volatile var needInput = false
            @Volatile var connLost = false
        }

        @Volatile private var runningService: ConversationForegroundService? = null
    }

    private class Lease(val serverUrl: String, val sessionId: String, val sub: ConnectionManager.Subscription)

    private val leases = ConcurrentHashMap<String, Lease>()
    private val sessionStates = ConcurrentHashMap<String, SessionState>()
    private val sessionTitles = ConcurrentHashMap<String, String>()
    private val handler = Handler(Looper.getMainLooper())
    private var idleStopTask: Runnable? = null
    private var degradedProbeTask: Runnable? = null
    @Volatile private var lastNotifState: String? = null

    // ---------- 生命周期 ----------

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        runningService = this
        ensureChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP_LIVE) {
            // 用户停止实时连接 ≠ 取消 Agent turn：只放租约停服务，turn 继续在服务端跑
            stopLive("用户停止实时连接")
            return START_NOT_STICKY
        }
        val sessionId = intent?.getStringExtra(EXTRA_SESSION_ID)
        if (sessionId.isNullOrEmpty()) {
            if (leases.isEmpty()) stopLive("无活动会话")
            return START_NOT_STICKY
        }
        val title = intent.getStringExtra(EXTRA_SESSION_TITLE) ?: sessionId
        sessionTitles[sessionId] = title

        if (!leases.containsKey(sessionId)) {
            KpiRecorder.onFgStart(sessionId) // AND-RT-06：电池基线——FGS 起计
            val state = SessionState()
            sessionStates[sessionId] = state
            val serverUrl = Prefs.serverUrl(this)
            val sub = ConnectionManager.get(this).subscribe(
                serverUrl, Prefs.token(this), sessionId,
                ConnectionManager.Mode.ACTIVE_TURN,
                object : WsClient.Listener by ServiceListenerBase {
                    override fun onOpen() {
                        state.connLost = false
                        onSessionEvent(sessionId)
                    }

                    override fun onWorkChanged(busy: Boolean) {
                        state.busy = busy
                        if (busy) state.connLost = false
                        onSessionEvent(sessionId)
                    }

                    override fun onClosed() {
                        // 断线由 ConnectionManager 自动重连；通知提示，恢复后自动切回
                        if (!state.connLost) {
                            state.connLost = true
                            onSessionEvent(sessionId)
                        }
                    }

                    override fun onAuthError() {
                        stopLive("Token 失效")
                    }
                }
            )
            leases[sessionId] = Lease(serverUrl, sessionId, sub)
            Log.i(TAG, "FGS lease acquired session=$sessionId")
            if (degradedProbeTask == null) {
                val probe = Runnable {
                    degradedProbeTask = null
                    val cm = ConnectionManager.get(this)
                    val degraded = leases.keys.any { cm.isSessionDegraded(serverUrl, it) }
                    if (degraded && sessionStates.values.none { it.busy }) {
                        Log.i(TAG, "session degraded → 停服务，轮询兜底")
                        stopLive("会话已降级")
                    }
                }
                degradedProbeTask = probe
                handler.postDelayed(probe, DEGRADED_PROBE_DELAY_MS)
            }
        }
        idleStopTask?.let { handler.removeCallbacks(it) }
        idleStopTask = null
        startInForeground()
        updateNotification()
        return START_NOT_STICKY
    }

    /** Android 14+ dataSync 限额（6h/24h）到期：优雅收场，不重建任务、不指望无限运行 */
    override fun onTimeout(startId: Int) {
        Log.w(TAG, "FGS dataSync timeout → 优雅停止，后续靠 seq 补齐/轮询对账")
        Toast.makeText(this, "后台实时已到系统时长上限，回复将自动对账补齐", Toast.LENGTH_LONG).show()
        stopLive("系统超时")
    }

    override fun onDestroy() {
        // AND-RT-06：电池基线——FGS 停计（含用户停止/空闲自停/系统超时所有路径）
        for (sid in leases.keys) KpiRecorder.onFgStop(sid)
        runningService = null
        idleStopTask?.let { handler.removeCallbacks(it) }
        idleStopTask = null
        degradedProbeTask?.let { handler.removeCallbacks(it) }
        degradedProbeTask = null
        super.onDestroy()
    }

    // ---------- 状态与通知 ----------

    private fun onSessionEvent(sessionId: String) {
        idleStopTask?.let { handler.removeCallbacks(it) }
        idleStopTask = null
        updateNotification()
        scheduleIdleStopIfAllIdle()
    }

    private fun scheduleIdleStopIfAllIdle() {
        if (sessionStates.values.any { it.busy || it.needInput } || leases.isEmpty()) return
        if (idleStopTask != null) return
        val task = Runnable {
            idleStopTask = null
            stopLive("全部会话空闲 ${IDLE_STOP_DELAY_MS / 1000}s")
        }
        idleStopTask = task
        handler.postDelayed(task, IDLE_STOP_DELAY_MS)
    }

    /** 仅在整体状态变化时更新通知（执行中 / 需介入 / 已完成 / 连接异常） */
    private fun updateNotification() {
        val states = sessionStates.values
        val state = when {
            states.any { it.needInput } -> "need_input"
            states.any { it.connLost } -> "conn_lost"
            states.any { it.busy } -> "running"
            states.isNotEmpty() -> "done"
            else -> "gone"
        }
        if (state == lastNotifState) return
        lastNotifState = state
        val text = when (state) {
            "need_input" -> "需要你处理（审批/回答）·${firstTitle()}"
            "conn_lost" -> "连接异常，自动重连中·${firstTitle()}"
            "running" -> "Agent 执行中·${firstTitle()}"
            "done" -> "执行完成·${firstTitle()}"
            else -> "实时连接保持中·${firstTitle()}"
        }
        getSystemService(NotificationManager::class.java).notify(NOTIFICATION_ID, buildNotification(text))
    }

    private fun firstTitle(): String =
        sessionStates.keys.firstOrNull()?.let { sessionTitles[it] ?: it.takeLast(12) } ?: ""

    private fun startInForeground() {
        val notification = buildNotification("Agent 执行中·${firstTitle()}")
        if (Build.VERSION.SDK_INT >= 29) {
            ServiceCompat.startForeground(
                this, NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun buildNotification(text: String): Notification {
        val sessionId = sessionStates.keys.firstOrNull() ?: ""
        val openIntent = PendingIntent.getActivity(
            this, 0,
            Intent(this, ChatActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra(ChatActivity.EXTRA_SESSION_ID, sessionId)
                .putExtra(ChatActivity.EXTRA_SESSION_TITLE, firstTitle()),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val stopIntent = PendingIntent.getService(
            this, 1,
            Intent(this, ConversationForegroundService::class.java).setAction(ACTION_STOP_LIVE),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("实时连接")
            .setContentText(text)
            .setContentIntent(openIntent)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .addAction(0, "停止实时连接", stopIntent)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    private fun ensureChannel() {
        val nm = getSystemService(NotificationManager::class.java)
        if (nm.getNotificationChannel(CHANNEL_ID) == null) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "对话实时连接", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "Agent 后台执行期间的常驻通知"
                    setShowBadge(false)
                }
            )
        }
    }

    /** 释放全部租约并停服务；turn 不受影响（归服务端队列） */
    private fun stopLive(reason: String) {
        Log.i(TAG, "FGS stop ($reason)")
        for (lease in leases.values) lease.sub.release()
        leases.clear()
        sessionStates.clear()
        sessionTitles.clear()
        lastNotifState = null
        idleStopTask?.let { handler.removeCallbacks(it) }
        idleStopTask = null
        degradedProbeTask?.let { handler.removeCallbacks(it) }
        degradedProbeTask = null
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    /** WsClient.Listener 全量空实现，供服务内匿名监听按需覆盖 */
    private object ServiceListenerBase : WsClient.Listener {
        override fun onOpen() {}
        override fun onClosed() {}
        override fun onAuthError() {}
        override fun onError(message: String) {}
        override fun onWorkChanged(busy: Boolean) {}
        override fun onPhase(kind: String, stream: String) {}
        override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) {}
        override fun onToolFrame(frameId: String, name: String, state: String, summary: String) {}
        override fun onFrameAppend(frameId: String, offset: Long, text: String) {}
        override fun onTurnState(state: String, error: String?) {}
        override fun onTranscriptReset() {}
        override fun onContextUsage(tokens: Long, maxTokens: Long) {}
    }
}
