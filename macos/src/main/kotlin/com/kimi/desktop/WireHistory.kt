package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.RandomAccessFile

/**
 * native kimi-code 本机会话历史直读：桥归一后历史统一走 9102 桥 API，
 * 本类仅保留为桥不可达时的兜底（HTTP 拉取失败且本机存在 wire.jsonl），
 * 直读 ~/.kimi-code/sessions/wd_xxx/session_<id>/agents/main/wire.jsonl。
 *
 * 文件 append-only = 行序即时序，可到 10 万+ 行。策略：
 * - 首次打开做一次流式索引（逐行丢弃，只记消息行起始字节偏移，内存恒定）；
 * - 渲染默认最后 100 条、向上翻页继续往前：都按偏移 seek 只读目标行，绝不整文件进内存；
 * - 刷新时文件只增，从上次索引长度起增量补扫。
 *
 * 相关行类型（实测）：
 * - agent.message.appended：完整对话流（user/assistant/tool），message.meta 带 source/promptId/createdAt；
 * - context.append_message：部分 user 消息（含 origin.kind=injection 注入标记），message.id 可与 meta.promptId 对上；
 * - 其余（loop_event/usage/interaction…）全部忽略。
 */
object WireHistory {

    private val sessionsRoot: File
        get() = File(System.getProperty("user.home"), ".kimi-code/sessions")

    /** 定位会话 agents/ 下全部 wire.jsonl（含 main 与 swarm 子代理目录），按文件名排序保证稳定；
     * 不存在（非本机会话/桥会话）返回空列表 → 调用方回退 HTTP */
    fun locateAll(sessionId: String): List<File> {
        if (sessionId.isEmpty()) return emptyList()
        if (!sessionsRoot.isDirectory) return emptyList()
        val want = HashSet<String>(listOf(sessionId, "session_$sessionId"))
        val wdDirs = sessionsRoot.listFiles { f -> f.isDirectory } ?: return emptyList()
        for (wd in wdDirs) {
            val sdDirs = wd.listFiles { f -> f.isDirectory && f.name.startsWith("session_") } ?: continue
            for (sd in sdDirs) {
                if (sd.name in want) {
                    val agents = File(sd, "agents")
                    // FIX-SUBAGENT-MIX：只读 agents/main 主线 wire——子代理（agent-xxx/）的
                    // wire 按时间归并会混入对话视图致"混排"（多子代理并行时爆发）；无 main 才回退全部
                    val mainWire = File(agents, "main/wire.jsonl").takeIf { it.isFile }
                    if (mainWire != null) return listOf(mainWire)
                    val wires = agents.listFiles { f -> f.isDirectory }?.mapNotNull { File(it, "wire.jsonl").takeIf { w -> w.isFile } }
                    return wires?.sortedBy { it.parentFile.name } ?: emptyList()
                }
            }
        }
        return emptyList()
    }

    /** 兼容旧调用：首个 wire 文件（main 目录排最前），无则 null */
    fun locate(sessionId: String): File? = locateAll(sessionId).firstOrNull()

    /** 一页历史（时间正序）；hasMore=更早还有未加载消息 */
    data class Page(val messages: List<ChatMessage>, val hasMore: Boolean, val startIndex: Int)

    private const val PAGE_SIZE = 100
    private const val TOOL_SUMMARY_MAX = 400

    /** 每会话一个 reader（AppState 持有）；offsets 随文件增长增量补齐 */
    class SessionReader(private val files: List<File>) {
        private class Entry(val time: Long, val fileIdx: Int, val offset: Long)
        /** 全局归并索引：swarm 会话 assistant 在 agents/<子代理>/wire.jsonl，聚合后按 time 排序 */
        private val entries = ArrayList<Entry>()
        private val indexedLens = LongArray(files.size)
        private var dirty = false

        val messageCount: Int get() = entries.size

        private fun lineTime(line: String): Long {
            // 行首 {"type":...,"time":123,...}——粗解析取 time，失败回退 Long.MAX_VALUE 保尾
            val key = "\"time\":"
            val k = line.indexOf(key)
            if (k < 0) return Long.MAX_VALUE
            var i = k + key.length
            var neg = false
            if (i < line.length && line[i] == '-') { neg = true; i++ }
            var v = 0L
            var any = false
            while (i < line.length && line[i].isDigit()) { v = v * 10 + (line[i] - '0'); any = true; i++ }
            return if (any) (if (neg) -v else v) else Long.MAX_VALUE
        }

