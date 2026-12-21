package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.time.Instant
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

data class IdeaItem(
    val id: String,
    val content: String,
    val source: String = "",
    val createdAt: String = "",
    val status: String = "inbox",
    val linkedTaskId: String = ""
) {
    val canTriage: Boolean get() = status == "inbox" || status == "triaged"
}

enum class IdeaTriageAction(val wireValue: String, val label: String, val resultStatus: String) {
    Keep("keep", "KEEP", "triaged"),
    Merge("merge", "MERGE", "triaged"),
    Plan("plan", "PLAN", "planned"),
    Reject("reject", "REJECT", "rejected")
}

enum class IdeaFilter(val status: String?, val label: String) {
    Inbox("inbox", "收件箱"), Triaged("triaged", "已保留"), Planned("planned", "已计划"),
    Rejected("rejected", "已拒绝"), All(null, "全部")
}

data class IdeaTriageResult(val items: List<IdeaItem> = emptyList(), val linkedTaskId: String = "")

enum class OwnerInboxGroup(val label: String) {
    Approvals("待批准"), Questions("待回答"), Decisions("待决策"), Exceptions("异常")
}

data class InboxActionEndpoint(val action: String, val path: String = "", val label: String = "")

data class OwnerInboxAction(
    val name: String,
    val label: String,
    val primary: Boolean = false,
    val inputLabel: String = "",
    val inputRequired: Boolean = false,
    val destructive: Boolean = false,
    /** g15_approval 拒绝动作的服务端 outcome：changes_requested=打回返工 / cancelled=取消任务 */
    val g15RejectOutcome: String = "",
    /** 重派附言占位提示（非空则弹窗收集，随 ActionBody.note 上报，服务端注入工人下一轮 prompt） */
    val noteLabel: String = ""
)

/** G15-REJECT：服务端 g15_reason 拒因回注要求（占位提示 ≥10 字） */
const val G15_REJECT_REASON_MIN_LENGTH = 10

/** BUDGET-AMENDMENT：与服务端 task_action 预算耗尽门禁一致 */
val BUDGET_EXHAUSTED_REASONS = setOf("dispatch_budget_exhausted", "attempts_exhausted", "reworks_exhausted")
const val BUDGET_AMEND_REASON_MIN_LENGTH = 10

internal fun isBudgetExhaustedReason(reason: String): Boolean = reason in BUDGET_EXHAUSTED_REASONS

internal fun ownerInboxGroup(kind: String): OwnerInboxGroup = when (kind) {
    "merge_approval", "plan_approval", "batch_merge", "batch_merge_approval", "g15_approval" -> OwnerInboxGroup.Approvals
    "shadow_progress", "auto_merge" -> OwnerInboxGroup.Decisions
    "agent_question", "owner_question", "question" -> OwnerInboxGroup.Questions
    "blocked_task", "quota_hold", "owner_decision", "decision" -> OwnerInboxGroup.Decisions
    else -> OwnerInboxGroup.Exceptions
}

internal fun inboxKindLabel(kind: String): String = when (kind) {
    "merge_approval" -> "合并审批"
    "g15_approval" -> "风险二次确认"
    "plan_approval" -> "计划审批"
    "batch_merge", "batch_merge_approval" -> "批组审批"
    "shadow_progress", "auto_merge" -> "自动合并放量"
    "agent_question", "owner_question", "question" -> "Agent 提问"
    "quota_hold" -> "配额暂停"
    "blocked_task" -> "任务阻塞"
    "lost_attempt" -> "执行失联"
    "lease_expired", "lease_expired_attempt" -> "执行超时"
    else -> kind.ifEmpty { "未知事项" }
}

