package com.kimi.desktop

import java.io.IOException
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

/** 异步 compact（async=true）协议契约：立即返回 operationId，失败抛 ApiBusinessException，超时不再按历史条数判成功。 */
class CompactTimeoutTest {

    @Test
    fun compactSessionSendsAsyncTrueAndReturnsOperationData() {
        LedgerTestServer { req ->
            if (req.method == "POST" && req.path == "/api/v1/sessions/s1:compact") {
                LedgerTestResponse(
                    """{"code":0,"msg":"","data":{"operationId":"op_abc123","kind":"compact","state":"accepted","sessionId":"s1"}}"""
                )
            } else {
                LedgerTestResponse("""{"code":404,"msg":"not found"}""", code = 404)
            }
        }.use { server ->
            val data = Api.compactSession(server.url, "t", "s1")
            assertEquals("op_abc123", data.optString("operationId"))
            assertEquals("accepted", data.optString("state"))
            assertEquals(1, server.requests.size)
            val req = server.requests.single()
            assertEquals("POST", req.method)
            assertEquals("/api/v1/sessions/s1:compact", req.path)
            assertEquals(true, req.json().optBoolean("async"))
            assertEquals("Bearer t", req.authorization)
        }
    }

    @Test
    fun compactSessionBusiness40991ThrowsApiBusinessException() {
        LedgerTestServer { req ->
            LedgerTestResponse("""{"code":40991,"msg":"provider.compaction_failed: 429 rate limit","data":{}}""")
        }.use { server ->
            val ex = assertFailsWith<ApiBusinessException> {
                Api.compactSession(server.url, "t", "s1")
            }
            assertEquals(40991, ex.code0)
            assertEquals(40991, ex.businessCode)
            assertEquals(200, ex.httpCode)
            assertTrue(ex.message!!.contains("429 rate limit"), "message 应包含真实原因：${ex.message}")
            // 业务失败不得再回拉历史消息做兜底
            assertEquals(1, server.requests.size)
        }
    }

    @Test
    fun compactSessionNetworkTimeoutThrowsIOExceptionWithoutHistoryFallback() {
        LedgerTestServer { req ->
            if (req.method == "POST" && req.path == "/api/v1/sessions/s1:compact") {
                Thread.sleep(1500)
            }
            LedgerTestResponse("""{"code":0,"data":{"items":[]}}""")
        }.use { server ->
            assertFailsWith<IOException> {
                Api.compactSession(server.url, "t", "s1", timeoutMs = 300)
            }
            assertEquals(1, server.requests.size, "超时后不得调用 getMessages 复核")
            assertTrue(server.requests.single().path.endsWith(":compact"))
        }
    }

    @Test
    fun compactSessionGetSessionOperationReadsState() {
        LedgerTestServer { req ->
            if (req.method == "GET" && req.path == "/api/v1/sessions/s1/operations/op_abc123") {
                LedgerTestResponse(
                    """{"code":0,"msg":"","data":{"operationId":"op_abc123","kind":"compact","state":"succeeded","sessionId":"s1","error":null,"result":{"tokensBefore":160000,"tokensAfter":42000,"compactedCount":19}}}"""
                )
            } else {
                LedgerTestResponse("""{"code":404,"msg":"not found"}""", code = 404)
            }
        }.use { server ->
            val data = Api.getSessionOperation(server.url, "t", "s1", "op_abc123")
            assertEquals("succeeded", data.optString("state"))
            assertEquals("op_abc123", data.optString("operationId"))
            assertEquals(42000L, data.optJSONObject("result")!!.optLong("tokensAfter"))
            assertEquals(1, server.requests.size)
            assertEquals("GET", server.requests.single().method)
        }
    }
}
