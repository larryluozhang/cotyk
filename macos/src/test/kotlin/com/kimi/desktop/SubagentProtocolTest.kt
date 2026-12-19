package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertIs
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/**
 * Stage 1 子代理 WS 协议与状态归并单测（cotyk-bridge v1.7.11/v1.7.12）：
 * 旧协议 transcript.ops 批帧、新协议 transcript.op 单帧、缺 parent_tool_call_id 的 finished、
 * 重复 started 幂等、乱序/未知 agent_id 容错，以及子代理普通正文不混入主对话。
 */
class SubagentProtocolTest {

    private class Recorder : WsClient.Listener {
        val events = mutableListOf<SubagentStreamEvent>()
        val upserts = mutableListOf<String>()
        val appends = mutableListOf<String>()
        val phases = mutableListOf<String>()
        val work = mutableListOf<Boolean>()
        val usage = mutableListOf<Pair<Long, Long>>()

        override fun onOpen() {}
        override fun onClosed() {}
        override fun onAuthError() {}
        override fun onError(message: String) {}
        override fun onWorkChanged(busy: Boolean) { work.add(busy) }
        override fun onPhase(kind: String, stream: String) { phases.add(kind) }
        override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) { upserts.add(text) }
        override fun onFrameAppend(frameId: String, offset: Long, text: String) { appends.add(text) }
        override fun onToolFrame(turnId: String, frameId: String, name: String, state: String, summary: String) {}
        override fun onTurnState(state: String, error: String?) {}
        override fun onTranscriptReset() {}
        override fun onContextUsage(contextTokens: Long, maxContextTokens: Long) { usage.add(contextTokens to maxContextTokens) }
        override fun onSubagentEvent(event: SubagentStreamEvent) { events.add(event) }
    }

    private fun oldOp(kind: String, agentId: String = "ab6a79f00", withParent: Boolean = true): JSONObject =
        JSONObject()
            .put("op", kind)
            .put("agent_id", agentId)
            .put("subagent_type", "explore")
            .apply {
                if (withParent) put("parent_tool_call_id", "tc1")
                if (kind == "subagent.event") {
                    put("event_type", "StatusUpdate")
                    put("event", JSONObject().put("context_tokens", 131072))
                }
                put(
                    "usage",
                    JSONObject()
                        .put("context_usage", 12.5)
                        .put("context_tokens", 131072)
                        .put("max_context_tokens", 262144)
                        .put("token_usage", JSONObject().put("input", 100).put("output", 20))
                )
            }

    private fun oldFrame(vararg ops: JSONObject): JSONObject =
        JSONObject().put("type", "transcript.ops")
            .put("payload", JSONObject().put("ops", JSONArray().apply { ops.forEach { put(it) } }))

    private fun newOpFrame(op: JSONObject): JSONObject =
        JSONObject().put("type", "transcript.op").put("session_id", "s1").put("seq", 7).put("op", op)

    private fun deliverOld(ws: WsClient, vararg ops: JSONObject) {
        val frame = oldFrame(*ops)
        val m = WsClient::class.java.getDeclaredMethod("handleOld", JSONObject::class.java, String::class.java)
        m.isAccessible = true
        m.invoke(ws, frame, frame.toString())
    }

    @Test
    fun `old protocol transcript ops parses started event finished with usage`() {
        val rec = Recorder()
        val ws = WsClient("http://127.0.0.1:1", "t", "s1", rec)
        // 同批含旧版兼容 op {"op":"subagent",...}，不得重复计数
        val legacy = JSONObject().put("op", "subagent").put("event", JSONObject().put("agent_id", "ab6a79f00"))
        deliverOld(
            ws,
            oldOp("subagent.started"),
            legacy,
            oldOp("subagent.event"),
            oldOp("subagent.finished", withParent = false)
        )

        assertEquals(3, rec.events.size)
        val started = assertIs<SubagentStreamEvent.Started>(rec.events[0])
        assertEquals("ab6a79f00", started.agentId)
        assertEquals("explore", started.subagentType)
        assertEquals("tc1", started.parentToolCallId)

        val updated = assertIs<SubagentStreamEvent.Updated>(rec.events[1])
        assertEquals("StatusUpdate", updated.eventType)
        assertEquals(131072L, updated.usage.contextTokens)
        assertEquals(262144L, updated.usage.maxContextTokens)
        assertEquals(12.5, updated.usage.contextUsage)
        assertEquals(100L, updated.usage.tokenInput)
        assertEquals(20L, updated.usage.tokenOutput)

        val finished = assertIs<SubagentStreamEvent.Finished>(rec.events[2])
        assertEquals("ab6a79f00", finished.agentId)
        assertNull(finished.parentToolCallId)
    }

    @Test
    fun `new protocol transcript op routes subagent ops without leaking subagent text into main chat`() {
        val rec = Recorder()
        val ws = WsClient("http://127.0.0.1:1", "t", "s1", rec).apply { forceNewProtoForTest() }

        ws.handleNew(newOpFrame(oldOp("subagent.started")))
        ws.handleNew(newOpFrame(oldOp("subagent.event")))
        ws.handleNew(newOpFrame(oldOp("subagent.finished", withParent = false)))
        // 新协议非 main 普通 agent 帧继续丢弃（WsMappingTest 契约）
        ws.handleNew(
            JSONObject().put("type", "item.delta").put("agent_id", "ab6a79f00")
                .put("item_id", "sub-i1").put("field", "text").put("delta", "子代理正文")
        )
        ws.handleNew(
            JSONObject().put("type", "context").put("agent_id", "ab6a79f00")
                .put("context_tokens", 5L).put("max_context_tokens", 9L)
        )
        // 防御：新协议收到批帧时同样提取子代理 op
        ws.handleNew(oldFrame(oldOp("subagent.started", agentId = "a_second")))

        assertEquals(4, rec.events.size)
        assertTrue(rec.upserts.isEmpty())
        assertTrue(rec.appends.isEmpty())
        assertTrue(rec.phases.isEmpty())
        assertTrue(rec.usage.isEmpty(), "子代理 context 帧不得覆盖主会话用量")
    }

    @Test
    fun `malformed ops missing agentId or main are ignored`() {
        val rec = Recorder()
        val ws = WsClient("http://127.0.0.1:1", "t", "s1", rec)
        deliverOld(
            ws,
            JSONObject().put("op", "subagent.started").put("subagent_type", "explore"),
            oldOp("subagent.started", agentId = "main"),
            oldOp("subagent.started", agentId = "../escape"),
            oldOp("subagent.started", agentId = "")
        )
        ws.forceNewProtoForTest()
        ws.handleNew(JSONObject().put("type", "transcript.op").put("op", JSONObject().put("op", "subagent.event")))
        assertTrue(rec.events.isEmpty())
    }

    @Test
    fun `tracker merges finished without parentToolCallId by agentId and keeps insertion order`() {
        var clock = 1000L
        val tracker = SubagentTracker { clock }
        val rec = Recorder()
        val ws = WsClient("http://127.0.0.1:1", "t", "s1", object : WsClient.Listener by rec {
            override fun onSubagentEvent(event: SubagentStreamEvent) {
                rec.events.add(event)
                tracker.apply("s1", event)
            }
        })
        deliverOld(ws, oldOp("subagent.started"))
        clock = 2000L
        deliverOld(ws, oldOp("subagent.event"))
        clock = 3000L
        deliverOld(ws, oldOp("subagent.started", agentId = "a_second"))
        clock = 4000L
        // flush_subagents 兜底 finished：无 parent_tool_call_id
        deliverOld(ws, oldOp("subagent.finished", withParent = false))

        val run = assertNotNull(tracker.get("s1", "ab6a79f00"))
        assertEquals(SubagentStatus.Finished, run.status)
        assertEquals("tc1", run.parentToolCallId, "finished 缺 parent_tool_call_id 时须保留 started 的 parent")
        assertEquals("explore", run.subagentType)
        assertEquals("StatusUpdate", run.lastEventType)
        assertEquals(131072L, run.contextTokens)
        assertEquals(262144L, run.maxContextTokens)
        assertEquals(100L, run.tokenInput)
        assertEquals(20L, run.tokenOutput)
        assertEquals(1000L, run.startedAt)
        assertEquals(4000L, run.updatedAt)

        assertEquals(listOf("ab6a79f00", "a_second"), tracker.list("s1").map { it.agentId })
        assertEquals(SubagentStatus.Running, tracker.get("s1", "a_second")?.status)
    }

    @Test
    fun `tracker handles duplicate started idempotently and out of order events`() {
        var clock = 10L
        val tracker = SubagentTracker { clock }
        val u1 = SubagentUsage(contextTokens = 100L, maxContextTokens = 200L, tokenInput = 10L, tokenOutput = 5L)

        tracker.apply("s1", SubagentStreamEvent.Started("a1", "explore", "tc1", u1))
        clock = 20L
        // 重复 started（如回放/重订阅）不得清空已累积用量或重置 startedAt
        tracker.apply("s1", SubagentStreamEvent.Started("a1", "", null, SubagentUsage()))
        val afterDup = assertNotNull(tracker.get("s1", "a1"))
        assertEquals(10L, afterDup.startedAt)
        assertEquals(100L, afterDup.contextTokens)
        assertEquals("explore", afterDup.subagentType)
        assertEquals("tc1", afterDup.parentToolCallId)

        clock = 30L
        tracker.apply("s1", SubagentStreamEvent.Finished("a1", "explore", null, SubagentUsage(contextTokens = 180L)))
        clock = 40L
        tracker.apply("s1", SubagentStreamEvent.Started("a1", "explore", "tc1"))
        val afterLateStart = assertNotNull(tracker.get("s1", "a1"))
        assertEquals(SubagentStatus.Finished, afterLateStart.status, "已 Finished 后迟到的 started 不得回退为 Running")
        assertEquals(180L, afterLateStart.contextTokens)
        assertEquals(10L, afterLateStart.startedAt)

        // 乱序：未收 started 先收 event / finished
        clock = 50L
        tracker.apply("s1", SubagentStreamEvent.Updated("a_late", "worker", "tc9", "StepBegin", u1))
        assertEquals(SubagentStatus.Running, tracker.get("s1", "a_late")?.status)
        tracker.apply("s1", SubagentStreamEvent.Finished("a_flush", "", null, SubagentUsage(tokenOutput = 42L)))
        val flushed = assertNotNull(tracker.get("s1", "a_flush"))
        assertEquals(SubagentStatus.Finished, flushed.status)
        assertEquals(42L, flushed.tokenOutput)

        // 不同 session 隔离；未知/空 session 拒绝
        assertTrue(tracker.list("other").isEmpty())
        assertNull(tracker.apply("", SubagentStreamEvent.Started("a1")))
        assertFalse(SubagentTracker.isValidSubagentId("main"))
        assertFalse(SubagentTracker.isValidSubagentId("a/b"))
        assertFalse(SubagentTracker.isValidSubagentId("a\\b"))
        assertFalse(SubagentTracker.isValidSubagentId(".."))
        assertTrue(SubagentTracker.isValidSubagentId("ab6a79f00"))
    }
}
