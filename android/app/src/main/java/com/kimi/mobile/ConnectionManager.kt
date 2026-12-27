package com.kimi.mobile

import android.content.Context
import android.content.SharedPreferences
import android.net.ConnectivityManager
import android.net.Network
import android.os.Handler
import android.os.Looper
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import kotlin.random.Random

/**
 * Application 级连接管理器（AND-RT-02）。
 *
 * 职责划分：连接的所有权在管理器（按桥地址建池），Activity 只订阅会话状态流；
 * ChatActivity 的 onStart/onStop 不再建断 WS，onDestroy 也不释放被活动任务持有的连接。
 *
 * 分层订阅（会话注册表）：
 *  - active_turn：强订阅（当前打开/有活动任务的会话）
 *  - pinned：可选订阅（预留，本期与 active_turn 同级）
 *  - history：无订阅（历史会话走 HTTP）
 *
 * 多路复用与降级：连接单元是注册的桥地址（同一 host:port 一条 WS）。当前桥（AND-RT-01
 * 之前）的帧不带 session_id 标签、无法在客户端分路，故默认拓扑为"每会话一条托管连接"
 * （即现状行为，由管理器持有，生命周期与 Activity 解耦）；一旦探测到帧携带 session_id
 * （AND-RT-01 就绪），该桥地址自动升级为单 WS 多会话复用。subscribe_v2/replay 能力探测
 * 失败（ack code != 0）时该会话标记 degraded，仅记日志，ChatActivity 靠既有 15s busy /
 * 空闲轮询兜底，行为与现状一致。探测结果全部经 Log.i("ConnMgr") 可见。
 *
 * EventSequencer：按会话 last_applied_seq 去重/检测缺口。seq 字段为 AND-RT-01 的占位——
 * 桥帧携带 seq 时启用（DUPLICATE 丢弃 / GAP 触发重放请求），缺席时按现状透传。
 * last_applied_seq 持久化见 [SeqStore]。
 */
class ConnectionManager private constructor(private val appContext: Context) {

    companion object {
        private const val TAG = "ConnMgr"
        /** 订阅全部释放且会话空闲后，连接保留的宽限期（毫秒），避免快速进出会话反复建连 */
        private const val IDLE_GRACE_MS = 30_000L
        /** 断线重连退避封顶：30~60s 区间随机 */
        private const val BACKOFF_MIN_MS = 1000L
        private const val BACKOFF_MAX_MS = 60_000L

        // ---------- AND-RT-04：三时钟监控 ----------
        /**
         * transport 静默判死阈值：65s 无任何入站帧（60~75s 区间取中）才主动关连触发重连。
         * agent 推理期无 delta 是常态，content/progress 静默不作为判死依据；
         * 兼容期服务端 JSON ping 持续入站即刷新 transport 时钟，30s OkHttp ping/pong 作为底层兜底。
         */
        private const val TRANSPORT_DEAD_MS = 65_000L
        /** watchdog 诊断日志阈值：transport 静默超 30s 时输出三时钟快照 */
        private const val TRANSPORT_DIAG_MS = 30_000L

        @Volatile private var instance: ConnectionManager? = null

        fun get(context: Context): ConnectionManager {
            return instance ?: synchronized(this) {
                instance ?: ConnectionManager(context.applicationContext).also { instance = it }
            }
        }
    }

    interface StatusListener {
        /** 轻量 status 帧（work_changed）：会话列表徽标消费，与对话页同一条事件流 */
        fun onSessionStatus(serverUrl: String, sessionId: String, busy: Boolean)
    }

    /** 订阅强度 */
    enum class Mode { ACTIVE_TURN, PINNED, HISTORY }

    /** 一次会话订阅的租约；release 后由管理器决定连接去留 */
    inner class Subscription(
        private val serverUrl: String,
        private val sessionId: String,
        private val mode: Mode,
        private val listener: WsClient.Listener
    ) {
        @Volatile private var released = false

        fun release() {
            if (released) return
            released = true
            handler.post { detach(serverUrl, sessionId, listener) }
        }
    }

