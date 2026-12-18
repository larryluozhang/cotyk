package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject

/** 计划节点的执行落点；host 与 agent 分开传，避免桌面端猜测账本的组合编码。 */
data class PlanTarget(val host: String, val agent: String) {
    val label: String get() = "$host × $agent"
}

val planTargets: List<PlanTarget> = listOf("mac", "146", "deck").flatMap { host ->
    listOf("claude", "codex", "kimi").map { agent -> PlanTarget(host, agent) }
}

internal fun planTarget(host: String, agent: String): PlanTarget? =
    planTargets.firstOrNull { it.host == host && it.agent == agent }

enum class PlanStatus(val wireValue: String, val label: String) {
    PendingApproval("pending_approval", "待批准"),
    Parked("parked", "已停放"),
    Ready("ready", "就绪"),
    Running("running", "运行中"),
    Blocked("blocked", "阻塞"),
    Completed("completed", "完成");

    companion object {
        fun from(value: String): PlanStatus? = when (value.trim().lowercase().replace('-', '_').replace(' ', '_')) {
            "pending_approval", "awaiting_approval", "approval_pending", "draft" -> PendingApproval
            "parked", "paused", "on_hold", "hold" -> Parked
            "ready", "scheduled" -> Ready
            "running", "active", "in_progress", "dispatched" -> Running
            "blocked", "failed", "stale_dependency" -> Blocked
            "completed", "complete", "done", "succeeded" -> Completed
            else -> null
        }
    }
}

data class PlanNode(
    val id: String,
    val title: String,
    val status: String = "pending",
    val agent: String = "claude",
    val host: String = "mac",
    val dependencies: List<String> = emptyList(),
    val taskId: String = "",
    val description: String = ""
) {
    val target: PlanTarget get() = planTarget(host, agent) ?: PlanTarget(host, agent)
}

data class PlanAttemptEvent(
    val id: String = "",
    val attemptId: String = "",
    val nodeId: String = "",
    val kind: String = "",
    val message: String = "",
    val status: String = "",
    val createdAt: String = ""
)

/** 一个 attempt 的摘要；events 为空时仍可在右栏展示启动/结束状态。 */
data class PlanAttempt(
    val id: String,
    val nodeId: String = "",
    val status: String = "",
    val startedAt: String = "",
    val endedAt: String = "",
    val summary: String = "",
    val events: List<PlanAttemptEvent> = emptyList()
)

