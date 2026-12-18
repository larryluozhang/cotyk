package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith

/** 压缩会话历史超时误报根治：compact 请求超时后重拉历史复核，历史已缩短则按成功处理。 */
class CompactTimeoutTest {

    /** canonical 单条消息（role+content.text 由 parseCanonicalItem 解析为可见气泡） */
    private fun msg(id: Int, role: String = "assistant", text: String = "m$id"): String =
        """{"id":"m$id","role":"$role","content":[{"type":"text","text":"$text"}]}"""

    /** /sessions 列表 JSON（getMessages 经 /messages 回退路径解析 items） */
    private fun pageJson(vararg msgs: String): String {
        val items = msgs.joinToString(",")
        return """{"code":0,"msg":"ok","data":{"items":[$items]}}"""
    }

    @Test
    fun compactTimeoutButActuallyCompletedIsTreatedAsSuccess() = kotlinx.coroutines.runBlocking {
        // compact 请求拖到超过 client 超时；重拉历史时已从 10 条缩成 2 条（压缩生效）
        var beforeCall = true
        LedgerTestServer { req ->
            when {
                // compact 端点挂起（睡眠远超 client 超时），迫使 client watchdog 关闭 socket → 超时 IOException
                req.method == "POST" && req.path == "/api/v1/sessions/s1:compact" -> {
                    Thread.sleep(1500)
                    LedgerTestResponse(pageJson(msg(1)))
                }
                // 老端点不识别 → 回退旧 GET /messages（无副作用，纯翻页说明）
                req.path.endsWith("/agents/main/turns") ->
                    LedgerTestResponse("""{"code":404,"msg":"not found"}""", code = 404)
                req.path == "/api/v1/sessions/s1/messages" -> {
                    val body = if (beforeCall) pageJson(msg(1), msg(2), msg(3), msg(4), msg(5), msg(6), msg(7), msg(8), msg(9), msg(10))
                    else pageJson(msg(1), msg(2)) // 压缩后：长历史被摘要成 2 条
                    beforeCall = false
                    LedgerTestResponse(body)
                }
                else -> LedgerTestResponse(pageJson(msg(1)))
            }
        }.use { server ->
            // 用很小超时注入，模拟 180s 超时场景（生产走 COMPACT_TIMEOUT_MS）
            val ok = Api.compactSession(server.url, "t", "s1", timeoutMs = 300)
            assertEquals(true, ok, "超时但历史已缩短应按成功处理")
        }
    }

    @Test
    fun compactTimeoutButHistoryUnchangedIsFailure() = kotlinx.coroutines.runBlocking {
        var beforeCall = true
        LedgerTestServer { req ->
            when {
                req.method == "POST" && req.path == "/api/v1/sessions/s1:compact" -> {
                    Thread.sleep(1500)
                    LedgerTestResponse(pageJson(msg(1)))
                }
                req.path.endsWith("/agents/main/turns") ->
                    LedgerTestResponse("""{"code":404,"msg":"not found"}""", code = 404)
                req.path == "/api/v1/sessions/s1/messages" -> {
                    // 压缩未生效：重拉仍 10 条
                    beforeCall = false
                    LedgerTestResponse(pageJson(msg(1), msg(2), msg(3), msg(4), msg(5), msg(6), msg(7), msg(8), msg(9), msg(10)))
                }
                else -> LedgerTestResponse(pageJson(msg(1)))
            }
        }.use { server ->
            val ex = assertFailsWith<ApiException> {
                Api.compactSession(server.url, "t", "s1", timeoutMs = 300)
            }
            kotlin.test.assertTrue(ex.message!!.contains("历史未见缩短"), "超时且历史未缩短应报失败：${ex.message}")
        }
    }
}
