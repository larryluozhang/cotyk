package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

/**
 * FEAT-DESKTOP-SUBAGENT-HISTORY：历史工具帧解析（Kimi / Claude Code / Codex）、
 * 幂等合并（实时状态优先、Finished 不回退 Running）、模拟 App 重启磁盘恢复、
 * REST meta 探测与 40404 空态、切会话慢回调丢弃。
 */
class SubagentHistoryTest {

    @Test
    fun parsesClaudeAgentToolCallAndResultWithAgentId() {
        val turns = JSONArray()
            .put(JSONObject().put("ordinal", 1).put("items", JSONArray()
                .put(JSONObject().put("item_id", "tu_1").put("type", "tool_call").put("name", "Task")
                    .put("input", JSONObject().put("description", "排查侧栏状态").put("subagent_type", "Explore")))))
            .put(JSONObject().put("ordinal", 2).put("items", JSONArray()
                .put(JSONObject().put("item_id", "tr_1").put("type", "tool_result").put("tool_use_id", "tu_1")
                    .put("toolUseResult", JSONObject().put("agentId", "ab6a79f00").put("agentType", "Explore").put("status", "completed")))))

        val found = SubagentHistoryParser.fromTurnsJson(turns)
        assertEquals(1, found.size)
        assertEquals("ab6a79f00", found[0].agentId)
        assertEquals("Explore", found[0].subagentType)
        assertEquals("排查侧栏状态", found[0].description)
        assertEquals("tu_1", found[0].parentToolCallId)
        assertTrue(found[0].finished)
    }

    @Test
    fun parsesClaudeAsyncAgentKeepsRunningAndIgnoresOrdinaryTools() {
        val msgs = listOf(
            ChatMessage("tu_bash", "tool", "$ ls", toolName = "Bash", toolDone = true),
            ChatMessage("tu_read", "tool", "SubagentModels.kt", toolName = "Read", toolDone = true),
            ChatMessage("tu_2", "tool", "[general-purpose] 收集事实", toolName = "Agent", toolDone = false),
            ChatMessage("tr_2", "tool", "{\"agentId\":\"agent_02\",\"status\":\"async_launched\",\"isAsync\":true}", toolName = "Agent", toolDone = true)
        )
        val found = SubagentHistoryParser.fromChatMessages(msgs)
        assertEquals(listOf("agent_02"), found.map { it.agentId })
        assertFalse(found[0].finished, "async_launched 子代理不应被误标为已完成")
        assertEquals("general-purpose", found[0].subagentType)
    }

    @Test
    fun parsesCodexCollabAgentToolCallReceiverThreadIdsAndAgentsStates() {
        val turns = JSONArray().put(JSONObject().put("ordinal", 3).put("items", JSONArray()
            .put(JSONObject().put("item_id", "call_1").put("type", "collabAgentToolCall")
                .put("tool", "spawnAgent")
                .put("receiver_thread_ids", JSONArray().put("019b-aaaa").put("019b-bbbb"))
                .put("prompt", "并行检查桌面端与桥端")
                .put("agents_states", JSONObject()
                    .put("019b-aaaa", JSONObject().put("status", "completed").put("agent_role", "explorer"))
                    .put("019b-bbbb", JSONObject().put("status", "running").put("agent_role", "coder"))))
            // listAgents 无 receiverThreadIds 不应产生伪子代理
            .put(JSONObject().put("item_id", "call_2").put("type", "collabAgentToolCall").put("tool", "listAgents"))))

        val found = SubagentHistoryParser.fromTurnsJson(turns).associateBy { it.agentId }
        assertEquals(setOf("019b-aaaa", "019b-bbbb"), found.keys)
        assertTrue(found.getValue("019b-aaaa").finished)
        assertEquals("explorer", found.getValue("019b-aaaa").subagentType)
        assertFalse(found.getValue("019b-bbbb").finished)
        assertEquals("coder", found.getValue("019b-bbbb").subagentType)
        assertEquals("并行检查桌面端与桥端", found.getValue("019b-bbbb").description)
    }

    @Test
    fun parsesBridgeCanonicalToolWithoutToolNameViaExplicitAgentId() {
        val items = JSONArray()
            .put(JSONObject().put("id", "t1").put("role", "tool").put("tool_name", "Shell")
                .put("content", JSONArray().put(JSONObject().put("type", "text").put("text", "agentId: not-a-subagent"))))
            .put(JSONObject().put("id", "t2").put("role", "tool")
                .put("content", JSONArray().put(JSONObject().put("type", "text")
                    .put("text", "{\"agentId\":\"claude-sub-9\",\"status\":\"completed\"}"))))
        val found = SubagentHistoryParser.fromCanonicalJson(items)
        assertEquals(listOf("claude-sub-9"), found.map { it.agentId })
    }