        private fun ensureIndexed() {
            var appended = false
            for ((i, f) in files.withIndex()) {
                if (f.length() < indexedLens[i]) { entries.removeAll { it.fileIdx == i }; indexedLens[i] = 0; dirty = true } // 文件被轮转/重写
                scanFrom(f, indexedLens[i]) { lineStart, line ->
                    if (isMessageLine(line)) {
                        entries.add(Entry(lineTime(line), i, lineStart))
                        appended = true
                    }
                }
                indexedLens[i] = f.length()
            }
            if (appended || dirty) {
                entries.sortWith(compareBy({ it.time }, { it.fileIdx }, { it.offset }))
                dirty = false
            }
        }

        /** 最新一页（时间正序） */
        fun readTail(): Page {
            ensureIndexed()
            val start = maxOf(0, entries.size - PAGE_SIZE)
            return readRange(start)
        }

        /** FIX-SLIDING-TAIL：从 [startIndex] 读到文件尾（锚定刷新——窗口起点不随后续新增行滑动，
         * 消息不会从"历史+尾页"的夹缝中消失）。超过 [cap] 条时前进锚点（被跳过的最老部分落在锚点前，
         * 可经 readBefore 分页回看——LazyColumn 在 600+ 重组项时组合窗口崩坏只渲染首尾项，cap 即性能上限）。
         * 返回实际生效的起始索引。 */
        fun readFrom(startIndex: Int, cap: Int = 250): Page {
            ensureIndexed()
            var start = startIndex.coerceIn(0, entries.size)
            if (entries.size - start > cap) start = entries.size - cap
            val page = readRange(start)
            return Page(page.messages, start > 0, start)
        }

        /** 加载 [beforeIndex] 往前一页；beforeIndex 为上次已加载最早消息的索引 */
        fun readBefore(beforeIndex: Int): Page {
            ensureIndexed()
            val start = maxOf(0, beforeIndex - PAGE_SIZE)
            return readRange(start, endIndex = beforeIndex)
        }

        private fun readRange(startIndex: Int, endIndex: Int = entries.size): Page {
            if (startIndex >= endIndex) return Page(emptyList(), false, startIndex)
            val out = ArrayList<ChatMessage>(endIndex - startIndex)
            val seenIds = HashSet<String>()
            val pendingCardIds = ArrayDeque<String>()
            val rafs = files.map { RandomAccessFile(it, "r") }
            try {
                for (i in startIndex until endIndex) {
                    val e = entries[i]
                    val line = readLineAt(rafs[e.fileIdx], e.offset) ?: continue
                    val before = out.size
                    parseMessageLine(line, e.offset, pendingCardIds, out)
                    // 页内去重：按 id（append_message 与 appended 双份落盘）+ 按 (role,text) 近邻——
                    // D3 多文件归并后同一 user 消息可跨文件双份（id 体系不同：message.id vs promptId），
                    // 靠文本判重兜底（用户报"两条相同命令"实证）
                    for (j in out.size - 1 downTo before) {
                        val m = out[j]
                        val dupById = !seenIds.add(m.id)
                        val dupByText = m.toolName.isEmpty() && m.role != "tool" &&
                            j > 0 && out[j - 1].role == m.role && out[j - 1].text == m.text
                        if (dupById || dupByText) out.removeAt(j)
                    }
                }
            } finally {
                rafs.forEach { runCatching { it.close() } }
            }
            // 页尾仍挂起（会话中断在工具调用上）→ 以参数摘要收尾，不再等结果
            for (id in pendingCardIds) {
                val idx = out.indexOfFirst { it.id == id }
                if (idx >= 0) out[idx] = out[idx].copy(toolDone = true)
            }
            return Page(out, startIndex > 0, startIndex)
        }

        private fun isMessageLine(line: String): Boolean =
            line.startsWith("{\"type\":\"agent.message.appended\"") ||
                line.startsWith("{\"type\":\"context.append_message\"") ||
                (line.startsWith("{\"type\":\"context.append_loop_event\"") &&
                    (line.contains("\"content.part\"") || line.contains("\"tool.call\"")))