    private val handler = Handler(Looper.getMainLooper())
    /** 桥地址（归一化 ws URL）→ Host；连接池单元 */
    private val hosts = ConcurrentHashMap<String, Host>()
    private val badgeListeners = CopyOnWriteArrayList<StatusListener>()

    init {
        registerNetworkCallback()
    }

    /**
     * AND-RT-04：Wi-Fi↔蜂窝切换等网络变更时主动重建全部托管连接。
     * 旧 socket 在切网后往往静默半开，靠 65s 看门狗回收太慢；onAvailable 直接
     * reset 退避并重建，重连后 subscribe_v2 携 last_applied_seq（after_seq）补齐缺口。
     */
    private fun registerNetworkCallback() {
        val cm = appContext.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        cm.registerDefaultNetworkCallback(object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                Log.i(TAG, "network available: $network → rebuild connections")
                handler.post { rebuildAll("network-switch") }
            }
        })
    }

    private fun rebuildAll(reason: String) {
        for (host in hosts.values) host.rebuildConnections(reason)
    }

    fun addStatusListener(l: StatusListener) { badgeListeners.add(l) }
    fun removeStatusListener(l: StatusListener) { badgeListeners.remove(l) }

    /** 会话是否已降级（subscribe_v2/replay 探测失败，WS 拿不到状态）；供前台服务探测是否值得驻留 */
    fun isSessionDegraded(serverUrl: String, sessionId: String): Boolean =
        hosts[hostKey(serverUrl)]?.channels?.get(sessionId)?.degraded ?: false

    fun subscribe(serverUrl: String, token: String, sessionId: String, mode: Mode,
                  listener: WsClient.Listener): Subscription {
        handler.post {
            val h = host(serverUrl, token)
            // M4：代理档案（proxy://）无 WS 通道——账本 bridge-proxy 为 HTTP 白名单
            // 转发，实时帧推送待账本 WS 面（后续段）；标 degraded 走轮询兜底，
            // 不反复建连一个必然失败的 proxy://ws。
            if (LedgerProxy.isProxyTarget(serverUrl)) {
                Log.i(TAG, "proxy target $serverUrl — 标 degraded，轮询兜底（M4 代理无 WS 面）")
                h.markDegraded(sessionId)
                return@post
            }
            h.attach(sessionId, listener, mode)
        }
        return Subscription(serverUrl, sessionId, mode, listener)
    }

    // ---------- 主线程内部状态 ----------

    private fun hostKey(serverUrl: String): String {
        var u = serverUrl.trim().trimEnd('/')
        // M4：代理目标不建 WS——key 原样返回（host() 仅作 degraded 标记容器）
        if (LedgerProxy.isProxyTarget(u)) return u
        u = when {
            u.startsWith("https://") -> "wss://" + u.removePrefix("https://")
            u.startsWith("http://") -> "ws://" + u.removePrefix("http://")
            else -> "ws://$u"
        }
        return "$u/api/v1/ws"
    }

    private fun host(serverUrl: String, token: String): Host =
        hosts.getOrPut(hostKey(serverUrl)) { Host(serverUrl, token, hostKey(serverUrl)) }

    private fun detach(serverUrl: String, sessionId: String, listener: WsClient.Listener) {
        hosts[hostKey(serverUrl)]?.detach(sessionId, listener)
    }

    /** 按桥地址聚合的连接池条目：持有该地址下全部会话信道与拓扑决策 */
    private inner class Host(val serverUrl: String, val token: String, val key: String) {
        /** 会话订阅注册表：sessionId → Channel */
        val channels = LinkedHashMap<String, Channel>()
        /** 帧是否携带 session_id 标签：null=未知，false=旧桥（每会话一条连接），true=可多路复用 */
        @Volatile var taggedFrames: Boolean? = null
        /** 多路复用连接（taggedFrames==true 时唯一） */
        var muxConn: BridgeConnection? = null

        /** M4：代理目标无 WS 面——只登记 degraded 信道，不建连 */
        @Synchronized
        fun markDegraded(sessionId: String) {
            channels.getOrPut(sessionId) { Channel(this@Host, sessionId) }.degraded = true
        }

        @Synchronized
        fun attach(sessionId: String, listener: WsClient.Listener, mode: Mode) {
            val ch = channels.getOrPut(sessionId) { Channel(this@Host, sessionId) }
            ch.listeners.add(listener)
            ch.graceTask?.let { handler.removeCallbacks(it); ch.graceTask = null }
            if (mode == Mode.HISTORY) {
                Log.i(TAG, "subscribe(history-only) session=$sessionId — 不建立订阅")
                return
            }
            Log.i(TAG, "subscribe mode=$mode session=$sessionId host=$key " +
                "topology=${if (taggedFrames == true) "mux" else "per-session"}")
            ch.ensureConnection()
        }

        @Synchronized
        fun detach(sessionId: String, listener: WsClient.Listener) {
            val ch = channels[sessionId] ?: return
            ch.listeners.remove(listener)
            if (ch.listeners.isNotEmpty()) return
            if (ch.busy) {
                // onDestroy 不释放被活动任务持有的连接：无 UI 订阅者仍保连，等空闲事件再收
                Log.i(TAG, "detach session=$sessionId — busy，保留连接至空闲")
                return
            }
            scheduleIdleClose(ch)
        }

        /** 会话信道：同一会话可挂多个监听者（ChatActivity + 徽标） */
        inner class Channel(val h: Host, val sessionId: String) {
            val listeners = CopyOnWriteArrayList<WsClient.Listener>()
            @Volatile var busy = false
            /** subscribe/replay 能力探测失败：不推送实时帧，靠轮询兜底 */
            @Volatile var degraded = false
            var conn: BridgeConnection? = null
            var graceTask: Runnable? = null
            /** 该会话已应用的最大 seq（AND-RT-01 占位；桥带 seq 后启用） */
            var lastAppliedSeq: Long = SeqStore.lastApplied(appContext, h.serverUrl, sessionId)

            fun ensureConnection() {
                if (degraded) {
                    Log.i(TAG, "session=$sessionId degraded — 跳过 WS，走轮询兜底")
                    return
                }
                if (h.taggedFrames == true) {
                    h.ensureMux()
                    return
                }
                if (conn == null) {
                    conn = BridgeConnection(h.serverUrl, h.token, this).also {
                        Log.i(TAG, "open per-session WS session=$sessionId host=$key")
                        it.start()
                    }
                }
            }

            fun close(reason: String) {
                graceTask?.let { handler.removeCallbacks(it); graceTask = null }
                conn?.stop()
                conn = null
                Log.i(TAG, "close channel session=$sessionId ($reason)")
            }
        }

        /** 切网重建（AND-RT-04）：仅重建已存在的连接，不动 degraded/无连接信道 */
        @Synchronized
        fun rebuildConnections(reason: String) {
            if (taggedFrames == true) {
                muxConn?.rebuild(reason)
                return
            }
            for (ch in channels.values) ch.conn?.rebuild(reason)
        }

        fun scheduleIdleClose(ch: Channel) {
            ch.graceTask?.let { handler.removeCallbacks(it) }
            val task = Runnable {
                ch.graceTask = null
                if (ch.listeners.isEmpty() && !ch.busy) {
                    ch.close("idle-grace")
                    channels.remove(ch.sessionId)
                    maybeDropHost()
                }
            }
            ch.graceTask = task
            handler.postDelayed(task, IDLE_GRACE_MS)
        }

        private fun maybeDropHost() {
            if (channels.isEmpty() && badgeListeners.isEmpty()) {
                muxConn?.stop()
                muxConn = null
                hosts.remove(key)
                Log.i(TAG, "drop host pool entry $key")
            }
        }

        /** AND-RT-01 就绪（帧带 session_id）后升级为单 WS 多会话复用 */
        @Synchronized
        fun ensureMux() {
            if (muxConn != null) return
            Log.i(TAG, "upgrade to mux WS host=$key sessions=${channels.keys}")
            muxConn = BridgeConnection(serverUrl, token, null, this).also { it.start() }
            channels.values.forEach { it.conn?.stop(); it.conn = null }
        }

        @Synchronized
        fun onUntaggedEvidence() {
            if (taggedFrames == true) return
            if (taggedFrames == null && channels.size > 1) {
                // 旧桥帧不带 session_id 且已有多个会话：无法分路，锁定 per-session 拓扑
                taggedFrames = false
                Log.i(TAG, "frames untagged + multi-session → per-session topology host=$key")
            }
        }

        fun onTaggedEvidence() {
            if (taggedFrames != true) {
                taggedFrames = true
                Log.i(TAG, "frames carry session_id → mux capable host=$key")
                ensureMux()
            }
        }

        fun dispatchBadge(serverUrl: String, sessionId: String, busy: Boolean) {
            // 与 SessionsActivity 的 profileUrl 同一归一化（trim 尾斜杠），便于匹配
            val url = serverUrl.trim().trimEnd('/')
            for (l in badgeListeners) l.onSessionStatus(url, sessionId, busy)
        }
    }

    // ---------- EventSequencer（AND-RT-01 占位） ----------

    enum class SeqVerdict { APPLY, DUPLICATE, GAP, NO_SEQ }

    /** 按会话 last_applied_seq 的去重/缺口判定；帧不带 seq 时一律 NO_SEQ（透传，现状行为） */
    private class EventSequencer {
        fun verdict(lastApplied: Long, seq: Long): SeqVerdict = when {
            seq <= 0 -> SeqVerdict.NO_SEQ
            seq <= lastApplied -> SeqVerdict.DUPLICATE
            seq == lastApplied + 1 -> SeqVerdict.APPLY
            else -> SeqVerdict.GAP
        }
    }

    private val sequencer = EventSequencer()

    /** WS 帧内可选 seq 提取点：payload.seq（AND-RT-01 定稿后如字段迁移只改这里） */
    private fun extractSeq(payload: JSONObject?): Long = payload?.optLong("seq", 0) ?: 0

    /**
     * seq 判定入口：返回 true 表示应继续分发。GAP 时不丢弃（旧桥无重放能力，
     * 丢帧=界面缺内容），记日志并透传；重放协议就绪后此处改为触发 replay 请求。
     */
    private fun applySeq(ch: Host.Channel, seq: Long): Boolean {
        return when (sequencer.verdict(ch.lastAppliedSeq, seq)) {
            SeqVerdict.NO_SEQ -> true
            SeqVerdict.DUPLICATE -> {
                Log.i(TAG, "seq=$seq duplicate for session=${ch.sessionId}, dropped")
                false
            }
            SeqVerdict.APPLY -> {
                ch.lastAppliedSeq = seq
                SeqStore.save(appContext, ch.h.serverUrl, ch.sessionId, seq)
                true
            }
            SeqVerdict.GAP -> {
                Log.w(TAG, "seq gap: got=$seq expected=${ch.lastAppliedSeq + 1} " +
                    "session=${ch.sessionId} — 透传（重放协议就绪后此处触发 replay）")
                ch.lastAppliedSeq = seq
                SeqStore.save(appContext, ch.h.serverUrl, ch.sessionId, seq)
                true
            }
        }
    }

    // ---------- 传输层：与 WsClient 同协议（hello/subscribe_v2/ping/pong/看门狗），支持多会话与分路 ----------

    /**
     * @param singleChannel 非 null：per-session 拓扑（只服务一个会话）
     * @param muxHost       非 null：mux 拓扑（host.channels 全部在本连接上订阅）
     */
    private inner class BridgeConnection(
        private val serverUrl: String,
        private val token: String,
        private val singleChannel: Host.Channel?,
        private val muxHost: Host? = null
    ) {
        private val scheduler = Executors.newSingleThreadScheduledExecutor()
        // AND-RT-04：标准 WS Ping/Pong 控制帧 30s 兜底（与服务端 JSON ping 兼容期双心跳并存，
        // 桥侧验证新 ping 路径后再移除 JSON ping 处理）
        private val client = OkHttpClient.Builder()
            .pingInterval(30, TimeUnit.SECONDS)
            .retryOnConnectionFailure(true)
            .build()

        @Volatile private var ws: WebSocket? = null
        @Volatile private var stopped = false
        private val reconnect = ReconnectController()

        // ---------- 三时钟（AND-RT-04） ----------
        /** transport：任何入站帧（含 JSON ping）刷新；唯判死依据 */
        @Volatile private var lastTransportAt = System.currentTimeMillis()
        /** content：transcript 正文变更（reset/ops 文本类 op）；推理期静默属常态，仅诊断 */
        @Volatile private var lastContentAt = System.currentTimeMillis()
        /** progress：任务推进信号（work_changed/turn 状态/工具帧/phase/用量）；仅诊断 */
        @Volatile private var lastProgressAt = System.currentTimeMillis()
        private var reconnectTask: ScheduledFuture<*>? = null
        private var watchdogTask: ScheduledFuture<*>? = null
        private var helloId: String? = null
        private val pendingSubIds = HashMap<String, String>()
        /** 最新 frame.append KPI 记录（applySeq 后标记 applied，rendered 由 ChatActivity 补标） */
        private val pendingFrameKpi = HashMap<String, KpiRecorder.KpiRecord>()

        private val sessions: List<Host.Channel>
            get() = singleChannel?.let { listOf(it) } ?: muxHost?.channels?.values?.toList() ?: emptyList()

        private fun channelOf(sessionId: String?): Host.Channel? {
            val chans = sessions
            if (!sessionId.isNullOrEmpty()) {
                return chans.firstOrNull { it.sessionId == sessionId }
            }
            return if (chans.size == 1) chans[0] else null
        }

        fun start() {
            stopped = false
            connect()
        }

        fun stop() {
            stopped = true
            reconnectTask?.cancel(false)
            watchdogTask?.cancel(false)
            ws?.close(1000, "bye")
            ws = null
            scheduler.shutdownNow()
        }

        /**
         * AND-RT-04 切网重建：reset 退避后立即重连（带 last_applied_seq 订阅重放）。
         * 若正在退避等待中，取消挂起的重连任务改为立即 connect。
         */
        @Synchronized
        fun rebuild(reason: String) {
            if (stopped) return
            Log.i(TAG, "rebuild connection ($reason) host=${muxHost?.key ?: serverUrl}")
            reconnect.reset()
            reconnectTask?.cancel(false)
            reconnectTask = null
            watchdogTask?.cancel(false)
            val socket = ws
            ws = null
            socket?.close(4000, reason)
            connect()
        }

        private fun wsUrl(): String {
            var u = serverUrl.trim().trimEnd('/')
            u = when {
                u.startsWith("https://") -> "wss://" + u.removePrefix("https://")
                u.startsWith("http://") -> "ws://" + u.removePrefix("http://")
                else -> "ws://$u"
            }
            return "$u/api/v1/ws"
        }

        private fun connect() {
            if (stopped) return
            lastTransportAt = System.currentTimeMillis()
            lastContentAt = lastTransportAt
            lastProgressAt = lastTransportAt
            watchdogTask?.cancel(false)
            // AND-RT-04 三时钟看门狗：只有 transport 静默超 65s 才判死链重连；
            // content/progress 静默（agent 推理期无 delta）不是断链信号，仅输出诊断快照
            watchdogTask = scheduler.scheduleWithFixedDelay({
                if (stopped) return@scheduleWithFixedDelay
                val now = System.currentTimeMillis()
                val idleTransport = now - lastTransportAt
                if (idleTransport > TRANSPORT_DEAD_MS) {
                    Log.w(TAG, "transport idle ${idleTransport}ms > ${TRANSPORT_DEAD_MS}ms — 判死链重连 " +
                        "(content idle=${now - lastContentAt}ms, progress idle=${now - lastProgressAt}ms)")
                    ws?.close(4000, "watchdog-timeout")
                } else if (idleTransport > TRANSPORT_DIAG_MS) {
                    Log.i(TAG, "transport idle ${idleTransport}ms（未达判死阈值） " +
                        "content idle=${now - lastContentAt}ms, progress idle=${now - lastProgressAt}ms")
                }
            }, 10_000L, 10_000L, TimeUnit.MILLISECONDS)
            val req = Request.Builder()
                .url(wsUrl())
                .header("Authorization", "Bearer $token")
                .build()
            client.newWebSocket(req, object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    ws = webSocket
                    reconnect.reset()
                    helloId = "h-" + UUID.randomUUID().toString()
                    webSocket.send(
                        JSONObject()
                            .put("type", "client_hello")
                            .put("id", helloId)
                            .put("payload", JSONObject().put("client_id", "cotyk-android-connmgr"))
                            .toString()
                    )
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    lastTransportAt = System.currentTimeMillis()
                    handle(text)
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(code, reason)
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    scheduleReconnect()
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    if (response?.code == 401 || response?.code == 403) {
                        stopped = true
                        dispatch { it.onAuthError() }
                        return
                    }
                    scheduleReconnect()
                }
            })
        }

        private fun scheduleReconnect() {
            if (stopped) return
            val delay = reconnect.nextDelayMs()
            Log.i(TAG, "ws closed, reconnect in ${delay}ms host=${muxHost?.key ?: serverUrl}")
            // AND-RT-06：电池基线——每会话重连计数
            for (ch in sessions) KpiRecorder.onReconnect(ch.sessionId)
            dispatch { it.onClosed() }
            reconnectTask = scheduler.schedule({ connect() }, delay, TimeUnit.MILLISECONDS)
        }

        private fun send(obj: JSONObject) {
            ws?.send(obj.toString())
        }

        private fun handle(text: String) {
            val msg = try { JSONObject(text) } catch (e: Exception) { return }
            when (msg.optString("type")) {
                // 兼容期双心跳：服务端 JSON ping 照常应答（AND-RT-04 后由桥侧决定下线时机）
                "ping" -> {
                    val nonce = msg.optJSONObject("payload")?.optString("nonce") ?: return
                    send(JSONObject().put("type", "pong").put("payload", JSONObject().put("nonce", nonce)))
                }
                "ack" -> {
                    val id = msg.optString("id")
                    if (id == helloId) {
                        if (msg.optInt("code", 0) != 0) {
                            Log.w(TAG, "hello rejected: ${msg.optString("msg")}")
                            return
                        }
                        subscribeAll()
                    } else {
                        val sid = pendingSubIds.remove(id) ?: return
                        val ch = channelOf(sid)
                        if (msg.optInt("code", 0) != 0) {
                            // 能力探测失败：subscribe_v2/replay 不被支持 → degraded，轮询兜底
                            ch?.degraded = true
                            Log.w(TAG, "capability probe FAILED for session=$sid: " +
                                "code=${msg.optInt("code")} msg=${msg.optString("msg")} → 轮询兜底")
                        } else {
                            Log.i(TAG, "capability probe OK (subscribe_v2 ack) session=$sid")
                            dispatchTo(listOfNotNull(ch)) { it.onOpen() }
                        }
                    }
                }
                "error" -> {
                    val p = msg.optJSONObject("payload")
                    val errMsg = p?.optString("msg") ?: "WebSocket 错误"
                    if (p?.optBoolean("fatal", false) == true) {
                        dispatch { it.onError(errMsg) }
                    }
                }
                "event.session.work_changed" -> {
                    val p = msg.optJSONObject("payload") ?: return
                    val busy = p.optBoolean("busy", false)
                    val sid = p.optString("session_id", "")
                    if (sid.isNotEmpty()) muxHost?.onTaggedEvidence()
                    lastProgressAt = System.currentTimeMillis()
                    val ch = channelOf(sid) ?: return
                    ch.busy = busy
                    if (!busy && ch.listeners.isEmpty()) {
                        // 活动任务已结束且无订阅者：宽限后收连接
                        ch.h.scheduleIdleClose(ch)
                    }
                    if (applySeq(ch, extractSeq(p))) {
                        KpiRecorder.begin("bridge", "work_changed",
                            p.optLong("ts", p.optLong("server_ts", 0L)), System.currentTimeMillis())
                        dispatchTo(listOf(ch)) { it.onWorkChanged(busy) }
                        ch.h.dispatchBadge(ch.h.serverUrl, ch.sessionId, busy)
                    }
                }
                "transcript.reset" -> {
                    val p = msg.optJSONObject("payload") ?: return
                    val sid = p.optString("session_id", "")
                    if (sid.isNotEmpty()) muxHost?.onTaggedEvidence()
                    lastContentAt = System.currentTimeMillis()
                    lastProgressAt = lastContentAt
                    val ch = channelOf(sid) ?: return
                    if (applySeq(ch, extractSeq(p))) {
                        dispatchTo(listOf(ch)) { it.onTranscriptReset() }
                        dispatchResetMeta(ch, p)
                    }
                }
                "transcript.ops" -> {
                    val p = msg.optJSONObject("payload") ?: return
                    val sid = p.optString("session_id", "")
                    if (sid.isNotEmpty()) muxHost?.onTaggedEvidence()
                    val receivedAt = System.currentTimeMillis()
                    lastContentAt = receivedAt
                    val ch = channelOf(sid) ?: return
                    if (!applySeq(ch, extractSeq(p))) return
                    val ops = p.optJSONArray("ops") ?: return
                    // AND-RT-06：KPI 四时间戳（received/applied 在此；rendered 由 ChatActivity 标）
                    val serverTs = p.optLong("ts", p.optLong("server_ts", p.optLong("event_at", 0L)))
                    for (i in 0 until ops.length()) {
                        val op = ops.optJSONObject(i) ?: continue
                        val rec = KpiRecorder.begin("bridge", op.optString("op", "unknown"), serverTs, receivedAt)
                        if (op.optString("op") == "append") pendingFrameKpi[ch.sessionId] = rec
                    }
                    pendingFrameKpi[ch.sessionId]?.let { KpiRecorder.markApplied(it); pendingFrameKpi.remove(ch.sessionId) }
                    dispatchOps(ch, ops)
                }
            }
        }

        /** transcript.reset 快照里的阶段/用量（同 WsClient 语义） */
        private fun dispatchResetMeta(ch: Host.Channel, p: JSONObject) {
            val meta = p.optJSONObject("snapshot")?.optJSONObject("meta")
            if (p.optString("agent_id") == "main" || meta != null) {
                val agent = meta?.optJSONObject("agent")
                val used = agent?.optLong("contextTokens", 0) ?: 0
                if (used > 0) {
                    dispatchTo(listOf(ch)) { it.onContextUsage(used, agent?.optLong("maxContextTokens", 0) ?: 0) }
                }
                val phase = agent?.optJSONObject("phase")
                if (phase != null) {
                    dispatchTo(listOf(ch)) {
                        it.onPhase(phase.optString("kind", ""), phase.optString("stream", ""))
                    }
                }
            }
        }

        private fun subscribeAll() {
            for (ch in sessions) {
                if (ch.degraded) continue
                val subId = "s-" + UUID.randomUUID().toString()
                pendingSubIds[subId] = ch.sessionId
                val payload = JSONObject()
                    .put("session_id", ch.sessionId)
                    .put("transcript", JSONObject().put("*", "delta"))
                // AND-RT-01 replay 占位：已持久化 last_applied_seq > 0 时随订阅上报，
                // 旧桥忽略未知字段无副作用；新桥据此从 cursor 之后补发
                if (ch.lastAppliedSeq > 0) payload.put("after_seq", ch.lastAppliedSeq)
                send(JSONObject().put("type", "subscribe_v2").put("id", subId).put("payload", payload))
            }
        }

        private fun dispatchOps(ch: Host.Channel, ops: JSONArray) {
            val targets = listOf(ch)
            for (i in 0 until ops.length()) {
                val op = ops.optJSONObject(i) ?: continue
                when (op.optString("op")) {
                    "frame.upsert" -> {
                        val frame = op.optJSONObject("frame") ?: continue
                        val kind = frame.optString("kind", "")
                        if (kind == "tool") {
                            val rawSummary = frame.optJSONObject("display")?.optString("summary", "")?.takeIf { it.isNotEmpty() }
                                ?: frame.optString("inputText", "").takeIf { it.isNotEmpty() }
                                ?: frame.optJSONObject("input")?.toString()
                                ?: ""
                            dispatchTo(targets) {
                                it.onToolFrame(
                                    frameId = frame.optString("frameId", ""),
                                    name = frame.optString("name", ""),
                                    state = frame.optString("state", ""),
                                    summary = rawSummary.replace('\n', ' ').take(80)
                                )
                            }
                            continue
                        }
                        dispatchTo(targets) {
                            it.onFrameUpsert(
                                turnId = op.optString("turnId", ""),
                                frameId = frame.optString("frameId", ""),
                                kind = kind,
                                role = frame.optString("role", ""),
                                text = frame.optString("text", "")
                            )
                        }
                    }
                    "append" -> {
                        val target = op.optJSONObject("target") ?: continue
                        if (target.optString("type") != "frame") continue
                        dispatchTo(targets) {
                            it.onFrameAppend(
                                frameId = target.optString("frameId", ""),
                                offset = op.optLong("offset", 0),
                                text = op.optString("text", "")
                            )
                        }
                    }
                    "meta.merge" -> {
                        val agent = op.optJSONObject("meta")?.optJSONObject("agent") ?: continue
                        val used = agent.optLong("contextTokens", 0)
                        if (used > 0) {
                            dispatchTo(targets) { it.onContextUsage(used, agent.optLong("maxContextTokens", 0)) }
                        }
                        val phase = agent.optJSONObject("phase") ?: continue
                        dispatchTo(targets) {
                            it.onPhase(phase.optString("kind", ""), phase.optString("stream", ""))
                        }
                    }
                    "turn.upsert" -> {
                        val turn = op.optJSONObject("turn") ?: continue
                        val state = turn.optString("state", "")
                        val err = if (turn.isNull("error")) null else turn.getString("error")
                        KpiRecorder.begin("bridge", "turn.state", 0L)
                        dispatchTo(targets) { it.onTurnState(state, err) }
                    }
                    "operation.updated" -> {
                        dispatchTo(targets) { it.onOperationUpdated(op) }
                    }
                    "context.usage" -> {
                        val usage = parseContextUsageTokens(op)
                        if (usage != null) {
                            dispatchTo(targets) { it.onContextUsage(usage.first, usage.second) }
                        }
                    }
                    "session.status" -> {
                        dispatchTo(targets) { it.onSessionStatus(op) }
                    }
                }
            }
        }

        /** 帧回调统一投主线程（契约要求；ChatActivity 内部 handler.post 为冗余安全网） */
        private fun dispatchTo(channels: List<Host.Channel>, block: (WsClient.Listener) -> Unit) {
            for (ch in channels) {
                for (l in ch.listeners) handler.post { if (!stopped) block(l) }
            }
        }

        private fun dispatch(block: (WsClient.Listener) -> Unit) {
            dispatchTo(sessions, block)
        }
    }

    /** 指数退避 1s→30~60s + ±20% jitter；连接成功后 reset 回 1s */
    private class ReconnectController {
        @Volatile private var currentMs = BACKOFF_MIN_MS

        fun nextDelayMs(): Long {
            val capped = currentMs.coerceAtMost(30_000L)
            val jitter = (capped * 0.2 * (Random.nextDouble() * 2 - 1)).toLong()
            val delay = (capped + jitter).coerceIn(500L, BACKOFF_MAX_MS)
            currentMs = (currentMs * 2).coerceAtMost(BACKOFF_MAX_MS)
            return delay
        }

        fun reset() { currentMs = BACKOFF_MIN_MS }
    }
}

/** last_applied_seq 按会话持久化（进程被杀恢复后从此继续） */
object SeqStore {
    private const val FILE = "kimi_event_seq"

    private fun sp(ctx: Context): SharedPreferences =
        ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    private fun key(serverUrl: String, sessionId: String) =
        "seq:${serverUrl.trim().trimEnd('/')}|$sessionId"

    fun lastApplied(ctx: Context, serverUrl: String, sessionId: String): Long =
        sp(ctx).getLong(key(serverUrl, sessionId), 0L)

    fun save(ctx: Context, serverUrl: String, sessionId: String, seq: Long) {
        sp(ctx).edit().putLong(key(serverUrl, sessionId), seq).apply()
    }
}
