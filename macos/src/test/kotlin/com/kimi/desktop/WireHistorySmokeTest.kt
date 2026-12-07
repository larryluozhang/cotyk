package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertTrue
import java.io.File

/** 真实 wire.jsonl 冒烟（仅本机存在 ~/.kimi-code 会话时生效；CI 无该目录自动跳过） */
class WireHistorySmokeTest {

    @Test
    fun `真实会话 wire 直读顺序正确`() {
        val root = File(System.getProperty("user.home"), ".kimi-code/sessions")
        val wire = (root.listFiles() ?: emptyArray()).asSequence()
            .filter { it.isDirectory }
            .flatMap { (it.listFiles() ?: emptyArray()).asSequence() }
            .filter { it.isDirectory && it.name.startsWith("session_") }
            .map { File(it, "agents/main/wire.jsonl") }
            .firstOrNull { it.isFile } ?: return
        val reader = WireHistory.SessionReader(listOf(wire))
        val page = reader.readTail()
        assertTrue(page.messages.isNotEmpty(), "非空 wire 至少解析出一条消息")
        assertTrue(page.messages.zipWithNext().all { (a, b) -> a.timeMillis <= b.timeMillis }, "页内时间不减（行序=时序）")
        // 与 WS 实时帧衔接去重：同 id 消息在页内不重复出现
        assertTrue(page.messages.size == page.messages.map { it.id }.distinct().size, "页内 id 唯一")
    }
}