        private fun parseMessageLine(line: String, offset: Long, pendingCardIds: ArrayDeque<String>, out: MutableList<ChatMessage>) {
            val obj = try { JSONObject(line) } catch (e: Exception) { return }
            val time = obj.optLong("time", 0L)
            when (obj.optString("type")) {
                "context.append_loop_event" -> parseLoopEvent(obj, time, offset, pendingCardIds, out)
                "context.append_message" -> {
                    val m = obj.optJSONObject("message")?.let { it.optJSONObject("message") ?: it } ?: return
                    if (m.optString("role") != "user") return // assistant 不经此类型落盘（走 agent.message.appended）
                    val text = textBlocks(m.optJSONArray("content"))
                    if (text.isEmpty()) return
                    out.add(
                        ChatMessage(
                            id = m.optString("id").ifEmpty { "w$offset" },
                            role = "user", text = text, timeMillis = time,
                            muted = m.optJSONObject("origin")?.optString("kind") == "injection"
                        )
                    )
                }
                "agent.message.appended" -> {
                    val wrap = obj.optJSONObject("message") ?: return
                    val m = wrap.optJSONObject("message") ?: wrap
                    val meta = wrap.optJSONObject("meta") ?: JSONObject()
                    when (m.optString("role")) {
                        "user" -> {
                            val text = textBlocks(m.optJSONArray("content"))
                            if (text.isEmpty()) return
                            out.add(
                                ChatMessage(
                                    id = meta.optString("promptId").ifEmpty { "w$offset" },
                                    role = "user", text = text, timeMillis = time,
                                    // notify/injection 来源（调度器注入、通知触发的 user 行）弱化显示
                                    muted = meta.optString("source") !in setOf("input", "user", "")
                                )
                            )
                        }
                        "assistant" -> {
                            val content = m.optJSONArray("content") ?: JSONArray()
                            val think = StringBuilder()
                            val text = StringBuilder()
                            for (b in content.iter<JSONObject>()) {
                                when (b.optString("type")) {
                                    "think" -> think.append(b.optString("think"))
                                    "text" -> text.append(b.optString("text"))
                                }
                            }
                            if (think.isNotBlank()) {
                                out.add(ChatMessage("w${offset}t", "thinking", think.toString(), timeMillis = time))
                            }
                            if (text.isNotBlank()) {
                                out.add(ChatMessage("w$offset", "assistant", text.toString(), timeMillis = time))
                            }
                            val calls = m.optJSONArray("toolCalls") ?: JSONArray()
                            for (c in calls.iter<JSONObject>()) {
                                val callId = c.optString("id").ifEmpty { "w$offset#c${out.size}" }
                                out.add(
                                    ChatMessage(
                                        id = callId, role = "tool", text = toolSummary(c),
                                        timeMillis = time, toolName = c.optString("name").ifEmpty { "tool" },
                                        toolDone = false
                                    )
                                )
                                pendingCardIds.addLast(callId)
                            }
                        }
                        "tool" -> {
                            val result = textBlocks(m.optJSONArray("content"))
                            val id = pendingCardIds.removeFirstOrNull()
                            if (id != null) {
                                val idx = out.indexOfFirst { it.id == id }
                                if (idx >= 0) {
                                    out[idx] = out[idx].copy(
                                        text = result.take(TOOL_SUMMARY_MAX).ifEmpty { out[idx].text },
                                        toolDone = true
                                    )
                                }
                            } else if (result.isNotEmpty()) {
                                // 页头孤儿工具结果（配对的 assistant 在上一页）→ 弱化工具卡
                                out.add(
                                    ChatMessage("w$offset", "tool", result.take(TOOL_SUMMARY_MAX), timeMillis = time, toolName = "tool", muted = true)
                                )
                            }
                        }
                    }
                }
            }
        }

