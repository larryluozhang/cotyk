package com.kimi.desktop

import java.util.Locale
import java.io.File
import org.json.JSONObject
import org.json.JSONArray

/** 子代理流式生命周期事件（由 WsClient 解析 WS op 后回调，UI 线程分发） */
sealed class SubagentStreamEvent {
    abstract val agentId: String
    abstract val subagentType: String
    abstract val parentToolCallId: String?
    abstract val usage: SubagentUsage

    data class Started(
        override val agentId: String,
        override val subagentType: String = "",
        override val parentToolCallId: String? = null,
        override val usage: SubagentUsage = SubagentUsage()
    ) : SubagentStreamEvent()

    data class Updated(
        override val agentId: String,
        override val subagentType: String = "",
        override val parentToolCallId: String? = null,
        val eventType: String = "",
        override val usage: SubagentUsage = SubagentUsage()
    ) : SubagentStreamEvent()

    data class Finished(
        override val agentId: String,
        override val subagentType: String = "",
        override val parentToolCallId: String? = null,
        override val usage: SubagentUsage = SubagentUsage()
    ) : SubagentStreamEvent()

    data class Failed(
        override val agentId: String,
        override val subagentType: String = "",
        override val parentToolCallId: String? = null,
        val error: String = "",
        override val usage: SubagentUsage = SubagentUsage()
    ) : SubagentStreamEvent()
}

/** 子代理 token 窗口用量快照；字段为 null 表示本次帧未携带该维度（归并时保留旧值） */
data class SubagentUsage(
    val contextUsage: Double? = null,
    val contextTokens: Long? = null,
    val maxContextTokens: Long? = null,
    val tokenInput: Long? = null,
    val tokenOutput: Long? = null
)

enum class SubagentStatus { Running, Finished, Failed }

/** 单个子代理聚合状态（UI 展示文案放 UI 层，模型层只保留原始语义字段） */
data class SubagentRun(
    val agentId: String,
    val subagentType: String = "",
    val parentToolCallId: String? = null,
    val status: SubagentStatus = SubagentStatus.Running,
    val lastEventType: String = "",
    /** 历史回补携带的任务描述（只读面板打开前即可展示，打开后由 REST meta.description 补充） */
    val description: String = "",
    val contextUsage: Double? = null,
    val contextTokens: Long? = null,
    val maxContextTokens: Long? = null,
    val tokenInput: Long? = null,
    val tokenOutput: Long? = null,
    val startedAt: Long = 0L,
    val updatedAt: Long = 0L,
    val errorMessage: String = ""
) {
    fun withUsage(usage: SubagentUsage): SubagentRun = copy(
        contextUsage = usage.contextUsage ?: contextUsage,
        contextTokens = usage.contextTokens ?: contextTokens,
        maxContextTokens = usage.maxContextTokens ?: maxContextTokens,
        tokenInput = usage.tokenInput ?: tokenInput,
        tokenOutput = usage.tokenOutput ?: tokenOutput
    )
}

/** 纯 Kotlin 子代理状态归并器（AWT 线程安全；sessionKey -> agentId 首次出现顺序） */
class SubagentTracker(private val nowMillis: () -> Long = System::currentTimeMillis) {
    private val lock = Any()
    private val sessions = HashMap<String, LinkedHashMap<String, SubagentRun>>()

