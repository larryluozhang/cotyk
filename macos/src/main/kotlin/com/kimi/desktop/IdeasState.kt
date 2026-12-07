package com.kimi.desktop

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

class IdeasState(private val baseUrl: () -> String) {
    val items = mutableStateListOf<IdeaItem>()
    var draft by mutableStateOf("")
    var loading by mutableStateOf(false)
        private set
    var saving by mutableStateOf(false)
        private set
    var triaging by mutableStateOf(false)
        private set
    var error by mutableStateOf<String?>(null)
        private set
    var message by mutableStateOf<String?>(null)
    var filter by mutableStateOf(IdeaFilter.Inbox)
        private set
    var triageMode by mutableStateOf(false)
        private set
    var selectedIds by mutableStateOf<Set<String>>(emptySet())
        private set
    private val loadMutex = Mutex()

    val visibleItems: List<IdeaItem> get() = items.filter { filter.status == null || it.status == filter.status }
        .sortedByDescending { ledgerInstant(it.createdAt)?.toEpochMilli() ?: 0L }

    val ledgerAddress: String get() = baseUrl()

    fun clearLedgerData() {
        items.clear()
        selectedIds = emptySet()
        triageMode = false
        error = null
        message = null
    }

    suspend fun reload() = loadMutex.withLock {
        loading = true
        error = null
        val before = items.associateBy { it.id }
        val address = baseUrl()
        try {
            val latest = withContext(Dispatchers.IO) { Api.fetchIdeas(address) }
            if (address != baseUrl()) return@withLock
            val changed = items.filter { before[it.id] != it }
            val changedIds = changed.mapTo(HashSet()) { it.id }
            val merged = latest.filterNot { it.id in changedIds } + changed
            items.clear()
            items.addAll(merged)
            selectedIds = selectedIds.intersect(merged.filter { it.canTriage }.mapTo(HashSet()) { it.id })
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            if (address == baseUrl()) error = exception.message ?: "创意箱加载失败"
        } finally {
            loading = false
        }
    }

    suspend fun capture(): Boolean {
        if (saving || draft.isBlank()) return false
        saving = true
        error = null
        message = null
        val original = draft
        val address = baseUrl()
        return try {
            val idea = withContext(Dispatchers.IO) { Api.createIdea(address, original) }
            if (address == baseUrl()) upsert(idea)
            if (draft == original) draft = ""
            message = if (address == baseUrl()) "已留档，原文已存入创意箱" else "已留档到原账本；当前账本已切换"
            true
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            error = "留档失败：${exception.message ?: "请重试"}"
            false
        } finally {
            saving = false
        }
    }

    fun selectFilter(next: IdeaFilter) {
        if (triaging) return
        filter = next
        selectedIds = emptySet()
    }

    fun changeTriageMode(enabled: Boolean) {
        if (triaging) return
        triageMode = enabled
        if (!enabled) selectedIds = emptySet()
    }

    fun toggleSelection(idea: IdeaItem) {
        if (!triageMode || triaging || !idea.canTriage) return
        selectedIds = if (idea.id in selectedIds) selectedIds - idea.id else selectedIds + idea.id
    }

    fun toggleSelectAll() {
        if (triaging) return
        val available = visibleItems.filter { it.canTriage }.mapTo(LinkedHashSet()) { it.id }
        selectedIds = if (selectedIds == available) emptySet() else available
    }

    suspend fun triage(action: IdeaTriageAction, taskTitle: String = ""): Boolean {
        if (triaging || selectedIds.isEmpty() || (action == IdeaTriageAction.Merge && selectedIds.size < 2)) return false
        triaging = true
        error = null
        message = null
        val selected = selectedIds.toList()
        val address = baseUrl()
        return try {
            val result = withContext(Dispatchers.IO) { Api.triageIdeas(address, selected, action, taskTitle) }
            if (address != baseUrl()) {
                message = "${action.label} 已在原账本完成；当前账本已切换"
                return true
            }
            for (index in items.indices) {
                val idea = items[index]
                if (idea.id in selected) items[index] = idea.copy(
                    status = action.resultStatus,
                    linkedTaskId = result.linkedTaskId.ifEmpty { idea.linkedTaskId }
                )
            }
            result.items.forEach(::upsert)
            selectedIds = emptySet()
            triageMode = false
            message = when (action) {
                IdeaTriageAction.Plan -> "已落入计划 · ${selected.size} 条创意已转为草稿任务，待批准执行"
                IdeaTriageAction.Keep -> "已保留 ${selected.size} 条创意"
                IdeaTriageAction.Merge -> "已合并 ${selected.size} 条创意"
                IdeaTriageAction.Reject -> "已拒绝 ${selected.size} 条创意"
            }
            reload()
            true
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            error = "分诊失败：${exception.message ?: "请重试"}"
            false
        } finally {
            triaging = false
        }
    }

    private fun upsert(idea: IdeaItem) {
        val index = items.indexOfFirst { it.id == idea.id }
        if (index < 0) items.add(0, idea) else items[index] = idea
    }
}