data class PlanItem(
    val id: String,
    val title: String,
    val status: String = PlanStatus.Parked.wireValue,
    val nodes: List<PlanNode> = emptyList(),
    val attempts: List<PlanAttempt> = emptyList(),
    val scheduledAt: String = "",
    val blockedReason: String = "",
    val revision: Int = 0,
    val startedAt: String = "",
    val materialized: Boolean = false,
    val objective: String = "",
    val statusLabelWire: String = ""
) {
    /** 关联 attempts 的事件流水，含 attempt 自身事件与 node 内嵌事件。 */
    val history: List<PlanAttemptEvent> get() = attempts.flatMap { attempt ->
        attempt.events.ifEmpty {
            listOf(PlanAttemptEvent(
                id = attempt.id, attemptId = attempt.id, nodeId = attempt.nodeId,
                kind = "attempt", message = attempt.summary.ifEmpty { "执行 ${attempt.id}" },
                status = attempt.status, createdAt = attempt.startedAt.ifEmpty { attempt.endedAt }
            ))
        }
    }.sortedByDescending { ledgerInstant(it.createdAt)?.toEpochMilli() ?: Long.MIN_VALUE }

    /** 账本 /plans 在已启动未完成的调度单上仍返回 status="materialized"，真实运行态在 status_label 或节点状态。 */
    private val effectiveStatus: String
        get() = if (PlanStatus.from(status) == null && startedAt.isNotEmpty()) {
            val fromLabel = PlanStatus.from(statusLabelWire)
            if (fromLabel != null) statusLabelWire
            else if (nodes.any { PlanStatus.from(it.status) == PlanStatus.Running }) PlanStatus.Running.wireValue else status
        } else status

    val planStatus: PlanStatus? get() = PlanStatus.from(effectiveStatus.trim().lowercase())
    val statusLabel: String get() = planStatus?.label ?: status.ifEmpty { "未知状态" }
    val parked: Boolean get() = planStatus == PlanStatus.Parked
    /** 运行中或已完成的计划不能改派；待批准/已停放/就绪/阻塞且尚未运行的计划可以。 */
    val canReassign: Boolean get() = planStatus !in setOf(PlanStatus.Running, PlanStatus.Completed) &&
        nodes.none { PlanStatus.from(it.status) == PlanStatus.Running }

    /** FIX-32 语义：started_at 非空或终态 completed 即视为已启动，UI 不再给启动按钮。 */
    val started: Boolean get() = startedAt.isNotEmpty() || planStatus in setOf(PlanStatus.Running, PlanStatus.Completed)

    /** 调度单（disp- 前缀）与 DAG 计划在列表里用不同角标区分。 */
    val dispatchPlan: Boolean get() = id.startsWith("disp-") || objective.startsWith("disp-")

    /** materialized + started_at 非空，或账本以 status_label / 节点状态报告 running。 */
    val dispatchRunning: Boolean get() = (materialized && startedAt.isNotEmpty()) ||
        (planStatus == PlanStatus.Running && dispatchPlan)

    /** 定时时间已过且从未启动的 scheduled 计划。 */
    val expired: Boolean get() = scheduledAt.isNotEmpty() && !started && planStatus != PlanStatus.Completed &&
        (ledgerInstant(scheduledAt)?.isBefore(java.time.Instant.now()) == true)
}

data class PlanStartConflict(
    val message: String,
    val missing: List<String>,
    val nodeIds: List<String> = emptyList(),
    val approvalRequired: Boolean = false
)

class PlanStartConflictException(
    val conflict: PlanStartConflict,
    httpCode: Int = 409
) : Exception(conflict.message) {
    val httpCode: Int = httpCode
}

/** 账本计划区端点；无会话 Bearer，沿用 Owner Inbox 的 Tailscale 内网账本协议。 */
object PlanApi {
    private fun url(baseUrl: String, suffix: String = "") = "${baseUrl.trimEnd('/')}/api/v1/plans$suffix"

    private fun get(baseUrl: String, suffix: String = ""): JSONObject {
        val response = MiniHttp.get(url(baseUrl, suffix), timeoutMs = 10_000)
        return checkLedgerResponse(response.code, response.body)
    }

    private fun post(baseUrl: String, suffix: String, payload: JSONObject, start: Boolean = false): JSONObject {
        val response = MiniHttp.post(url(baseUrl, suffix), emptyMap(), payload.toString(), timeoutMs = 15_000)
        if (start && response.code == 409) throw PlanStartConflictException(parseStartConflict(response.body))
        return checkLedgerResponse(response.code, response.body)
    }

    fun list(baseUrl: String): List<PlanItem> = parsePlans(get(baseUrl))

    fun detail(baseUrl: String, planId: String): PlanItem =
        parsePlan(get(baseUrl, "/${ledgerPathSegment(planId)}"))

    /** POST /api/v1/plans/{id}/start；HTTP 409 保留服务端缺项供 UI 弹窗逐条展示。 */
    fun start(baseUrl: String, planId: String): PlanItem =
        parsePlan(post(baseUrl, "/${ledgerPathSegment(planId)}/start", JSONObject(), start = true))

    /** 调 schedule 端点；run_at 为新字段名，scheduled_at 为旧客户端别名（服务端两者兼容）。 */
    fun schedule(baseUrl: String, planId: String, scheduledAt: String): PlanItem = parsePlan(
        post(baseUrl, "/${ledgerPathSegment(planId)}/schedule",
            JSONObject().put("run_at", scheduledAt).put("scheduled_at", scheduledAt))
    )