    fun apply(sessionKey: String, event: SubagentStreamEvent): SubagentRun? {
        if (sessionKey.isBlank() || !isValidSubagentId(event.agentId)) return null
        synchronized(lock) {
            val map = sessions.getOrPut(sessionKey) { LinkedHashMap() }
            val now = nowMillis()
            val prev = map[event.agentId]
            val next = when (event) {
                is SubagentStreamEvent.Failed -> {
                    (prev ?: SubagentRun(
                        agentId = event.agentId,
                        subagentType = event.subagentType,
                        parentToolCallId = event.parentToolCallId,
                        startedAt = now
                    )).copy(
                        subagentType = event.subagentType.ifEmpty { prev?.subagentType.orEmpty() },
                        parentToolCallId = event.parentToolCallId ?: prev?.parentToolCallId,
                        status = SubagentStatus.Failed,
                        lastEventType = "failed",
                        errorMessage = event.error.ifEmpty { prev?.errorMessage.orEmpty() },
                        updatedAt = now
                    ).withUsage(event.usage)
                }
                is SubagentStreamEvent.Started -> {
                    if (prev == null) {
                        SubagentRun(
                            agentId = event.agentId,
                            subagentType = event.subagentType,
                            parentToolCallId = event.parentToolCallId,
                            status = SubagentStatus.Running,
                            startedAt = now,
                            updatedAt = now
                        ).withUsage(event.usage)
                    } else {
                        // started 幂等：已 Finished / Failed 不重置回 Running；保留首次 startedAt
                        prev.copy(
                            subagentType = event.subagentType.ifEmpty { prev.subagentType },
                            parentToolCallId = event.parentToolCallId ?: prev.parentToolCallId,
                            updatedAt = now
                        ).withUsage(event.usage)
                    }
                }
                is SubagentStreamEvent.Updated -> {
                    // 乱序容错：未收 started 先收 event 时按新运行中建账
                    (prev ?: SubagentRun(
                        agentId = event.agentId,
                        subagentType = event.subagentType,
                        parentToolCallId = event.parentToolCallId,
                        status = SubagentStatus.Running,
                        startedAt = now,
                        updatedAt = now
                    )).copy(
                        subagentType = event.subagentType.ifEmpty { prev?.subagentType.orEmpty() },
                        parentToolCallId = event.parentToolCallId ?: prev?.parentToolCallId,
                        lastEventType = event.eventType.ifEmpty { prev?.lastEventType.orEmpty() },
                        updatedAt = now
                    ).withUsage(event.usage)
                }
                is SubagentStreamEvent.Finished -> {
                    // flush_subagents 兜底 finished 无 parent_tool_call_id，按 agentId 归并并保留原 parent
                    (prev ?: SubagentRun(
                        agentId = event.agentId,
                        subagentType = event.subagentType,
                        parentToolCallId = event.parentToolCallId,
                        startedAt = now
                    )).copy(
                        subagentType = event.subagentType.ifEmpty { prev?.subagentType.orEmpty() },
                        parentToolCallId = event.parentToolCallId ?: prev?.parentToolCallId,
                        status = SubagentStatus.Finished,
                        errorMessage = "",
                        updatedAt = now
                    ).withUsage(event.usage)
                }
            }
            map[event.agentId] = next
            return next
        }
    }

    fun get(sessionKey: String, agentId: String): SubagentRun? =
        synchronized(lock) { sessions[sessionKey]?.get(agentId) }

    fun list(sessionKey: String): List<SubagentRun> =
        synchronized(lock) { sessions[sessionKey]?.values?.toList().orEmpty() }

    /** 历史回补归并：与实时 WS 事件按 agentId 幂等合并。
     * - 已有 Finished / Failed 不被历史候选重置回 Running；
     * - 已有实时记录只补齐缺失的 description / subagentType / parentToolCallId；
     * - 无实时记录时按候选状态建账（finished=true → Finished，否则 Running）。 */
    fun applyHistory(sessionKey: String, candidates: List<SubagentHistoryCandidate>): List<SubagentRun> {
        if (sessionKey.isBlank() || candidates.isEmpty()) return emptyList()
        val now = nowMillis()
        synchronized(lock) {
            val map = sessions.getOrPut(sessionKey) { LinkedHashMap() }
            val changed = ArrayList<SubagentRun>()
            for (c in candidates) {
                if (!isValidSubagentId(c.agentId)) continue
                val prev = map[c.agentId]
                val next = if (prev == null) {
                    SubagentRun(
                        agentId = c.agentId,
                        subagentType = c.subagentType,
                        parentToolCallId = c.parentToolCallId,
                        status = if (c.finished) SubagentStatus.Finished else SubagentStatus.Running,
                        description = c.description,
                        startedAt = now,
                        updatedAt = now
                    )
                } else {
                    val nextStatus = if (prev.status == SubagentStatus.Running && c.finished) {
                        SubagentStatus.Finished
                    } else prev.status
                    prev.copy(
                        subagentType = prev.subagentType.ifEmpty { c.subagentType },
                        parentToolCallId = prev.parentToolCallId ?: c.parentToolCallId,
                        description = prev.description.ifEmpty { c.description },
                        status = nextStatus,
                        updatedAt = if (nextStatus != prev.status) now else prev.updatedAt
                    )
                }
                if (next != prev) {
                    map[c.agentId] = next
                    changed.add(next)
                }
            }
            return changed
        }
    }

