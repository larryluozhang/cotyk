package com.kimi.desktop

import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.RandomAccessFile
import java.nio.file.Files
import java.nio.file.attribute.BasicFileAttributes
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * X-ALIGN s1 本地会话索引：直扫 ~/.kimi-code/sessions/*/session_*/state.json，
 * 建立标题 + 首条用户消息 + 最近活动的内存索引（按 mtime 缓存，重复搜索零 IO 成本），
 * 侧边栏搜索框先走本索引即时过滤，再由服务端搜索合并补充（见 MainScreen.Sidebar）。
 *
 * state.json 字段（实测）：id/title/lastPrompt/cwd/createdAt/updatedAt/archived/isCustomTitle；
 * 首条用户消息：title 非自定义时即由首条 prompt 生成，自定义标题则回退读 wire.jsonl 头部首条 user 行。
 */
object SessionIndex {

    data class Entry(
        val id: String,
        val title: String,
        val firstUser: String,
        val updatedAtMillis: Long,
        val updatedAtText: String,
        val cwd: String,
        val archived: Boolean,
        val statePath: String
    )

    private val sessionsRoot: File
        get() = File(System.getProperty("user.home"), ".kimi-code/sessions")

    /** state.json 路径 → (mtime, length, Entry)；文件未变直接复用，避免每次键入全量重解析（length 防 mtime 同秒粒度） */
    private val cache = HashMap<String, Pair<LongArray, Entry>>()

    /** 可注入 root 供测试；生产用 ~/.kimi-code/sessions */
    internal fun scan(root: File = sessionsRoot): List<Entry> {
        if (!root.isDirectory) return emptyList()
        val out = ArrayList<Entry>()
        val stale = HashSet(cache.keys)
        val wdDirs = root.listFiles { f -> f.isDirectory } ?: return emptyList()
        for (wd in wdDirs) {
            val sdDirs = wd.listFiles { f -> f.isDirectory && f.name.startsWith("session_") } ?: continue
            for (sd in sdDirs) {
                val stateFile = File(sd, "state.json")
                if (!stateFile.isFile) continue
                stale.remove(stateFile.path)
                val stamp = Files.readAttributes(stateFile.toPath(), BasicFileAttributes::class.java).let {
                    longArrayOf(it.lastModifiedTime().toMillis(), it.lastModifiedTime().toInstant().nano.toLong(), it.size())
                }
                val cached = cache[stateFile.path]
                if (cached != null && cached.first.contentEquals(stamp)) {
                    out.add(cached.second)
                } else {
                    val entry = parse(stateFile) ?: continue
                    cache[stateFile.path] = stamp to entry
                    out.add(entry)
                }
            }
        }
        for (p in stale) cache.remove(p)
        return out
    }

    /** 关键词过滤：标题或首条用户消息命中即保留，按最近活动倒序，[limit] 条封顶 */
    fun search(entries: List<Entry>, query: String, limit: Int = 50): List<Entry> {
        val q = query.trim()
        if (q.isEmpty()) return emptyList()
        return entries.asSequence()
            .filter { it.title.contains(q, ignoreCase = true) || it.firstUser.contains(q, ignoreCase = true) }
            .sortedByDescending { it.updatedAtMillis }
            .take(limit)
            .toList()
    }

    private fun parse(stateFile: File): Entry? {
        val obj = try { JSONObject(stateFile.readText()) } catch (e: Exception) { return null }
        val id = obj.optString("id").removePrefix("session_")
        if (id.isEmpty()) return null
        val title = obj.optString("title")
        val lastPrompt = obj.optString("lastPrompt")
        val updated = obj.optLong("updatedAt", obj.optLong("createdAt", 0L))
        val wire = File(stateFile.parentFile, "agents/main/wire.jsonl")
        // 首条用户消息：有 lastPrompt 用它（多数会话就是它触发的首条），自定义标题则读 wire 头部
        val firstUser = when {
            lastPrompt.isNotEmpty() -> lastPrompt
            wire.isFile -> firstUserMessage(wire) ?: title
            else -> title
        }
        if (title.isEmpty() && firstUser.isEmpty()) return null
        val fmt = SimpleDateFormat("yyyy-MM-dd HH:mm", Locale.getDefault())
        return Entry(
            id = id, title = title, firstUser = firstUser,
            updatedAtMillis = updated, updatedAtText = if (updated > 0) fmt.format(Date(updated)) else "",
            cwd = obj.optString("cwd"), archived = obj.optBoolean("archived", false),
            statePath = stateFile.path
        )
    }

    /** wire.jsonl 头部首条 user 消息（最多读 256KB，找到即停；无则 null） */
    private fun firstUserMessage(wire: File, maxBytes: Long = 256 * 1024): String? {
        RandomAccessFile(wire, "r").use { raf ->
            val buf = ByteArray(64 * 1024)
            var pending = ByteArrayOutputStream()
            var read = 0L
            while (read < maxBytes) {
                val n = raf.read(buf)
                if (n < 0) break
                val take = minOf(n, (maxBytes - read).toInt())
                read += take
                var i = 0
                while (i < take) {
                    val nl = buf.indexOf('\n'.code.toByte(), i, take)
                    if (nl < 0) {
                        pending.write(buf, i, take - i); i = take
                    } else {
                        pending.write(buf, i, nl - i)
                        val msg = userMessageLine(pending.toString("UTF-8"))
                        if (msg != null) return msg
                        pending = ByteArrayOutputStream()
                        i = nl + 1
                    }
                }
            }
            return userMessageLine(pending.toString("UTF-8"))
        }
    }

    private fun userMessageLine(line: String): String? {
        if (!line.contains("\"role\":\"user\"")) return null
        val obj = try { JSONObject(line) } catch (e: Exception) { return null }
        val m = when (obj.optString("type")) {
            "agent.message.appended" -> {
                val wrap = obj.optJSONObject("message") ?: return null
                wrap.optJSONObject("message") ?: wrap
            }
            "context.append_message" ->
                obj.optJSONObject("message")?.let { it.optJSONObject("message") ?: it } ?: return null
            else -> return null
        }
        if (m.optString("role") != "user") return null
        val sb = StringBuilder()
        val content = m.optJSONArray("content") ?: return null
        for (b in (0 until content.length()).mapNotNull { content.optJSONObject(it) }) {
            if (b.optString("type") == "text") {
                if (sb.isNotEmpty()) sb.append('\n')
                sb.append(b.optString("text"))
            }
        }
        return sb.toString().trim().ifEmpty { null }
    }
}

private fun ByteArray.indexOf(b: Byte, from: Int, to: Int): Int {
    for (i in from until to) if (this[i] == b) return i
    return -1
}