    @Test
    fun parsesLocalWireJsonlPairsToolCallDescriptionWithToolResultAgentId() {
        val tmp = File.createTempFile("wire-subagent-", ".jsonl")
        try {
            tmp.writeText(
                listOf(
                    JSONObject().put("type", "context.append_loop_event").put("time", 1000L)
                        .put("event", JSONObject().put("type", "tool.call").put("toolCallId", "c1").put("name", "Agent")
                            .put("args", JSONObject().put("description", "核对设计令牌").put("subagent_type", "Explore"))).toString(),
                    JSONObject().put("type", "context.append_loop_event").put("time", 2000L)
                        .put("event", JSONObject().put("type", "tool.result").put("toolCallId", "c1")
                            .put("result", "{\"agentId\":\"wire-agent-1\",\"status\":\"completed\"}")).toString()
                ).joinToString("\n"),
                Charsets.UTF_8
            )
            val found = SubagentHistoryParser.fromWireFiles(listOf(tmp))
            assertEquals(1, found.size)
            assertEquals("wire-agent-1", found[0].agentId)
            assertEquals("核对设计令牌", found[0].description)
            assertEquals("Explore", found[0].subagentType)
            assertTrue(found[0].finished)
        } finally {
            tmp.delete()
        }
    }

    @Test
    fun historyBackfillMergesIdempotentlyAndNeverResetsFinishedToRunning() {
        val store = SubagentSessionStore { 1000L }
        store.activate("p1:s1")
        // 实时 WS 已启动且仍在运行
        store.onEvent("p1:s1", SubagentStreamEvent.Started("a1", "explore", parentToolCallId = "tc1"))
        // 历史回补先到（候选误标 finished=false）→ 补齐描述，不改 Running
        store.onHistory("p1:s1", listOf(SubagentHistoryCandidate("a1", "explore", "查日志", "tc1", finished = false)))
        assertEquals(SubagentStatus.Running, store.runs[0].status)
        assertEquals("查日志", store.runs[0].description)

        // 实时 WS 完成
        store.onEvent("p1:s1", SubagentStreamEvent.Finished("a1", "explore"))
        assertEquals(SubagentStatus.Finished, store.runs[0].status)

        // 迟到的历史候选（finished=false / async）与重复 started 都不得把 Finished 重置回 Running
        store.onHistory("p1:s1", listOf(SubagentHistoryCandidate("a1", "", "", null, finished = false)))
        store.onEvent("p1:s1", SubagentStreamEvent.Started("a1", "explore"))
        assertEquals(1, store.runs.size)
        assertEquals(SubagentStatus.Finished, store.runs[0].status)
        assertEquals("explore", store.runs[0].subagentType)
        assertEquals("查日志", store.runs[0].description)
    }

    @Test
    fun restartRestoresSubagentsFromDiskCacheAnd40404KeepsGracefulEmptyState() = kotlinx.coroutines.runBlocking {
        val dir = kotlin.io.path.createTempDirectory("subagent-cache-test").toFile()
        try {
            val cache1 = SubagentDiskCache(dir)
            val store1 = SubagentSessionStore(cache = cache1) { 1000L }
            store1.activate("mac:kimi:sess-1")
            store1.onHistory(
                "mac:kimi:sess-1",
                listOf(SubagentHistoryCandidate("hist-1", "Explore", "重启前已完成的子代理", "tc1", finished = true))
            )
            assertTrue(File(dir, "mac_kimi_sess-1.json").isFile)

            // 模拟 App 重启：全新 Store + 同一磁盘目录
            val store2 = SubagentSessionStore(cache = SubagentDiskCache(dir)) { 2000L }
            store2.activate("mac:kimi:sess-1")
            assertEquals(1, store2.runs.size)
            assertEquals("hist-1", store2.runs[0].agentId)
            assertEquals(SubagentStatus.Finished, store2.runs[0].status)
            assertEquals("重启前已完成的子代理", store2.runs[0].description)

            // 点击卡片打开只读面板：REST 返回 40404 → 优雅空态而非错误
            val panel = SubagentPanelState("hist-1", SubagentTranscriptLoader { _, _ ->
                throw ApiBusinessException(40404, 40404, "子代理转录不存在")
            })
            panel.loadInitial()
            assertEquals(SubagentPanelState.Status.Empty, panel.status)
            assertEquals("", panel.errorMessage)
        } finally {
            dir.deleteRecursively()
        }
    }

    @Test
    fun staleSessionHistoryCallbacksAreDroppedAfterSwitch() {
        val store = SubagentSessionStore { 1000L }
        store.activate("p1:s1")
        store.activate("p1:s2")
        val applied = store.onHistory(
            "p1:s1",
            listOf(SubagentHistoryCandidate("slow-1", "coder", "迟到历史", null, finished = true))
        )
        assertTrue(applied.isEmpty())
        assertTrue(store.runs.isEmpty())
        assertNull(store.onResolved("p1:s1", SubagentRun("slow-1", status = SubagentStatus.Finished)))
    }

    @Test
    fun subagentMetaProbeMapsRunningAndFinishedAndUsage() {
        val running = Api.parseSubagentTurnsPage(
            JSONObject().put("meta", JSONObject().put("agent_id", "a1").put("subagent_type", "Explore")
                .put("status", "running").put("description", "实时排查")
                .put("usage", JSONObject().put("token_usage", JSONObject().put("input", 1500).put("output", 200)))),
            "a1"
        )
        val run1 = Api.subagentRunFromMeta("a1", running)!!
        assertEquals(SubagentStatus.Running, run1.status)
        assertEquals(1500L, run1.tokenInput)
        assertEquals("实时排查", run1.description)

        val finished = Api.parseSubagentTurnsPage(
            JSONObject().put("meta", JSONObject().put("agent_id", "a1").put("finished", true)),
            "a1"
        )
        assertEquals(SubagentStatus.Finished, Api.subagentRunFromMeta("a1", finished)!!.status)
        assertNull(Api.subagentRunFromMeta("a1", null))
    }
}
