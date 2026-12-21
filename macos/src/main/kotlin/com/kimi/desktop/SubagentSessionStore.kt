package com.kimi.desktop

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.util.Locale
import kotlin.math.roundToInt

/**
 * Stage 2 会话级子代理状态 holder（按 sessionKey = "$profileId:$sessionId" 隔离）。
 *
 * 子代理生命周期只走 WS（subagent.started/event/finished），不落主会话 messages jsonl；
 * turn 结束 refreshHistory / frames.clear() 不清空本 holder，切会话时 activate 切换当前视图，
 * 旧会话在进程驻留期间仍保留记录；非当前激活会话的慢回调直接丢弃，防止切会话后串台。
 */
class SubagentSessionStore(
    private val cache: SubagentDiskCache? = null,
    private val nowMillis: () -> Long = System::currentTimeMillis
) {
    private val tracker = SubagentTracker(nowMillis)

    @Volatile
    var activeSessionKey: String = ""
        private set

    /** 当前激活会话的子代理列表（首次出现顺序，Compose 可观察） */
    val runs = mutableStateListOf<SubagentRun>()

    /** 当前激活会话已从历史/磁盘恢复并完成状态探测的 agentId（避免每轮轮询重复请求 turns） */
    private val resolvedAgents = HashMap<String, MutableSet<String>>()

    fun isResolved(sessionKey: String, agentId: String): Boolean =
        resolvedAgents[sessionKey]?.contains(agentId) == true

    fun markResolved(sessionKey: String, agentIds: Collection<String>) {
        if (sessionKey.isBlank() || agentIds.isEmpty()) return
        resolvedAgents.getOrPut(sessionKey) { HashSet() }.addAll(agentIds)
    }

    fun activate(sessionKey: String) {
        if (activeSessionKey == sessionKey) return
        activeSessionKey = sessionKey
        runs.clear()
        if (sessionKey.isNotEmpty()) {
            // App 重启后内存 tracker 为空：先从本地磁盘缓存即时恢复（切会话秒开），后台再拉历史/WS 校验
            if (tracker.list(sessionKey).isEmpty()) {
                val cached = cache?.load(sessionKey).orEmpty()
                if (cached.isNotEmpty()) tracker.applyHistory(sessionKey, cached)
            }
            runs.addAll(tracker.list(sessionKey))
        }
    }

    /** 仅接受当前激活会话的事件；返回归并后的 run（非法 id / 过期会话回调返回 null） */
    fun onEvent(sessionKey: String, event: SubagentStreamEvent): SubagentRun? {
        if (sessionKey.isBlank() || sessionKey != activeSessionKey) return null
        val run = tracker.apply(sessionKey, event) ?: return null
        upsertVisible(run)
        persist(sessionKey)
        return run
    }

    /** 历史回补：按 agentId 幂等合并到 tracker 与当前可见列表；迟到慢回调在切会话后直接丢弃 */
    fun onHistory(sessionKey: String, candidates: List<SubagentHistoryCandidate>): List<SubagentRun> {
        if (sessionKey.isBlank() || sessionKey != activeSessionKey || candidates.isEmpty()) return emptyList()
        val changed = tracker.applyHistory(sessionKey, candidates)
        if (changed.isNotEmpty()) {
            for (run in changed) upsertVisible(run)
            persist(sessionKey)
        }
        return changed
    }

    /** REST turns meta 探测结果回填（状态 / 描述 / 类型 / 用量） */
    fun onResolved(sessionKey: String, run: SubagentRun): SubagentRun? {
        if (sessionKey.isBlank() || sessionKey != activeSessionKey) return null
        val merged = tracker.applyResolved(sessionKey, run) ?: return null
        upsertVisible(merged)
        persist(sessionKey)
        return merged
    }

    private fun upsertVisible(run: SubagentRun) {
        val idx = runs.indexOfFirst { it.agentId == run.agentId }
        if (idx >= 0) runs[idx] = run else runs.add(run)
    }

    private fun persist(sessionKey: String) {
        cache?.save(sessionKey, tracker.list(sessionKey))
    }

    fun removeSession(sessionKey: String) {
        tracker.removeSession(sessionKey)
        resolvedAgents.remove(sessionKey)
        cache?.remove(sessionKey)
        if (sessionKey == activeSessionKey) runs.clear()
    }

    fun clear() {
        tracker.clear()
        resolvedAgents.clear()
        cache?.clear()
        runs.clear()
    }
}