        /** loop_event 事件流：native kimi-code 的 assistant 正文走 content.part（turnId/step/block），
         * 不一定会再写 append_message 消息行——按 part 逐块产出（相邻 text part 由 UI 顺序呈现）。 */
        private fun parseLoopEvent(obj: JSONObject, time: Long, offset: Long, pendingCardIds: ArrayDeque<String>, out: MutableList<ChatMessage>) {
            val ev = obj.optJSONObject("event") ?: return
            when (ev.optString("type")) {
                "content.part" -> {
                    val part = ev.optJSONObject("part") ?: return
                    val uuid = ev.optString("uuid").ifEmpty { "w$offset" }
                    when (part.optString("type")) {
                        "text" -> {
                            val t = part.optString("text")
                            if (t.isNotBlank()) out.add(ChatMessage(uuid, "assistant", t, timeMillis = time))
                        }
                        "think" -> {
                            val t = part.optString("think")
                            if (t.isNotBlank()) out.add(ChatMessage("${uuid}t", "thinking", t, timeMillis = time))
                        }
                    }
                }
                "tool.call" -> {
                    val callId = ev.optString("toolCallId").ifEmpty { "w$offset#c${out.size}" }
                    if (pendingCardIds.contains(callId)) return
                    out.add(
                        ChatMessage(
                            id = callId, role = "tool",
                            text = ev.optJSONObject("args")?.optString("description")?.take(TOOL_SUMMARY_MAX) ?: "",
                            timeMillis = time,
                            toolName = ev.optString("name").ifEmpty { "tool" },
                            toolDone = false
                        )
                    )
                    pendingCardIds.addLast(callId)
                }
                "tool.result" -> {
                    val callId = ev.optString("toolCallId")
                    val result = ev.optString("result")
                    val idx = out.indexOfFirst { it.id == callId }
                    if (idx >= 0) {
                        out[idx] = out[idx].copy(text = result.take(TOOL_SUMMARY_MAX).ifEmpty { out[idx].text }, toolDone = true)
                    } else if (pendingCardIds.remove(callId)) {
                        // 卡片在本页之前：弱孤儿卡
                        out.add(ChatMessage("w$offset", "tool", result.take(TOOL_SUMMARY_MAX), timeMillis = time, toolName = "tool", muted = true))
                    }
                }
            }
        }
    }

    private inline fun <reified T> JSONArray.iter(): Iterable<T> =
        (0 until length()).mapNotNull { optJSONObject(it) as? T }

    private fun textBlocks(content: JSONArray?): String {
        if (content == null) return ""
        val sb = StringBuilder()
        for (b in content.iter<JSONObject>()) if (b.optString("type") == "text") {
            if (sb.isNotEmpty()) sb.append('\n')
            sb.append(b.optString("text"))
        }
        return sb.toString()
    }

    private fun toolSummary(call: JSONObject): String {
        val args = call.optString("arguments")
        return if (args.isEmpty()) "" else args.take(TOOL_SUMMARY_MAX)
    }

    /** 流式扫 [startOffset] 起的行（含尾部无换行残行）；逐行回调后即丢弃，内存恒定 */
    private fun scanFrom(file: File, startOffset: Long, onLine: (startOffset: Long, line: String) -> Unit) {
        val len = file.length()
        if (len <= startOffset) return
        RandomAccessFile(file, "r").use { raf ->
            raf.seek(startOffset)
            val chunk = ByteArray(1 shl 20)
            var pending = ByteArrayOutputStream()
            var lineStart = startOffset
            var cursor = startOffset
            while (true) {
                val n = raf.read(chunk)
                if (n < 0) break
                var i = 0
                while (i < n) {
                    val nl = chunk.indexOf('\n'.code.toByte(), i, n)
                    if (nl < 0) {
                        pending.write(chunk, i, n - i)
                        cursor += n - i
                        i = n
                    } else {
                        pending.write(chunk, i, nl - i)
                        val line = pending.toString("UTF-8")
                        pending = ByteArrayOutputStream()
                        cursor += nl - i + 1
                        onLine(lineStart, line)
                        lineStart = cursor
                        i = nl + 1
                    }
                }
            }
            if (pending.size() > 0) onLine(lineStart, pending.toString("UTF-8"))
        }
    }

    /** seek 到 [offset] 读一行（读到 '\n' 为止，UTF-8 解码）；文件已截短返回 null */
    private fun readLineAt(raf: RandomAccessFile, offset: Long): String? {
        if (offset >= raf.length()) return null
        raf.seek(offset)
        val buf = ByteArrayOutputStream()
        val b = ByteArray(4096)
        while (true) {
            val n = raf.read(b)
            if (n < 0) break
            for (i in 0 until n) {
                if (b[i] == '\n'.code.toByte()) return buf.toString("UTF-8")
                buf.write(b[i].toInt())
            }
        }
        return buf.toString("UTF-8")
    }
}

private fun ByteArray.indexOf(b: Byte, from: Int, to: Int): Int {
    for (i in from until to) if (this[i] == b) return i
    return -1
}