    /** 仅更新单个子代理（REST turns meta 探测结果），不回退已完成状态 */
    fun applyResolved(sessionKey: String, run: SubagentRun): SubagentRun? {
        if (sessionKey.isBlank() || !isValidSubagentId(run.agentId)) return null
        synchronized(lock) {
            val map = sessions.getOrPut(sessionKey) { LinkedHashMap() }
            val prev = map[run.agentId] ?: return null
            val merged = prev.copy(
                subagentType = run.subagentType.ifEmpty { prev.subagentType },
                description = run.description.ifEmpty { prev.description },
                status = if (prev.status != SubagentStatus.Running) prev.status else run.status,
                errorMessage = run.errorMessage.ifEmpty { prev.errorMessage },
                contextUsage = run.contextUsage ?: prev.contextUsage,
                contextTokens = run.contextTokens ?: prev.contextTokens,
                maxContextTokens = run.maxContextTokens ?: prev.maxContextTokens,
                tokenInput = run.tokenInput ?: prev.tokenInput,
                tokenOutput = run.tokenOutput ?: prev.tokenOutput,
                updatedAt = if (run != prev) nowMillis() else prev.updatedAt
            )
            if (merged != prev) map[run.agentId] = merged
            return merged
        }
    }

    fun removeSession(sessionKey: String) {
        synchronized(lock) { sessions.remove(sessionKey) }
    }

    fun clear() {
        synchronized(lock) { sessions.clear() }
    }

    companion object {
        /** 与桥端 is_valid_agent_id 对齐：拒绝空、main、路径分隔符、.. 与控制字符 */
        fun isValidSubagentId(agentId: String): Boolean =
            agentId.isNotBlank() &&
                agentId != "main" &&
                agentId != "." &&
                agentId != ".." &&
                !agentId.contains("..") &&
                agentId.none { it == '/' || it == '\\' || it.isISOControl() || it.isWhitespace() }
    }
}

/** REST 只读子代理 turns 模型：完整保留 user/assistant/thinking/tool_call 与附件 */
data class SubagentAttachment(
    val kind: String,
    val fileId: String = "",
    val url: String = "",
    val name: String = "",
    val mimeType: String = ""
)

data class SubagentTurnItem(
    val itemId: String,
    val type: String,
    val text: String = "",
    val createdAt: String = "",
    val name: String = "",
    val toolName: String = "",
    val toolDone: Boolean = true,
    val status: String = "",
    val attachments: List<SubagentAttachment> = emptyList()
)

data class SubagentTurn(
    val ordinal: Int,
    val agentId: String = "",
    val readonly: Boolean = true,
    val items: List<SubagentTurnItem> = emptyList()
)

data class SubagentTurnsPage(
    val turns: List<SubagentTurn> = emptyList(),
    val hasMore: Boolean = false,
    val oldestOrdinal: Int? = null,
    val metaDescription: String = "",
    val metaAgentId: String = "",
    val metaSubagentType: String = "",
    val metaStatus: String = "",
    val metaUsage: org.json.JSONObject? = null
)

/** 从主会话历史工具帧中识别出的子代理候选（尚未经 turns meta 校验状态） */
data class SubagentHistoryCandidate(
    val agentId: String,
    val subagentType: String = "",
    val description: String = "",
    val parentToolCallId: String? = null,
    val finished: Boolean = true
)

/** 历史回补解析器：从 REST turns / canonical messages / 本地 wire.jsonl / 内存帧中识别子代理工具调用。
 * 兼容三类 CLI 历史形态：
 * - Kimi / Claude Code：工具名 Agent / Task，input 含 description / subagent_type，
 *   结果或 toolUseResult 含 agentId / agentType / status（async_launched 表示仍在后台运行）；
 * - Codex：collabAgentToolCall / subAgentActivity，字段 agent_thread_id / receiver_thread_id(s) /
 *   receiverThreadIds / agents_states / agentsStates / agent_role / agent_nickname。
 */
object SubagentHistoryParser {
    private val agentToolNames = setOf(
        "agent", "task", "collabagenttoolcall", "collab_agent_tool_call",
        "subagentactivity", "sub_agent_activity", "spawnagent", "collabagent"
    )
    private val agentKeys = listOf("agentId", "agent_id", "receiver_thread_id", "agent_thread_id")
    private val listKeys = listOf("receiver_thread_ids", "receiverThreadIds", "agent_thread_ids", "agentThreadIds")
    private val stateMapKeys = listOf("agents_states", "agentsStates")
    private val excludedIds = setOf("main", "tool", "agent", "collabagent", "task", "running", "completed", "failed")

    fun isAgentToolName(name: String): Boolean = name.trim().lowercase(Locale.US) in agentToolNames