    fun reassign(baseUrl: String, planId: String, nodeId: String, target: PlanTarget): PlanItem = parsePlan(
        post(
            baseUrl,
            "/${ledgerPathSegment(planId)}/nodes/${ledgerPathSegment(nodeId)}/reassign",
            JSONObject().put("host", target.host).put("agent", target.agent)
        )
    )

    internal fun parsePlans(data: JSONObject): List<PlanItem> {
        val array = data.optJSONArray("items") ?: data.optJSONArray("plans") ?: data.optJSONArray("data")
        if (array != null) return parsePlanArray(array)
        val one = data.optJSONObject("plan") ?: data.takeIf { it.firstLedgerString("id", "plan_id").isNotEmpty() }
        return one?.let { listOf(parsePlan(it)) }.orEmpty().distinctBy { it.id }
    }

    internal fun parsePlanArray(array: JSONArray): List<PlanItem> = (0 until array.length()).mapNotNull { index ->
        array.optJSONObject(index)?.let(::parsePlan)?.takeIf { it.id.isNotEmpty() }
    }.distinctBy { it.id }

    private fun strings(value: Any?): List<String> = when (value) {
        is JSONArray -> (0 until value.length()).mapNotNull { index ->
            val entry = value.opt(index)
            when (entry) {
                is JSONObject -> entry.firstLedgerString("id", "node_id", "task_id", "stage_key")
                is String -> entry
                is Number -> entry.toString()
                else -> null
            }?.takeIf { it.isNotEmpty() }
        }
        is String -> value.split(',').map { it.trim() }.filter { it.isNotEmpty() }
        else -> emptyList()
    }

    private fun parseNode(entry: JSONObject): PlanNode {
        val target = entry.optJSONObject("target") ?: entry.optJSONObject("assignee") ?: entry.optJSONObject("dispatch") ?: JSONObject()
        val taskId = entry.firstLedgerString("task_id")
        return PlanNode(
            id = entry.firstLedgerString("node_id", "id", "stage_key").ifEmpty { taskId },
            title = entry.firstLedgerString("title", "name", "objective", "task_title").ifEmpty { taskId },
            status = entry.firstLedgerString("status", "state").ifEmpty { "pending" },
            agent = entry.firstLedgerString("agent", "backend").ifEmpty { target.firstLedgerString("agent", "backend") }.ifEmpty { "claude" },
            host = entry.firstLedgerString("host", "host_id").ifEmpty { target.firstLedgerString("host", "host_id") }.ifEmpty { "mac" },
            dependencies = strings(entry.opt("dependencies") ?: entry.opt("depends_on") ?: entry.opt("dependency_ids") ?: entry.opt("deps")),
            taskId = taskId,
            description = entry.firstLedgerString("description", "summary", "detail")
        )
    }

    private fun parseAttempt(entry: JSONObject, nodeId: String = ""): PlanAttemptEvent = PlanAttemptEvent(
        id = entry.firstLedgerString("event_id", "id"),
        attemptId = entry.firstLedgerString("attempt_id"),
        nodeId = entry.firstLedgerString("node_id", "stage_key").ifEmpty { nodeId },
        kind = entry.firstLedgerString("kind", "event", "type"),
        message = entry.firstLedgerString("message", "summary", "detail", "reason"),
        status = entry.firstLedgerString("status", "state"),
        createdAt = entry.firstLedgerString("created_at", "timestamp", "time")
    )

    private fun parseAttemptGroup(entry: JSONObject, nodeId: String = ""): PlanAttempt {
        val id = entry.firstLedgerString("attempt_id", "id")
        val events = parseAttemptArray(entry.optJSONArray("events") ?: entry.optJSONArray("history"), nodeId)
        return PlanAttempt(
            id = id,
            nodeId = entry.firstLedgerString("node_id", "stage_key").ifEmpty { nodeId },
            status = entry.firstLedgerString("status", "state"),
            startedAt = entry.firstLedgerString("started_at", "created_at"),
            endedAt = entry.firstLedgerString("ended_at", "finished_at"),
            summary = entry.firstLedgerString("summary", "message", "reason"),
            events = events.map { if (it.attemptId.isEmpty()) it.copy(attemptId = id) else it }
        )
    }

