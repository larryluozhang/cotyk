package com.kimi.desktop

import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/**
 * Stage 1 REST 只读子代理 turns 单测：
 * envelope 解析、tool_call/thinking/attachments 完整保留、before_ordinal 翻页拼接、
 * 40404 转录不存在与网络/HTTP 错误的区分、路径段安全校验。
 */
class ApiSubagentTurnsTest {

    private fun turnJson(ordinal: Int, agentId: String = "ab6a79f00"): String = """
        {
          "ordinal": $ordinal,
          "agent_id": "$agentId",
          "readonly": true,
          "items": [
            {
              "item_id": "u-$ordinal",
              "type": "user_message",
              "text": "只读排查任务 $ordinal",
              "created_at": "2026-12-19T06:00:00+08:00",
              "attachments": [{"kind": "image", "file_id": "file_abc$ordinal"}]
            },
            {
              "item_id": "th-$ordinal",
              "type": "thinking",
              "text": "先查文件",
              "created_at": "2026-12-19T06:00:01+08:00"
            },
            {
              "item_id": "tc-$ordinal",
              "type": "tool_call",
              "text": "",
              "created_at": "2026-12-19T06:00:02+08:00",
              "name": "Shell",
              "tool_name": "Shell",
              "tool_done": false,
              "status": "running"
            }
          ]
        }
    """.trimIndent()

