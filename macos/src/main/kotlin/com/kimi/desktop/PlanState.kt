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
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/** 计划未启动的判定同时看计划态和 attempts，不能只看节点 pending（运行历史可能仍有活动）。 */
fun PlanItem.canEditAssignments(): Boolean = canReassign && attempts.none {
    PlanStatus.from(it.status) == PlanStatus.Running
}

/** 依赖只有明确 completed 才算解锁；awaiting_merge/failed/未知状态都不能放行。 */
fun PlanItem.isNodeLocked(node: PlanNode): Boolean {
    if (PlanStatus.from(status) == PlanStatus.Completed) return false
    return node.dependencies.any { dependency ->
        val upstream = nodes.firstOrNull { it.id == dependency || it.taskId == dependency }
        upstream == null || upstream.status != "completed"
    }
}

fun PlanItem.nodeLabel(nodeId: String): String = nodes.firstOrNull { it.id == nodeId }?.title ?: nodeId

/** 一次性定时只接受合法本地时间；输出带东八区偏移的 ISO，避免把 UTC 当作本地输入。 */
fun planScheduleIso(value: String): String {
    val local = LocalDateTime.parse(value.trim().replace(' ', 'T'), DateTimeFormatter.ISO_LOCAL_DATE_TIME)
    return local.atZone(ZoneId.of("Asia/Shanghai")).toOffsetDateTime().format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
}

class PlanState(private val baseUrl: () -> String) {
    val items = mutableStateListOf<PlanItem>()
    var selectedPlanId by mutableStateOf("")
        private set
    var selectedNodeId by mutableStateOf("")
        private set
    var loading by mutableStateOf(false)
        private set
    var busyKey by mutableStateOf<String?>(null)
        private set
    var error by mutableStateOf<String?>(null)
    var message by mutableStateOf<String?>(null)
    /** 演示数据只在设置里显式开启（默认关）；不再因 404 自动降级误导用户。 */
    var demoMode by mutableStateOf(Prefs.plansDemoMode())
        private set
    /** 账本计划 API 404/网络错时的明确空态标记，配合重试按钮。 */
    var apiUnavailable by mutableStateOf(false)
        private set
    var startConflict by mutableStateOf<PlanStartConflict?>(null)
        private set
    /** 启动成功后当前计划固定展示运行视图，直到选择其他计划或主动返回列表。 */
    var runningView by mutableStateOf(false)
        private set
    var scheduleVisible by mutableStateOf(false)
        private set
    private val loadMutex = Mutex()

    val selectedPlan: PlanItem? get() = items.firstOrNull { it.id == selectedPlanId }
    val selectedNode: PlanNode? get() = selectedPlan?.nodes?.firstOrNull { it.id == selectedNodeId }
    val parkedCount: Int get() = items.count { it.parked }
    val ledgerAddress: String get() = baseUrl()

    fun clearLedgerData() {
        items.clear()
        selectedPlanId = ""
        selectedNodeId = ""
        startConflict = null
        runningView = false
        scheduleVisible = false
        demoMode = Prefs.plansDemoMode()
        apiUnavailable = false
        error = null
        message = null
    }

    fun selectPlan(id: String) {
        selectedPlanId = id
        selectedNodeId = items.firstOrNull { it.id == id }?.nodes?.firstOrNull()?.id.orEmpty()
        startConflict = null
        runningView = false
        scheduleVisible = false
        error = null
    }

    fun showSchedule() {
        scheduleVisible = true
    }

    /** 设置里的显式演示开关；关闭后回到真实账本数据。 */
    fun setDemoModeEnabled(enabled: Boolean) {
        Prefs.setPlansDemoMode(enabled)
        demoMode = enabled
        apiUnavailable = false
        error = null
        if (!enabled) {
            items.clear()
            selectedPlanId = ""
            selectedNodeId = ""
            runningView = false
        }
    }

    /** 列表允许只返回摘要；选择后补拉 DAG / attempts，不让空白详情冒充无节点计划。 */
    suspend fun loadSelectedDetail() {
        val id = selectedPlanId
        val summary = selectedPlan ?: return
        // 已经有节点的详情不因 timer/并行刷新重复拉取；真正的空 DAG 仍可重试。
        if (demoMode || summary.nodes.isNotEmpty() || summary.attempts.isNotEmpty() || summary.revision > 0) return
        val address = baseUrl()
        try {
            val detail = withContext(Dispatchers.IO) { PlanApi.detail(address, id) }
            if (selectedPlanId == id && address == baseUrl() && detail.id.isNotEmpty()) upsert(detail)
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            if (selectedPlanId == id && address == baseUrl()) error = "计划详情加载失败：${exception.message ?: "请重试"}"
        }
    }

    fun selectNode(id: String) {
        if (selectedPlan?.nodes?.any { it.id == id } == true) selectedNodeId = id
    }

    fun backToList() {
        selectedPlanId = ""
        selectedNodeId = ""
        runningView = false
        scheduleVisible = false
        startConflict = null
    }