    private fun parseAttemptArray(array: JSONArray?, nodeId: String = ""): List<PlanAttemptEvent> =
        if (array == null) emptyList() else (0 until array.length()).mapNotNull { index ->
            array.optJSONObject(index)?.let { parseAttempt(it, nodeId) }
        }

    internal fun parsePlan(data: JSONObject): PlanItem {
        val entry = data.optJSONObject("plan") ?: data
        val nodeArray = entry.optJSONArray("nodes") ?: entry.optJSONArray("tasks") ?: entry.optJSONArray("stages") ?: JSONArray()
        val nodes = (0 until nodeArray.length()).mapNotNull { index ->
            nodeArray.optJSONObject(index)?.let(::parseNode)
        }
        // 兼容 DAG 以 plan.dependencies 边表表达，而 node 内不重复 depends_on 的响应。
        val edges = entry.optJSONArray("dependencies") ?: entry.optJSONArray("edges") ?: JSONArray()
        val extraDependencies = mutableMapOf<String, MutableList<String>>()
        for (index in 0 until edges.length()) {
            val edge = edges.optJSONObject(index) ?: continue
            val to = edge.firstLedgerString("to", "node_id", "task_id", "dependent_id", "downstream")
            val from = edge.firstLedgerString("from", "depends_on", "dependency_id", "upstream")
            if (to.isNotEmpty() && from.isNotEmpty()) extraDependencies.getOrPut(to) { mutableListOf() }.add(from)
        }
        val normalizedNodes = nodes.map { node ->
            node.copy(dependencies = (node.dependencies + extraDependencies[node.id].orEmpty()).distinct())
        }
        val attempts = mutableListOf<PlanAttempt>()
        for (index in 0 until nodeArray.length()) {
            val node = nodeArray.optJSONObject(index) ?: continue
            val nodeId = normalizedNodes.getOrNull(index)?.id.orEmpty()
            for (key in listOf("attempts", "history", "events")) {
                val array = node.optJSONArray(key) ?: continue
                for (eventIndex in 0 until array.length()) {
                    array.optJSONObject(eventIndex)?.let { attempts.add(parseAttemptGroup(it, nodeId)) }
                }
            }
        }
        for (key in listOf("attempts", "events", "history")) {
            val array = entry.optJSONArray(key) ?: continue
            for (index in 0 until array.length()) {
                array.optJSONObject(index)?.let { attempts.add(parseAttemptGroup(it)) }
            }
        }
        return PlanItem(
            id = entry.firstLedgerString("id", "plan_id"),
            title = entry.firstLedgerString("title", "objective", "name").ifEmpty { "未命名计划" },
            status = entry.firstLedgerString("status", "state").ifEmpty { PlanStatus.Parked.wireValue },
            nodes = normalizedNodes,
            attempts = attempts,
            scheduledAt = entry.firstLedgerString("scheduled_at", "schedule_at", "run_at"),
            blockedReason = entry.firstLedgerString("blocked_reason", "reason"),
            revision = entry.optInt("revision", entry.optInt("plan_revision", 0)),
            startedAt = entry.firstLedgerString("started_at", "start_at"),
            materialized = entry.optBoolean("materialized"),
            objective = entry.firstLedgerString("objective"),
            statusLabelWire = entry.firstLedgerString("status_label")
        )
    }

