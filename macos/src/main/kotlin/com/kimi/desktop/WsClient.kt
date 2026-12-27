package com.kimi.desktop

import org.json.JSONArray
import javax.swing.SwingUtilities
import org.json.JSONObject
import java.io.EOFException
import java.io.IOException
import java.net.InetSocketAddress
import java.net.URI
import java.nio.ByteBuffer
import java.nio.channels.SelectionKey
import java.nio.channels.Selector
import java.nio.channels.SocketChannel
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * Kimi Code daemon WebSocket 客户端（传输层：阻塞式 NIO SocketChannel + 手写 WS 帧编解码，
 * 原因见 MiniHttp 的注释）。
 *
 * 双协议自动协商（2.7.0 服务端重写 WS 协议后引入；旧服务端/cotyk-bridge 仍兼容）：
 *  - 握手(101) 后等首帧 1.5s：
 *    · 收到 {"type":"server_hello"} → 旧协议：client_hello → ack → subscribe_v2 → ack（原流程）
 *    · 超时未收到（2.7.0 服务端连接后不主动发任何帧）→ 新协议：发
 *      {"type":"subscribe","request_id","session_id","agent_ids":["main"]}，
 *      3s 内收到对应 response(code=0) 即订阅成功；超时无响应则回退旧 client_hello 流程（双向兜底）
 *  - 旧协议帧：server_hello / ack / transcript.ops / transcript.reset /
 *    event.session.work_changed / error（handleOld，原实现保留）
 *  - 新协议帧（规范 /tmp/kimi-asyncapi.json，2.7.0 实测）：response / agent / context / session /
 *    goal / todo / task.list / turns（最新一页快照）/ turn.started|turn.ended /
 *    item.started|item.ended / item.delta / interaction（审批/问答）/ notice / ping（回 pong）
 *  - 注意：实测 v0.37.2 起非 loopback（如 Tailscale IP）连接上服务端不发心跳 ping，
 *    因此不能依赖被动收包判活：空闲 15s 主动发协议级 ping(0x9) 探活，
 *    超过 35s 仍无任何帧才判定掉线重连
 */