    @Test
    fun `fetchSubagentTurns parses envelope preserving toolCall thinking attachments and meta`() {
        LedgerTestServer { req ->
            assertEquals("Bearer tok", req.authorization)
            assertEquals("/api/v1/sessions/session_s-sub/agents/ab6a79f00/turns", req.path)
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"turns":[${turnJson(3)},${turnJson(2)}],"has_more":true,
                   "meta":{"agent_id":"ab6a79f00","subagent_type":"explore","status":"running","description":"Finalize facts summary"}}}"""
            )
        }.use { server ->
            val page = Api.fetchSubagentTurns(server.url, "tok", "session_s-sub", "ab6a79f00", pageSize = 2)
            assertTrue(page.hasMore)
            assertEquals(2, page.oldestOrdinal)
            assertEquals("Finalize facts summary", page.metaDescription)
            assertEquals("explore", page.metaSubagentType)
            assertEquals("running", page.metaStatus)
            assertEquals(listOf(3, 2), page.turns.map { it.ordinal })
            assertTrue(page.turns.all { it.readonly && it.agentId == "ab6a79f00" })

            val items = page.turns.first().items
            assertEquals(listOf("user_message", "thinking", "tool_call"), items.map { it.type })
            assertEquals("file_abc3", items[0].attachments.single().fileId)
            assertEquals("image", items[0].attachments.single().kind)
            assertEquals("先查文件", items[1].text)
            val tool = items[2]
            assertEquals("Shell", tool.name)
            assertEquals("Shell", tool.toolName)
            assertFalse(tool.toolDone)
            assertEquals("running", tool.status)
            assertEquals("", tool.text, "无 text 的 tool_call 也必须保留")

            // 取本页最旧 turn ordinal 作为下一页 before_ordinal
            val nextCursor = page.oldestOrdinal!!
            val page2 = Api.fetchSubagentTurns(
                server.url, "tok", "session_s-sub", "ab6a79f00",
                pageSize = 2, beforeOrdinal = nextCursor
            )
            assertNotNull(page2)
        }
        // LedgerTestServer 只记 path 不含 query，用原始请求行核对 query 拼接
        val raw = captureRawRequest { base ->
            Api.fetchSubagentTurns(base, "tok", "session_s-sub", "ab6a79f00", pageSize = 2, beforeOrdinal = 2)
        }
        assertTrue(
            raw.startsWith("GET /api/v1/sessions/session_s-sub/agents/ab6a79f00/turns?page_size=2&before_ordinal=2 HTTP/1.1"),
            "raw=$raw"
        )
    }

    @Test
    fun `fetchSubagentTurns delegates main to main turns endpoint`() {
        LedgerTestServer {
            LedgerTestResponse("""{"code":0,"msg":"","data":{"turns":[{"ordinal":1,"items":[]}],"has_more":false}}""")
        }.use { server ->
            val page = Api.fetchSubagentTurns(server.url, "tok", "s1", "main", beforeOrdinal = 5)
            assertEquals("/api/v1/sessions/s1/agents/main/turns", server.requests.last().path)
            assertEquals("", page.metaDescription)
            assertEquals(1, page.turns.size)
        }
        val raw = captureRawRequest { base ->
            Api.fetchSubagentTurns(base, "tok", "s1", "main", beforeOrdinal = 5)
        }
        assertTrue(
            raw.startsWith("GET /api/v1/sessions/s1/agents/main/turns?page_size=50&before_ordinal=5 HTTP/1.1"),
            "raw=$raw"
        )
    }

    private fun captureRawRequest(block: (String) -> Unit): String {
        val serverSocket = java.net.ServerSocket(0, 1, java.net.InetAddress.getByName("127.0.0.1"))
        val body = """{"code":0,"msg":"","data":{"turns":[],"has_more":false}}""".toByteArray(Charsets.UTF_8)
        val thread = Thread({
            runCatching {
                serverSocket.accept().use { socket ->
                    val input = socket.getInputStream()
                    val head = StringBuilder()
                    while (true) {
                        val b = input.read()
                        if (b < 0) break
                        head.append(b.toChar())
                        if (head.endsWith("\r\n\r\n")) break
                    }
                    capturedRequestLine = head.lineSequence().first()
                    socket.getOutputStream().write(
                        ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ${body.size}\r\nConnection: close\r\n\r\n")
                            .toByteArray(Charsets.US_ASCII) + body
                    )
                }
            }
        }, "raw-http-capture").apply { isDaemon = true; start() }
        try {
            block("http://127.0.0.1:${serverSocket.localPort}")
            thread.join(5000)
        } finally {
            serverSocket.close()
        }
        return capturedRequestLine
    }

    @Volatile private var capturedRequestLine: String = ""

    @Test
    fun `40404 transcript missing throws ApiBusinessException distinct from http and auth errors`() {
        LedgerTestServer { req ->
            when {
                req.path.contains("missing-agent") ->
                    LedgerTestResponse("""{"code":40404,"msg":"子代理转录不存在","data":{}}""", 200)
                req.path.contains("bad-agent") ->
                    LedgerTestResponse("""{"code":40001,"msg":"非法的 agent_id","data":{}}""", 400)
                else -> LedgerTestResponse("""{"detail":"bad token"}""", 401)
            }
        }.use { server ->
            val missing = assertFailsWith<ApiBusinessException> {
                Api.fetchSubagentTurns(server.url, "tok", "s1", "missing-agent")
            }
            assertEquals(40404, missing.businessCode)
            assertEquals(200, missing.httpCode)
            assertEquals("子代理转录不存在", missing.message)

            val bad = assertFailsWith<ApiBusinessException> {
                Api.fetchSubagentTurns(server.url, "tok", "s1", "bad-agent")
            }
            assertEquals(40001, bad.businessCode)
            assertEquals(400, bad.httpCode)

            val auth = assertFailsWith<ApiException> {
                Api.fetchSubagentTurns(server.url, "bad", "s1", "ab6a79f00")
            }
            assertFalse(auth is ApiBusinessException)
            assertEquals(401, auth.httpCode)
        }
    }

    @Test
    fun `empty turns page has null oldestOrdinal and unsafe path segments rejected before network`() {
        LedgerTestServer { LedgerTestResponse("""{"code":0,"msg":"","data":{"turns":[],"has_more":false}}""") }.use { server ->
            val page = Api.fetchSubagentTurns(server.url, "tok", "s1", "ab6a79f00")
            assertNull(page.oldestOrdinal)
            assertFalse(page.hasMore)
            assertTrue(page.turns.isEmpty())
        }
        assertFailsWith<IllegalArgumentException> { Api.fetchSubagentTurns("http://127.0.0.1:1", "t", "../s1", "ab6a79f00") }
        assertFailsWith<IllegalArgumentException> { Api.fetchSubagentTurns("http://127.0.0.1:1", "t", "s/1", "ab6a79f00") }
        assertFailsWith<IllegalArgumentException> { Api.fetchSubagentTurns("http://127.0.0.1:1", "t", "s1", "../main") }
        assertFailsWith<IllegalArgumentException> { Api.fetchSubagentTurns("http://127.0.0.1:1", "t", "s1", "a/b") }
        assertFailsWith<IllegalArgumentException> { Api.fetchSubagentTurns("http://127.0.0.1:1", "t", "s1", "") }
    }

    @Test
    fun `parseSubagentTurnsPage handles tool_name fallback and absent meta`() {
        val data = JSONObject(
            """{"turns":[{"ordinal":9,"items":[{"item_id":"t1","type":"tool_call","text":"ok","name":"Read","status":"ended"}]}],"has_more":false}"""
        )
        val page = Api.parseSubagentTurnsPage(data, agentId = "a9")
        val item = page.turns.single().items.single()
        assertEquals("Read", item.toolName)
        assertTrue(item.toolDone)
        assertEquals("ended", item.status)
        assertEquals("", page.metaDescription)
        assertEquals(9, page.oldestOrdinal)
    }
}