    internal fun parseStartConflict(body: String): PlanStartConflict {
        val root = runCatching { JSONObject(body) }.getOrNull()
        val data = root?.optJSONObject("data") ?: root?.optJSONObject("detail")
            ?: root?.optJSONObject("error")?.takeIf { it.length() > 0 } ?: root
        val message = data?.firstLedgerString("message", "msg", "detail", "reason").orEmpty()
            .ifEmpty { root?.firstLedgerString("message", "msg", "detail", "reason").orEmpty() }
            .ifEmpty { "计划尚不满足启动条件" }
        if (data == null) return PlanStartConflict(message, listOf(message))
        val missing = ArrayList<String>()
        val nodeIds = ArrayList<String>()
        fun collect(value: Any?) {
            when (value) {
                is JSONArray -> for (index in 0 until value.length()) collect(value.opt(index))
                is JSONObject -> {
                    val text = value.firstLedgerString("message", "reason", "title", "detail", "description", "label", "name")
                    val node = value.firstLedgerString("node_id", "task_id", "id", "stage_key")
                    if (node.isNotEmpty()) nodeIds.add(node)
                    val suffix = if (node.isNotEmpty() && text.isNotEmpty() && !text.contains(node)) "（$node）" else ""
                    if (text.isNotEmpty()) missing.add(text + suffix)
                    else if (node.isNotEmpty()) missing.add(node)
                    for (key in listOf("missing", "missing_dependencies", "unmet_dependencies", "blocking_reasons", "issues")) {
                        if (value.has(key)) collect(value.opt(key))
                    }
                }
                is String -> if (value.isNotBlank()) missing.add(value)
                is Number, is Boolean -> missing.add(value.toString())
            }
        }
        for (key in listOf(
            "missing", "missing_items", "missing_dependencies", "unmet_dependencies", "unmet",
            "blocking_reasons", "reasons", "errors", "issues", "blockers"
        )) if (data.has(key)) collect(data.opt(key))
        val approvalRequired = data.optBoolean("approval_required", data.optBoolean("requires_approval", false)) ||
            data.firstLedgerString("code", "error_code").contains("approval", ignoreCase = true) ||
            message.contains("批准", ignoreCase = true) || message.contains("approval", ignoreCase = true)
        if (approvalRequired && missing.none { it.contains("批准") || it.contains("approval", true) }) missing.add("计划尚未获得批准")
        if (missing.isEmpty()) missing.add(message)
        return PlanStartConflict(message, missing.distinct(), nodeIds.distinct(), approvalRequired)
    }
}

/** 仅用于账本没有计划 API（404）的演示，绝不能把演示动作当作真实账本执行。 */
object DemoPlanApi {
    private val parked = PlanItem(
        id = "demo-parked",
        title = "桌面计划区演示 · 待启动",
        status = "parked",
        nodes = listOf(
            PlanNode("design", "梳理合同与节点依赖", status = "completed", host = "mac", agent = "claude"),
            PlanNode("ledger", "账本 API 与事件流水", status = "pending", host = "146", agent = "codex", dependencies = listOf("design")),
            PlanNode("desktop", "桌面 DAG 与操作入口", status = "pending", host = "mac", agent = "claude", dependencies = listOf("design")),
            PlanNode("verify", "编译与人工验收", status = "pending", host = "deck", agent = "kimi", dependencies = listOf("ledger", "desktop"))
        ),
        attempts = listOf(
            PlanAttempt("demo-attempt-1", "design", "completed", "2026-11-19T02:00:00Z", summary = "前置节点已完成",
                events = listOf(PlanAttemptEvent("demo-event-1", "demo-attempt-1", "design", "completed", "前置节点已完成", "completed", "2026-11-19T02:00:00Z"))),
            PlanAttempt("demo-attempt-2", "desktop", "ready", "2026-11-19T02:10:00Z", summary = "已生成桌面工作区",
                events = listOf(PlanAttemptEvent("demo-event-2", "demo-attempt-2", "desktop", "dispatched", "已生成桌面工作区", "ready", "2026-11-19T02:10:00Z")))
        ),
        revision = 1
    )

