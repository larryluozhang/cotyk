package com.kimi.mobile

import com.kimi.mobile.ChatActivity.CompactAction
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** Wave 3 compact 异步终态契约回归：Api.sessionAction body / 数字错误码信封、
 *  reduceCompactOperation 纯函数裁决、WsClient.dispatchOps 新 op 分发与 context.usage null 语义。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class CompactActionTest {

    private lateinit var server: MockWebServer

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
    }

    @After
    fun tearDown() {
        server.shutdown()
    }

    private fun base() = server.url("/").toString().removeSuffix("/")

    private fun envelope(code: Int, data: JSONObject? = null, msg: String = ""): MockResponse {
        val obj = JSONObject().put("code", code).put("msg", msg)
        if (data != null) obj.put("data", data)
        return MockResponse().setResponseCode(200).setBody(obj.toString())
    }

    @Test
    fun sessionAction_compactAsync_sendsAsyncTrueInBodyAndReturnsOperationData() {
        server.enqueue(
            envelope(0, JSONObject().put("operationId", "op_x").put("kind", "compact").put("state", "queued"))
        )
        val data = Api.sessionAction(base(), "tok", "s1", "compact", JSONObject().put("async", true))
        assertEquals("op_x", data.optString("operationId"))
        assertEquals("queued", data.optString("state"))

        val req = server.takeRequest()
        assertEquals("POST", req.method)
        assertEquals("/api/v1/sessions/s1:compact", req.path)
        assertEquals("Bearer tok", req.getHeader("Authorization"))
        assertNull(req.getHeader("Prefer"))
        val sent = JSONObject(req.body.readUtf8())
        assertTrue(sent.optBoolean("async", false))
        assertEquals("true", sent.get("async").toString())
    }

    @Test
    fun sessionAction_defaultBody_remainsEmptyJsonObject() {
        server.enqueue(envelope(0, JSONObject().put("id", "s2")))
        Api.sessionAction(base(), "tok", "s1", "archive")
        val req = server.takeRequest()
        assertEquals("/api/v1/sessions/s1:archive", req.path)
        assertEquals(0, JSONObject(req.body.readUtf8()).length())
    }

    @Test
    fun sessionAction_code40991_throwsApiExceptionWithRateLimitReason() {
        val reason = "APIProviderRateLimitError: 429 too many requests (rate limit exceeded)"
        server.enqueue(envelope(40991, msg = reason))
        val e = try {
            Api.sessionAction(base(), "tok", "s1", "compact", JSONObject().put("async", true))
            throw AssertionError("must throw ApiException on code=40991")
        } catch (ex: ApiException) {
            ex
        }
        assertEquals(200, e.httpCode)
        assertEquals(40991, e.businessCode)
        assertEquals("", e.errorCode)
        assertFalse(Api.isModelRejected(e))
        assertTrue(e.message.orEmpty().contains("APIProviderRateLimitError: 429 too many requests"))
        assertTrue(e.message.orEmpty().contains(reason))
    }

    @Test
    fun sessionAction_code40910And40990_preserveBusinessCodeAndData() {
        server.enqueue(envelope(40910, msg = "No messages to compact in current history."))
        val empty = try {
            Api.sessionAction(base(), "tok", "s1", "compact")
            throw AssertionError("must throw on 40910")
        } catch (ex: ApiException) {
            ex
        }
        assertEquals(40910, empty.businessCode)
        assertTrue(empty.message.orEmpty().contains("No messages to compact"))

        server.enqueue(envelope(40990, JSONObject().put("operationId", "op_bg").put("state", "running"), "压缩已受理，正在后台执行"))
        val pending = try {
            Api.sessionAction(base(), "tok", "s1", "compact")
            throw AssertionError("must throw on 40990")
        } catch (ex: ApiException) {
            ex
        }
        assertEquals(40990, pending.businessCode)
        assertEquals("op_bg", pending.data?.optString("operationId"))
        assertEquals("running", pending.data?.optString("state"))
    }

    @Test
    fun getSessionOperation_requestsSessionScopedOperationPathAndReturnsData() {
        val result = JSONObject().put("tokensBefore", 160000).put("tokensAfter", 42000)
        server.enqueue(
            envelope(
                0,
                JSONObject().put("operationId", "op_x").put("kind", "compact")
                    .put("state", "succeeded").put("result", result)
            )
        )
        val data = Api.getSessionOperation(base(), "tok", "s1", "op_x")
        assertEquals("op_x", data.optString("operationId"))
        assertEquals("succeeded", data.optString("state"))
        assertEquals(42000, data.getJSONObject("result").getInt("tokensAfter"))

        val req = server.takeRequest()
        assertEquals("GET", req.method)
        assertEquals("/api/v1/sessions/s1/operations/op_x", req.path)
        assertEquals("Bearer tok", req.getHeader("Authorization"))
    }

    @Test
    fun reduceCompactOperation_mapsAllTerminalAndNonTerminalStates() {
        val reducer = { state: String, error: Any? ->
            val op = JSONObject()
                .put("op", "operation.updated")
                .put("operationId", "op_1")
                .put("sessionId", "s1")
                .put("kind", "compact")
                .put("state", state)
            if (error != null) op.put("error", error)
            ChatActivity.reduceCompactOperation(op, "op_1")
        }

        assertEquals(CompactAction.Started, reducer("accepted", null))
        assertEquals(CompactAction.Started, reducer("queued", null))
        assertEquals(CompactAction.Started, reducer("running", null))
        assertEquals(CompactAction.Succeeded, reducer("succeeded", null))
        assertEquals(
            CompactAction.Failed("APIProviderRateLimitError: 429"),
            reducer("failed", JSONObject().put("code", "provider.rate_limit").put("message", "APIProviderRateLimitError: 429"))
        )
        assertEquals(CompactAction.Failed("plain failure"), reducer("failed", "plain failure"))
        assertEquals(CompactAction.Cancelled, reducer("cancelled", null))
        val unknown = reducer("unknown", null)
        assertEquals(CompactAction.Unknown, unknown)
        assertFalse(unknown is CompactAction.Succeeded)
        assertEquals(CompactAction.None, reducer("bogus_state", null))
    }

    @Test
    fun reduceCompactOperation_ignoresNonCompactKindAndMismatchedOperationId() {
        val forkDone = JSONObject()
            .put("op", "operation.updated")
            .put("operationId", "op_other")
            .put("kind", "fork")
            .put("state", "succeeded")
        assertEquals(CompactAction.None, ChatActivity.reduceCompactOperation(forkDone, "op_1"))
        assertEquals(CompactAction.None, ChatActivity.reduceCompactOperation(forkDone, null))

        val staleSucceeded = JSONObject()
            .put("operationId", "op_old")
            .put("kind", "compact")
            .put("state", "succeeded")
        assertEquals(CompactAction.None, ChatActivity.reduceCompactOperation(staleSucceeded, "op_current"))

        val currentSucceeded = JSONObject(staleSucceeded.toString()).put("operationId", "op_current")
        assertEquals(CompactAction.Succeeded, ChatActivity.reduceCompactOperation(currentSucceeded, "op_current"))
        assertEquals(CompactAction.Succeeded, ChatActivity.reduceCompactOperation(currentSucceeded, null))
    }

    @Test
    fun reduceCompactOperation_supportsNestedPayloadLayout() {
        val nested = JSONObject()
            .put("op", "operation.updated")
            .put(
                "payload",
                JSONObject()
                    .put("operationId", "op_n")
                    .put("kind", "compact")
                    .put("state", "failed")
                    .put("error", JSONObject().put("message", "nested error"))
            )
        assertEquals(
            CompactAction.Failed("nested error"),
            ChatActivity.reduceCompactOperation(nested, "op_n")
        )
    }

    private class RecordingListener : WsClient.Listener {
        val usageEvents = ArrayList<Pair<Long, Long>>()
        val operations = ArrayList<JSONObject>()
        val statuses = ArrayList<JSONObject>()
        var phases = 0

        override fun onOpen() {}
        override fun onClosed() {}
        override fun onAuthError() {}
        override fun onError(message: String) {}
        override fun onWorkChanged(busy: Boolean) {}
        override fun onPhase(kind: String, stream: String) { phases++ }
        override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) {}
        override fun onToolFrame(frameId: String, name: String, state: String, summary: String) {}
        override fun onFrameAppend(frameId: String, offset: Long, text: String) {}
        override fun onTurnState(state: String, error: String?) {}
        override fun onTranscriptReset() {}
        override fun onContextUsage(tokens: Long, maxTokens: Long) {
            usageEvents.add(tokens to maxTokens)
        }
        override fun onOperationUpdated(op: JSONObject) { operations.add(op) }
        override fun onSessionStatus(statusJson: JSONObject) { statuses.add(statusJson) }
    }

    @Test
    fun wsClientDispatchOps_routesNewOpsAndIgnoresNullContextUsageWithoutZeroing() {
        val listener = RecordingListener()
        val client = WsClient("http://127.0.0.1:1", "tok", "s1", listener)
        try {
            val m = WsClient::class.java.getDeclaredMethod("dispatchOps", JSONArray::class.java)
            m.isAccessible = true
            val ops = JSONArray()
                .put(JSONObject().put("op", "operation.updated").put("operationId", "op_ws").put("kind", "compact").put("state", "running"))
                .put(JSONObject().put("op", "context.usage").put("usedTokens", JSONObject.NULL).put("maxTokens", JSONObject.NULL))
                .put(JSONObject().put("op", "context.usage").put("usedTokens", 72000).put("maxTokens", 1048576))
                .put(JSONObject().put("op", "context.usage").put("payload", JSONObject().put("usedTokens", 80000).put("maxTokens", JSONObject.NULL)))
                .put(JSONObject().put("op", "session.status").put("sessionId", "s1").put("status", "idle").put("busy", false))
                .put(
                    JSONObject().put("op", "meta.merge").put(
                        "meta",
                        JSONObject().put(
                            "agent",
                            JSONObject().put("contextTokens", 80001).put("phase", JSONObject().put("kind", "running").put("stream", "text"))
                        )
                    )
                )
                .put(JSONObject().put("op", "unknown.future.op").put("foo", "bar"))
            m.invoke(client, ops)

            assertEquals(1, listener.operations.size)
            assertEquals("op_ws", listener.operations[0].optString("operationId"))
            assertEquals(1, listener.statuses.size)
            assertEquals("idle", listener.statuses[0].optString("status"))

            assertEquals(listOf(72000L to 1048576L, 80000L to 0L, 80001L to 0L), listener.usageEvents)
            assertEquals(1, listener.phases)
            assertTrue(listener.usageEvents.none { it.first == 0L && it.second == 0L })
        } finally {
            client.stop()
        }
    }

    @Test
    fun parseContextUsageTokens_handlesNullAndPositiveFields() {
        assertNull(parseContextUsageTokens(JSONObject().put("op", "context.usage").put("usedTokens", JSONObject.NULL)))
        assertEquals(100L to 0L, parseContextUsageTokens(JSONObject().put("usedTokens", 100)))
        assertEquals(0L to 200L, parseContextUsageTokens(JSONObject().put("maxTokens", 200)))
        assertEquals(100L to 200L, parseContextUsageTokens(JSONObject().put("usedTokens", 100).put("maxTokens", 200)))
        assertNotNull(parseContextUsageTokens(JSONObject().put("payload", JSONObject().put("usedTokens", 1))))
    }
}