internal fun ownerInboxActions(item: InboxItem): List<OwnerInboxAction> = when (item.kind) {
    "merge_approval", "plan_approval" -> listOf(
        OwnerInboxAction("approve", "批准", primary = true),
        OwnerInboxAction("reject", "驳回", inputLabel = "驳回原因（可选）", destructive = true)
    )
    "g15_approval" -> listOf(
        OwnerInboxAction("approve", "批准", primary = true),
        OwnerInboxAction("reject", "拒绝", destructive = true, g15RejectOutcome = "changes_requested")
    )
    "shadow_progress", "auto_merge" -> listOf(OwnerInboxAction("enable_canary", "开启自动合并（low canary）", primary = true))
    "batch_merge", "batch_merge_approval" -> listOf(OwnerInboxAction("approve", "批准整批", primary = true))
    "agent_question", "owner_question", "question" -> listOf(
        OwnerInboxAction("answer", "回答", primary = true, inputLabel = "你的回答", inputRequired = true)
    )
    "blocked_task", "quota_hold" -> listOf(
        OwnerInboxAction("redispatch", "重派", primary = true, noteLabel = "重派附言（可选，如「先 rebase 到当前 main」）"),
        OwnerInboxAction("cancel", "终止", destructive = true)
    )
    "lost_attempt", "lease_expired", "lease_expired_attempt" -> listOf(
        OwnerInboxAction("takeover", "重派", primary = true, noteLabel = "重派附言（可选，如「先 rebase 到当前 main」）"),
        OwnerInboxAction("cancel", "终止", destructive = true)
    )
    else -> item.actions.mapNotNull { endpoint ->
        when (endpoint.action) {
            "approve" -> OwnerInboxAction("approve", endpoint.label.ifEmpty { "批准" }, primary = true)
            "reject" -> OwnerInboxAction("reject", endpoint.label.ifEmpty { "驳回" }, destructive = true)
            "answer" -> OwnerInboxAction("answer", endpoint.label.ifEmpty { "回答" }, primary = true, inputLabel = "你的回答", inputRequired = true)
            "redispatch", "takeover" -> OwnerInboxAction(endpoint.action, endpoint.label.ifEmpty { "重派" }, primary = true, noteLabel = "重派附言（可选）")
            "cancel" -> OwnerInboxAction("cancel", endpoint.label.ifEmpty { "终止" }, destructive = true)
            else -> null
        }
    }
}

internal fun JSONObject.firstLedgerString(vararg names: String): String = names.firstNotNullOfOrNull { name ->
    if (isNull(name)) null else opt(name)?.takeIf { it is String || it is Number }?.toString()?.takeIf { it.isNotEmpty() }
}.orEmpty()

internal fun parseIdeaItem(entry: JSONObject): IdeaItem = IdeaItem(
    id = entry.firstLedgerString("id", "idea_id"),
    content = entry.firstLedgerString("content"),
    source = entry.firstLedgerString("source"),
    createdAt = entry.firstLedgerString("created_at"),
    status = entry.firstLedgerString("status").ifEmpty { "inbox" },
    linkedTaskId = entry.firstLedgerString("linked_task_id")
)

internal fun parseIdeasArray(entries: JSONArray): List<IdeaItem> = (0 until entries.length()).mapNotNull { index ->
    entries.optJSONObject(index)?.let(::parseIdeaItem)?.takeIf { it.id.isNotEmpty() }
}.distinctBy { it.id }

internal fun parseIdeasObject(data: JSONObject): List<IdeaItem> {
    val entries = data.optJSONArray("items") ?: data.optJSONArray("ideas")
    if (entries != null) return parseIdeasArray(entries)
    val idea = data.optJSONObject("idea") ?: data.takeIf { it.firstLedgerString("id", "idea_id").isNotEmpty() }
    return idea?.let { listOf(parseIdeaItem(it)) }.orEmpty()
}

internal fun parseIdeasResponse(body: String): List<IdeaItem> {
    if (body.trimStart().startsWith("[")) return parseIdeasArray(JSONArray(body))
    val root = checkLedgerResponse(200, body)
    return root.optJSONArray("data")?.let(::parseIdeasArray) ?: parseIdeasObject(root)
}

/** g15_approval：风险命中明细（hits 前 3，severity 用于红/黄分级着色） */
data class RiskHit(val text: String, val severity: String = "")

internal fun parseRiskHits(entry: JSONObject, risk: JSONObject?): List<RiskHit> {
    val arr = risk?.optJSONArray("hits") ?: entry.optJSONArray("risk_hits") ?: entry.optJSONArray("hits") ?: return emptyList()
    // 只展示带 severity（红/黄分级）的命中，无分级的不进列表；最多 3 条
    val out = ArrayList<RiskHit>()
    for (index in 0 until arr.length()) {
        if (out.size >= 3) break
        when (val hit = arr.opt(index)) {
            is String -> {}
            is JSONObject -> {
                val severity = hit.firstLedgerString("severity", "level")
                val text = listOf(
                    hit.firstLedgerString("rule", "name", "title"),
                    hit.firstLedgerString("detail", "summary", "description", "message")
                ).filter { it.isNotEmpty() }.joinToString("：")
                if (severity.isNotEmpty() && text.isNotEmpty()) out.add(RiskHit(text, severity))
            }
            else -> {}
        }
    }
    return out
}