    fun initialPlans(): List<PlanItem> = listOf(
        parked,
        parked.copy(
            id = "demo-conflict",
            title = "启动拦截演示 · 缺少上游依赖",
            nodes = listOf(
                PlanNode("blocked-upstream", "未批准的上游", status = "pending", host = "146", agent = "codex"),
                PlanNode("needs-upstream", "等待上游完成", status = "pending", host = "mac", agent = "claude", dependencies = listOf("blocked-upstream"))
            ),
            attempts = emptyList()
        ),
        PlanItem(
            id = "demo-ready",
            title = "夜间回归 · 就绪",
            status = "ready",
            nodes = listOf(PlanNode("regression", "运行账本与桌面回归", status = "ready", host = "146", agent = "kimi")),
            scheduledAt = "2027-06-01T23:00:00+08:00"
        ),
        PlanItem(
            id = "demo-running",
            title = "运行中的多机协作",
            status = "running",
            nodes = listOf(
                PlanNode("run-a", "实现账本侧计划接口", status = "running", host = "146", agent = "codex"),
                PlanNode("run-b", "汇总运行结果", status = "pending", host = "deck", agent = "claude", dependencies = listOf("run-a"))
            ),
            attempts = listOf(PlanAttempt("attempt-42", "run-a", "running", "2026-11-19T10:00:00+08:00",
                events = listOf(PlanAttemptEvent("run-event", "attempt-42", "run-a", "started", "执行已开始", "running", "2026-11-19T10:00:00+08:00"))))
        ),
        PlanItem(
            id = "demo-blocked",
            title = "上游失败后的阻塞示例",
            status = "blocked",
            blockedReason = "上游 API 节点失败，按 on_failure=block 停放下游",
            nodes = listOf(
                PlanNode("blocked-a", "上游构建", status = "failed", host = "deck", agent = "kimi"),
                PlanNode("blocked-b", "下游发布", status = "blocked", host = "mac", agent = "claude", dependencies = listOf("blocked-a"))
            )
        ),
        PlanItem("demo-completed", "已完成的历史计划", "completed", listOf(PlanNode("done", "编译验证", "completed", "claude", "mac"))),
        PlanItem("demo-pending", "待批准的资源计划", "pending_approval", listOf(PlanNode("approve", "等待计划审批", "pending_approval", "codex", "146")))
    )

    fun start(plan: PlanItem): PlanItem {
        if (plan.id == "demo-pending") throw PlanStartConflictException(
            PlanStartConflict("计划尚未批准", listOf("计划尚未获得批准"), approvalRequired = true)
        )
        if (plan.id == "demo-conflict") throw PlanStartConflictException(
            PlanStartConflict("存在未满足的依赖", listOf("节点「未批准的上游」尚未完成", "节点「等待上游完成」仍被依赖锁定"), listOf("blocked-upstream", "needs-upstream"))
        )
        if (plan.nodes.any { it.status == "failed" || it.status == "blocked" }) throw PlanStartConflictException(
            PlanStartConflict("存在未解决的依赖", listOf("上游节点失败，请先处理阻塞节点", "计划需要重新批准"))
        )
        return plan.copy(status = "running", attempts = plan.attempts + PlanAttempt(
            id = "demo-start-${plan.attempts.size + 1}", nodeId = plan.nodes.firstOrNull()?.id.orEmpty(),
            status = "running", summary = "演示：已在本地切换运行视图，未向账本派发",
            events = listOf(PlanAttemptEvent(
                id = "demo-start-event-${plan.attempts.size + 1}", attemptId = "demo-start-${plan.attempts.size + 1}",
                nodeId = plan.nodes.firstOrNull()?.id.orEmpty(), kind = "started",
                message = "演示：已在本地切换运行视图，未向账本派发", status = "running"
            ))
        ))
    }

    fun schedule(plan: PlanItem, at: String): PlanItem = plan.copy(status = "ready", scheduledAt = at)

    fun reassign(plan: PlanItem, nodeId: String, target: PlanTarget): PlanItem = plan.copy(
        nodes = plan.nodes.map { if (it.id == nodeId) it.copy(host = target.host, agent = target.agent) else it }
    )
}
