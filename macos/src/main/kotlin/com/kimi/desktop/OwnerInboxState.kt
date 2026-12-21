package com.kimi.desktop

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

class InboxAttentionTracker(
    readKeys: Set<String> = emptySet(),
    notifiedKeys: Set<String> = emptySet(),
    private val persist: (Set<String>, Set<String>) -> Unit = { _, _ -> }
) {
    private val read = readKeys.toMutableSet()
    private val notified = (notifiedKeys + readKeys).toMutableSet()

    private fun key(namespace: String, item: InboxItem): String = "${namespace.trimEnd('/')}:${item.stableKey}"

    @Synchronized
    fun isRead(namespace: String, item: InboxItem): Boolean = key(namespace, item) in read

    @Synchronized
    fun markRead(namespace: String, items: List<InboxItem>) {
        var changed = false
        for (item in items) {
            val identity = key(namespace, item)
            if (read.add(identity)) changed = true
            if (notified.add(identity)) changed = true
        }
        if (changed) persist(read.toSet(), notified.toSet())
    }

    @Synchronized
    fun newItems(namespace: String, items: List<InboxItem>): List<InboxItem> {
        val fresh = items.filter { notified.add(key(namespace, it)) }
        if (fresh.isNotEmpty()) persist(read.toSet(), notified.toSet())
        return fresh
    }
}

class OwnerInboxState(
    private val baseUrl: () -> String,
    private val attention: InboxAttentionTracker = InboxAttentionTracker(),
    private val notify: (List<InboxItem>) -> Unit = PendingNotifier::onOwnerInbox
) {
    var response by mutableStateOf<InboxResponse?>(null)
        private set
    var loading by mutableStateOf(false)
        private set
    var error by mutableStateOf<String?>(null)
        private set
    var message by mutableStateOf<String?>(null)
    var busyKey by mutableStateOf<String?>(null)
        private set
    /** 拉取异常（超时/5xx/网络错）时置位：空列表是“不可达”而非“暂无”，配合重试按钮。 */
    var apiUnavailable by mutableStateOf(false)
        private set
    var selectedGroup by mutableStateOf(OwnerInboxGroup.Approvals)
    var unreadCount by mutableStateOf(0)
        private set
    private val loadMutex = Mutex()

    val items: List<InboxItem> get() = response?.items.orEmpty()
    val visibleItems: List<InboxItem> get() = items.filter { it.group == selectedGroup }
        .sortedBy { when (it.severity) { "high" -> 0; "medium" -> 1; "low" -> 2; else -> 3 } }

    val ledgerAddress: String get() = baseUrl()

    fun clearLedgerData() {
        response = null
        unreadCount = 0
        apiUnavailable = false
        error = null
        message = null
    }

    suspend fun reload(visible: Boolean = false) = loadMutex.withLock {
        loading = true
        error = null
        val namespace = baseUrl()
        try {
            val latest = withContext(Dispatchers.IO) { Api.fetchInbox(namespace) }
            if (namespace != baseUrl()) return@withLock
            apiUnavailable = false
            response = latest
            if (visible) attention.markRead(namespace, visibleItems)
            val fresh = attention.newItems(namespace, latest.items)
            refreshUnread(namespace)
            if (fresh.isNotEmpty()) notify(fresh)
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            if (namespace == baseUrl()) {
                apiUnavailable = true
                error = exception.message ?: "Owner Inbox 加载失败"
            }
        } finally {
            loading = false
        }
    }

    fun markVisibleRead() {
        val namespace = baseUrl()
        attention.markRead(namespace, visibleItems)
        refreshUnread(namespace)
    }

    suspend fun act(
        item: InboxItem, action: OwnerInboxAction,
        input: String = "", note: String = "", amendReason: String = ""
    ): Boolean {
        if (busyKey != null || (action.inputRequired && input.isBlank())) return false
        if (action.name != "cancel" && isBudgetExhaustedReason(item.reason) &&
            amendReason.trim().length < BUDGET_AMEND_REASON_MIN_LENGTH) return false
        busyKey = item.stableKey
        error = null
        message = null
        val address = baseUrl()
        return try {
            withContext(Dispatchers.IO) { Api.performOwnerInboxAction(address, item, action, input, note, amendReason) }
            attention.markRead(address, listOf(item))
            if (address != baseUrl()) {
                message = "${action.label}已在原账本完成；当前账本已切换"
                return true
            }
            response = response?.copy(items = items.filterNot { it.stableKey == item.stableKey })
            refreshUnread(baseUrl())
            message = when {
                item.kind == "g15_approval" && action.name == "approve" -> "已放行，进入合并管道"
                item.kind == "g15_approval" && action.name == "reject" && action.g15RejectOutcome == "cancelled" -> "已取消任务"
                item.kind == "g15_approval" && action.name == "reject" -> "已打回，拒因将注入工人下一轮派单"
                action.name == "approve" && item.kind in setOf("merge_approval", "batch_merge", "batch_merge_approval") -> "已批准，等待合并门禁执行；尚未合并完成"
                else -> "${action.label}成功"
            }
            // 成功消息置位后不在此处立即 reload：reload 会清 message，竞态下吞掉操作回执
            // （「已批准/已放行/已取消」必须可见）。下一次 30s 轮询或手动刷新自然对齐列表。
            true
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            error = "${action.label}失败：${exception.message ?: "请重试"}"
            false
        } finally {
            busyKey = null
        }
    }

    private fun refreshUnread(namespace: String) {
        unreadCount = items.count { !attention.isRead(namespace, it) }
    }
}