    /** 从已解析的主会话消息列表提取（toolName / role=tool / 正文结果文本） */
    fun fromChatMessages(messages: List<ChatMessage>): List<SubagentHistoryCandidate> {
        val byToolId = LinkedHashMap<String, MutableCandidate>()
        val byAgentId = LinkedHashMap<String, MutableCandidate>()
        for (m in messages) {
            val isTool = m.toolName.isNotEmpty() || m.role == "tool"
            if (!isTool && m.role != "assistant") continue
            if (isTool && m.toolName.isNotEmpty() && !isAgentToolName(m.toolName)) continue
            val synthetic = JSONObject()
                .put("id", m.id)
                .put("type", "tool_call")
                .put("name", m.toolName)
                .put("text", m.text)
                .put("status", if (m.toolDone) "completed" else "running")
            collectFromJson(synthetic, byToolId, byAgentId, defaultFinished = m.toolDone)
        }
        return mergeCandidates(byToolId, byAgentId)
    }

    /** 从流式工具帧提取（WS 迟到/回放时补账） */
    fun fromStreamFrames(frames: List<StreamFrame>): List<SubagentHistoryCandidate> =
        fromChatMessages(frames.filter { it.kind == "tool" }.map {
            ChatMessage(it.frameId, "tool", it.text, toolName = it.name, toolDone = it.state != "running")
        })

    /** 从 v2.7.0 REST turns 原始 JSON 数组提取（含 tool_call / collabAgentToolCall 完整 input 与结果） */
    fun fromTurnsJson(turns: JSONArray?): List<SubagentHistoryCandidate> {
        if (turns == null) return emptyList()
        val byToolId = LinkedHashMap<String, MutableCandidate>()
        val byAgentId = LinkedHashMap<String, MutableCandidate>()
        for (i in 0 until turns.length()) {
            val turn = turns.optJSONObject(i) ?: continue
            val items = turn.optJSONArray("items") ?: continue
            for (j in 0 until items.length()) {
                val item = items.optJSONObject(j) ?: continue
                collectFromJson(item, byToolId, byAgentId)
            }
        }
        return mergeCandidates(byToolId, byAgentId)
    }

    /** 从 canonical /messages 原始 JSON items 提取（桥 tool_name + content.text） */
    fun fromCanonicalJson(items: JSONArray?): List<SubagentHistoryCandidate> {
        if (items == null) return emptyList()
        val byToolId = LinkedHashMap<String, MutableCandidate>()
        val byAgentId = LinkedHashMap<String, MutableCandidate>()
        for (i in 0 until items.length()) {
            val o = items.optJSONObject(i) ?: continue
            val role = o.optString("role")
            if (role != "tool" && role != "assistant") continue
            val toolName = o.optString("tool_name", o.optJSONObject("tool")?.optString("tool_name").orEmpty())
            if (role == "tool" && toolName.isNotEmpty() && !isAgentToolName(toolName)) continue
            val content = o.optJSONArray("content")
            val text = buildString {
                if (content != null) {
                    for (j in 0 until content.length()) {
                        val b = content.optJSONObject(j) ?: continue
                        if (b.optString("type") == "text") {
                            if (isNotEmpty()) append('\n')
                            append(b.optString("text"))
                        }
                    }
                }
            }
            val node = JSONObject()
                .put("id", o.optString("id"))
                .put("type", "tool_call")
                .put("name", toolName)
                .put("text", text)
                .put("status", if (o.optBoolean("tool_done", true)) "completed" else "running")
            collectFromJson(node, byToolId, byAgentId, defaultFinished = o.optBoolean("tool_done", true))
        }
        return mergeCandidates(byToolId, byAgentId)
    }

    /** 本地 wire.jsonl 兜底扫描：按 toolCallId 配对 tool.call（args/description）与 tool.result（agentId），
     * 逐行流式读取，不整文件进内存。 */
    fun fromWireFiles(files: List<File>): List<SubagentHistoryCandidate> {
        if (files.isEmpty()) return emptyList()
        val byToolId = LinkedHashMap<String, MutableCandidate>()
        val byAgentId = LinkedHashMap<String, MutableCandidate>()
        for (f in files) {
            if (!f.isFile) continue
            runCatching {
                f.forEachLine(Charsets.UTF_8) { line ->
                    if (line.length > 1_048_576) return@forEachLine
                    val lower = line.lowercase(Locale.US)
                    val interesting = lower.contains("\"agent\"") || lower.contains("\"task\"") ||
                        lower.contains("collabagent") || lower.contains("agent_thread_id") ||
                        lower.contains("receiver_thread_id") || lower.contains("receiverthreadids") ||
                        lower.contains("agentid") || lower.contains("tool.call") || lower.contains("tool.result")
                    if (!interesting) return@forEachLine
                    val obj = runCatching { JSONObject(line) }.getOrNull() ?: return@forEachLine
                    collectWireLine(obj, byToolId, byAgentId)
                }
            }
        }
        return mergeCandidates(byToolId, byAgentId)
    }

