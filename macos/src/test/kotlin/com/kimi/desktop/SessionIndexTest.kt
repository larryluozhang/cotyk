package com.kimi.desktop

import org.junit.Test
import java.io.File
import kotlin.io.path.createTempDirectory
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class SessionIndexTest {

    private val root = createTempDirectory("session-index-test").toFile()

    private fun writeSession(
        id: String,
        title: String,
        lastPrompt: String = "",
        updatedAt: Long = 1000L,
        wireFirstUser: String? = null
    ) {
        val sd = File(root, "wd_test/session_$id").apply { mkdirs() }
        val wireAgent = File(sd, "agents/main").apply { mkdirs() }
        File(sd, "state.json").writeText(
            """{"id":"session_$id","title":"$title","lastPrompt":"$lastPrompt","createdAt":900,
               "updatedAt":$updatedAt,"archived":false,"cwd":"/tmp/x","isCustomTitle":${wireFirstUser != null}}"""
        )
        if (wireFirstUser != null) {
            File(wireAgent, "wire.jsonl").writeText(
                """{"type":"metadata","time":900}
                   {"type":"agent.message.appended","time":901,"message":{"message":{"role":"user","content":[{"type":"text","text":"$wireFirstUser"}]}}}"""
            )
        }
    }

    @Test
    fun scanIndexesTitleLastPromptAndActivity() {
        writeSession("a", "磁盘空间查询", lastPrompt = "用 df -h 查磁盘", updatedAt = 5000)
        writeSession("b", "部署脚手架", updatedAt = 6000)
        val entries = SessionIndex.scan(root).sortedBy { it.id }
        assertEquals(2, entries.size)
        val a = entries.first { it.id == "a" }
        assertEquals("磁盘空间查询", a.title)
        assertEquals("用 df -h 查磁盘", a.firstUser)
        assertEquals(5000L, a.updatedAtMillis)
        assertTrue(a.updatedAtText.isNotBlank())
    }

    @Test
    fun customTitleSessionsFallBackToWireFirstUserMessage() {
        writeSession("c", "自定义标题", wireFirstUser = "修复搜索框的过滤延迟")
        val entries = SessionIndex.scan(root)
        assertEquals(1, entries.size)
        assertEquals("修复搜索框的过滤延迟", entries[0].firstUser)
    }

    @Test
    fun searchMatchesTitleOrFirstUserAndSortsByRecentActivity() {
        writeSession("old", "搜索旧会话", updatedAt = 1000)
        writeSession("new", "别的主题", lastPrompt = "谈谈本地搜索索引", updatedAt = 2000)
        val hits = SessionIndex.search(SessionIndex.scan(root), "搜索")
        assertEquals(listOf("new", "old"), hits.map { it.id })
    }

    @Test
    fun scanCachesUnchangedStateFilesAndDropsStaleEntries() {
        writeSession("a", "标题一")
        assertEquals(1, SessionIndex.scan(root).size)
        writeSession("a", "标题二")
        assertEquals("标题二", SessionIndex.scan(root).single().title)
        File(root, "wd_test/session_a").deleteRecursively()
        assertTrue(SessionIndex.scan(root).isEmpty())
    }
}
