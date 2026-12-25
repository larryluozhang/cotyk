package com.kimi.desktop

import java.io.File
import java.lang.reflect.InvocationTargetException
import java.lang.reflect.Method
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class CompactOperationTest {

    private class Recorder : WsClient.Listener {
        val operations = mutableListOf<JSONObject>()
        val usageEvents = mutableListOf<Triple<Long?, Long?, Boolean>>()
        val legacyUsage = mutableListOf<Pair<Long, Long>>()
        val sessionStatuses = mutableListOf<JSONObject>()
        val turns = mutableListOf<Pair<String, String?>>()

        override fun onOpen() {}
        override fun onClosed() {}
        override fun onAuthError() {}
        override fun onError(message: String) {}
        override fun onWorkChanged(busy: Boolean) {}
        override fun onPhase(kind: String, stream: String) {}
        override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) {}
        override fun onFrameAppend(frameId: String, offset: Long, text: String) {}
        override fun onToolFrame(turnId: String, frameId: String, name: String, state: String, summary: String) {}
        override fun onTurnState(state: String, error: String?) { turns.add(state to error) }
        override fun onTranscriptReset() {}

        override fun onContextUsage(contextTokens: Long, maxContextTokens: Long) {
            legacyUsage.add(contextTokens to maxContextTokens)
        }

        override fun onContextUsageEvent(usedTokens: Long?, maxTokens: Long?, isEstimate: Boolean) {
            usageEvents.add(Triple(usedTokens, maxTokens, isEstimate))
            if (usedTokens != null && usedTokens > 0) {
                legacyUsage.add(usedTokens to (maxTokens ?: -1L))
            }
        }

        override fun onOperationUpdated(op: JSONObject) { operations.add(op) }
        override fun onSessionStatus(sessionStatus: JSONObject) { sessionStatuses.add(sessionStatus) }
    }

    @BeforeTest
    fun setUp() {
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    @AfterTest
    fun tearDown() {
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    private fun oldClient(rec: Recorder): WsClient = WsClient("http://127.0.0.1:1", "t", "s1", rec)

    private fun deliverOld(ws: WsClient, vararg ops: JSONObject) {
        val method: Method = WsClient::class.java.getDeclaredMethod("handleOld", JSONObject::class.java, String::class.java)
        method.isAccessible = true
        val frame = JSONObject()
            .put("type", "transcript.ops")
            .put("payload", JSONObject().put("ops", JSONArray().apply { ops.forEach { put(it) } }))
        try {
            method.invoke(ws, frame, frame.toString())
        } catch (e: InvocationTargetException) {
            throw (e.cause ?: e)
        }
    }

    private fun opFrame(vararg ops: JSONObject): JSONObject =
        JSONObject()
            .put("type", "transcript.ops")
            .put("payload", JSONObject().put("ops", JSONArray().apply { ops.forEach { put(it) } }))

    @Test
    fun operationUpdatedRunningAndSucceededDispatchedFromHandleOld() {
        val rec = Recorder()
        val ws = oldClient(rec)
        val running = JSONObject()
            .put("op", "operation.updated")
            .put("operationId", "op_1")
            .put("sessionId", "s1")
            .put("kind", "compact")
            .put("state", "running")
        val succeeded = JSONObject()
            .put("op", "operation.updated")
            .put("operationId", "op_1")
            .put("sessionId", "s1")
            .put("kind", "compact")
            .put("state", "succeeded")
        deliverOld(ws, running, succeeded)

        assertEquals(2, rec.operations.size)
        assertEquals("running", rec.operations[0].optString("state"))
        assertEquals("succeeded", rec.operations[1].optString("state"))
        assertEquals("op_1", rec.operations[1].optString("operationId"))
    }

    @Test
    fun operationUpdatedFailedErrorMessageReadableAndNestedPayloadSupported() {
        val rec = Recorder()
        val ws = oldClient(rec)
        deliverOld(
            ws,
            JSONObject()
                .put("op", "operation.updated")
                .put("operationId", "op_fail")
                .put("kind", "compact")
                .put("state", "failed")
                .put("error", JSONObject().put("code", "provider.compaction_failed").put("message", "429 rate limit exceeded")),
            JSONObject()
                .put("op", "operation.updated")
                .put("payload", JSONObject()
                    .put("operationId", "op_fail2")
                    .put("sessionId", "s1")
                    .put("kind", "compact")
                    .put("state", "failed")
                    .put("error", JSONObject().put("message", "nested failure")))
        )
        assertEquals(2, rec.operations.size)
        assertEquals("429 rate limit exceeded", rec.operations[0].optJSONObject("error")!!.optString("message"))
        assertEquals("nested failure", rec.operations[1].optJSONObject("payload")!!.optJSONObject("error")!!.optString("message"))
    }

    @Test
    fun contextUsageSupportsFlatAndNestedPayloadAndNullDoesNotClearUsage() {
        val rec = Recorder()
        val ws = oldClient(rec)
        deliverOld(
            ws,
            JSONObject().put("op", "context.usage").put("usedTokens", 72_000L).put("maxTokens", 1_048_576L).put("isEstimate", false),
            JSONObject().put("op", "context.usage").put("payload", JSONObject()
                .put("usedTokens", 80_000L).put("maxTokens", 200_000L).put("isEstimate", true)),
            JSONObject().put("op", "context.usage").put("usedTokens", JSONObject.NULL).put("maxTokens", JSONObject.NULL)
        )
        assertEquals(3, rec.usageEvents.size)
        assertEquals(Triple(72_000L, 1_048_576L, false), rec.usageEvents[0])
        assertEquals(Triple(80_000L, 200_000L, true), rec.usageEvents[1])
        assertEquals(Triple<Long?, Long?, Boolean>(null, null, false), rec.usageEvents[2])
        // null 用量不会触发把已有显示覆盖成 0 的 onContextUsage
        assertEquals(listOf(72_000L to 1_048_576L, 80_000L to 200_000L), rec.legacyUsage)
        assertFalse(rec.legacyUsage.any { it.first == 0L })
    }

    @Test
    fun sessionStatusAndSessionFilteringWorkForNewOps() {
        val rec = Recorder()
        val ws = oldClient(rec)
        deliverOld(
            ws,
            JSONObject().put("op", "operation.updated").put("sessionId", "other_session").put("kind", "compact").put("state", "succeeded"),
            JSONObject().put("op", "context.usage").put("sessionId", "other_session").put("usedTokens", 999),
            JSONObject().put("op", "session.status").put("sessionId", "other_session").put("busy", false),
            JSONObject().put("op", "operation.updated").put("session_id", "s1").put("operationId", "op_s1").put("kind", "compact").put("state", "running"),
            JSONObject().put("op", "session.status").put("sessionId", "s1").put("status", "running").put("busy", true)
        )
        assertEquals(1, rec.operations.size)
        assertEquals("op_s1", rec.operations[0].optString("operationId"))
        assertTrue(rec.usageEvents.isEmpty(), "其他会话的 context.usage 不应触发回调")
        assertEquals(1, rec.sessionStatuses.size)
        assertTrue(rec.sessionStatuses[0].optBoolean("busy"))
    }

    @Test
    fun unknownOpsAreSilentlyIgnoredWithoutCrash() {
        val rec = Recorder()
        val ws = oldClient(rec)
        deliverOld(
            ws,
            JSONObject().put("op", "totally.unknown.op").put("foo", "bar"),
            JSONObject().put("op", "future.compact.thing").put("state", "weird"),
            JSONObject().put("op", "turn.upsert").put("turn", JSONObject().put("state", "running"))
        )
        assertTrue(rec.operations.isEmpty())
        assertTrue(rec.usageEvents.isEmpty())
        assertEquals(listOf<Pair<String, String?>>("running" to null), rec.turns)
    }

    @Test
    fun handleNewTranscriptOpsDispatchesThreeNewOpsWithoutBreakingOtherFrames() {
        val rec = Recorder()
        val ws = WsClient("http://127.0.0.1:1", "t", "s1", rec).apply { forceNewProtoForTest() }
        ws.handleNew(
            opFrame(
                JSONObject().put("op", "operation.updated").put("operationId", "op_n1").put("kind", "compact").put("state", "running"),
                JSONObject().put("op", "context.usage").put("usedTokens", 500L).put("maxTokens", 1000L),
                JSONObject().put("op", "session.status").put("status", "idle").put("busy", false),
                JSONObject().put("op", "llm.failed").put("reason", "APIError").put("error", "should not double dispatch")
            )
        )
        assertEquals(1, rec.operations.size)
        assertEquals(1, rec.usageEvents.size)
        assertEquals(1, rec.sessionStatuses.size)
        assertTrue(rec.turns.isEmpty(), "handleNew 中非新三类 op（如 llm.failed）不应被重复分派")

        // 平铺 ops 数组布局也兼容
        ws.handleNew(
            JSONObject().put("type", "transcript.ops")
                .put("session_id", "s1")
                .put("ops", JSONArray().put(JSONObject().put("op", "operation.updated").put("operationId", "op_n2").put("state", "succeeded")))
        )
        assertEquals(2, rec.operations.size)
        assertEquals("op_n2", rec.operations[1].optString("operationId"))
    }

    @Test
    fun reduceCompactStateProducesCorrectEffectsForAllTerminalStates() {
        val running = reduceCompactState(
            currentCompacting = false,
            currentOpId = null,
            op = JSONObject().put("op", "operation.updated").put("kind", "compact").put("operationId", "op_a").put("state", "running")
        )!!
        assertTrue(running.compacting)
        assertEquals("op_a", running.operationId)
        assertNull(running.notice)

        val succeeded = reduceCompactState(
            currentCompacting = true,
            currentOpId = "op_a",
            op = JSONObject().put("op", "operation.updated").put("kind", "compact").put("operationId", "op_a").put("state", "succeeded")
        )!!
        assertFalse(succeeded.compacting)
        assertTrue(succeeded.isSuccess)
        assertTrue(succeeded.refreshHistory)
        assertTrue(succeeded.notice!!.contains("已压缩"))

        val failed = reduceCompactState(
            currentCompacting = true,
            currentOpId = "op_a",
            op = JSONObject().put("op", "operation.updated").put("kind", "compact").put("operationId", "op_a")
                .put("state", "failed").put("error", JSONObject().put("message", "额度耗尽"))
        )!!
        assertFalse(failed.compacting)
        assertFalse(failed.isSuccess)
        assertTrue(failed.isError)
        assertFalse(failed.refreshHistory)
        assertTrue(failed.notice!!.contains("额度耗尽"))

        val cancelled = reduceCompactState(
            currentCompacting = true,
            currentOpId = "op_a",
            op = JSONObject().put("op", "operation.updated").put("kind", "compact").put("operationId", "op_a").put("state", "cancelled")
        )!!
        assertFalse(cancelled.compacting)
        assertTrue(cancelled.notice!!.contains("压缩已取消"))
        assertFalse(cancelled.isSuccess)

        val unknown = reduceCompactState(
            currentCompacting = true,
            currentOpId = "op_a",
            op = JSONObject().put("op", "operation.updated").put("kind", "compact").put("operationId", "op_a").put("state", "unknown")
        )!!
        assertFalse(unknown.compacting)
        assertFalse(unknown.isSuccess, "unknown 绝不能显示为成功")
        assertFalse(unknown.refreshHistory)
        assertTrue(unknown.notice!!.contains("待确认"))

        // payload 嵌套布局兼容
        val nested = reduceCompactState(
            currentCompacting = true,
            currentOpId = "op_a",
            op = JSONObject().put("op", "operation.updated")
                .put("payload", JSONObject().put("kind", "compact").put("operationId", "op_a").put("state", "succeeded"))
        )!!
        assertTrue(nested.isSuccess)

        // 迟到旧 operationId / 非 compact kind / 其他 session 全部忽略
        assertNull(reduceCompactState(true, "op_new", JSONObject().put("kind", "compact").put("operationId", "op_old").put("state", "succeeded")))
        assertNull(reduceCompactState(true, "op_a", JSONObject().put("kind", "fork").put("operationId", "op_a").put("state", "succeeded")))
        assertNull(
            reduceCompactState(
                true,
                "op_a",
                JSONObject().put("kind", "compact").put("operationId", "op_a").put("sessionId", "other").put("state", "succeeded"),
                sessionId = "s1"
            )
        )
    }

    @Test
    fun handleCompactOperationUpdateAppliesStateAndMessagesOnlyOnMatchingTerminal() = runBlocking {
        LedgerTestServer { req ->
            when {
                req.path.endsWith("/agents/main/turns") -> LedgerTestResponse("""{"code":404,"msg":"not found"}""", code = 404)
                req.path.endsWith("/prompts") -> LedgerTestResponse("""{"code":0,"data":{"active":null,"queued":[]}}""")
                else -> LedgerTestResponse("""{"code":0,"data":{"items":[]}}""")
            }
        }.use { server ->
            val state = AppState()
            val profile = HostProfile(id = "p-compact", name = "CompactBridge", url = server.url, token = "", type = "kimi")
            Prefs.upsertProfile(profile)
            Prefs.setActiveProfile(profile.id)
            state.profiles = listOf(profile)
            state.activeProfileId = profile.id
            state.activeSessionId = "s1"
            state.compacting = true
            state.compactOperationId = "op_1"
            val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

            // running 只保持压缩中，不弹成功
            handleCompactOperationUpdate(
                state,
                "s1",
                JSONObject().put("kind", "compact").put("operationId", "op_1").put("state", "running"),
                scope
            )
            assertTrue(state.compacting)
            assertTrue(state.messages.isEmpty())

            // 不匹配的 operationId 忽略
            handleCompactOperationUpdate(
                state,
                "s1",
                JSONObject().put("kind", "compact").put("operationId", "op_stale").put("state", "succeeded"),
                scope
            )
            assertTrue(state.compacting)

            // succeeded 复位并给成功消息
            handleCompactOperationUpdate(
                state,
                "s1",
                JSONObject().put("kind", "compact").put("operationId", "op_1").put("state", "succeeded"),
                scope
            )
            assertFalse(state.compacting)
            assertNull(state.compactOperationId)
            assertTrue(state.messages.any { it.text == "✅ 会话历史已压缩" })

            // failed 给真实失败原因且不显示成功
            state.compacting = true
            state.compactOperationId = "op_2"
            handleCompactOperationUpdate(
                state,
                "s1",
                JSONObject().put("kind", "compact").put("operationId", "op_2").put("state", "failed")
                    .put("error", JSONObject().put("message", "provider 429")),
                scope
            )
            assertFalse(state.compacting)
            assertTrue(state.messages.any { it.text.contains("压缩失败") && it.text.contains("provider 429") })

            // unknown 提示待确认
            state.compacting = true
            state.compactOperationId = "op_3"
            handleCompactOperationUpdate(
                state,
                "s1",
                JSONObject().put("kind", "compact").put("operationId", "op_3").put("state", "unknown"),
                scope
            )
            assertFalse(state.compacting)
            assertTrue(state.messages.any { it.text.contains("结果待确认") })

            // cancelled 提示已取消
            state.compacting = true
            state.compactOperationId = "op_4"
            handleCompactOperationUpdate(
                state,
                "s1",
                JSONObject().put("kind", "compact").put("operationId", "op_4").put("state", "cancelled"),
                scope
            )
            assertFalse(state.compacting)
            assertTrue(state.messages.any { it.text.contains("压缩已取消") })
        }
    }
}