    private fun collectWireLine(
        obj: JSONObject,
        byToolId: MutableMap<String, MutableCandidate>,
        byAgentId: MutableMap<String, MutableCandidate>
    ) {
        when (obj.optString("type")) {
            "agent.message.appended" -> {
                val wrap = obj.optJSONObject("message") ?: return
                val m = wrap.optJSONObject("message") ?: wrap
                when (m.optString("role")) {
                    "assistant" -> {
                        val calls = m.optJSONArray("toolCalls") ?: return
                        for (i in 0 until calls.length()) {
                            val c = calls.optJSONObject(i) ?: continue
                            val name = c.optString("name")
                            if (!isAgentToolName(name)) continue
                            val callId = c.optString("id").ifEmpty { "wire-call-${System.identityHashCode(c)}" }
                            val args = asObject(c.opt("arguments")) ?: asObject(c.opt("input"))
                            val desc = firstNonBlank(
                                args?.optString("description"),
                                args?.optString("prompt")?.lineSequence()?.firstOrNull()?.take(120)
                            )
                            val stype = firstNonBlank(args?.optString("subagent_type"), args?.optString("agentType"))
                            byToolId[callId] = MutableCandidate("", stype, desc, callId, finished = false)
                            // arguments 本身可能已带 agentId（恢复/重放调用）
                            args?.let { argObj ->
                                for (aid in extractAgentIds(argObj)) {
                                    putCandidate(byAgentId, aid, stype, desc, callId, finished = false)
                                }
                            }
                        }
                    }
                    "tool" -> {
                        val callId = firstNonBlank(
                            m.optString("tool_call_id"),
                            m.optString("toolCallId"),
                            obj.optString("tool_call_id")
                        )
                        val resultText = textBlocks(m.optJSONArray("content"))
                        val nested = asObject(m.opt("toolUseResult")) ?: asObject(m.opt("tool_use_result"))
                            ?: asObject(resultText)
                        val ids = LinkedHashSet<String>()
                        ids.addAll(extractAgentIds(JSONObject().put("text", resultText)))
                        nested?.let { ids.addAll(extractAgentIds(it)) }
                        if (ids.isEmpty()) return
                        val pending = callId.takeIf { it.isNotEmpty() }?.let { byToolId.remove(it) }
                        for (aid in ids) {
                            putCandidate(
                                byAgentId, aid,
                                firstNonBlank(nested?.optString("agentType"), nested?.optString("subagent_type"), pending?.subagentType),
                                pending?.description.orEmpty(),
                                callId.takeIf { it.isNotEmpty() } ?: pending?.parentToolCallId,
                                finished = !isAsyncResult(nested) && nested?.optString("status") != "running"
                            )
                        }
                    }
                }
            }
            "context.append_loop_event" -> {
                val ev = obj.optJSONObject("event") ?: return
                when (ev.optString("type")) {
                    "tool.call" -> {
                        val name = ev.optString("name")
                        if (!isAgentToolName(name)) return
                        val callId = ev.optString("toolCallId").ifEmpty { "wire-call-${System.identityHashCode(ev)}" }
                        val args = ev.optJSONObject("args")
                        val desc = firstNonBlank(
                            args?.optString("description"),
                            args?.optString("prompt")?.lineSequence()?.firstOrNull()?.take(120)
                        )
                        val stype = firstNonBlank(args?.optString("subagent_type"), args?.optString("agentType"))
                        byToolId[callId] = MutableCandidate("", stype, desc, callId, finished = false)
                        args?.let { argObj ->
                            for (aid in extractAgentIds(argObj)) {
                                putCandidate(byAgentId, aid, stype, desc, callId, finished = false)
                            }
                        }
                    }
                    "tool.result" -> {
                        val callId = ev.optString("toolCallId")
                        val resultText = ev.optString("result")
                        val nested = asObject(ev.opt("toolUseResult")) ?: asObject(ev.opt("result"))
                        val ids = LinkedHashSet<String>()
                        ids.addAll(extractAgentIds(JSONObject().put("text", resultText)))
                        nested?.let { ids.addAll(extractAgentIds(it)) }
                        if (ids.isEmpty()) return
                        val pending = callId.takeIf { it.isNotEmpty() }?.let { byToolId.remove(it) }
                        for (aid in ids) {
                            putCandidate(
                                byAgentId, aid,
                                firstNonBlank(nested?.optString("agentType"), pending?.subagentType),
                                pending?.description.orEmpty(),
                                callId.takeIf { it.isNotEmpty() } ?: pending?.parentToolCallId,
                                finished = nested?.optString("status") != "running"
                            )
                        }
                    }
                }
            }
        }
    }