/** 会话子代理发现结果本地缓存：仅存 agentId / 类型 / 描述 / 状态等元数据（不存转录正文与凭证），
 * App 重启后重进会话立即显示历史卡片，再由 REST turns meta 与 WS 实时事件校验更新。 */
class SubagentDiskCache(
    private val dir: java.io.File = java.io.File(System.getProperty("user.home"), ".cotyk/subagents")
) {
    private fun fileFor(sessionKey: String): java.io.File? {
        if (sessionKey.isBlank() || sessionKey.contains("..")) return null
        val safe = sessionKey.replace(Regex("[^A-Za-z0-9_.-]"), "_").take(160)
        if (safe.isEmpty()) return null
        return java.io.File(dir, "$safe.json")
    }

    @Synchronized
    fun load(sessionKey: String): List<SubagentHistoryCandidate> {
        val f = fileFor(sessionKey) ?: return emptyList()
        if (!f.isFile) return emptyList()
        return runCatching {
            val arr = org.json.JSONObject(f.readText(Charsets.UTF_8)).optJSONArray("agents") ?: return emptyList()
            buildList {
                for (i in 0 until arr.length()) {
                    val o = arr.optJSONObject(i) ?: continue
                    val aid = o.optString("agent_id")
                    if (!SubagentTracker.isValidSubagentId(aid)) continue
                    add(
                        SubagentHistoryCandidate(
                            agentId = aid,
                            subagentType = o.optString("subagent_type"),
                            description = o.optString("description"),
                            parentToolCallId = o.optString("parent_tool_call_id").takeIf { it.isNotEmpty() && it != "null" },
                            finished = o.optString("status") != "running"
                        )
                    )
                }
            }
        }.getOrDefault(emptyList())
    }

    @Synchronized
    fun save(sessionKey: String, runs: List<SubagentRun>) {
        val f = fileFor(sessionKey) ?: return
        runCatching {
            dir.mkdirs()
            val arr = org.json.JSONArray()
            for (r in runs) {
                arr.put(
                    org.json.JSONObject()
                        .put("agent_id", r.agentId)
                        .put("subagent_type", r.subagentType)
                        .put("description", r.description)
                        .put("parent_tool_call_id", r.parentToolCallId ?: "")
                        .put("status", r.status.name.lowercase(java.util.Locale.US))
                )
            }
            val tmp = java.io.File(dir, "${f.name}.tmp")
            tmp.writeText(org.json.JSONObject().put("agents", arr).toString(), Charsets.UTF_8)
            if (!tmp.renameTo(f)) {
                f.writeText(tmp.readText(Charsets.UTF_8), Charsets.UTF_8)
                tmp.delete()
            }
        }
    }

    @Synchronized
    fun remove(sessionKey: String) {
        fileFor(sessionKey)?.delete()
    }

    @Synchronized
    fun clear() {
        dir.listFiles { f -> f.isFile && f.extension == "json" }?.forEach { it.delete() }
    }
}

/** 只读转录加载器（生产走 Api.fetchSubagentTurns，单测注入内存 fake） */
fun interface SubagentTranscriptLoader {
    suspend fun load(agentId: String, beforeOrdinal: Int): SubagentTurnsPage
}

fun apiSubagentTranscriptLoader(
    server: String,
    token: String,
    sessionId: String,
    pageSize: Int = 50
): SubagentTranscriptLoader = SubagentTranscriptLoader { agentId, beforeOrdinal ->
    withContext(Dispatchers.IO) {
        Api.fetchSubagentTurns(server, token, sessionId, agentId, pageSize = pageSize, beforeOrdinal = beforeOrdinal)
    }
}

/** 子代理转录 item 在面板中的渲染形态（复用主对话 MessageBubble / ToolActivityRow） */
enum class SubagentDisplayKind { User, Assistant, Thinking, Tool, Error }

data class SubagentDisplayItem(
    val key: String,
    val kind: SubagentDisplayKind,
    val role: String,
    val text: String,
    val toolName: String = "",
    val toolDone: Boolean = true,
    val imageFileIds: List<String> = emptyList()
)