class WsClient(
    private val serverHttp: String,
    private val token: String,
    private val sessionId: String,
    private val listener: Listener
) {
    interface Listener {
        fun onOpen()
        fun onClosed()
        fun onAuthError()
        fun onError(message: String)
        fun onWorkChanged(busy: Boolean)
        fun onPhase(kind: String, stream: String)
        fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String)
        fun onFrameAppend(frameId: String, offset: Long, text: String)
        /** 工具调用帧（frame.kind="tool"）；summary 已去换行并截断 */
        fun onToolFrame(turnId: String, frameId: String, name: String, state: String, summary: String)
        fun onTurnState(state: String, error: String?)
        fun onTranscriptReset()
        /** 上下文使用量（token）；maxContextTokens<=0 表示服务端未上报上限。默认空实现（E2e 等不关心） */
        fun onContextUsage(contextTokens: Long, maxContextTokens: Long) {}
        /** 审批/问答交互推送（2.7.0 新协议 interaction 帧，完整 JSON）。默认空实现 */
        fun onInteraction(json: JSONObject) {}
        /** 子代理生命周期/用量流（cotyk-bridge v1.7.11+ subagent.* op）。默认空实现 */
        fun onSubagentEvent(event: SubagentStreamEvent) {}
        /** 桥/SDK 广播的 op 级错误（如 llm.failed），默认转发到 onTurnState("failed", ...) */
        fun onStreamError(reason: String, error: String) { onTurnState("failed", error) }
        /** 桥 operation 生命周期更新（compact 等）；op 为完整 op JSON（可能含嵌套 payload），默认空实现 */
        fun onOperationUpdated(op: JSONObject) {}
        /** 上下文用量事件（context.usage）：null 表示未知，调用方不得用 0 覆盖已有值。默认转发到 onContextUsage */
        fun onContextUsageEvent(usedTokens: Long?, maxTokens: Long?, isEstimate: Boolean) {
            if (usedTokens != null && usedTokens > 0) onContextUsage(usedTokens, maxTokens ?: -1L)
            else if (maxTokens != null && maxTokens > 0) onContextUsage(-1L, maxTokens)
        }
        /** 会话运行与能力快照（session.status op），默认空实现 */
        fun onSessionStatus(sessionStatus: JSONObject) {}
        /** 桥白名单原生扩展事件（provider.event op），默认空实现 */
        fun onProviderEvent(event: JSONObject) {}
    }

    private enum class Proto { OLD, NEW }

    private val scheduler = Executors.newSingleThreadScheduledExecutor()
    private val random = SecureRandom()
    private val writeLock = Any()

    @Volatile private var channel: SocketChannel? = null
    @Volatile private var stopped = false
    @Volatile private var reconnectDelayMs = 1000L
    @Volatile private var lastRxAt = System.currentTimeMillis()
    @Volatile private var proto: Proto = Proto.OLD

    /** 测试专用：跳过握手协商，直接按 2.7.0 新协议分派（实例化不建连） */
    internal fun forceNewProtoForTest() { proto = Proto.NEW }
    private var reconnectTask: ScheduledFuture<*>? = null
    private var watchdogTask: ScheduledFuture<*>? = null
    private var ioThread: Thread? = null
    private var helloId: String? = null
    private var subId: String? = null
    private var subscribeId: String? = null

    @Volatile private var probePingSentAt = 0L

    fun start() {
        stopped = false
        watchdogTask = scheduler.scheduleWithFixedDelay({
            val ch = channel
            val idleMs = System.currentTimeMillis() - lastRxAt
            if (!stopped && ch != null) {
                if (idleMs > 35_000) {
                    runCatching { ch.close() } // 读线程抛错后走重连
                } else if (idleMs > 15_000 && System.currentTimeMillis() - probePingSentAt > 15_000) {
                    // 非 loopback 连接服务端不发心跳（实测 v0.37.2），主动发协议级 ping 探活
                    probePingSentAt = System.currentTimeMillis()
                    runCatching { sendFrame(0x9, ByteArray(0)) }
                }
            }
        }, 10, 10, TimeUnit.SECONDS)
        connectAsync()
    }

    fun stop() {
        stopped = true
        reconnectTask?.cancel(false)
        watchdogTask?.cancel(false)
        runCatching { channel?.close() }
        channel = null
        scheduler.shutdown()
    }

    private fun wsUri(): URI {
        var u = serverHttp.trim().trimEnd('/')
        u = when {
            u.startsWith("https://") -> "wss://" + u.removePrefix("https://")
            u.startsWith("http://") -> "ws://" + u.removePrefix("http://")
            else -> "ws://$u"
        }
        return URI("$u/api/v1/ws")
    }

    private fun connectAsync() {
        ioThread = Thread({
            try {
                AppLog.log("WS", "连接 ${wsUri()}")
                connectAndRead()
            } catch (e: AuthFailure) {
                AppLog.log("WS", "认证失败(401/403)")
                stopped = true
                onUi { listener.onAuthError() }
            } catch (e: Exception) {
                AppLog.error("WS", "连接/读取中断", e)
                if (!stopped) scheduleReconnect()
            }
        }, "kimi-ws-io")
        ioThread!!.isDaemon = true
        ioThread!!.start()
    }

    private class AuthFailure : Exception()

    private fun connectAndRead() {
        val uri = wsUri()
        val host = uri.host
        val port = if (uri.port > 0) uri.port else 80
        val ch = SocketChannel.open()
        val connectKiller = scheduler.schedule({ runCatching { ch.close() } }, 10, TimeUnit.SECONDS)
        try {
            ch.connect(InetSocketAddress(host, port))
        } finally {
            connectKiller.cancel(false)
        }
        handshake(ch, host, port, uri.rawPath ?: "/api/v1/ws")
        AppLog.log("WS", "握手成功(101)")
        channel = ch
        reconnectDelayMs = 1000L
        lastRxAt = System.currentTimeMillis()

        if (!negotiate(ch)) return // 已 stop
        readerLoop(ch)
    }

    /**
     * 双协议协商（WS IO 线程）。返回 false 表示已 stop，调用方不应再进入读循环。
     * 协商期间收到的非 response 帧先缓冲，协议确定后按序补发（onUi 保序）；
     * 协商期 JSON ping 就地回 pong。
     */
    private fun negotiate(ch: SocketChannel): Boolean {
        val buffered = ArrayList<JSONObject>()

        // 阶段1：等首帧 1.5s 判协议。旧服务端/桥连接即发 server_hello；2.7.0 服务端静默。
        val deadline1 = System.currentTimeMillis() + 1_500
        var hello: JSONObject? = null
        phase1@ while (!stopped) {
            val m = readTextFrame(ch, deadline1) ?: break
            when (m.optString("type")) {
                "server_hello" -> { hello = m; break@phase1 }
                "ping" -> answerJsonPing(m)
                else -> buffered.add(m)
            }
        }
        if (stopped) return false
        val h = hello
        if (h != null) {
            proto = Proto.OLD
            AppLog.log("WS", "检测到旧协议(server_hello)")
            sendOldHello()
            onUi { dispatchMsg(h, h.toString()) }
            return true
        }

        // 阶段2：新协议 subscribe，3s 内等对应 response；超时回退旧 client_hello（双向兜底）
        proto = Proto.NEW
        subscribeId = "sub-" + UUID.randomUUID().toString()
        sendJson(
            JSONObject()
                .put("type", "subscribe")
                .put("request_id", subscribeId)
                .put("session_id", sessionId)
                .put("agent_ids", JSONArray().put("main"))
        )
        AppLog.log("WS", "未收到 server_hello，按 2.7.0 新协议订阅 session=$sessionId")

        val deadline2 = System.currentTimeMillis() + 3_000
        var acked = false
        var code = -1
        var respMsg = ""
        phase2@ while (!stopped) {
            val m = readTextFrame(ch, deadline2) ?: break
            if (m.optString("type") == "response" && m.optString("request_id") == subscribeId) {
                acked = true
                code = m.optInt("code", -1)
                respMsg = m.optString("msg", "")
                break@phase2
            }
            if (m.optString("type") == "ping") { answerJsonPing(m); continue }
            buffered.add(m)
        }
        if (stopped) return false

        if (!acked) {
            // 对面可能是慢速旧服务端：subscribe 被忽略且无响应
            AppLog.log("WS", "subscribe 3s 无响应，回退旧协议 client_hello")
            proto = Proto.OLD
            sendOldHello()
            for (m in buffered) onUi { dispatchMsg(m, m.toString()) }
            return true
        }
        for (m in buffered) onUi { dispatchMsg(m, m.toString()) }
        if (code == 0) {
            AppLog.log("WS", "订阅成功 session=$sessionId")
            onUi { listener.onOpen() }
        } else {
            // 如 40401 会话不存在：上报错误但保活连接（与旧协议 ack code!=0 行为一致）
            AppLog.log("WS", "订阅被拒 code=$code msg=$respMsg")
            onUi { listener.onError(respMsg.ifEmpty { "订阅失败 code=$code" }) }
        }
        return true
    }

    /** 旧协议握手第一帧（与原实现一致） */
    private fun sendOldHello() {
        helloId = "h-" + UUID.randomUUID().toString()
        sendJson(
            JSONObject()
                .put("type", "client_hello")
                .put("id", helloId)
                .put("payload", JSONObject().put("client_id", "kimi-mobile-desktop"))
        )
    }

    /** 协议级 JSON ping → pong；nonce 在顶层或 payload 里则带回（2.7.0 实测 ping 无 nonce） */
    private fun answerJsonPing(msg: JSONObject) {
        val pong = JSONObject().put("type", "pong")
        val nested = msg.optJSONObject("payload")?.optString("nonce").orEmpty()
        val nonce = msg.optString("nonce").ifEmpty { nested }
        if (nonce.isNotEmpty()) pong.put("nonce", nonce)
        sendJson(pong)
    }

    /** HTTP Upgrade 握手；101 通过，401/403 抛 AuthFailure，其余抛 IOException */
    private fun handshake(ch: SocketChannel, host: String, port: Int, path: String) {
        val keyBytes = ByteArray(16).also { random.nextBytes(it) }
        val key = Base64.getEncoder().encodeToString(keyBytes)
        val req = StringBuilder()
            .append("GET $path HTTP/1.1\r\n")
            .append("Host: $host:$port\r\n")
            .append("Upgrade: websocket\r\n")
            .append("Connection: Upgrade\r\n")
            .append("Sec-WebSocket-Key: $key\r\n")
            .append("Sec-WebSocket-Version: 13\r\n")
            .append("Authorization: Bearer $token\r\n")
            .append("\r\n")
        MiniHttp.writeAll(ch, req.toString().toByteArray(StandardCharsets.US_ASCII))

        val headBytes = MiniHttp.readUntil(ch, "\r\n\r\n".toByteArray(StandardCharsets.US_ASCII))
        val head = String(headBytes, StandardCharsets.ISO_8859_1)
        val lines = head.split("\r\n")
        val code = lines[0].split(" ").getOrNull(1)?.toIntOrNull()
            ?: throw IOException("bad handshake status: ${lines[0]}")
        if (code == 401 || code == 403) throw AuthFailure()
        if (code != 101) throw IOException("handshake failed: HTTP $code")
        val expect = Base64.getEncoder().encodeToString(
            MessageDigest.getInstance("SHA-1")
                .digest((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").toByteArray(StandardCharsets.US_ASCII))
        )
        val accept = lines.firstOrNull { it.startsWith("Sec-WebSocket-Accept:", ignoreCase = true) }
            ?.substringAfter(':')?.trim()
        if (accept != null && accept != expect) throw IOException("bad Sec-WebSocket-Accept")
    }

    /** WS/调度线程上的回调统一投到 AWT 线程（Compose 状态只允许 UI 线程碰；invokeLater 保序） */
    private fun onUi(block: () -> Unit) = SwingUtilities.invokeLater(block)

    private fun scheduleReconnect() {
        if (stopped) return
        onUi { listener.onClosed() }
        val delay = reconnectDelayMs
        reconnectDelayMs = (reconnectDelayMs * 2).coerceAtMost(30_000L)
        reconnectTask = scheduler.schedule({ if (!stopped) connectAsync() }, delay, TimeUnit.MILLISECONDS)
    }

    private fun sendJson(obj: JSONObject) {
        sendFrame(0x1, obj.toString().toByteArray(StandardCharsets.UTF_8))
    }

    /** 客户端帧必须 mask */
    private fun sendFrame(opcode: Int, payload: ByteArray) {
        val ch = channel ?: return
        synchronized(writeLock) {
            try {
                val header = java.io.ByteArrayOutputStream()
                header.write(0x80 or opcode)
                when {
                    payload.size < 126 -> header.write(0x80 or payload.size)
                    payload.size <= 0xFFFF -> {
                        header.write(0x80 or 126)
                        header.write((payload.size ushr 8) and 0xFF)
                        header.write(payload.size and 0xFF)
                    }
                    else -> {
                        header.write(0x80 or 127)
                        for (i in 7 downTo 0) header.write(((payload.size.toLong() ushr (8 * i)) and 0xFF).toInt())
                    }
                }
                val mask = ByteArray(4).also { random.nextBytes(it) }
                header.write(mask)
                MiniHttp.writeAll(ch, header.toByteArray())
                val masked = ByteArray(payload.size) { i -> (payload[i].toInt() xor mask[i % 4].toInt()).toByte() }
                MiniHttp.writeAll(ch, masked)
            } catch (e: Exception) {
                runCatching { ch.close() } // 让读线程感知并重连
            }
        }
    }

    private class RawFrame(val fin: Boolean, val opcode: Int, val payload: ByteArray)

    /**
     * 读一个完整 WS 帧；超时返回 null（deadlineMs<=0 为无限等待：纯阻塞读，与旧实现一致；
     * deadlineMs>0 仅在协商期使用，Selector 判可读 + 分段守住截止时间）。
     */
    private fun readFrame(ch: SocketChannel, deadlineMs: Long): RawFrame? {
        val h = readN(ch, 2, deadlineMs) ?: return null
        val fin = h[0].toInt() and 0x80 != 0
        val opcode = h[0].toInt() and 0x0F
        val masked = h[1].toInt() and 0x80 != 0
        var len = (h[1].toInt() and 0x7F).toLong()
        if (len == 126L) {
            val ext = readN(ch, 2, deadlineMs) ?: return null
            len = ((ext[0].toInt() and 0xFF) shl 8 or (ext[1].toInt() and 0xFF)).toLong()
        } else if (len == 127L) {
            val ext = readN(ch, 8, deadlineMs) ?: return null
            len = 0
            for (i in 0 until 8) len = (len shl 8) or (ext[i].toInt() and 0xFF).toLong()
        }
        val mask = if (masked) readN(ch, 4, deadlineMs) else null
        if (masked && mask == null) return null
        val payload = if (len > 0) (readN(ch, len.toInt(), deadlineMs) ?: return null) else ByteArray(0)
        if (payload.size.toLong() < len) return null
        if (mask != null) for (i in payload.indices) payload[i] = (payload[i].toInt() xor mask[i % 4].toInt()).toByte()
        return RawFrame(fin, opcode, payload)
    }

    /** 精确读 n 字节；超时返回 null。deadlineMs<=0 为纯阻塞无限等待（行为同 MiniHttp.readN） */
    private fun readN(ch: SocketChannel, n: Int, deadlineMs: Long): ByteArray? {
        if (n <= 0) return ByteArray(0)
        val buf = ByteArray(n)
        var off = 0
        while (off < n) {
            if (deadlineMs > 0) {
                val rem = deadlineMs - System.currentTimeMillis()
                if (rem <= 0 || !waitReadable(ch, rem)) return null
            }
            val r = ch.read(ByteBuffer.wrap(buf, off, n - off))
            if (r < 0) throw EOFException("unexpected EOF")
            if (r > 0) off += r
        }
        return buf
    }

    /** 等可读最多 timeoutMs（仅协商期使用）。协商读期间临时切非阻塞注册 Selector，用完恢复阻塞 */
    private fun waitReadable(ch: SocketChannel, timeoutMs: Long): Boolean {
        val sel = Selector.open()
        return try {
            ch.configureBlocking(false)
            try {
                ch.register(sel, SelectionKey.OP_READ)
                sel.select(timeoutMs) > 0
            } finally {
                runCatching { ch.keyFor(sel)?.cancel() }
                ch.configureBlocking(true)
            }
        } finally {
            runCatching { sel.close() }
        }
    }

    /**
     * 协商期读文本帧（控制帧就地应答：close→抛 EOF、WS ping→pong）；超时/已 stop 返回 null。
     * 解析失败的文本帧返回 null（调用方按超时处理，路径罕见）。
     */
    private fun readTextFrame(ch: SocketChannel, deadlineMs: Long): JSONObject? {
        while (!stopped) {
            val f = readFrame(ch, deadlineMs) ?: return null
            lastRxAt = System.currentTimeMillis()
            when (f.opcode) {
                0x8 -> {
                    runCatching { sendFrame(0x8, ByteArray(0)) }
                    throw EOFException("server closed")
                }
                0x9 -> sendFrame(0xA, f.payload)
                0xA -> { }
                0x1 -> return try {
                    JSONObject(String(f.payload, StandardCharsets.UTF_8))
                } catch (e: Exception) {
                    null
                }
                else -> { }
            }
        }
        return null
    }

    private fun readerLoop(ch: SocketChannel) {
        val textBuf = StringBuilder()
        var fragmented = false
        while (!stopped) {
            val f = readFrame(ch, -1) ?: continue
            lastRxAt = System.currentTimeMillis()
            when (f.opcode) {
                0x8 -> { // close
                    runCatching { sendFrame(0x8, ByteArray(0)) }
                    throw EOFException("server closed")
                }
                0x9 -> sendFrame(0xA, f.payload) // ping -> pong
                0xA -> { } // pong
                0x1, 0x0 -> {
                    if (f.opcode == 0x1) { textBuf.setLength(0); fragmented = !f.fin }
                    textBuf.append(String(f.payload, StandardCharsets.UTF_8))
                    if (f.fin) {
                        fragmented = false
                        val text = textBuf.toString()
                        textBuf.setLength(0)
                        onUi { handle(text) }
                    }
                }
                else -> { } // 二进制等忽略
            }
        }
    }

    private fun handle(text: String) {
        val msg = try {
            JSONObject(text)
        } catch (e: Exception) {
            AppLog.log("WS", "无法解析的消息: ${text.take(200)}")
            return
        }
        // WS IO 线程不碰 Compose 状态：整条消息处理投到 AWT 线程执行（invokeLater 保序）。
        // （曾用 withMutableSnapshot 包后台写状态治崩溃，但快照 apply 的失效通知会 invokeAndWait
        //   跳回 AWT，与 AWT 上的状态写互等形成死锁——整个窗口冻住）
        dispatchMsg(msg, text)
    }

    /** 按协商结果分派：OLD 走 2.7.0 之前的旧帧，NEW 走 2.7.0 帧 */
    private fun dispatchMsg(msg: JSONObject, raw: String) {
        if (proto == Proto.NEW) handleNew(msg) else handleOld(msg, raw)
    }

    /** 2.7.0 新协议帧（/tmp/kimi-asyncapi.json）映射到现有 Listener 回调。
     *  internal 仅供 WsMappingTest 脱离 socket 直测映射（实例化不建连，须先置 proto=NEW）。 */
    internal fun handleNew(msg: JSONObject) {
        when (msg.optString("type")) {
            "ping" -> answerJsonPing(msg)
            "transcript.op" -> {
                // 桥 subscribe_v3 / 2.7.0 新协议单 op 信封：{"type":"transcript.op","op":{...},"seq":N}
                val op = msg.optJSONObject("op") ?: return
                dispatchOps(JSONArray().put(op), msg.optString("session_id"))
            }
            "transcript.ops" -> {
                // 防御：新协议通道收到批帧时同样提取子代理 op，不触碰普通帧过滤
                val payload = msg.optJSONObject("payload")
                val ops = payload?.optJSONArray("ops") ?: msg.optJSONArray("ops") ?: return
                val envelopeSessionId = msg.optString("session_id").ifEmpty { payload?.optString("session_id", "") ?: "" }
                for (i in 0 until ops.length()) {
                    val op = ops.optJSONObject(i) ?: continue
                    if (isSubagentOp(op)) dispatchSubagentOp(op)
                    if (op.optString("op") in NEW_COMPACT_OPS) {
                        dispatchOps(JSONArray().put(op), envelopeSessionId)
                    }
                }
            }
            "response" -> AppLog.log("WS", "response request_id=${msg.optString("request_id")} code=${msg.optInt("code")}")
            "agent" -> {
                if (!isMainAgent(msg)) return
                AppLog.log("WS", "agent status=${msg.optString("status")}")
                listener.onWorkChanged(msg.optString("status") == "running")
            }
            "session" -> {
                // 全局扁平事件：带所有会话的变更，必须按 id 过滤到本连接绑定的会话
                val s = msg.optJSONObject("session") ?: return
                if (s.optString("id") != sessionId) return
                val busy = s.optString("activity") == "turn"
                AppLog.log("WS", "session change=${msg.optString("change")} activity=${s.optString("activity")} busy=$busy")
                listener.onWorkChanged(busy)
            }
            "context" -> {
                if (!isMainAgent(msg)) return
                listener.onContextUsage(
                    msg.optLong("context_tokens", -1),
                    msg.optLong("max_context_tokens", -1)
                )
            }
            "interaction" -> {
                if (msg.optString("session_id") != sessionId) return
                AppLog.log("WS", "interaction ${msg.optString("interaction_id")} kind=${msg.optString("kind")} status=${msg.optString("status")}")
                listener.onInteraction(msg)
            }
            "turn.started", "turn.ended" -> {
                if (!isMainAgent(msg)) return
                val turn = msg.optJSONObject("turn") ?: return
                if (msg.optString("type") == "turn.started") {
                    itemKinds.clear() // 新 turn：阶段判定缓存作废
                    listener.onTurnState("running", null)
                    return
                }
                // ended 映射到旧状态字，让 MainScreen 的结束清理（历史对齐+清帧）生效
                val outcome = turn.optString("outcome")
                val state = when (outcome) {
                    "failed" -> "failed"
                    "interrupted" -> "cancelled"
                    else -> "completed"
                }
                val error = if (state == "failed") extractErrorMessage(turn) else null
                listener.onTurnState(state, error)
            }
            "llm.failed" -> {
                if (!isMainAgent(msg)) return
                listener.onStreamError(msg.optString("reason", ""), extractErrorMessage(msg) ?: "LLM 调用失败")
            }
            "turns.failed" -> {
                if (!isMainAgent(msg)) return
                listener.onStreamError("turns.failed", extractErrorMessage(msg) ?: "轮次执行失败")
            }
            "item.started", "item.ended" -> {
                if (!isMainAgent(msg)) return
                val item = msg.optJSONObject("item") ?: return
                rememberItemKind(item)
                dispatchItem(msg.optString("turn_id"), item, live = true)
            }
            "item.delta" -> {
                if (!isMainAgent(msg)) return
                // MainScreen 的 onFrameAppend 忽略 offset 只做追加（offset 语义已确认），给 0
                if (msg.optString("field") == "text") {
                    listener.onFrameAppend(msg.optString("item_id"), 0, msg.optString("delta"))
                    // 流式文本阶段：assistant→正在输出，reasoning→正在思考；迟订阅靠 turns 快照补类型
                    when (itemKinds[msg.optString("item_id")]) {
                        "reasoning" -> listener.onPhase("thinking", "")
                        else -> listener.onPhase("streaming", "")
                    }
                }
            }
            "turns" -> {
                if (!isMainAgent(msg)) return
                // 订阅/重连后最新一页快照：逐条 upsert items（与 item 事件同映射），
                // 迟订阅也能立刻拿到完整 transcript（item.delta 依赖帧已存在才能追加）
                val turns = msg.optJSONArray("turns") ?: return
                AppLog.log("WS", "turns 快照 n=${turns.length()} has_more=${msg.optBoolean("has_more")}")
                for (i in 0 until turns.length()) {
                    val turn = turns.optJSONObject(i) ?: continue
                    val items = turn.optJSONArray("items") ?: continue
                    for (j in 0 until items.length()) {
                        val item = items.optJSONObject(j) ?: continue
                        rememberItemKind(item)
                        dispatchItem(turn.optString("turn_id"), item, live = false)
                    }
                }
            }
            "goal", "todo", "task.list", "task", "task.output", "notice",
            "turn.updated", "item.updated", "item.removed", "turns.removed", "turns.failed" ->
                AppLog.log("WS", "新协议帧 type=${msg.optString("type")}（未映射，仅记录）")
            else -> AppLog.log("WS", "新协议未知帧 type=${msg.optString("type")}")
        }
    }

    private fun isMainAgent(msg: JSONObject) =
        msg.optString("agent_id", "main") == "main" &&
            (msg.optString("session_id").isEmpty() || msg.optString("session_id") == sessionId)

    /** 新协议 item_id → type 缓存：item.delta 只有 item_id，靠它判定流式阶段（thinking/streaming） */
    private val itemKinds = HashMap<String, String>()

    private fun rememberItemKind(item: JSONObject) {
        val id = item.optString("item_id")
        if (id.isEmpty()) return
        if (itemKinds.size > 4000) itemKinds.clear()
        itemKinds[id] = item.optString("type")
    }

    /**
     * item 帧映射（item.started/ended 与 turns 快照共用）：reasoning/notification/system 跳过。
     * live=true（实时事件）时给阶段提示：assistant→streaming、tool_call→tool_call、reasoning→thinking；
     * 快照回放（live=false）不碰阶段，避免把历史 turn 的阶段刷到头部状态行。
     */
    private fun dispatchItem(turnId: String, item: JSONObject, live: Boolean) {
        when (item.optString("type")) {
            "user_message", "assistant_message" -> {
                if (live && item.optString("type") == "assistant_message" && item.optString("text", "").isNotEmpty()) {
                    listener.onPhase("streaming", "")
                }
                listener.onFrameUpsert(
                    turnId = turnId,
                    frameId = item.optString("item_id"),
                    kind = "text",
                    role = if (item.optString("type") == "user_message") "user" else "assistant",
                    text = item.optString("text", "")
                )
            }
            "tool_call" -> {
                if (live && item.optString("status") != "ended") listener.onPhase("tool_call", "")
                val display = item.optJSONObject("display")
                // 实测 display 多为 {"kind":...} 无 summary，常态走 input 序列化
                var summary = display?.optString("summary", "") ?: ""
                if (summary.isEmpty()) summary = item.optString("input_text", "")
                if (summary.isEmpty()) summary = item.opt("input")?.toString() ?: ""
                summary = summary.replace('\n', ' ').replace('\r', ' ').trim()
                if (summary.length > 80) summary = summary.take(80) + "…"
                listener.onToolFrame(
                    turnId = turnId,
                    frameId = item.optString("item_id"),
                    name = item.optString("name", ""),
                    state = if (item.optString("status") == "ended") item.optString("outcome", "ended") else "running",
                    summary = summary
                )
            }
            else -> {
                // reasoning：不给文本帧（MainScreen 不支持 think kind），仅 live 阶段提示
                if (live && item.optString("type") == "reasoning") listener.onPhase("thinking", "")
            }
        }
    }

    /** 2.7.0 之前旧协议帧（原实现保留：v0.35.0 client_hello/subscribe_v2 + transcript.ops 流程） */
    private fun handleOld(msg: JSONObject, text: String) {
        val type = msg.optString("type")
        when (type) {
            "ping" -> {
                val nonce = msg.optJSONObject("payload")?.optString("nonce") ?: return
                sendJson(JSONObject().put("type", "pong").put("payload", JSONObject().put("nonce", nonce)))
            }
            "ack" -> {
                val id = msg.optString("id")
                if (msg.optInt("code", 0) != 0) {
                    listener.onError(msg.optString("msg", "服务器拒绝请求"))
                    return
                }
                if (id == helloId) {
                    subId = "s-" + UUID.randomUUID().toString()
                    sendJson(
                        JSONObject()
                            .put("type", "subscribe_v2")
                            .put("id", subId)
                            .put(
                                "payload",
                                JSONObject()
                                    .put("session_id", sessionId)
                                    .put("transcript", JSONObject().put("*", "delta"))
                            )
                    )
                } else if (id == subId) {
                    AppLog.log("WS", "订阅成功 session=$sessionId")
                    listener.onOpen()
                }
            }
            "transcript.ops" -> {
                val p = msg.optJSONObject("payload") ?: return
                val ops = p.optJSONArray("ops") ?: return
                val kinds = StringBuilder()
                for (i in 0 until ops.length()) {
                    if (i > 0) kinds.append(',')
                    kinds.append(ops.optJSONObject(i)?.optString("op") ?: "?")
                }
                AppLog.log("WS", "transcript.ops x${ops.length()}: $kinds")
                dispatchOps(ops)
            }
            "transcript.reset" -> {
                AppLog.log("WS", "transcript.reset")
                // 迟订阅收不到进行中 turn 的 transcript.ops（实测 v0.37.2），
                // 但 reset 快照 meta.agent.phase 带实时阶段（running/streaming/tool_call/ended…）。
                // 多 agent 会发多条 reset：只取 main agent（agent_id=="main"，或无 agent_id 且 meta 非空）
                val p = msg.optJSONObject("payload")
                if (p != null) {
                    val meta = p.optJSONObject("snapshot")?.optJSONObject("meta")
                    val agentId = p.optString("agent_id", "")
                    if (agentId == "main" || (agentId.isEmpty() && meta != null && meta.length() > 0)) {
                        val agent = meta?.optJSONObject("agent")
                        val phase = agent?.optJSONObject("phase")
                        if (phase != null) {
                            AppLog.log("WS", "reset 快照 phase=${phase.optString("kind", "")}")
                            listener.onPhase(
                                kind = phase.optString("kind", ""),
                                stream = phase.optString("stream", "")
                            )
                        }
                        // 同层取上下文使用量（contextTokens/maxContextTokens）
                        if (agent != null && agent.has("contextTokens")) {
                            listener.onContextUsage(
                                agent.optLong("contextTokens", -1),
                                agent.optLong("maxContextTokens", -1)
                            )
                        }
                    }
                }
                listener.onTranscriptReset()
            }
            "event.session.work_changed" -> {
                val p = msg.optJSONObject("payload") ?: return
                AppLog.log("WS", "work_changed busy=${p.optBoolean("busy", false)}")
                listener.onWorkChanged(p.optBoolean("busy", false))
            }
            "error" -> {
                val p = msg.optJSONObject("payload")
                val errMsg = p?.optString("msg") ?: "WebSocket 错误"
                AppLog.log("WS", "error: $errMsg fatal=${p?.optBoolean("fatal", false)}")
                if (p?.optBoolean("fatal", false) == true) {
                    listener.onError(errMsg)
                }
            }
            else -> AppLog.log("WS", "收到消息 type=$type len=${text.length}")
        }
    }

    private fun dispatchOps(ops: JSONArray, envelopeSessionId: String = "") {
        for (i in 0 until ops.length()) {
            val op = ops.optJSONObject(i) ?: continue
            val p = op.optJSONObject("payload")
            val opSessionId = envelopeSessionId.ifEmpty {
                op.optString("session_id").ifEmpty {
                    op.optString("sessionId").ifEmpty { p?.optString("sessionId", "") ?: "" }
                }
            }
            if (opSessionId.isNotEmpty() && opSessionId != sessionId) continue
            when (op.optString("op")) {
                "frame.upsert" -> {
                    val frame = op.optJSONObject("frame") ?: continue
                    if (frame.optString("kind", "") == "tool") {
                        // 工具帧：信息在 name/state/input/inputText/display 里，text 为空
                        val display = frame.optJSONObject("display")
                        var summary = display?.optString("summary", "") ?: ""
                        if (summary.isEmpty()) summary = frame.optString("inputText", "")
                        if (summary.isEmpty()) summary = frame.opt("input")?.toString() ?: ""
                        summary = summary.replace('\n', ' ').replace('\r', ' ').trim()
                        if (summary.length > 80) summary = summary.take(80) + "…"
                        listener.onToolFrame(
                            turnId = op.optString("turnId", ""),
                            frameId = frame.optString("frameId", ""),
                            name = frame.optString("name", ""),
                            state = frame.optString("state", ""),
                            summary = summary
                        )
                        continue
                    }
                    listener.onFrameUpsert(
                        turnId = op.optString("turnId", ""),
                        frameId = frame.optString("frameId", ""),
                        kind = frame.optString("kind", ""),
                        role = frame.optString("role", ""),
                        text = frame.optString("text", "")
                    )
                }
                "append" -> {
                    val target = op.optJSONObject("target") ?: continue
                    if (target.optString("type") != "frame") continue
                    listener.onFrameAppend(
                        frameId = target.optString("frameId", ""),
                        offset = op.optLong("offset", 0),
                        text = op.optString("text", "")
                    )
                }
                "meta.merge" -> {
                    val agent = op.optJSONObject("meta")?.optJSONObject("agent") ?: continue
                    val phase = agent.optJSONObject("phase")
                    if (phase != null) {
                        listener.onPhase(
                            kind = phase.optString("kind", ""),
                            stream = phase.optString("stream", "")
                        )
                    }
                    // agent.contextTokens（可能无 phase 同发，二者独立处理）
                    if (agent.has("contextTokens") && !agent.isNull("contextTokens")) {
                        listener.onContextUsage(
                            agent.optLong("contextTokens", -1),
                            agent.optLong("maxContextTokens", -1)
                        )
                    }
                }
                "turn.upsert" -> {
                    val turn = op.optJSONObject("turn") ?: continue
                    val state = turn.optString("state", "")
                    val err = if (state == "failed") extractErrorMessage(turn)
                    else if (turn.isNull("error")) null else extractErrorMessage(turn)
                    listener.onTurnState(state, err)
                }
                "llm.failed" -> {
                    if (op.optString("agent_id", "main") != "main") continue
                    listener.onStreamError(op.optString("reason", ""), extractErrorMessage(op) ?: "LLM 调用失败")
                }
                "subagent.started", "subagent.event", "subagent.finished", "subagent.failed" -> dispatchSubagentOp(op)
                // 旧版兼容 op {"op":"subagent","event":{...}}：与结构化 subagent.* 同批下发，忽略避免重复计数
                "operation.updated" -> listener.onOperationUpdated(op)
                "context.usage" -> {
                    val p2 = op.optJSONObject("payload") ?: op
                    val used = nullableLong(p2, "usedTokens") ?: if (p2 !== op) nullableLong(op, "usedTokens") else null
                    val max = nullableLong(p2, "maxTokens") ?: if (p2 !== op) nullableLong(op, "maxTokens") else null
                    val isEstimate = (if (p2.has("isEstimate")) p2 else op).optBoolean("isEstimate", false)
                    listener.onContextUsageEvent(used, max, isEstimate)
                }
                "session.status" -> listener.onSessionStatus(op)
                "provider.event" -> listener.onProviderEvent(op)
            }
        }
    }

    private fun nullableLong(obj: JSONObject, key: String): Long? {
        if (!obj.has(key) || obj.isNull(key)) return null
        val v = obj.optLong(key, Long.MIN_VALUE)
        return if (v == Long.MIN_VALUE) null else v
    }

    private fun isSubagentOp(op: JSONObject): Boolean =
        op.optString("op") in setOf("subagent.started", "subagent.event", "subagent.finished", "subagent.failed")

    /** 解析桥端 subagent.started / subagent.event / subagent.finished 裸 op（旧 transcript.ops 与新 transcript.op 共用） */
    private fun dispatchSubagentOp(op: JSONObject) {
        val agentId = op.optString("agent_id", "")
        if (!SubagentTracker.isValidSubagentId(agentId)) return
        val type = op.optString("subagent_type", "")
        // flush_subagents 兜底 finished 无 parent_tool_call_id：保留 null 交 Tracker 按 agentId 归并
        val parentToolCallId = op.optString("parent_tool_call_id", "").takeIf {
            it.isNotEmpty() && it != "null"
        }
        val usage = parseSubagentUsage(op.optJSONObject("usage"))
        val event: SubagentStreamEvent = when (op.optString("op")) {
            "subagent.started" -> SubagentStreamEvent.Started(agentId, type, parentToolCallId, usage)
            "subagent.event" -> SubagentStreamEvent.Updated(
                agentId = agentId,
                subagentType = type,
                parentToolCallId = parentToolCallId,
                eventType = op.optString("event_type", ""),
                usage = usage
            )
            "subagent.finished" -> SubagentStreamEvent.Finished(agentId, type, parentToolCallId, usage)
            "subagent.failed" -> SubagentStreamEvent.Failed(
                agentId, type, parentToolCallId, extractErrorMessage(op) ?: "子代理执行失败", usage
            )
            else -> return
        }
        listener.onSubagentEvent(event)
    }

    companion object {
        private val NEW_COMPACT_OPS = setOf("operation.updated", "context.usage", "session.status")

        /** 从 turn / llm.failed / subagent.failed 载荷提取人类可读错误摘要：
         * 兼容 error 为字符串或 {"message": ..., "type"/"code": ...} 对象、end_reason、reason。 */
        internal fun extractErrorMessage(obj: JSONObject): String? {
            when (val err = obj.opt("error")) {
                is JSONObject -> {
                    val msg = err.optString("message").ifEmpty { err.optString("msg") }
                    if (msg.isNotEmpty()) return msg
                    val code = err.optString("code").ifEmpty { err.optString("type") }
                    if (code.isNotEmpty()) return code
                }
                is String -> if (err.isNotBlank() && err != "null") return err
            }
            for (key in listOf("error_message", "message", "end_reason", "reason")) {
                val v = obj.optString(key, "")
                if (v.isNotEmpty() && v != "null") return v
            }
            return null
        }
    }

    private fun parseSubagentUsage(obj: JSONObject?): SubagentUsage {
        if (obj == null) return SubagentUsage()
        val tokenUsage = obj.optJSONObject("token_usage")
        return SubagentUsage(
            contextUsage = if (obj.has("context_usage") && !obj.isNull("context_usage")) obj.optDouble("context_usage") else null,
            contextTokens = if (obj.has("context_tokens") && !obj.isNull("context_tokens")) obj.optLong("context_tokens") else null,
            maxContextTokens = if (obj.has("max_context_tokens") && !obj.isNull("max_context_tokens")) obj.optLong("max_context_tokens") else null,
            tokenInput = tokenUsage?.let {
                when {
                    it.has("input") && !it.isNull("input") -> it.optLong("input")
                    it.has("input_other") && !it.isNull("input_other") -> it.optLong("input_other")
                    else -> null
                }
            },
            tokenOutput = tokenUsage?.let {
                if (it.has("output") && !it.isNull("output")) it.optLong("output") else null
            }
        )
    }
}