    /** 单条 JSON（REST item / 文本载荷）提取子代理线索 */
    private fun collectFromJson(
        node: JSONObject,
        byToolId: MutableMap<String, MutableCandidate>,
        byAgentId: MutableMap<String, MutableCandidate>,
        defaultFinished: Boolean = true
    ) {
        val type = node.optString("type")
        val toolName = firstNonBlank(
            node.optString("name"),
            node.optString("tool_name"),
            node.optString("toolName"),
            node.optString("tool")
        )
        val namedAgentTool = isAgentToolName(type) || isAgentToolName(toolName)
        val looksLikeAgentTool = namedAgentTool ||
            node.has("receiverThreadIds") || node.has("receiver_thread_ids") ||
            node.has("agentThreadId") || node.has("agent_thread_id") ||
            node.has("agentsStates") || node.has("agents_states")

        val inputObj = asObject(node.opt("input")) ?: asObject(node.opt("args"))
        val resultObj = asObject(node.opt("toolUseResult")) ?: asObject(node.opt("tool_use_result"))
            ?: asObject(node.opt("result")) ?: asObject(node.opt("output"))
        val textParts = listOfNotNull(
            node.optString("text").takeIf { it.isNotEmpty() && it != "null" },
            asObject(node.opt("display"))?.optString("summary"),
            node.optString("summary").takeIf { it.isNotEmpty() && it != "null" },
            node.optString("output").takeIf { it.isNotEmpty() && it != "null" },
            node.optString("result").takeIf { it.isNotEmpty() && it != "null" }
        )

        if (!looksLikeAgentTool && inputObj == null && resultObj == null) {
            // 桥 canonical 可能丢失 tool_name：只有明确含 agentId 字段的 tool 结果才建账
            if (node.optString("role") != "tool" && node.optString("type") != "tool_result" && toolName.isNotEmpty()) return
            val idsFromText = textParts.flatMap { extractAgentIds(JSONObject().put("text", it)) }
            if (idsFromText.isEmpty()) return
        }

        val embeddedResult = textParts.firstNotNullOfOrNull { t ->
            t.trim().takeIf { it.startsWith("{") }?.let { asObject(it) }
        }?.takeIf { it.has("agentId") || it.has("agent_id") || it.has("receiver_thread_id") || it.has("agent_thread_id") }
        val status = firstNonBlank(
            resultObj?.optString("status"),
            embeddedResult?.optString("status"),
            node.optString("status"),
            node.optString("outcome")
        ).lowercase(Locale.US)
        val isAsync = isAsyncResult(resultObj) || isAsyncResult(embeddedResult) || status == "async_launched" || status == "running"
        val finished = when {
            isAsync -> false
            status in setOf("completed", "failed", "interrupted", "cancelled", "ended", "done", "success") -> true
            else -> defaultFinished && node.optString("state") != "running"
        }

        val nodeId = firstNonBlank(node.optString("id"), node.optString("item_id")).takeIf { it.isNotEmpty() && it != "null" }
        val parentId = firstNonBlank(
            node.optString("parent_tool_call_id"),
            node.optString("tool_use_id"),
            node.optString("toolUseId"),
            nodeId
        ).takeIf { it.isNotEmpty() && it != "null" }

        val desc = firstNonBlank(
            inputObj?.optString("description"),
            node.optString("description").takeIf { namedAgentTool },
            resultObj?.optString("description"),
            node.optString("prompt").takeIf { namedAgentTool }?.lineSequence()?.firstOrNull()?.take(120),
            inputObj?.optString("prompt")?.lineSequence()?.firstOrNull()?.take(120),
            textParts.firstOrNull()?.takeIf { namedAgentTool && !it.trim().startsWith("{") }?.lineSequence()?.firstOrNull()?.take(120)
        )
        val summaryType = textParts.firstNotNullOfOrNull { t ->
            Regex("""^\[([A-Za-z0-9_-]{1,48})\]\s*""").find(t.trim())?.groupValues?.get(1)
        }.orEmpty()
        val stype = firstNonBlank(
            resultObj?.optString("agentType"),
            resultObj?.optString("subagent_type"),
            inputObj?.optString("subagent_type"),
            inputObj?.optString("agentType"),
            node.optString("subagent_type"),
            node.optString("agent_role"),
            node.optString("agentRole"),
            node.optString("agent_nickname"),
            node.optString("agentNickname"),
            summaryType
        )

        val directIds = LinkedHashSet<String>()
        if (looksLikeAgentTool || resultObj != null || namedAgentTool) {
            directIds.addAll(extractAgentIds(node))
            inputObj?.let { directIds.addAll(extractAgentIds(it)) }
            resultObj?.let { directIds.addAll(extractAgentIds(it)) }
        }
        // 工具结果（无 tool_name 或 Agent 结果）：从 text JSON / 摘要文本中提取 agentId
        if (directIds.isEmpty() && (toolName.isEmpty() || namedAgentTool || node.optString("role") == "tool")) {
            directIds.addAll(textParts.flatMap { extractAgentIds(JSONObject().put("text", it)) })
        }

        // 若本条结果没有 tool_name 但携带 tool_use_id，回填先前排队的工具调用描述
        val explicitToolUseId = firstNonBlank(node.optString("tool_use_id"), node.optString("toolUseId"))
        val linkedToolId = explicitToolUseId.takeIf { it.isNotEmpty() }
            ?: if (directIds.isNotEmpty() && inputObj == null) byToolId.keys.lastOrNull() else null
        val prior = linkedToolId?.let { byToolId.remove(it) }
        // 任务描述以发起调用的 tool_use.input.description 为准（结果帧 content 是子代理汇报而非任务描述）；
        // 类型优先取结果帧显式 agentType，其次发起调用 input.subagent_type（general-purpose 可被结果帧覆盖）。
        val effType = when {
            stype.isNotEmpty() && stype != "general-purpose" -> stype
            prior?.subagentType?.isNotEmpty() == true -> prior.subagentType
            summaryType.isNotEmpty() -> summaryType
            else -> stype
        }
        val effDesc = (prior?.description?.takeIf { it.isNotEmpty() } ?: desc)
            .removePrefix(if (summaryType.isNotEmpty()) "[$summaryType] " else "\u0000")
        val effParent = prior?.parentToolCallId ?: parentId
        // tool.call 阶段 finished=false 仅表示「尚无结果」，收到 tool_result 后由结果帧的 finished 决定终态
        val effFinished = if (prior != null) finished else finished && (prior?.finished ?: true)

        for (aid in directIds) {
            putCandidate(byAgentId, aid, effType, effDesc, effParent, effFinished)
        }

        // Codex agentsStates / agents_states：key 为 receiver thread id，value 含 status / agent_role
        for (mapKey in stateMapKeys) {
            val states = asObject(node.opt(mapKey)) ?: continue
            for (rawKey in states.keys()) {
                val st = states.optJSONObject(rawKey) ?: continue
                val ids = extractAgentIds(st).ifEmpty { listOf(sanitizeExternalId(rawKey)).filter { it.isNotEmpty() } }
                for (aid in ids) {
                    val stStatus = st.optString("status").lowercase(Locale.US)
                    val stFinished = stStatus in setOf("completed", "failed", "interrupted", "cancelled", "done")
                    putCandidate(
                        byAgentId, aid,
                        effType.ifEmpty { firstNonBlank(st.optString("agent_role"), st.optString("agentRole")) },
                        effDesc, effParent, finished = stFinished && effFinished
                    )
                }
            }
        }

        if (directIds.isEmpty() && parentId != null && namedAgentTool) {
            byToolId[parentId] = MutableCandidate("", effType, effDesc, parentId, finished)
        }
    }