/** g15_approval：LLM 预审意见（服务端 llm_review；只取展示字段，内部字段不进 UI） */
data class LlmReview(
    val verdict: String = "",
    val reason: String = "",
    val modelId: String = "",
    val elapsedS: String = "",
    val isPrecheck: Boolean = false
) {
    val present: Boolean get() = verdict.isNotEmpty() || reason.isNotEmpty()
}

internal fun parseLlmReview(entry: JSONObject): LlmReview? {
    val review = entry.optJSONObject("llm_review") ?: return null
    val parsed = LlmReview(
        verdict = review.firstLedgerString("verdict"),
        reason = review.firstLedgerString("reason"),
        modelId = review.firstLedgerString("model_id", "model"),
        elapsedS = review.firstLedgerString("elapsed_s", "elapsed"),
        isPrecheck = review.optBoolean("is_precheck", false)
    )
    return parsed.takeIf { it.present }
}

internal fun parseInboxItem(entry: JSONObject): InboxItem {
    val source = entry.optJSONObject("source") ?: entry.optJSONObject("source_object") ?: JSONObject()
    val endpoints = entry.optJSONArray("actions") ?: JSONArray()
    val actions = (0 until endpoints.length()).mapNotNull { index ->
        val endpoint = endpoints.optJSONObject(index)
        if (endpoint != null) {
            val action = endpoint.firstLedgerString("action", "name", "id")
            action.takeIf { it.isNotEmpty() }?.let {
                InboxActionEndpoint(it, endpoint.firstLedgerString("path", "url", "endpoint"), endpoint.firstLedgerString("label"))
            }
        } else endpoints.optString(index).takeIf { it.isNotEmpty() && it != "null" }?.let { InboxActionEndpoint(it) }
    }
    val taskId = entry.firstLedgerString("task_id")
    val risk = entry.optJSONObject("risk")
    return InboxItem(
        kind = entry.firstLedgerString("kind"),
        severity = entry.firstLedgerString("severity").ifEmpty { "low" },
        attemptId = entry.firstLedgerString("attempt_id"),
        taskId = taskId,
        taskTitle = entry.firstLedgerString("task_title", "title", "objective"),
        status = entry.firstLedgerString("status"),
        mrPrefix = entry.firstLedgerString("mr_prefix", "merge_request_id").ifEmpty { taskId },
        riskTier = entry.firstLedgerString("risk_tier").ifEmpty { risk?.firstLedgerString("tier").orEmpty() },
        riskSummary = entry.firstLedgerString("risk_summary").ifEmpty { risk?.firstLedgerString("summary").orEmpty() },
        riskHits = parseRiskHits(entry, risk),
        llmReview = parseLlmReview(entry),
        mergeRequestId = entry.firstLedgerString("merge_request_id"),
        hostId = entry.firstLedgerString("host_id").ifEmpty { source.firstLedgerString("host_id") },
        sessionId = entry.firstLedgerString("session_id").ifEmpty { source.firstLedgerString("session_id") },
        headSha = entry.firstLedgerString("head_sha"),
        targetBranch = entry.firstLedgerString("target_branch"),
        sessionKey = entry.firstLedgerString("session_key"),
        approvalToken = entry.firstLedgerString("approval_token", "g15_token"),
        approvalExpiresAt = entry.firstLedgerString("approval_expires_at", "g15_expires_at", "expires_at"),
        id = entry.firstLedgerString("id", "inbox_id", "question_id", "hold_id"),
        title = entry.firstLedgerString("title", "task_title", "objective").ifEmpty { source.firstLedgerString("title") },
        summary = entry.firstLedgerString("summary", "description", "content").ifEmpty { source.firstLedgerString("summary", "description", "content") },
        reason = entry.firstLedgerString("blocked_reason", "reason", "hold_reason"),
        createdAt = entry.firstLedgerString("created_at", "lease_until"),
        sourceType = source.firstLedgerString("type", "kind").ifEmpty { entry.firstLedgerString("source_type", "source") },
        sourceId = source.firstLedgerString("id").ifEmpty { entry.firstLedgerString("source_id") },
        planId = entry.firstLedgerString("plan_id"),
        planPrefix = entry.firstLedgerString("plan_prefix", "plan_id"),
        revision = entry.optInt("revision", 0),
        stageCount = entry.optInt("stage_count", 0),
        gateOverall = entry.firstLedgerString("gate_overall"),
        reviewerVerdict = entry.firstLedgerString("reviewer_verdict"),
        batchToken = entry.firstLedgerString("batch_token"),
        mrCount = entry.optInt("mr_count", 0),
        questionId = entry.firstLedgerString("question_id"),
        question = entry.firstLedgerString("question", "prompt"),
        actionPath = entry.firstLedgerString("action_url", "action_path", "action_endpoint"),
        actions = actions
    )
}

