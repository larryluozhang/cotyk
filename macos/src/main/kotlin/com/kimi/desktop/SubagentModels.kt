package com.kimi.desktop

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
}

/** 子代理 token 窗口用量快照；字段为 null 表示本次帧未携带该维度（归并时保留旧值） */
data class SubagentUsage(
    val contextUsage: Double? = null,
    val contextTokens: Long? = null,
    val maxContextTokens: Long? = null,
    val tokenInput: Long? = null,
    val tokenOutput: Long? = null
)

enum class SubagentStatus { Running, Finished }

/** 单个子代理聚合状态（UI 展示文案放 UI 层，模型层只保留原始语义字段） */
data class SubagentRun(
    val agentId: String,
    val subagentType: String = "",
    val parentToolCallId: String? = null,
    val status: SubagentStatus = SubagentStatus.Running,
    val lastEventType: String = "",
    val contextUsage: Double? = null,
    val contextTokens: Long? = null,
    val maxContextTokens: Long? = null,
    val tokenInput: Long? = null,
    val tokenOutput: Long? = null,
    val startedAt: Long = 0L,
    val updatedAt: Long = 0L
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
                        // started 幂等：已 Finished 不重置回 Running；保留首次 startedAt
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
    val metaStatus: String = ""
)