    /** 从任意 JSON 对象/嵌套 text JSON 字符串中提取合法子代理 ID */
    fun extractAgentIds(obj: JSONObject): List<String> {
        val out = LinkedHashSet<String>()
        for (k in agentKeys) {
            val v = obj.optString(k, "")
            if (v.isNotEmpty() && v != "null") sanitizeExternalId(v).takeIf { it.isNotEmpty() }?.let { out.add(it) }
        }
        for (k in listKeys) {
            when (val arr = obj.opt(k)) {
                is JSONArray -> for (i in 0 until arr.length()) {
                    val v = arr.optString(i, "")
                    if (v.isNotEmpty()) sanitizeExternalId(v).takeIf { it.isNotEmpty() }?.let { out.add(it) }
                }
                is String -> if (arr.isNotBlank() && arr != "null") {
                    sanitizeExternalId(arr).takeIf { it.isNotEmpty() }?.let { out.add(it) }
                }
            }
        }
        val text = obj.optString("text", "")
        if (text.isNotEmpty()) {
            val trimmed = text.trim()
            if (trimmed.startsWith("{")) {
                runCatching { JSONObject(trimmed) }.getOrNull()?.let { nested ->
                    if (nested !== obj) out.addAll(extractAgentIds(nested))
                }
            } else {
                val m = Regex("""(?:agent_?[Ii]d|receiver_thread_id|agent_thread_id)\s*[:=]\s*([A-Za-z0-9_-]{1,64})""").find(text)
                if (m != null) sanitizeExternalId(m.groupValues[1]).takeIf { it.isNotEmpty() }?.let { out.add(it) }
            }
        }
        return out.toList()
    }

