package com.kimi.desktop

import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue

/**
 * bd90946 WS 新协议阶段映射回归（2.7.0 native）：
 * item.delta→输出/reasoning→思考、tool_call→工具帧、turn.ended outcome 映射、
 * session activity→busy。不走 socket：实例化后 forceNewProtoForTest 直接喂帧。
 */
class WsMappingTest {

    private class Recorder : WsClient.Listener {
        val phases = mutableListOf<Pair<String, String>>()
        val work = mutableListOf<Boolean>()
        val turns = mutableListOf<Pair<String, String?>>()
        val upserts = mutableListOf<String>()
        val appends = mutableListOf<String>()
        val tools = mutableListOf<Triple<String, String, String>>() // name/state/summary
        var usage: Pair<Long, Long>? = null
        var interaction: JSONObject? = null

        override fun onOpen() {}
        override fun onClosed() {}
        override fun onAuthError() {}
        override fun onError(message: String) {}
        override fun onWorkChanged(busy: Boolean) { work.add(busy) }
        override fun onPhase(kind: String, stream: String) { phases.add(kind to stream) }
        override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) { upserts.add(role) }
        override fun onFrameAppend(frameId: String, offset: Long, text: String) { appends.add(text) }
        override fun onToolFrame(turnId: String, frameId: String, name: String, state: String, summary: String) { tools.add(Triple(name, state, summary)) }
        override fun onTurnState(state: String, error: String?) { turns.add(state to error) }
        override fun onTranscriptReset() {}
        override fun onContextUsage(contextTokens: Long, maxContextTokens: Long) { usage = contextTokens to maxContextTokens }
        override fun onInteraction(json: JSONObject) { interaction = json }
    }

    private fun client(rec: Recorder) = WsClient("http://127.0.0.1:1", "t", "s1", rec).apply { forceNewProtoForTest() }

    @Test
    fun `itemDelta reasoning maps to thinking, assistant to streaming`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "item.started").put("agent_id", "main").put("turn_id", "t1")
            .put("item", JSONObject().put("item_id", "i1").put("type", "reasoning")))
        ws.handleNew(JSONObject().put("type", "item.delta").put("agent_id", "main")
            .put("item_id", "i1").put("field", "text").put("delta", "想"))
        ws.handleNew(JSONObject().put("type", "item.started").put("agent_id", "main").put("turn_id", "t1")
            .put("item", JSONObject().put("item_id", "i2").put("type", "assistant_message")))
        ws.handleNew(JSONObject().put("type", "item.delta").put("agent_id", "main")
            .put("item_id", "i2").put("field", "text").put("delta", "答"))
        // item.started(reasoning) 与 item.delta 各发一次 thinking；assistant started 空文本不发、delta 发 streaming
        assertEquals(listOf("thinking" to "", "thinking" to "", "streaming" to ""), rec.phases)
        assertEquals(listOf("想", "答"), rec.appends)
    }

    @Test
    fun `itemDelta unknown itemId falls back to streaming`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "item.delta").put("agent_id", "main")
            .put("item_id", "ghost").put("field", "text").put("delta", "x"))
        assertEquals(listOf("streaming" to ""), rec.phases)
    }

    @Test
    fun `turnEnded outcome maps to old state words`() {
        val rec = Recorder()
        val ws = client(rec)
        fun ended(outcome: String, reason: String = "") = JSONObject()
            .put("type", "turn.ended").put("agent_id", "main")
            .put("turn", JSONObject().put("turn_id", "t1").put("outcome", outcome).put("end_reason", reason))
        ws.handleNew(ended("failed", "boom"))
        ws.handleNew(ended("interrupted"))
        ws.handleNew(ended("completed"))
        ws.handleNew(JSONObject().put("type", "turn.ended").put("agent_id", "main")
            .put("turn", JSONObject().put("turn_id", "t1")))
        assertEquals(listOf("failed" to "boom", "cancelled" to null, "completed" to null, "completed" to null), rec.turns)
    }

    @Test
    fun `session activity maps busy, other sessions filtered`() {
        val rec = Recorder()
        val ws = client(rec)
        fun session(id: String, activity: String) = JSONObject().put("type", "session")
            .put("session", JSONObject().put("id", id).put("activity", activity))
        ws.handleNew(session("s1", "turn"))
        ws.handleNew(session("other", "turn"))
        ws.handleNew(session("s1", "idle"))
        assertEquals(listOf(true, false), rec.work)
    }

    @Test
    fun `toolCall frame maps summary fallback truncation and state`() {
        val rec = Recorder()
        val ws = client(rec)
        val longInput = JSONObject().put("path", "x".repeat(200))
        ws.handleNew(JSONObject().put("type", "item.started").put("agent_id", "main").put("turn_id", "t1")
            .put("item", JSONObject().put("item_id", "i3").put("type", "tool_call").put("name", "read_file")
                .put("input_text", "read a.txt")))
        ws.handleNew(JSONObject().put("type", "item.ended").put("agent_id", "main").put("turn_id", "t1")
            .put("item", JSONObject().put("item_id", "i3").put("type", "tool_call").put("name", "read_file")
                .put("status", "ended").put("outcome", "success").put("input", longInput)))
        assertEquals(listOf("tool_call" to ""), rec.phases)
        assertEquals(2, rec.tools.size)
        assertEquals(Triple("read_file", "running", "read a.txt"), rec.tools[0])
        val (name, state, summary) = rec.tools[1]
        assertEquals("read_file", name)
        assertEquals("success", state)
        assertTrue(summary.length <= 81 && summary.endsWith("…"), "summary=$summary")
    }

    @Test
    fun `turns snapshot prefills item kinds without touching phase`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "turns").put("agent_id", "main")
            .put("turns", org.json.JSONArray().put(JSONObject()
                .put("turn_id", "t0")
                .put("items", org.json.JSONArray().put(JSONObject().put("item_id", "r1").put("type", "reasoning"))))))
        // 快照回放不刷阶段（历史 turn 阶段不顶掉头部状态行）
        assertTrue(rec.phases.isEmpty())
        // 但类型已缓存：后续该 item 的 delta 按 reasoning 判为 thinking
        ws.handleNew(JSONObject().put("type", "item.delta").put("agent_id", "main")
            .put("item_id", "r1").put("field", "text").put("delta", "想"))
        assertEquals(listOf("thinking" to ""), rec.phases)
    }

    @Test
    fun `interaction and context filtered by session and agent`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "interaction").put("session_id", "s2"))
        ws.handleNew(JSONObject().put("type", "interaction").put("session_id", "s1").put("kind", "approval"))
        ws.handleNew(JSONObject().put("type", "context").put("agent_id", "sub")
            .put("context_tokens", 5L).put("max_context_tokens", 9L))
        ws.handleNew(JSONObject().put("type", "context").put("agent_id", "main")
            .put("context_tokens", 100L).put("max_context_tokens", 200L))
        assertNull(rec.interaction?.let { if (it.optString("session_id") == "s2") it else null })
        assertEquals("approval", rec.interaction?.optString("kind"))
        assertEquals(100L to 200L, rec.usage)
    }

    @Test
    fun `llm failed frame maps reason and error to failed turn state`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "llm.failed").put("agent_id", "main")
            .put("reason", "RateLimitError").put("error", "429 too many requests"))
        // 子代理 agent_id 的 llm.failed 不污染主对话状态
        ws.handleNew(JSONObject().put("type", "llm.failed").put("agent_id", "sub-1")
            .put("reason", "Timeout").put("error", "sub timeout"))
        // 其他会话的 llm.failed 不串台
        ws.handleNew(JSONObject().put("type", "llm.failed").put("session_id", "other")
            .put("reason", "Timeout").put("error", "other session"))
        assertEquals(listOf<Pair<String, String?>>("failed" to "429 too many requests"), rec.turns)
    }

    @Test
    fun `transcript op llm failed in new protocol maps error summary`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "transcript.op").put("session_id", "s1")
            .put("op", JSONObject().put("op", "llm.failed").put("reason", "APIError").put("error", "provider unavailable")))
        assertEquals(listOf<Pair<String, String?>>("failed" to "provider unavailable"), rec.turns)
    }

    @Test
    fun `turn ended with structured error object extracts message`() {
        val rec = Recorder()
        val ws = client(rec)
        ws.handleNew(JSONObject().put("type", "turn.ended").put("agent_id", "main")
            .put("turn", JSONObject().put("turn_id", "t9").put("outcome", "failed")
                .put("error", JSONObject().put("message", "context window exceeded").put("code", "CTX_FULL"))))
        ws.handleNew(JSONObject().put("type", "turn.ended").put("agent_id", "main")
            .put("turn", JSONObject().put("turn_id", "t10").put("outcome", "failed")))
        assertEquals(
            listOf<Pair<String, String?>>("failed" to "context window exceeded", "failed" to null),
            rec.turns
        )
    }

    @Test
    fun `old protocol turn upsert failed with object or string error maps reason`() {
        val rec = Recorder()
        val ws = WsClient("http://127.0.0.1:1", "t", "s1", rec)
        val m = WsClient::class.java.getDeclaredMethod("handleOld", JSONObject::class.java, String::class.java)
        m.isAccessible = true
        fun deliver(vararg ops: JSONObject) {
            val frame = JSONObject().put("type", "transcript.ops")
                .put("payload", JSONObject().put("ops", org.json.JSONArray().apply { ops.forEach { put(it) } }))
            m.invoke(ws, frame, frame.toString())
        }
        deliver(
            JSONObject().put("op", "turn.upsert").put("turn", JSONObject().put("state", "failed")
                .put("error", JSONObject().put("message", "LLM 认证失败"))),
            JSONObject().put("op", "turn.upsert").put("turn", JSONObject().put("state", "failed")
                .put("error", "网络连接超时")),
            JSONObject().put("op", "llm.failed").put("reason", "LLMNotSet").put("error", "未配置模型")
        )
        assertEquals(
            listOf<Pair<String, String?>>("failed" to "LLM 认证失败", "failed" to "网络连接超时", "failed" to "未配置模型"),
            rec.turns
        )
    }
}