internal fun mapSubagentTurnItem(turnOrdinal: Int, index: Int, item: SubagentTurnItem): SubagentDisplayItem? {
    val id = item.itemId.ifEmpty { "$turnOrdinal-$index" }
    val type = item.type.lowercase(Locale.US)
    val imageIds = item.attachments.filter { it.kind == "image" && it.fileId.isNotEmpty() }.map { it.fileId }
    return when (type) {
        "user", "user_message" -> {
            if (item.text.isBlank() && imageIds.isEmpty()) null
            else SubagentDisplayItem("item-$id", SubagentDisplayKind.User, "user", item.text, imageFileIds = imageIds)
        }
        "assistant", "assistant_message", "text", "message" -> {
            if (item.text.isBlank() && imageIds.isEmpty()) null
            else SubagentDisplayItem("item-$id", SubagentDisplayKind.Assistant, "assistant", item.text, imageFileIds = imageIds)
        }
        "thinking", "think", "reasoning" -> {
            if (item.text.isBlank()) null
            else SubagentDisplayItem("item-$id", SubagentDisplayKind.Thinking, "thinking", item.text)
        }
        "tool_call", "tool", "tool_use" -> SubagentDisplayItem(
            key = "item-$id",
            kind = SubagentDisplayKind.Tool,
            role = "tool",
            text = toolResultSummary(item.text),
            toolName = item.toolName.ifEmpty { item.name }.ifEmpty { "tool" },
            toolDone = item.toolDone
        )
        "error" -> if (item.text.isBlank()) null
        else SubagentDisplayItem("item-$id", SubagentDisplayKind.Error, "error", item.text)
        else -> if (item.text.isBlank()) null
        else SubagentDisplayItem("item-$id", SubagentDisplayKind.Assistant, "assistant", item.text)
    }
}

/** 子代理卡片右侧用量摘要：优先 ↑input ↓output tokens；无 token 时退到上下文占用 */
internal fun subagentUsageLabel(run: SubagentRun): String? {
    val input = run.tokenInput
    val output = run.tokenOutput
    if (input != null || output != null) {
        return "↑${formatSubagentTokens(input ?: 0)} ↓${formatSubagentTokens(output ?: 0)} tokens"
    }
    val tokens = run.contextTokens ?: return null
    val max = run.maxContextTokens
    if (max != null && max > 0) {
        val pct = (tokens * 100.0 / max).roundToInt()
        return "ctx ${formatSubagentTokens(tokens)}/${formatSubagentTokens(max)} ($pct%)"
    }
    return "ctx ${formatSubagentTokens(tokens)}"
}

internal fun formatSubagentTokens(n: Long): String =
    if (n >= 1000) {
        val k = n / 1000.0
        if (k == k.toLong().toDouble()) "${k.toLong()}k" else "%.1fk".format(Locale.US, k)
    } else n.toString()

internal fun subagentDisplayType(run: SubagentRun): String = run.subagentType.ifEmpty { "agent" }

internal fun subagentStatusLabel(run: SubagentRun): String {
    val type = subagentDisplayType(run)
    return when (run.status) {
        SubagentStatus.Running -> "子代理 · $type 工作中"
        SubagentStatus.Finished -> "子代理 · $type 已完成 ✓"
        SubagentStatus.Failed -> "子代理 · $type 失败 ✕"
    }
}

internal fun subagentAccessibilityLabel(run: SubagentRun): String = when (run.status) {
    SubagentStatus.Running -> "查看子代理 ${subagentDisplayType(run)} 工作过程"
    SubagentStatus.Finished -> "查看子代理 ${subagentDisplayType(run)} 已完成过程"
    SubagentStatus.Failed -> "查看子代理 ${subagentDisplayType(run)} 失败原因与过程"
}

/** 常驻摘要条文案：`子代理 · 1 运行中 / 共 3 个 ›`（含失败时附带 `N 失败`） */
internal fun subagentSummaryLabel(runs: List<SubagentRun>): String {
    val running = runs.count { it.status == SubagentStatus.Running }
    val failed = runs.count { it.status == SubagentStatus.Failed }
    val statePart = when {
        running > 0 && failed > 0 -> "$running 运行中 · $failed 失败"
        running > 0 -> "$running 运行中"
        failed > 0 -> "$failed 失败"
        else -> "全部完成"
    }
    return "子代理 · $statePart / 共 ${runs.size} 个 ›"
}