    /** 与桥端 subagent_ops.safe_agent_id 对齐：清洗外部 thread UUID / 非法字符，拒绝 main / 控制词 */
    fun sanitizeExternalId(raw: String): String {
        val s = raw.trim()
        if (s.lowercase(Locale.US) in excludedIds) return ""
        if (SubagentTracker.isValidSubagentId(s) && s.length <= 64) return s
        val cleaned = s.replace(Regex("[^A-Za-z0-9_-]"), "_").take(64)
        return if (cleaned.isNotEmpty() && cleaned.lowercase(Locale.US) !in excludedIds &&
            SubagentTracker.isValidSubagentId(cleaned)
        ) cleaned else ""
    }

    private fun putCandidate(
        map: MutableMap<String, MutableCandidate>,
        agentId: String,
        subagentType: String,
        description: String,
        parentToolCallId: String?,
        finished: Boolean
    ) {
        if (agentId.lowercase(Locale.US) in excludedIds || agentId.startsWith("toolu_")) return
        val c = map.getOrPut(agentId) { MutableCandidate(agentId, finished = finished) }
        if (subagentType.isNotEmpty() && (c.subagentType.isEmpty() || c.subagentType == "general-purpose")) {
            c.subagentType = subagentType
        }
        if (c.description.isEmpty() && description.isNotEmpty()) c.description = description
        if (c.parentToolCallId == null && parentToolCallId != null) c.parentToolCallId = parentToolCallId
        c.finished = c.finished && finished
    }

    private fun mergeCandidates(
        byToolId: Map<String, MutableCandidate>,
        byAgentId: Map<String, MutableCandidate>
    ): List<SubagentHistoryCandidate> {
        // 同一 parentToolCallId 下，工具结果晚于 tool.call 到达时已通过 byToolId 关联；
        // 若仍残留仅有 agentId 无描述的候选，用 parentToolCallId 再补一次描述。
        val byParent = byToolId.values.associateBy { it.parentToolCallId }
        return byAgentId.values.map { c ->
            val p = c.parentToolCallId?.let { byParent[it] }
            SubagentHistoryCandidate(
                agentId = c.agentId,
                subagentType = c.subagentType.ifEmpty { p?.subagentType.orEmpty() },
                description = c.description.ifEmpty { p?.description.orEmpty() },
                parentToolCallId = c.parentToolCallId,
                finished = c.finished
            )
        }
    }

    private fun isAsyncResult(obj: JSONObject?): Boolean =
        obj?.optBoolean("isAsync", false) == true || obj?.optString("status") == "async_launched"

    private class MutableCandidate(
        val agentId: String,
        var subagentType: String = "",
        var description: String = "",
        var parentToolCallId: String? = null,
        var finished: Boolean = true
    )

    private fun asObject(v: Any?): JSONObject? = when (v) {
        is JSONObject -> v
        is String -> v.trim().takeIf { it.startsWith("{") }?.let { runCatching { JSONObject(it) }.getOrNull() }
        else -> null
    }

    private fun textBlocks(content: JSONArray?): String {
        if (content == null) return ""
        val sb = StringBuilder()
        for (i in 0 until content.length()) {
            val b = content.optJSONObject(i) ?: continue
            if (b.optString("type") == "text") {
                if (sb.isNotEmpty()) sb.append('\n')
                sb.append(b.optString("text"))
            }
        }
        return sb.toString()
    }

    private fun firstNonBlank(vararg values: String?): String =
        values.firstOrNull { !it.isNullOrBlank() && it != "null" }.orEmpty()
}