internal fun inboxItemKey(item: InboxItem): String {
    val identity = when (item.kind) {
        "merge_approval" -> item.mergeRequestId.ifEmpty { item.mrPrefix }.ifEmpty { item.id }
        "g15_approval" -> item.mrPrefix.ifEmpty { item.id }
        "plan_approval", "batch_merge", "batch_merge_approval" -> item.planId.ifEmpty { item.planPrefix }.ifEmpty { item.id }
            .takeIf { it.isNotEmpty() }?.let { "$it:r${item.revision}" }.orEmpty()
        "agent_question", "owner_question", "question" -> item.questionId.ifEmpty { item.id }
        else -> item.id.ifEmpty { item.attemptId }.ifEmpty { item.sourceId }.ifEmpty { item.taskId }
    }.ifEmpty {
        listOf(item.taskId, item.attemptId, item.sessionId, item.hostId, item.displayTitle, item.question, item.summary, item.createdAt).joinToString("|")
    }
    val digest = MessageDigest.getInstance("SHA-256").digest(identity.toByteArray(StandardCharsets.UTF_8))
        .joinToString("") { byte -> "%02x".format(byte.toInt() and 0xff) }
    return "${item.kind}:$digest"
}

internal fun checkLedgerResponse(code: Int, body: String): JSONObject {
    val data = runCatching { JSONObject(body) }.getOrNull()
    val message = data?.firstLedgerString("msg", "detail", "message", "error").orEmpty()
    if (code !in 200..299) throw ApiException(code, message.ifEmpty { "HTTP $code: ${body.take(200)}" })
    if (body.isBlank()) return JSONObject()
    if (data == null) throw ApiException(code, "账本响应不是有效 JSON")
    val businessCode = data.optInt("code", 0)
    if (businessCode != 0 || data.optBoolean("ok", true) == false) {
        throw ApiException(code, message.ifEmpty { "账本返回错误 code=$businessCode" })
    }
    return data.optJSONObject("data") ?: data
}

internal fun ledgerPathSegment(value: String): String {
    require(value.isNotBlank()) { "来源对象 ID 缺失，请刷新后重试" }
    return URLEncoder.encode(value, StandardCharsets.UTF_8).replace("+", "%20")
}

internal fun ledgerActionUrl(baseUrl: String, path: String): String {
    val base = URI(baseUrl.trimEnd('/'))
    val action = URI(path)
    val resolved = base.resolve(action)
    require(resolved.scheme == base.scheme && resolved.host == base.host && resolved.port == base.port &&
        resolved.normalize().rawPath.startsWith("/api/v1/") && resolved.path.split('/').none { it == "." || it == ".." } &&
        resolved.fragment == null) { "账本动作地址不合法" }
    return resolved.toString()
}

private val ledgerZone = ZoneId.of("Asia/Shanghai")
private val ledgerTimeFormat = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")

internal fun ledgerInstant(value: String): Instant? = runCatching { OffsetDateTime.parse(value).toInstant() }.getOrNull()
    ?: runCatching { Instant.parse(value) }.getOrNull()
    ?: runCatching { LocalDateTime.parse(value.replace(' ', 'T')).atZone(ledgerZone).toInstant() }.getOrNull()

internal fun ledgerTimeLabel(value: String): String = ledgerInstant(value)?.atZone(ledgerZone)?.format(ledgerTimeFormat)
    ?.let { "$it 北京时间" } ?: value
