package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue
import java.io.File
import java.nio.file.Files

class WireHistoryTest {

    private val tmp: File = Files.createTempDirectory("wiretest").toFile().apply { deleteOnExit() }

    private fun wireDir(sessionId: String): File {
        val home = tmp.resolve("home")
        val d = home.resolve(".kimi-code/sessions/wd_test/session_$sessionId/agents/main")
        d.mkdirs()
        System.setProperty("user.home", home.absolutePath)
        return d.resolve("wire.jsonl")
    }

    private fun appendedUser(text: String, promptId: String, time: Long, source: String = "input") =
        """{"type":"agent.message.appended","agentId":"main","time":$time,"message":{"meta":{"source":"$source","promptId":"$promptId","createdAt":"2026-11-22T10:00:00Z"},"message":{"role":"user","content":[{"type":"text","text":${textQuoted(text)}}],"toolCalls":[]}}}"""

    private val textQuoted: (String) -> String = { org.json.JSONObject.quote(it) }

    private fun appendedAssistant(text: String, time: Long, calls: List<Pair<String, String>> = emptyList(), think: String = ""): String {
        val callJson = calls.joinToString(",") { (id, name) ->
            """{"type":"function","id":"$id","name":"$name","arguments":"{\"cmd\":\"ls\"}"}"""
        }
        val thinkJson = if (think.isEmpty()) "" else """{"type":"think","think":${textQuoted(think)}},"""
        val textJson = if (text.isEmpty()) "" else """{"type":"text","text":${textQuoted(text)}}"""
        return """{"type":"agent.message.appended","agentId":"main","time":$time,"message":{"meta":{"source":"llm"},"message":{"role":"assistant","content":[$thinkJson$textJson],"toolCalls":[$callJson]}}}"""
    }

    private fun toolResult(text: String, time: Long) =
        """{"type":"agent.message.appended","agentId":"main","time":$time,"message":{"meta":{"source":"tool"},"message":{"role":"tool","content":[{"type":"text","text":${textQuoted(text)}}],"toolCalls":[]}}}"""

    private fun injectedUser(text: String, id: String, time: Long) =
        """{"type":"context.append_message","agentId":"main","time":$time,"message":{"role":"user","content":[{"type":"text","text":${textQuoted(text)}}],"toolCalls":[],"origin":{"kind":"injection"},"id":"$id"}}"""

    @Test
    fun `tail 页默认 100 条且 hasMore 正确`() {
        val f = wireDir("s1")
        // 60 轮 × (user + assistant + tool) = 180 条消息
        f.bufferedWriter().use { w ->
            repeat(60) { i ->
                w.write(appendedUser("问题$i", "msg_$i", 1000L + i)); w.write("\n")
                w.write(appendedAssistant("回答$i", 1001L + i, listOf("t$i" to "Bash"))); w.write("\n")
                w.write(toolResult("结果$i", 1002L + i)); w.write("\n")
                w.write("""{"type":"context.append_loop_event","event":{"type":"step.begin"}}"""); w.write("\n")
            }
        }
        val page = WireHistory.SessionReader(listOf(f)).readTail()
        assertEquals(100, page.messages.size)
        assertTrue(page.hasMore)
        // 顺序：尾部最后一条应为最后 tool 结果；倒数十条应跨越多轮且时间不减
        assertTrue(page.messages.last().timeMillis >= page.messages.first().timeMillis)
        // 最后一条是第 59 轮的 tool 结果卡
        val last = page.messages.last()
        assertEquals("tool", last.role)
        assertEquals("结果59", last.text)
        assertTrue(last.toolDone)
    }

    @Test
    fun `工具调用与结果配对为工具卡`() {
        val f = wireDir("s2")
        f.writeText(
            listOf(
                appendedUser("看下目录", "m0", 1),
                appendedAssistant("", 2, listOf("ta" to "Read", "tb" to "Grep"), think = "先读文件"),
                toolResult("文件内容 abc", 3),
                toolResult("grep 命中 2 行", 4)
            ).joinToString("\n") + "\n"
        )
        val msgs = WireHistory.SessionReader(listOf(f)).readTail().messages
        // think + 2 工具卡（配对回填结果）
        val cards = msgs.filter { it.toolName.isNotEmpty() }
        assertEquals(2, cards.size)
        assertEquals("Read", cards[0].toolName); assertEquals("文件内容 abc", cards[0].text); assertTrue(cards[0].toolDone)
        assertEquals("Grep", cards[1].toolName); assertEquals("grep 命中 2 行", cards[1].text)
        val think = msgs.first { it.role == "thinking" }
        assertEquals("先读文件", think.text)
    }

    @Test
    fun `注入消息弱化且与 appended 同 id 去重`() {
        val f = wireDir("s3")
        f.writeText(
            listOf(
                appendedUser("你好", "msg_x", 1),
                injectedUser("你好", "msg_x", 2),
                injectedUser("今天日期", "msg_y", 3)
            ).joinToString("\n") + "\n"
        )
        val msgs = WireHistory.SessionReader(listOf(f)).readTail().messages
        val users = msgs.filter { it.role == "user" }
        // context.append_message 与 appended 的 user 同 id（msg_x），reconcile distinctBy id 只留一份
        assertEquals(1, users.count { it.id == "msg_x" })
        assertEquals(1, users.count { it.id == "msg_y" })
        assertTrue(users.first { it.id == "msg_y" }.muted)
        assertFalse(users.first { it.id == "msg_x" }.muted)
    }

    @Test
    fun `readBefore 向前翻页且区间连续`() {
        val f = wireDir("s4")
        f.bufferedWriter().use { w ->
            repeat(120) { i -> w.write(appendedUser("q$i", "p$i", i.toLong())); w.write("\n") }
        }
        val reader = WireHistory.SessionReader(listOf(f))
        val tail = reader.readTail()
        assertEquals(100, tail.messages.size)
        assertEquals("q119", tail.messages.last().text)
        val older = reader.readBefore(tail.startIndex)
        assertEquals(20, older.messages.size)
        assertFalse(older.hasMore)
        assertEquals("q0", older.messages.first().text)
        // 时间正序跨页拼接
        assertEquals("q20", tail.messages.first().text)
    }

    @Test
    fun `空文件与会话目录缺失`() {
        val f = wireDir("s5")
        f.writeText("")
        val page = WireHistory.SessionReader(listOf(f)).readTail()
        assertTrue(page.messages.isEmpty())
        assertFalse(page.hasMore)
        // 不存在的会话：locate 返回 null（走 HTTP 回退）
        System.setProperty("user.home", tmp.resolve("home2").absolutePath)
        assertEquals(null, WireHistory.locate("nope"))
    }

    @Test
    fun `增量刷新：文件追加后补扫且不重复`() {
        val f = wireDir("s6")
        f.writeText(appendedUser("第一问", "p1", 1) + "\n")
        val reader = WireHistory.SessionReader(listOf(f))
        assertEquals(1, reader.readTail().messages.size)
        f.appendText(appendedAssistant("第一答", 2) + "\n")
        val page = reader.readTail()
        assertEquals(2, page.messages.size)
        assertEquals("第一答", page.messages.last().text)
    }
}