    suspend fun reload() = loadMutex.withLock {
        loading = true
        error = null
        val address = baseUrl()
        val selectedBeforeLoad = selectedPlanId
        try {
            val latest = if (demoMode) DemoPlanApi.initialPlans() else withContext(Dispatchers.IO) { PlanApi.list(address) }
            if (address != baseUrl()) return@withLock
            replaceAll(latest)
            apiUnavailable = false
            if (selectedBeforeLoad.isNotEmpty() && !demoMode) {
                val summary = selectedPlan
                if (summary != null && summary.nodes.isEmpty() && summary.attempts.isEmpty() && summary.revision == 0) {
                    val detail = withContext(Dispatchers.IO) { PlanApi.detail(address, selectedBeforeLoad) }
                    if (detail.id.isNotEmpty()) upsert(detail)
                }
            }
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: ApiException) {
            // FIX-31：404/网络错不再自动切演示数据；只在显式 demo 模式下用本地预览。
            if (!demoMode && address == baseUrl()) {
                apiUnavailable = true
                items.clear()
                selectedPlanId = ""
                selectedNodeId = ""
            } else if (address == baseUrl()) error = "计划加载失败：${exception.message ?: "请重试"}"
        } catch (exception: Exception) {
            if (!demoMode && address == baseUrl()) {
                apiUnavailable = true
                items.clear()
                selectedPlanId = ""
                selectedNodeId = ""
            } else if (address == baseUrl()) error = "计划加载失败：${exception.message ?: "请重试"}"
        } finally {
            loading = false
        }
    }

    private fun replaceAll(latest: List<PlanItem>) {
        items.clear()
        items.addAll(latest)
        if (selectedPlanId.isNotEmpty() && latest.none { it.id == selectedPlanId }) backToList()
        val selected = selectedPlan
        if (selected != null && selected.nodes.none { it.id == selectedNodeId }) {
            selectedNodeId = selected.nodes.firstOrNull()?.id.orEmpty()
        }
    }

    private fun upsert(plan: PlanItem) {
        val index = items.indexOfFirst { it.id == plan.id }
        if (index >= 0) items[index] = plan else items.add(0, plan)
    }

    suspend fun start(plan: PlanItem): Boolean {
        if (busyKey != null) return false
        // FIX-32 语义对齐：已完成计划点启动只提示，不弹错误。
        if (plan.planStatus == PlanStatus.Completed) {
            message = "该计划已完成"
            return false
        }
        busyKey = "${plan.id}:start"
        error = null
        message = null
        startConflict = null
        val address = baseUrl()
        return try {
            val updated = if (demoMode) DemoPlanApi.start(plan) else withContext(Dispatchers.IO) { PlanApi.start(address, plan.id) }
            // 响应若只有 ok/status 也应回显启动结果；nodes 不为空时以完整响应为准。
            upsert(if (updated.id.isEmpty() || plan.nodes.isNotEmpty() && updated.nodes.isEmpty()) {
                plan.copy(status = updated.status.ifEmpty { "running" })
            } else updated)
            selectPlan(plan.id)
            runningView = true
            message = if (demoMode) "演示：已切换运行视图，未向账本派发" else "计划已启动"
            true
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: PlanStartConflictException) {
            // 服务端对已完成/已启动计划回 409：按 FIX-32 语义给轻提示而非报错弹窗。
            if (exception.conflict.message.contains("完成") || exception.conflict.message.contains("已启动")) {
                message = "该计划已完成"
            } else {
                startConflict = exception.conflict
            }
            false
        } catch (exception: Exception) {
            error = "启动失败：${exception.message ?: "请重试"}"
            false
        } finally {
            busyKey = null
        }
    }

    suspend fun schedule(plan: PlanItem, localDateTime: String): Boolean {
        if (busyKey != null) return false
        val iso = try {
            planScheduleIso(localDateTime)
        } catch (exception: Exception) {
            error = "请输入有效时间：yyyy-MM-dd HH:mm（北京时间）"
            return false
        }
        busyKey = "${plan.id}:schedule"
        error = null
        message = null
        val address = baseUrl()
        return try {
            val updated = if (demoMode) DemoPlanApi.schedule(plan, iso) else withContext(Dispatchers.IO) {
                PlanApi.schedule(address, plan.id, iso)
            }
            upsert(if (updated.id.isEmpty() || plan.nodes.isNotEmpty() && updated.nodes.isEmpty()) {
                plan.copy(status = updated.status.ifEmpty { plan.status }, scheduledAt = updated.scheduledAt.ifEmpty { iso })
            } else updated)
            message = if (demoMode) "演示：定时已保存在当前预览" else "已设置定时 · ${ledgerTimeLabel(iso)}"
            true
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            error = "定时设置失败：${exception.message ?: "请重试"}"
            false
        } finally {
            busyKey = null
        }
    }

    suspend fun reassign(plan: PlanItem, node: PlanNode, target: PlanTarget): Boolean {
        if (busyKey != null || !plan.canEditAssignments()) return false
        busyKey = "${plan.id}:${node.id}:reassign"
        error = null
        message = null
        val address = baseUrl()
        return try {
            val updated = if (demoMode) DemoPlanApi.reassign(plan, node.id, target) else withContext(Dispatchers.IO) {
                PlanApi.reassign(address, plan.id, node.id, target)
            }
            upsert(if (updated.id.isEmpty() || updated.nodes.size != plan.nodes.size) {
                plan.copy(nodes = plan.nodes.map { if (it.id == node.id) it.copy(host = target.host, agent = target.agent) else it })
            } else updated)
            message = if (demoMode) "演示：${node.title} → ${target.label}（未写入账本）" else "${node.title} 已改派到 ${target.label}"
            true
        } catch (exception: CancellationException) {
            throw exception
        } catch (exception: Exception) {
            error = "改派失败：${exception.message ?: "请重试"}"
            false
        } finally {
            busyKey = null
        }
    }

    /** 过期调度单一键改期：跳到下一个空闲窗口（当晚 23:00，已过则明晚）。 */
    suspend fun rescheduleExpired(plan: PlanItem): Boolean = schedule(plan, nextFreeWindow())

    fun dismissConflict() {
        startConflict = null
    }
}