/** 只读子代理转录面板状态机（纯 Kotlin 可测；turns 统一按 ordinal 升序=旧→新存放） */
class SubagentPanelState(
    val agentId: String,
    private val loader: SubagentTranscriptLoader,
    private val pageSize: Int = 50
) {
    enum class Status { Loading, Empty, Error, Ready }

    var status by mutableStateOf(Status.Loading)
        private set
    var errorMessage by mutableStateOf("")
        private set
    var loadingOlder by mutableStateOf(false)
        private set
    var olderError by mutableStateOf("")
        private set
    var hasMore by mutableStateOf(false)
        private set
    var oldestOrdinal by mutableStateOf<Int?>(null)
        private set
    var description by mutableStateOf("")
        private set
    var metaStatus by mutableStateOf("")
        private set
    var metaSubagentType by mutableStateOf("")
        private set
    var olderLoadedOnce by mutableStateOf(false)
        private set

    /** 升序（ordinal 小→大），展示时直接按列表顺序渲染 */
    val turns = mutableStateListOf<SubagentTurn>()

    private fun applyMeta(page: SubagentTurnsPage) {
        if (page.metaDescription.isNotEmpty()) description = page.metaDescription
        if (page.metaSubagentType.isNotEmpty()) metaSubagentType = page.metaSubagentType
        if (page.metaStatus.isNotEmpty()) metaStatus = page.metaStatus
    }

    /** 首次加载 / 错误重试；40404 视为「尚未产出可读取的转录」空态而非硬错误 */
    suspend fun loadInitial() {
        status = Status.Loading
        errorMessage = ""
        try {
            val page = loader.load(agentId, 0)
            turns.clear()
            turns.addAll(page.turns.sortedBy { it.ordinal })
            hasMore = page.hasMore && page.turns.isNotEmpty()
            oldestOrdinal = page.oldestOrdinal ?: page.turns.minOfOrNull { it.ordinal }
            applyMeta(page)
            status = if (turns.isEmpty()) Status.Empty else Status.Ready
        } catch (e: ApiBusinessException) {
            if (e.businessCode == 40404) {
                turns.clear()
                hasMore = false
                oldestOrdinal = null
                status = Status.Empty
            } else {
                errorMessage = e.message ?: "加载子代理过程失败"
                status = Status.Error
            }
        } catch (e: Exception) {
            errorMessage = e.message ?: "网络错误，无法加载子代理过程"
            status = Status.Error
        }
    }

    /**
     * 加载更早一页（beforeOrdinal = oldestOrdinal）并前插，保持滚动位置由 UI 层按索引补偿。
     * 返回前插的 turn 数（0 表示无新增）。
     */
    suspend fun loadOlder(): Int {
        val cursor = oldestOrdinal
        if (status != Status.Ready || !hasMore || loadingOlder || cursor == null || cursor <= 0) return 0
        loadingOlder = true
        olderError = ""
        try {
            val page = loader.load(agentId, cursor)
            val known = turns.mapTo(HashSet()) { it.ordinal }
            val fresh = page.turns.filter { it.ordinal !in known }.sortedBy { it.ordinal }
            applyMeta(page)
            if (fresh.isNotEmpty()) {
                turns.addAll(0, fresh)
                olderLoadedOnce = true
            }
            val nextOldest = fresh.minOfOrNull { it.ordinal } ?: page.oldestOrdinal
            // 游标未前进说明服务端无更早数据，收敛 hasMore 防死循环
            if (nextOldest != null && nextOldest < cursor) {
                oldestOrdinal = nextOldest
                hasMore = page.hasMore
            } else {
                hasMore = false
            }
            return fresh.size
        } catch (e: Exception) {
            olderError = e.message ?: "加载更早失败"
            return 0
        } finally {
            loadingOlder = false
        }
    }

    /**
     * Running 期间 2.5s 静默刷新最新页：按 ordinal 归并新 turn（保留已加载的更早分页游标），
     * 返回新增 turn 数（供 UI 判断是否在底部附近跟随滚动）。
     */
    suspend fun refreshLatest(): Int {
        if (status == Status.Loading) return 0
        return try {
            val page = loader.load(agentId, 0)
            applyMeta(page)
            val known = turns.mapTo(HashSet()) { it.ordinal }
            val fresh = page.turns.filter { it.ordinal !in known }.sortedBy { it.ordinal }
            if (fresh.isNotEmpty()) {
                val merged = (turns + fresh).distinctBy { it.ordinal }.sortedBy { it.ordinal }
                turns.clear()
                turns.addAll(merged)
                if (status != Status.Ready) {
                    oldestOrdinal = merged.minOfOrNull { it.ordinal }
                    hasMore = page.hasMore
                }
            }
            status = if (turns.isEmpty()) Status.Empty else Status.Ready
            fresh.size
        } catch (_: Exception) {
            // 静默刷新失败不清空已展示内容，下一轮再试
            0
        }
    }
}
