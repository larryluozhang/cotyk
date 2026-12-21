package com.kimi.desktop

import java.io.IOException
import org.json.JSONArray
import org.json.JSONObject

open class ApiException(val httpCode: Int, message: String) : Exception(message)

/** 桥/服务端在 HTTP 200 信封中返回非 0 业务 code（如子代理 40404 转录不存在、40001 非法 agent_id） */
class ApiBusinessException(
    httpCode: Int,
    val businessCode: Int,
    message: String
) : ApiException(httpCode, message)

/** 模型池条目适用范围取值（GET /api/v1/model-pool models[].routable_scope，
 *  model-pool-routable-scope-01；与 task-ledger ROUTABLE_SCOPES 同集合） */
val ROUTABLE_SCOPES = setOf("gateway", "native", "both")
val ROUTABLE_SCOPE_BOTH = "both"
val ROUTABLE_SCOPE_GATEWAY = "gateway"
val ROUTABLE_SCOPE_NATIVE = "native"

data class SessionItem(
    val id: String,
    val title: String,
    val updatedAt: String,
    val busy: Boolean,
    val workspaceId: String,
    /** 待交互状态：none / approval（待审批）/ question（待回答） */
    val pendingInteraction: String = "none",
    val lastPrompt: String = "",
    val profileId: String = "",
    val profileName: String = "",
    val profileUrl: String = "",
    val workspaceName: String = "",
    val serverType: String? = null,
    val dispatchId: String = "",
    /** bridge-mode-truth：GET /sessions 列表与详情携带的上次实际运行档；空串=未知（旧桥无此字段同样为空） */
    val serverPermissionMode: String = "",
    val serverModel: String = "",
    /** 会话来源（桥 /sessions 列表 origin 字段）：bridge=桥/SDK 自建，native=原生 CLI 存量；
     *  空串=未知（旧桥无此字段，或官方 kimi 服务端不下发）——模型池 routable_scope 过滤时不生效（不误伤） */
    val origin: String = ""
) {
    val consoleKey: String get() = "$profileId:$id"
}

data class WorkspaceItem(
    val id: String,
    val name: String,
    val root: String
)

data class HistoryMessage(
    val id: String,
    val role: String,
    val text: String,
    val createdAt: String = "",
    /** content 中 type=image 块提取的 file_id 列表（显示用 GET /api/v1/files/{file_id} 拉回） */
    val imageFileIds: List<String> = emptyList(),
    /** wire 直读：工具调用卡片名（非空时气泡渲染为工具卡） */
    val toolName: String = "",
    /** wire 直读：工具卡是否已有结果回填 */
    val toolDone: Boolean = true,
    /** wire 直读：origin 注入/notify 来源消息弱化显示 */
    val muted: Boolean = false,
    /** wire 直读：行首 epoch millis（createdAt 为空时的排序依据，FIX-NATIVE-WIRE-D2） */
    val timeMillis: Long = 0
)

/** Owner Inbox 条目；保留未知 kind 与来源摘要，兼容账本增量扩展。 */
data class InboxItem(
    val kind: String,
    val severity: String,
    val attemptId: String = "",
    val taskId: String = "",
    val taskTitle: String = "",
    val status: String = "",
    /** merge_approval：MR 前缀（/approve 的 mr_prefix）；服务端未给时回退 merge_request_id / task_id */
    val mrPrefix: String = "",
    val mergeRequestId: String = "",
    val hostId: String = "",
    val sessionId: String = "",
    val headSha: String = "",
    val targetBranch: String = "",
    /** merge_approval：来源会话 key（非空时可在详情区拉取变更文件清单） */
    val sessionKey: String = "",
    /** merge_approval：批准凭据（POST /approve 透传） */
    val approvalToken: String = "",
    /** merge_approval：批准凭据过期时间（原始字符串展示） */
    val approvalExpiresAt: String = "",
    /** g15_approval：风险分级（high/medium/…，红/黄 chip） */
    val riskTier: String = "",
    /** g15_approval：风险摘要（服务端 risk.summary 或 risk_summary） */
    val riskSummary: String = "",
    /** g15_approval：风险命中明细（hits 前 3） */
    val riskHits: List<RiskHit> = emptyList(),
    /** g15_approval：LLM 预审意见（llm_review；null 时 UI 不变） */
    val llmReview: LlmReview? = null,
    val id: String = "",
    val title: String = "",
    val summary: String = "",
    val reason: String = "",
    val createdAt: String = "",
    val sourceType: String = "",
    val sourceId: String = "",
    val planId: String = "",
    val planPrefix: String = "",
    val revision: Int = 0,
    val stageCount: Int = 0,
    val gateOverall: String = "",
    val reviewerVerdict: String = "",
    val batchToken: String = "",
    val mrCount: Int = 0,
    val questionId: String = "",
    val question: String = "",
    val actionPath: String = "",
    val actions: List<InboxActionEndpoint> = emptyList()
) {
    val stableKey: String get() = inboxItemKey(this)
    val group: OwnerInboxGroup get() = ownerInboxGroup(kind)
    val displayTitle: String get() = title.ifEmpty { taskTitle }.ifEmpty { question }
        .ifEmpty { planPrefix }.ifEmpty { planId }.ifEmpty { sourceId }.ifEmpty { taskId }.ifEmpty { "未命名来源对象" }
}

/** 待处理收件箱各类计数汇总 */
data class InboxCounts(
    val mergeApprovals: Int = 0,
    val blockedTasks: Int = 0,
    val lostAttempts: Int = 0,
    val leaseExpiredAttempts: Int = 0,
    val planApprovals: Int = 0,
    val batchMerges: Int = 0,
    val agentQuestions: Int = 0,
    val quotaHolds: Int = 0
)

/** 待处理收件箱响应：counts 汇总 + items 列表 */
data class InboxResponse(
    val counts: InboxCounts,
    val items: List<InboxItem>
)

/** 与 Android 版 Api.kt 相同的接口与协议；传输层换成本机可用的 MiniHttp（NIO） */
object Api {
    /** FIX-AUTH-2：账本写请求显式带 Bearer（prefs_inbox_token；读不到时回退 registry token）。
     *  不再依赖 MiniHttp 统一出口的 URL 前缀兜底——那要求 baseUrl 与 prefs_inbox_url 完全一致，
     *  创意箱/Inbox/计划区各自注入的地址可能不一致导致兜底失配（triage 401 实证）。 */
    private fun ledgerHeaders(): Map<String, String> {
        // 优先级：用户显式配置的 inbox_token > LedgerAuth 注入链（生产=registryToken，测试=可覆写）
        val t = Prefs.sanitizeToken(
            LedgerAuth.explicitTokenProvider().ifEmpty { LedgerAuth.tokenProvider() }
        )
        return if (t.isBlank()) emptyMap() else mapOf("Authorization" to "Bearer $t")
    }



    /** 出厂兜底：正常路径走 Prefs.inboxUrl()（未设置时跟随当前主机），
     *  产品化不留私有地址。registry 同理。 */
    const val DEFAULT_INBOX_URL = "http://127.0.0.1:9300"
    const val DEFAULT_REGISTRY_URL = "http://127.0.0.1:9400"

    /** 压缩会话历史请求超时：压缩是把长历史 LLM 摘要成单条，耗时随历史长度增长，
     *  默认 30s 在长会话上经常误报（超时误报根治），统一提到 180s，抽成常量不硬编码在调用点。 */
    const val COMPACT_TIMEOUT_MS = 180_000L

    /**
     * 拉取待处理收件箱：GET {baseUrl}/api/v1/inbox（无鉴权），响应顶层为 {counts, items}（非 checkAuth 的 {code,data} 包裹）。
     * severity ∈ high|medium|low
     */
    fun fetchInbox(baseUrl: String = DEFAULT_INBOX_URL): InboxResponse {
        val resp = MiniHttp.get("${baseUrl.trimEnd('/')}/api/v1/inbox", timeoutMs = 10_000)
        if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${resp.body.take(200)}")
        return parseInboxResponse(resp.body)
    }

    internal fun parseInboxResponse(body: String): InboxResponse {
        val root = JSONObject(body)
        val obj = root.optJSONObject("data") ?: root
        val c = obj.optJSONObject("counts") ?: JSONObject()
        val counts = InboxCounts(
            mergeApprovals = c.optInt("merge_approvals", 0),
            blockedTasks = c.optInt("blocked_tasks", 0),
            lostAttempts = c.optInt("lost_attempts", 0),
            leaseExpiredAttempts = c.optInt("lease_expired_attempts", 0),
            planApprovals = c.optInt("plan_approvals", 0),
            batchMerges = c.optInt("batch_merges", 0),
            agentQuestions = c.optInt("agent_questions", 0),
            quotaHolds = c.optInt("quota_holds", 0)
        )
        val items = obj.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<InboxItem>()
        for (index in 0 until items.length()) {
            val entry = items.optJSONObject(index) ?: continue
            out.add(parseInboxItem(entry))
        }
        return InboxResponse(counts, out.distinctBy { it.stableKey })
    }

    /** 收件箱动作类接口的统一响应检查：非 2xx 时抛服务端 msg（有 code 包裹则取 data） */
    private fun checkInboxAction(code: Int, body: String): JSONObject {
        return checkLedgerResponse(code, body)
    }

    /**
     * 批准合并请求：POST {baseUrl}/api/v1/approve，body {mr_prefix, token}。
     * token 为 /inbox 条目携带的 approval_token / g15_token（批准凭据，服务端校验有效性/过期）。
     * kind 非空时随请求下发（g15_approval 需要服务端按风险二次确认凭据校验）。
     */
    /** auto_merge 放量卡：GET /api/v1/auto-merge/status 的 shadow_gate_status 全量 */
    data class AutoMergeStatus(
        val shadowTrueCount: Int = 0,
        val shadowTarget: Int = 20,
        val wrongCount: Int = 0,
        val eligible: Boolean = false,
        val canaryEnabled: Boolean = false
    )

    /**
     * 查询 auto-merge 放量状态：GET {baseUrl}/api/v1/auto-merge/status。
     * 兼容 shadow_gate_status 嵌套与顶层平铺两种返回结构。
     */
    fun fetchAutoMergeStatus(baseUrl: String = DEFAULT_INBOX_URL): AutoMergeStatus {
        val resp = MiniHttp.get("${baseUrl.trimEnd('/')}/api/v1/auto-merge/status", timeoutMs = 10_000)
        val data = checkLedgerResponse(resp.code, resp.body)
        return parseAutoMergeStatus(data)
    }

    internal fun parseAutoMergeStatus(data: JSONObject): AutoMergeStatus {
        val gate = data.optJSONObject("shadow_gate_status") ?: data
        return AutoMergeStatus(
            shadowTrueCount = gate.optInt("shadow_true_count", 0),
            shadowTarget = gate.optInt("shadow_target", 20),
            wrongCount = gate.optInt("wrong_count", 0),
            eligible = gate.optBoolean("eligible", false),
            canaryEnabled = data.optBoolean("canary_enabled", gate.optBoolean("canary_enabled", false))
        )
    }

    /**
     * 开关 auto-merge canary：POST {baseUrl}/api/v1/auto-merge/canary，body {enabled, force}。
     * 正常路径受放量门禁约束（shadow>=20 且 wrong=0，不满足服务端 409）；force 仅 owner 强制通道，桌面端固定 false。
     */
    fun setAutoMergeCanary(baseUrl: String, enabled: Boolean, force: Boolean = false) {
        val payload = JSONObject().put("enabled", enabled).put("force", force)
        val resp = MiniHttp.post("${baseUrl.trimEnd('/')}/api/v1/auto-merge/canary", ledgerHeaders(), payload.toString(), timeoutMs = 15_000)
        checkLedgerResponse(resp.code, resp.body)
    }

    fun approveInbox(baseUrl: String, mrPrefix: String, token: String, kind: String = "") {
        val payload = JSONObject().put("mr_prefix", mrPrefix).put("token", token)
        if (kind.isNotEmpty()) payload.put("kind", kind)
        val resp = MiniHttp.post("${baseUrl.trimEnd('/')}/api/v1/approve", ledgerHeaders(), payload.toString(), timeoutMs = 15_000)
        checkInboxAction(resp.code, resp.body)
    }

    /**
     * G15-REJECT：二审拒绝 g15_blocked 态 MR。POST {baseUrl}/api/v1/mr/{prefix}/reject，
     * body {token, outcome, reason, force=true}。outcome=changes_requested 任务打回返工
     * （拒因回注工人）；outcome=cancelled 直接取消。服务端联动失败自动还原 MR 并返回
     * 422/409 detail（原样文本即用户指引，不吞错）。
     * force=true：人工紧急通道跳过证据链三源校验（服务端 8f6398e 已修透传）。
     */
    fun rejectG15Mr(baseUrl: String, mrPrefix: String, token: String, reason: String, outcome: String) {
        require(reason.trim().isNotEmpty()) { "拒绝理由必填" }
        val payload = JSONObject()
            .put("token", token)
            .put("outcome", outcome)
            .put("reason", reason.trim())
            .put("force", true)
        val resp = MiniHttp.post(
            "${baseUrl.trimEnd('/')}/api/v1/mr/${ledgerPathSegment(mrPrefix)}/reject",
            ledgerHeaders(), payload.toString(), timeoutMs = 15_000
        )
        checkInboxAction(resp.code, resp.body)
    }

    /**
     * 任务动作：POST {baseUrl}/api/v1/tasks/{taskPrefix}/action，body {action, note?}。
     * action ∈ cancel（终止）/ redispatch（重派）/ takeover（接管失联/超时任务）。
     * note：人工重派附言，服务端注入工人下一轮 prompt（FIX-NOTE-REPLAY）。
     */
    fun taskAction(
        baseUrl: String, taskPrefix: String, action: String, note: String = "",
        budgetAmendment: Boolean = false, amendReason: String = ""
    ) {
        val payload = JSONObject().put("action", action)
        if (note.isNotBlank()) payload.put("note", note.trim())
        if (budgetAmendment) {
            payload.put("budget_amendment", true)
            if (amendReason.isNotBlank()) payload.put("amend_reason", amendReason.trim())
        }
        val resp = MiniHttp.post("${baseUrl.trimEnd('/')}/api/v1/tasks/${ledgerPathSegment(taskPrefix)}/action", ledgerHeaders(), payload.toString(), timeoutMs = 15_000)
        checkInboxAction(resp.code, resp.body)
    }

    fun fetchIdeas(baseUrl: String = DEFAULT_INBOX_URL): List<IdeaItem> {
        val response = MiniHttp.get("${baseUrl.trimEnd('/')}/api/v1/ideas", timeoutMs = 10_000)
        if (response.code !in 200..299) checkLedgerResponse(response.code, response.body)
        return parseIdeasResponse(response.body)
    }

    fun createIdea(baseUrl: String, content: String): IdeaItem {
        require(content.isNotBlank()) { "请先输入创意" }
        val payload = JSONObject().put("content", content).put("source", "desktop")
        val response = MiniHttp.post("${baseUrl.trimEnd('/')}/api/v1/ideas", ledgerHeaders(), payload.toString(), timeoutMs = 10_000)
        val data = checkLedgerResponse(response.code, response.body)
        val idea = parseIdeaItem(data.optJSONObject("idea") ?: data)
        if (idea.id.isEmpty()) throw ApiException(response.code, "账本未返回创意 ID，请刷新收件箱确认是否已保存")
        return idea.copy(content = idea.content.ifEmpty { content }, source = idea.source.ifEmpty { "desktop" })
    }

    fun triageIdeas(baseUrl: String, ids: List<String>, action: IdeaTriageAction, taskTitle: String = ""): IdeaTriageResult {
        val selected = ids.filter { it.isNotBlank() }.distinct()
        require(selected.isNotEmpty()) { "请先选择创意" }
        require(action != IdeaTriageAction.Merge || selected.size >= 2) { "MERGE 至少需要两条创意" }
        val payload = JSONObject().put("ids", JSONArray(selected)).put("action", action.wireValue)
        if (action == IdeaTriageAction.Plan && taskTitle.isNotBlank()) payload.put("task_title", taskTitle.trim())
        val response = MiniHttp.post(
            "${baseUrl.trimEnd('/')}/api/v1/ideas/${ledgerPathSegment(selected.first())}/triage",
            ledgerHeaders(), payload.toString(), timeoutMs = 15_000
        )
        val data = checkLedgerResponse(response.code, response.body)
        val task = data.optJSONObject("task")
        return IdeaTriageResult(
            items = parseIdeasObject(data),
            linkedTaskId = data.firstLedgerString("linked_task_id", "task_id").ifEmpty {
                task?.firstLedgerString("id", "task_id").orEmpty()
            }
        )
    }

    fun performOwnerInboxAction(
        baseUrl: String, item: InboxItem, action: OwnerInboxAction,
        input: String = "", note: String = "", amendReason: String = ""
    ) {
        // g15_approval 固定走 /approve + kind 契约（风险二次确认凭据），不走 actions 声明的地址
        if (item.kind == "g15_approval") {
            when (action.name) {
                "approve" -> approveInbox(baseUrl, item.mrPrefix, item.approvalToken, kind = "g15_approval")
                "reject" -> rejectG15Mr(
                    baseUrl, item.mrPrefix, item.approvalToken,
                    reason = input, outcome = action.g15RejectOutcome.ifEmpty { "changes_requested" }
                )
                else -> throw ApiException(501, "账本尚未提供「${action.label}」接口，请通过来源会话或飞书处理")
            }
            return
        }
        val endpoint = item.actions.firstOrNull { it.action == action.name }
        if (endpoint?.path?.isNotEmpty() == true || item.actionPath.isNotEmpty()) {
            val path = endpoint?.path?.takeIf { it.isNotEmpty() } ?: item.actionPath
            val payload = JSONObject().put("action", action.name)
            if (item.id.isNotEmpty()) payload.put("id", item.id)
            if (item.taskId.isNotEmpty()) payload.put("task_id", item.taskId)
            if (item.planId.isNotEmpty()) payload.put("plan_id", item.planId)
            if (item.attemptId.isNotEmpty()) payload.put("attempt_id", item.attemptId)
            if (item.sourceId.isNotEmpty()) payload.put("source_id", item.sourceId)
            if (item.kind == "merge_approval" && item.mrPrefix.isNotEmpty()) payload.put("mr_prefix", item.mrPrefix)
            if (item.questionId.isNotEmpty()) payload.put("question_id", item.questionId)
            val token = item.approvalToken.ifEmpty { item.batchToken }
            if (token.isNotEmpty()) payload.put("token", token)
            if (action.name == "answer") payload.put("answer", input)
            else if (input.isNotBlank()) payload.put("reason", input)
            val response = MiniHttp.post(ledgerActionUrl(baseUrl, path), ledgerHeaders(), payload.toString(), timeoutMs = 15_000)
            checkLedgerResponse(response.code, response.body)
            return
        }
        when {
            item.kind == "merge_approval" && action.name == "approve" -> approveInbox(baseUrl, item.mrPrefix, item.approvalToken)
            item.kind == "plan_approval" -> {
                val payload = JSONObject().put("action", action.name).put("token", item.approvalToken)
                if (input.isNotBlank()) payload.put("reason", input)
                postLedgerAction(baseUrl, "/api/v1/plans/${ledgerPathSegment(item.planPrefix.ifEmpty { item.planId })}/action", payload)
            }
            item.kind in setOf("batch_merge", "batch_merge_approval") && action.name == "approve" -> {
                val payload = JSONObject().put("action", "approve").put("token", item.batchToken)
                postLedgerAction(baseUrl, "/api/v1/plans/${ledgerPathSegment(item.planPrefix.ifEmpty { item.planId })}/merge-batch", payload)
            }
            action.name in setOf("redispatch", "takeover", "cancel") && item.taskId.isNotEmpty() -> taskAction(
                baseUrl, item.taskId, action.name, note,
                budgetAmendment = action.name != "cancel" && isBudgetExhaustedReason(item.reason),
                amendReason = amendReason
            )
            else -> throw ApiException(501, "账本尚未提供「${action.label}」接口，请通过来源会话或飞书处理")
        }
    }

    private fun postLedgerAction(baseUrl: String, path: String, payload: JSONObject) {
        val response = MiniHttp.post(ledgerActionUrl(baseUrl, path), ledgerHeaders(), payload.toString(), timeoutMs = 15_000)
        checkLedgerResponse(response.code, response.body)
    }

    /** 变更文件条目：路径 + 新增/删除行数（GET .../worktree?files_only=true） */
    data class ChangedFile(val path: String, val added: Int, val deleted: Int)

    /**
     * 拉取会话工作区变更文件清单（仅统计，不拉内容）：GET {server}/api/v1/sessions/{sessionKey}/worktree?files_only=true。
     * 兼容 files / changed_files 两种数组字段名，条目兼容 additions/deletions 与 added/deleted 两套字段。
     */
    fun fetchWorktreeFiles(server: String, token: String, sessionKey: String): List<ChangedFile> {
        val data = getData(server, token, "/api/v1/sessions/$sessionKey/worktree?files_only=true")
        val arr = data.optJSONArray("changed_files") ?: data.optJSONArray("files") ?: JSONArray()
        val out = ArrayList<ChangedFile>()
        for (i in 0 until arr.length()) {
            val f = arr.optJSONObject(i) ?: continue
            val path = f.optString("path", "").ifEmpty { f.optString("file", "") }
            if (path.isEmpty()) continue
            out.add(
                ChangedFile(
                    path = path,
                    added = f.optInt("additions", f.optInt("added", 0)),
                    deleted = f.optInt("deletions", f.optInt("deleted", 0))
                )
            )
        }
        return out
    }

    /** 返回 HTTP code；-1 表示连接失败 */
    fun healthz(server: String): Int {
        return try {
            MiniHttp.get("$server/api/v1/healthz", timeoutMs = 3000).code
        } catch (e: Exception) {
            -1
        }
    }

    private fun checkAuth(code: Int, body: String): JSONObject {
        if (code == 401 || code == 403) throw ApiException(code, "Token 无效或已过期（HTTP $code）")
        val obj = try { JSONObject(body) } catch (e: Exception) { null }
        val code0 = obj?.optInt("code", 0) ?: 0
        if (code0 != 0) {
            // 服务端把业务错误包在 HTTP 200（或 4xx JSON 信封）里返回；保留业务 code 供调用方区分
            AppLog.log("HTTP", "业务错误 http=$code code=$code0 body=${body.take(300)}")
            throw ApiBusinessException(code, code0, obj!!.optString("msg", "服务器返回错误 code=$code0"))
        }
        if (code != 200) throw ApiException(code, "HTTP $code: ${body.take(200)}")
        return obj?.optJSONObject("data") ?: JSONObject()
    }

    /** 幻影消息：系统注入的 user 文本（官方 UI 不显示），整条隐藏 */
    fun isPhantomUserText(role: String, text: String): Boolean {
        if (role != "user") return false
        val t = text.trimStart()
        return t.startsWith("<system-reminder>") || t.startsWith("<cron-fire") || t.startsWith("<notification")
    }

    /** 兼容剥离历史 user 文本开头的 <hook_result>…</hook_result>（旧桥或原生透传兜底） */
    internal fun stripHookResultPrefix(text: String): String {
        var s = text.trimStart()
        while (s.startsWith("<hook_result")) {
            val end = s.indexOf("</hook_result>", startIndex = 12)
            if (end < 0) break
            s = s.substring(end + "</hook_result>".length).trimStart()
        }
        return s
    }


    /** 空白安全 Authorization 头：token 空白时**不设置**该头——让 MiniHttp 的
     *  LedgerAuth 注入链接管（proxy 档案 token 为空是 M4 设计常态，显式空
     *  Bearer 会覆盖注入链致服务端 401「缺少 Bearer token」，2026-11-30 X1
     *  family 代理档案全灭实证）；非空（直连档案桥 token）显式发送。 */
    private fun authHeader(token: String): Map<String, String> =
        if (token.isBlank()) emptyMap() else mapOf("Authorization" to "Bearer $token")

    private fun getData(server: String, token: String, path: String, timeoutMs: Long = 30_000): JSONObject {
        val resp = MiniHttp.get("$server$path", authHeader(token), timeoutMs = timeoutMs)
        return checkAuth(resp.code, resp.body)
    }

    private fun postData(server: String, token: String, path: String, payload: JSONObject, timeoutMs: Long = 30_000): JSONObject {
        val resp = MiniHttp.post("$server$path", authHeader(token), payload.toString(), timeoutMs)
        return checkAuth(resp.code, resp.body)
    }

    /** PATCH 版 postData（重命名等端点用）；39ee5002 合入时漏带本帮手致 main 编译断（2026-11-28 补） */
    private fun patchData(server: String, token: String, path: String, payload: JSONObject): JSONObject {
        val resp = MiniHttp.patch("$server$path", authHeader(token), payload.toString())
        return checkAuth(resp.code, resp.body)
    }

    /** v2.7.0 断代判定：路由不存在（HTTP 404），或动作端点不识别该动作（HTTP 200 包业务错误 "unsupported action"） */
    private fun isRouteUnsupported(e: ApiException): Boolean {
        if (e.httpCode == 404) return true
        return e.httpCode == 200 && e.message?.contains("unsupported action") == true
    }

    /** timeoutMs：侧栏独立拉取传 8s 短超时（FIX-SIDEBAR-ISOLATION；默认 30s 保旧调用方行为） */
    fun listSessions(server: String, token: String, timeoutMs: Long = 30_000): List<SessionItem> {
        // 不传 busy 过滤：busy=false 会把运行中/卡审批的会话从列表滤掉（用户感知为“会话丢失”）
        val data = getData(server, token, "/api/v1/sessions?page_size=50&include_archive=false&exclude_empty=false&archived_only=false", timeoutMs)
        return parseSessions(data)
    }

    /** 解析 /sessions 列表响应（主列表/已归档/已删除共用） */
    private fun parseSessions(data: JSONObject): List<SessionItem> {
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<SessionItem>()
        for (i in 0 until items.length()) {
            val s = items.getJSONObject(i)
            var title = s.optString("title", "")
            if (title.isEmpty()) title = s.optString("last_prompt", "")
            if (title.isEmpty()) title = "（未命名会话）"
            out.add(
                SessionItem(
                    id = s.optString("id"),
                    title = title,
                    updatedAt = s.optString("updated_at", ""),
                    busy = s.optBoolean("busy", false) || s.optString("activity") == "turn",
                    workspaceId = s.optString("workspace_id", ""),
                    pendingInteraction = s.optString("pending_interaction", "none"),
                    dispatchId = s.optString("dispatch_id", ""),
                    serverPermissionMode = s.optString("permission_mode", ""),
                    serverModel = s.optString("model", ""),
                    origin = s.optString("origin", "")
                )
            )
        }
        return out
    }

    /** 已归档会话列表（archived_only 查询；bridge 已支持，官方 kimi 服务端行为以其实际响应为准） */
    fun listArchivedSessions(server: String, token: String, timeoutMs: Long = 30_000): List<SessionItem> {
        return parseSessions(getData(server, token, "/api/v1/sessions?page_size=50&archived_only=true", timeoutMs))
    }

    /** 已删除（软删除）会话列表；仅 bridge 服务端支持 */
    fun listDeletedSessions(server: String, token: String): List<SessionItem> {
        return parseSessions(getData(server, token, "/api/v1/sessions?page_size=50&deleted_only=true"))
    }

    /** scope 非空时随请求下发（bridge 支持 "title"=仅标题；官方 kimi 服务端不传该字段，由调用方过滤结果） */
    fun searchSessions(server: String, token: String, query: String, scope: String = ""): List<SessionItem> {
        val payload = JSONObject().put("query", query).put("page_size", 20)
        if (scope.isNotEmpty()) payload.put("scope", scope)
        val data = postData(server, token, "/api/v1/search", payload)
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = LinkedHashMap<String, SessionItem>()
        for (i in 0 until items.length()) {
            val item = items.optJSONObject(i) ?: continue
            val details = item.optJSONObject("session") ?: item
            val id = item.optString("session_id", "").ifEmpty { details.optString("id", "") }
            if (id.isEmpty()) continue
            val title = details.optString("title", "")
                .ifEmpty { item.optString("title", "") }
                .ifEmpty { details.optString("last_prompt", "") }
                .ifEmpty { "（未命名会话）" }
            val snippet = item.optString("snippet", "")
                .ifEmpty { details.optString("snippet", "") }
                .ifEmpty { title }
            out[id] = SessionItem(
                id = id,
                title = title,
                updatedAt = details.optString("updated_at", item.optString("updated_at", "")),
                busy = details.optBoolean("busy", false) || details.optString("activity") == "turn",
                workspaceId = details.optString("workspace_id", item.optString("workspace_id", "")),
                pendingInteraction = details.optString("pending_interaction", "none"),
                lastPrompt = snippet,
                dispatchId = details.optString("dispatch_id", "").ifEmpty { item.optString("dispatch_id", "") }
            )
        }
        return out.values.toList()
    }

    fun listWorkspaces(server: String, token: String, timeoutMs: Long = 30_000): List<WorkspaceItem> {
        val data = getData(server, token, "/api/v1/workspaces", timeoutMs)
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<WorkspaceItem>()
        for (i in 0 until items.length()) {
            val w = items.getJSONObject(i)
            out.add(
                WorkspaceItem(
                    id = w.optString("id"),
                    name = w.optString("name", "").ifEmpty { w.optString("root", "") },
                    root = w.optString("root", "")
                )
            )
        }
        return out
    }

    /** 登记新工作区（主机目录）：POST /api/v1/workspaces {path}，返回该工作区条目。目录不存在抛 ApiException。 */
    fun createWorkspace(server: String, token: String, path: String): WorkspaceItem {
        val payload = JSONObject().put("path", path.trim())
        val data = postData(server, token, "/api/v1/workspaces", payload)
        return WorkspaceItem(
            id = data.optString("id"),
            name = data.optString("name", "").ifEmpty { data.optString("root", "") },
            root = data.optString("root", "")
        )
    }

    fun createSession(server: String, token: String, workspace: WorkspaceItem?): SessionItem {
        return createSessionAt(server, token, workspace?.root ?: Prefs.DEFAULT_WORKSPACE_ROOT, workspace?.id)
    }

    /** 指定 cwd 建会话（测试用，如 /tmp） */
    fun createSessionAt(server: String, token: String, cwd: String, workspaceId: String? = null): SessionItem {
        val payload = JSONObject()
            .put("metadata", JSONObject().put("cwd", cwd))
        if (workspaceId != null) payload.put("workspace_id", workspaceId)
        val data = postData(server, token, "/api/v1/sessions", payload)
        return SessionItem(
            id = data.getString("id"),
            title = data.optString("title", "").ifEmpty { "（新会话）" },
            updatedAt = data.optString("updated_at", ""),
            busy = false,
            workspaceId = data.optString("workspace_id", workspaceId ?: "")
        )
    }

    /** 服务端可用模型；model 为下发值，displayName 仅用于展示。
     *  provider 语义按数据源不同：桥 /api/v1/models（data.items[]）为 provider 字段；
     *  账本 /api/v1/model-pool（models[]）为模型后端（backend，见 model-pool-backend-field-01），
     *  选择器按「backend == 当前对话 profile 后端」过滤用；空串=旧账本/旧桥无归属信息（不误伤）。
     *  routableScope 为适用范围（见 model-pool-routable-scope-01）：gateway/native/both，
     *  旧服务端/桥回落路径无该字段 → 缺省 both（不过滤，不误伤） */
    data class ModelItem(
        val provider: String,
        val model: String,
        val displayName: String,
        val maxContextSize: Long,
        /** 适用范围（model-pool-routable-scope-01）：gateway=仅网关/SDK 可路由的池别名（原生 CLI 不认真名）、
         *  native=仅 CLI 原生真名、both=皆可；缺字段/旧服务端回落 "both"（不过滤） */
        val routableScope: String = ROUTABLE_SCOPE_BOTH
    )

    /** 拉取服务端模型列表；失败抛异常由调用方回退内置预设 */
    fun listModels(server: String, token: String): List<ModelItem> {
        val data = getData(server, token, "/api/v1/models")
        return parseModelItems(data)
    }

    /** 联邦配置中心用：按主机档案拉桥模型清单。direct 档案直连；proxy 档案
     *  （route 非空、url 空）经 Prefs.serverUrl 走账本 bridge-proxy，鉴权与
     *  FederationApi.request 同口径（档案 token，空则交 LedgerAuth 注入链）。 */
    internal var modelsPath = "/api/v1/models"

    fun listModelsForProfile(profile: HostProfile): List<ModelItem> {
        val base = try {
            Prefs.serverUrl(profile)
        } catch (e: IllegalStateException) {
            throw ApiException(-1, e.message ?: "档案 url 配置缺失")
        }
        val token = Prefs.sanitizeToken(profile.token)
        val headers = if (token.isBlank()) emptyMap() else mapOf("Authorization" to "Bearer $token")
        val resp = MiniHttp.get("$base$modelsPath", headers, 10_000)
        if (resp.code !in 200..299) throw ApiException(resp.code, "HTTP ${resp.code}: ${resp.body.take(200)}")
        val obj = try { JSONObject(resp.body) } catch (e: Exception) {
            throw ApiException(resp.code, "服务端返回的不是有效 JSON：${e.message}")
        }
        val data = obj.optJSONObject("data") ?: obj
        return parseModelItems(data)
    }

    /** GET /api/v1/models 的 data.items[] 解析（listModels / listModelsForProfile 共用） */
    private fun parseModelItems(data: JSONObject): List<ModelItem> {
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<ModelItem>()
        for (i in 0 until items.length()) {
            val m = items.optJSONObject(i) ?: continue
            val model = m.optString("model", "")
            if (model.isEmpty()) continue
            out.add(
                ModelItem(
                    provider = m.optString("provider", ""),
                    model = model,
                    displayName = m.optString("display_name", "").ifEmpty { model },
                    maxContextSize = m.optLong("max_context_size", -1)
                )
            )
        }
        return out
    }

    /** 账本模型池（GET /api/v1/model-pool）：选择器数据源收归 task-ledger；
     *  revision 供客户端缓存比对，default_model 为 MODEL_NOT_ALLOWED 回默认目标；
     *  policy_mode（open/allowlist）+ policy_version + grants（decision=allow/deny）
     *  驱动选择器三态；旧账本不发新字段时 policyMode="" 视为未配置，行为同 open */
    data class ModelPool(
        val revision: Long,
        val defaultModel: String,
        val models: List<ModelItem>,
        val policyMode: String = "",
        val policyVersion: Long = 0L,
        val grants: List<ModelGrant> = emptyList()
    )

    /** 账本模型授权行（GET /api/v1/model-pool 的 grants[]）：model_key = backend:model_id */
    data class ModelGrant(
        val modelKey: String,
        val decision: String,
        val enabled: Boolean
    )

    /** 拉取账本模型池；账本不可用/旧版无端点抛异常由调用方回落旧桥 /api/v1/models */
    fun fetchModelPool(ledgerBase: String): ModelPool {
        val resp = MiniHttp.get(
            "${ledgerBase.trim().trimEnd('/')}/api/v1/model-pool",
            headers = ledgerHeaders(),
            timeoutMs = 10_000
        )
        if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${resp.body.take(200)}")
        val obj = JSONObject(resp.body).optJSONObject("data") ?: JSONObject(resp.body)
        val items = obj.optJSONArray("models") ?: JSONArray()
        val out = parsePoolModelItems(items)
        return ModelPool(
            revision = obj.optLong("revision", 0L),
            defaultModel = obj.optString("default_model", ""),
            models = out,
            policyMode = obj.optString("policy_mode", ""),
            policyVersion = obj.optLong("policy_version", 0L),
            grants = parseModelGrants(obj)
        )
    }

    /** routable_scope 归一（model-pool-routable-scope-01）：只认 gateway/native/both 三值，
     *  缺字段/旧服务端/非法值一律回落 "both"（=不过滤，不误伤旧服务端） */
    internal fun routableScopeOf(raw: String): String {
        val v = raw.trim().lowercase()
        return if (v in ROUTABLE_SCOPES) v else ROUTABLE_SCOPE_BOTH
    }

    /** 模型池 models[] 解析：provider 字段填模型后端（model-pool-backend-field-01）——
     *  优先读条目 backend；旧账本（model-pool-backend-field-01 前）无该字段时回落：
     *  ① model_key 的 `:` 前段（与 grants.model_key = backend:model_id 同口径；
     *     model_key 末段须等于 model_id，形状不符视为自由键不采）；
     *  ② grants 中同模型授权行的 model_key 前缀；
     *  仍无 → 空串（旧账本兼容：选择器按无归属条目保留显示，不误伤旧服务端） */
    internal fun parsePoolModelItems(items: JSONArray): List<ModelItem> {
        val grantBackends = HashMap<String, String>()
        for (i in 0 until items.length()) {
            val m = items.optJSONObject(i) ?: continue
            val model = m.optString("model_id", "")
            if (model.isEmpty()) continue
            val key = m.optString("model_key", "")
            if (key.contains(':') && key.substringAfterLast(':') == model) {
                grantBackends.putIfAbsent(model, key.substringBefore(':'))
            }
        }
        val out = ArrayList<ModelItem>()
        for (i in 0 until items.length()) {
            val m = items.optJSONObject(i) ?: continue
            val model = m.optString("model_id", "")
            if (model.isEmpty()) continue
            out.add(
                ModelItem(
                    provider = m.optString("backend", "").ifEmpty { grantBackends[model] ?: "" },
                    model = model,
                    displayName = m.optString("display_name", "").ifEmpty { model },
                    maxContextSize = -1,
                    routableScope = routableScopeOf(m.optString("routable_scope", ""))
                )
            )
        }
        return out
    }

    private fun parseModelGrants(obj: JSONObject): List<ModelGrant> {
        val items = obj.optJSONArray("grants") ?: return emptyList()
        val out = ArrayList<ModelGrant>()
        for (i in 0 until items.length()) {
            val g = items.optJSONObject(i) ?: continue
            val key = g.optString("model_key", "")
            if (key.isEmpty()) continue
            out.add(
                ModelGrant(
                    modelKey = key,
                    decision = g.optString("decision", "allow"),
                    enabled = g.optBoolean("enabled", true)
                )
            )
        }
        return out
    }

    /** 会话模式档（对应 agent_config） */
    data class SessionProfile(
        val model: String,
        val thinking: String,
        val permissionMode: String, // manual / yolo / auto；空=未知（随服务端实际档，sendPrompt 不下发）
        val planMode: Boolean,
        val swarmMode: Boolean,
        val goalObjective: String,
        val goalControl: String,
        /** bridge-mode-truth：服务端记录的上次实际运行档（GET /sessions 列表/详情下发）；空=未知 */
        val serverPermissionMode: String = "",
        val serverModel: String = ""
    ) {
        /** 合入服务端上次运行档（非空才覆盖，未知时保留原值） */
        fun withServerLast(perm: String, model: String): SessionProfile =
            if (perm.isEmpty() && model.isEmpty()) this
            else copy(
                serverPermissionMode = perm.ifEmpty { serverPermissionMode },
                serverModel = model.ifEmpty { serverModel }
            )
    }

    private fun parseProfile(data: JSONObject): SessionProfile {
        val ac = data.optJSONObject("agent_config") ?: JSONObject()
        return SessionProfile(
            model = ac.optString("model", ""),
            thinking = ac.optString("thinking", ""),
            permissionMode = ac.optString("permission_mode", "manual"),
            planMode = ac.optBoolean("plan_mode", false),
            swarmMode = ac.optBoolean("swarm_mode", false),
            goalObjective = ac.optString("goal_objective", ""),
            goalControl = ac.optString("goal_control", "")
        )
    }

    fun getProfile(server: String, token: String, sessionId: String): SessionProfile {
        return try {
            val data = getData(server, token, "/api/v1/sessions/$sessionId/profile")
            parseProfile(data)
        } catch (e: ApiException) {
            // v2.7.0 服务端移除 GET /profile（仅保留 POST），agent_config 服务端不回显，
            // 会话模式以本地 Prefs 为准；这里给空档让调用方走本地回退
            if (e.httpCode != 404) throw e
            AppLog.log("HTTP", "GET /profile 404（v2.7.0 服务端），回退本地会话模式")
            // permissionMode 留空表示未知：随服务端实际档位，sendPrompt 不下发以免静默改写
            SessionProfile("", "", "", false, false, "", "")
        }
    }

    /** patch 例：JSONObject().put("plan_mode", true)。注意 v0.35.0 服务端不回显，仅确认接受 */
    fun updateProfile(server: String, token: String, sessionId: String, patch: JSONObject) {
        AppLog.log("HTTP", "profile patch: $patch")
        postData(server, token, "/api/v1/sessions/$sessionId/profile", JSONObject().put("agent_config", patch))
    }

    /** 一页历史消息；hasMore 粗判：本页原始 items 数达到 page_size 即认为前面还有 */
    data class MessagesPage(val messages: List<HistoryMessage>, val hasMore: Boolean)

    /**
     * 拉取历史消息（过滤后可见文本气泡，时间正序）。
     * 优先 v2.7.0 turns 端点（GET /agents/main/turns，before_ordinal 翻页）；
     * 服务端无该路由（旧版服务端 / 桥）时回退旧 GET /messages（before_id 翻页）。
     * beforeId 为当前列表首条服务端消息 id：turns 模式下编码 "{ordinal}:{item_id}"，从这里解析 before_ordinal。
     */
    fun getMessages(server: String, token: String, sessionId: String, beforeId: String? = null): MessagesPage {
        try {
            return getMessagesTurns(server, token, sessionId, beforeId)
        } catch (e: ApiException) {
            // 只有"路由不存在"才回退旧 API；其余错误（401/5xx 等）照常上抛
            if (e.httpCode != 404) throw e
            AppLog.log("HTTP", "turns 端点 404，回退旧 GET /messages")
        }
        var path = "/api/v1/sessions/$sessionId/messages?page_size=100"
        if (!beforeId.isNullOrEmpty()) path += "&before_id=$beforeId"
        val data = getData(server, token, path)
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<HistoryMessage>()
        for (i in 0 until items.length()) {
            parseCanonicalItem(items.getJSONObject(i))?.let { out.add(it) }
        }
        // API 返回最新在前，反转为时间正序（最旧在上）再渲染
        return MessagesPage(out.asReversed(), hasMore = items.length() >= 100)
    }

    /**
     * canonical /messages 单条记录 → 可见气泡（纯函数，便于回归单测）。
     * 桥 wire_canonical.read_page 的记录角色：user/assistant/thinking/tool；
     * thinking 与 tool 必须透传（由 UI 折叠/卡片呈现），原始 JSON 绝不进正文。
     * 返回 null = 该条整条隐藏（未知角色/全被过滤/幻影注入）。
     */
    internal fun parseCanonicalItem(m: JSONObject): HistoryMessage? {
        val role = m.optString("role", "")
        if (role != "user" && role != "assistant" && role != "thinking" && role != "tool") return null
        val content = m.optJSONArray("content") ?: return null
        val sb = StringBuilder()
        val imageFileIds = ArrayList<String>()
        for (j in 0 until content.length()) {
            val block = content.optJSONObject(j) ?: continue
            when (block.optString("type")) {
                "text" -> {
                    val text = block.optString("text", "")
                    // 幻影消息：系统注入的 user 文本块整条隐藏
                    if (isPhantomUserText(role, text)) continue
                    if (sb.isNotEmpty()) sb.append('\n')
                    sb.append(text)
                }
                // 图片块：{"type":"image","source":{"kind":"file","file_id":"..."}}，提取 file_id 供气泡拉回显示
                "image" -> {
                    val fid = block.optJSONObject("source")?.optString("file_id", "") ?: ""
                    if (fid.isNotEmpty()) imageFileIds.add(fid)
                }
            }
        }
        if (sb.isEmpty() && imageFileIds.isEmpty()) return null
        val finalText = if (role == "user") stripHookResultPrefix(sb.toString()) else sb.toString()
        if (finalText.isEmpty() && imageFileIds.isEmpty()) return null
        return HistoryMessage(
            m.optString("id"), role, finalText, m.optString("created_at", ""), imageFileIds,
            // canonical 桥未把 tool_name/tool_done 随 items 透出，这里容忍两种携带位置
            toolName = m.optString("tool_name", m.optJSONObject("tool")?.optString("tool_name", "") ?: ""),
            toolDone = m.optBoolean("tool_done", true),
            muted = m.optBoolean("muted", false)
        )
    }

    /** turns 消息 id 游标：" {ordinal}:{item_id} "（ordinal 用于 before_ordinal 向前翻页） */
    private fun turnCursor(id: String): Int? {
        val sep = id.indexOf(':')
        if (sep <= 0) return null
        return id.substring(0, sep).toIntOrNull()
    }

    /**
     * v2.7.0 服务端历史读取：GET /agents/main/turns。
     * 一页 ≤1MiB 且 ≤page_size 个 turn，页内 ordinal 升序（时间正序）；
     * 无 before_ordinal 时返回最新一页，否则返回 ordinal 更小的前一页，data.has_more 表示还有更早的。
     * 只提取 user_message（origin.kind=user）/ assistant_message 文本与图片附件，
     * 游标编码进消息 id（见 turnCursor）。
     * 极端情况：整页都是工具 turn（无可见气泡）但 has_more —— 内部续翻更早页，避免 UI 拿到空页空转。
     */
    private fun getMessagesTurns(server: String, token: String, sessionId: String, beforeId: String?): MessagesPage {
        var beforeOrdinal = beforeId?.let { turnCursor(it) }
        val out = ArrayList<HistoryMessage>()
        var hasMoreOut = false
        var guard = 0
        var continueFetch: Boolean
        do {
            var path = "/api/v1/sessions/$sessionId/agents/main/turns?page_size=200"
            if (beforeOrdinal != null) path += "&before_ordinal=$beforeOrdinal"
            val data = getData(server, token, path)
            val page = parseTurnsPage(data.optJSONArray("turns") ?: JSONArray())
            out.addAll(page.first)
            hasMoreOut = data.optBoolean("has_more", false)
            // 游标推进：strictly 更早的一页；无 turn（minOrdinal=-1）时置 0 终止循环
            val nextOrdinal = if (page.second >= 0) page.second else 0
            continueFetch = out.isEmpty() && hasMoreOut && nextOrdinal > 0 && guard < 20
            beforeOrdinal = nextOrdinal
            guard++
        } while (continueFetch)
        return MessagesPage(out, hasMoreOut)
    }

    /** 解析 turns 页为可见气泡（时间正序）与最小 ordinal */
    private fun parseTurnsPage(turns: JSONArray): Pair<List<HistoryMessage>, Int> {
        val out = ArrayList<HistoryMessage>()
        var minOrdinal = -1
        for (i in 0 until turns.length()) {
            val turn = turns.getJSONObject(i)
            val ordinal = turn.optInt("ordinal", -1)
            if (minOrdinal < 0 || (ordinal in 0 until minOrdinal)) minOrdinal = ordinal
            val items = turn.optJSONArray("items") ?: continue
            for (j in 0 until items.length()) {
                val item = items.optJSONObject(j) ?: continue
                val role = when (item.optString("type")) {
                    "user_message" -> "user"
                    "assistant_message" -> "assistant"
                    // turns 端点未来可能直接下发 thinking/tool 项：与 canonical 同语义透传，由 UI 折叠/卡片呈现
                    "thinking" -> "thinking"
                    "tool_call", "tool_result" -> "tool"
                    else -> continue
                }
                if (role == "user") {
                    val kind = item.optJSONObject("origin")?.optString("kind") ?: ""
                    if (kind != "user") continue
                }
                val text = if (role == "user") stripHookResultPrefix(item.optString("text", "")) else item.optString("text", "")
                if (text.isNotEmpty() && isPhantomUserText(role, text)) continue
                val imageFileIds = ArrayList<String>()
                val atts = item.optJSONArray("attachments")
                if (atts != null) for (k in 0 until atts.length()) {
                    val a = atts.optJSONObject(k) ?: continue
                    if (a.optString("kind") == "image") {
                        val fid = a.optString("file_id", "")
                        if (fid.isNotEmpty()) imageFileIds.add(fid)
                    }
                }
                if (text.isNotEmpty() || imageFileIds.isNotEmpty()) {
                    out.add(
                        HistoryMessage(
                            "$ordinal:${item.optString("item_id")}", role, text,
                            item.optString("created_at", ""), imageFileIds
                        )
                    )
                }
            }
        }
        return out to minOrdinal
    }

    /**
     * 拉取指定子代理的只读 turns 历史（cotyk-bridge v1.7.11+）：
     * GET {server}/api/v1/sessions/{sessionId}/agents/{agentId}/turns?page_size=N[&before_ordinal=M]
     * - 最新在前（ordinal 降序），下一页游标取 turns.last().ordinal 作为 before_ordinal；
     * - 子代理转录尚未落盘/不存在时抛 [ApiBusinessException]（businessCode=40404），调用方可与网络/鉴权错误区分；
     * - agent_id="main" 委托主会话 turns（无 meta / readonly）。
     */
    fun fetchSubagentTurns(
        server: String,
        token: String,
        sessionId: String,
        agentId: String,
        pageSize: Int = 50,
        beforeOrdinal: Int = 0
    ): SubagentTurnsPage {
        require(pageSize in 1..500) { "pageSize 超出范围" }
        require(beforeOrdinal >= 0) { "beforeOrdinal 不能为负" }
        val base = server.trim().trimEnd('/')
        val sid = agentPathSegment(sessionId, "sessionId")
        if (agentId == "main") {
            var path = "/api/v1/sessions/$sid/agents/main/turns?page_size=$pageSize"
            if (beforeOrdinal > 0) path += "&before_ordinal=$beforeOrdinal"
            val data = getData(base, token, path)
            return parseSubagentTurnsPage(data, agentId = "main")
        }
        require(SubagentTracker.isValidSubagentId(agentId)) { "非法的 agentId" }
        val aid = agentPathSegment(agentId, "agentId")
        var path = "/api/v1/sessions/$sid/agents/$aid/turns?page_size=$pageSize"
        if (beforeOrdinal > 0) path += "&before_ordinal=$beforeOrdinal"
        val data = getData(base, token, path)
        return parseSubagentTurnsPage(data, agentId = agentId)
    }

    /** 校验并编码 URL path segment：拒绝空、路径分隔符、.. 穿越与控制字符 */
    private fun agentPathSegment(value: String, label: String): String {
        require(value.isNotBlank() && value != "." && value != ".." && !value.contains("..") &&
            value.none { it == '/' || it == '\\' || it.isISOControl() || it.isWhitespace() }) {
            "非法的 $label"
        }
        return ledgerPathSegment(value)
    }

    internal fun parseSubagentTurnsPage(data: JSONObject, agentId: String = ""): SubagentTurnsPage {
        val meta = data.optJSONObject("meta")
        val turnsArr = data.optJSONArray("turns") ?: JSONArray()
        val turns = ArrayList<SubagentTurn>(turnsArr.length())
        var oldest: Int? = null
        for (i in 0 until turnsArr.length()) {
            val t = turnsArr.optJSONObject(i) ?: continue
            val ordinal = t.optInt("ordinal", -1)
            if (ordinal >= 0 && (oldest == null || ordinal < oldest)) oldest = ordinal
            val itemsArr = t.optJSONArray("items") ?: JSONArray()
            val items = ArrayList<SubagentTurnItem>(itemsArr.length())
            for (j in 0 until itemsArr.length()) {
                val it = itemsArr.optJSONObject(j) ?: continue
                items.add(parseSubagentTurnItem(it))
            }
            turns.add(
                SubagentTurn(
                    ordinal = ordinal,
                    agentId = t.optString("agent_id", agentId),
                    readonly = t.optBoolean("readonly", agentId != "main"),
                    items = items
                )
            )
        }
        return SubagentTurnsPage(
            turns = turns,
            hasMore = data.optBoolean("has_more", false),
            oldestOrdinal = oldest,
            metaDescription = meta?.optString("description", "") ?: "",
            metaAgentId = meta?.optString("agent_id", "") ?: "",
            metaSubagentType = meta?.optString("subagent_type", meta.optString("agentType", "")) ?: "",
            metaStatus = meta?.optString("status", if (meta.optBoolean("finished", false)) "finished" else "") ?: "",
            metaUsage = meta?.optJSONObject("usage")
        )
    }

    private fun parseSubagentTurnItem(it: JSONObject): SubagentTurnItem {
        val atts = ArrayList<SubagentAttachment>()
        val arr = it.optJSONArray("attachments")
        if (arr != null) {
            for (k in 0 until arr.length()) {
                val a = arr.optJSONObject(k) ?: continue
                atts.add(
                    SubagentAttachment(
                        kind = a.optString("kind", ""),
                        fileId = a.optString("file_id", ""),
                        url = a.optString("url", ""),
                        name = a.optString("name", ""),
                        mimeType = a.optString("mime_type", "")
                    )
                )
            }
        }
        val name = it.optString("name", "")
        return SubagentTurnItem(
            itemId = it.optString("item_id", ""),
            type = it.optString("type", ""),
            text = it.optString("text", ""),
            createdAt = it.optString("created_at", ""),
            name = name,
            toolName = it.optString("tool_name", name),
            toolDone = it.optBoolean("tool_done", it.optString("status") != "running"),
            status = it.optString("status", ""),
            attachments = atts
        )
    }

    /** 桥子代理列表端点（若桥提供 `GET /sessions/{sid}/subagents` 则优先使用；404 时返回 null 由调用方回退历史回补） */
    fun fetchSessionSubagents(server: String, token: String, sessionId: String): List<SubagentHistoryCandidate>? {
        val sid = agentPathSegment(sessionId, "sessionId")
        val data = try {
            getData(server, token, "/api/v1/sessions/$sid/subagents")
        } catch (e: ApiException) {
            if (e.httpCode == 404) return null
            throw e
        }
        val arr = data.optJSONArray("subagents") ?: data.optJSONArray("agents") ?: data.optJSONArray("items") ?: return null
        val out = ArrayList<SubagentHistoryCandidate>()
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            val aid = o.optString("agent_id", o.optString("agentId"))
            if (!SubagentTracker.isValidSubagentId(aid)) continue
            val st = o.optString("status", "")
            out.add(
                SubagentHistoryCandidate(
                    agentId = aid,
                    subagentType = o.optString("subagent_type", o.optString("agentType")),
                    description = o.optString("description"),
                    parentToolCallId = o.optString("parent_tool_call_id").takeIf { it.isNotEmpty() && it != "null" },
                    finished = st != "running" && st != "pending"
                )
            )
        }
        return out
    }

    /** 拉取主会话原始 turns 页（含 tool_call / collabAgentToolCall 完整 input/result，供历史子代理回补） */
    fun fetchMainTurnsRaw(
        server: String,
        token: String,
        sessionId: String,
        pageSize: Int = 200,
        beforeOrdinal: Int = 0
    ): JSONObject {
        val sid = agentPathSegment(sessionId, "sessionId")
        var path = "/api/v1/sessions/$sid/agents/main/turns?page_size=$pageSize"
        if (beforeOrdinal > 0) path += "&before_ordinal=$beforeOrdinal"
        return getData(server, token, path)
    }

    /** 拉取 canonical /messages 原始 items（旧桥无 turns 路由时回退，含 tool_name / content） */
    fun fetchCanonicalMessagesRaw(server: String, token: String, sessionId: String): JSONObject {
        val sid = agentPathSegment(sessionId, "sessionId")
        return getData(server, token, "/api/v1/sessions/$sid/messages?page_size=200")
    }

    /** 探测单个子代理 REST turns meta（状态/描述/类型/用量）；40404 表示转录尚未产出 */
    fun probeSubagentMeta(server: String, token: String, sessionId: String, agentId: String): SubagentTurnsPage? =
        try {
            fetchSubagentTurns(server, token, sessionId, agentId, pageSize = 1)
        } catch (e: ApiBusinessException) {
            if (e.businessCode == 40404) null else throw e
        }

    /** 从子代理 turns meta 提取归并后的运行状态与用量 */
    internal fun subagentRunFromMeta(agentId: String, page: SubagentTurnsPage?): SubagentRun? {
        if (page == null) return null
        val metaStatus = page.metaStatus.lowercase(java.util.Locale.US)
        val running = metaStatus in setOf("running", "in_progress", "pending", "started")
        val usageObj = page.metaUsage
        val usage = usageObj?.let { u ->
            val tu = u.optJSONObject("token_usage")
            SubagentUsage(
                contextUsage = if (u.has("context_usage") && !u.isNull("context_usage")) u.optDouble("context_usage") else null,
                contextTokens = if (u.has("context_tokens") && !u.isNull("context_tokens")) u.optLong("context_tokens") else null,
                maxContextTokens = if (u.has("max_context_tokens") && !u.isNull("max_context_tokens")) u.optLong("max_context_tokens") else null,
                tokenInput = tu?.let { if (it.has("input")) it.optLong("input") else it.optLong("input_other") },
                tokenOutput = tu?.optLong("output")
            )
        } ?: SubagentUsage()
        return SubagentRun(
            agentId = agentId,
            subagentType = page.metaSubagentType,
            status = if (running) SubagentStatus.Running else SubagentStatus.Finished,
            description = page.metaDescription,
            contextUsage = usage.contextUsage,
            contextTokens = usage.contextTokens,
            maxContextTokens = usage.maxContextTokens,
            tokenInput = usage.tokenInput,
            tokenOutput = usage.tokenOutput
        )
    }

    /**
     * prompt 队列快照：queued=排队中；active=当前正在执行的 prompt（实测 v0.37.2 起 active 不在 queued[] 里）。
     * activeSystem=true：服务端 active 的文本是系统注入（<notification> 后台任务回调 / <system-reminder> /
     * <cron-fire>，如 kimi 原生后台任务失败通知 task:bash-xxx:failed）。这是真实占用 turn 的 active，
     * 但文本不该显示成用户气泡（FIX-ACTIVE-SYSTEM，2026-12-16：此前 promptText 把幻影文本滤空 → active=null →
     * 轮询误判 busy 消失，对话页「工作中」被误清、忙闲两信号分叉）。
     */
    data class QueuedPrompt(val text: String, val createdAt: String, val id: String = "", val system: Boolean = false)
    data class PromptQueue(val queued: List<QueuedPrompt>, val active: QueuedPrompt?)

    /**
     * 纯函数：解析 GET /sessions/{id}/prompts?status=queued 的 data 负载 → PromptQueue。
     * 规则：
     * - queued[]：文本取非幻影 text 块拼接（幻影纯文本条目跳过，保持旧行为不显示）；
     * - active：**存在即忙**——只要 active 是对象，即使文本全为幻影系统注入，也产出 QueuedPrompt(system=true)，
     *   绝不因文本被滤空而返回 null（忙闲判定的真相来源是 active 对象是否存在）。
     */
    fun parsePromptQueue(data: JSONObject): PromptQueue {
        val items = data.optJSONArray("queued") ?: JSONArray()
        val out = ArrayList<QueuedPrompt>()
        for (i in 0 until items.length()) {
            val p = items.optJSONObject(i)
            val text = promptText(p)
            val id = p?.let { prompt -> prompt.optString("prompt_id", "").ifEmpty { prompt.optString("id", "") } }.orEmpty()
            if (text.isNotEmpty()) out.add(QueuedPrompt(text, p?.optString("created_at", "") ?: "", id))
        }
        val activeObj = data.optJSONObject("active")
        val activeText = promptText(activeObj)
        val activeId = activeObj?.let { prompt -> prompt.optString("prompt_id", "").ifEmpty { prompt.optString("id", "") } }.orEmpty()
        val active = when {
            activeObj == null -> null
            activeText.isNotEmpty() -> QueuedPrompt(activeText, activeObj.optString("created_at", ""), activeId)
            else -> QueuedPrompt("", activeObj.optString("created_at", ""), activeId, system = true)
        }
        return PromptQueue(out, active)
    }

    /**
     * 服务端排队/执行中的 prompt 快照（会话 busy 时 POST /prompts 排队，不进 GET /messages 历史）。
     * queued 取 data.queued[] 每条 prompt 的 prompt_id（兼容 id）+ text + created_at；active 取 data.active。
     * 多 text 块以换行拼接，与 getMessages 口径一致。
     */
    fun listQueuedPrompts(server: String, token: String, sessionId: String): PromptQueue {
        val data = getData(server, token, "/api/v1/sessions/$sessionId/prompts?status=queued")
        return parsePromptQueue(data)
    }

    /** 提取单条 prompt 的 text 内容（多 text 块以换行拼接；幻影系统注入文本剔除） */
    private fun promptText(p: JSONObject?): String {
        val content = p?.optJSONArray("content") ?: return ""
        val sb = StringBuilder()
        for (j in 0 until content.length()) {
            val block = content.optJSONObject(j) ?: continue
            if (block.optString("type") == "text") {
                val text = block.optString("text", "")
                if (isPhantomUserText("user", text)) continue
                if (sb.isNotEmpty()) sb.append('\n')
                sb.append(text)
            }
        }
        return sb.toString()
    }

    /** 返回 data.status：running / queued（会话 busy 时消息排队，不立即进入历史） */
    fun sendPrompt(server: String, token: String, sessionId: String, text: String, model: String, modes: SessionProfile? = null, imageFileId: String? = null): String {
        val content = JSONArray()
        // 图文混排：图片块在前（先经 uploadFile 拿到 file_id），text 块在后
        if (!imageFileId.isNullOrEmpty()) {
            content.put(
                JSONObject().put("type", "image")
                    .put("source", JSONObject().put("kind", "file").put("file_id", imageFileId))
            )
        }
        if (text.isNotEmpty()) {
            content.put(JSONObject().put("type", "text").put("text", text))
        }
        val payload = JSONObject()
            .put("content", content)
            // 服务端要求顶层必须带 model，否则报 Model not set；模式栏有会话级模型时优先
            .put("model", modes?.model?.ifEmpty { null } ?: model)
        if (modes != null) {
            // 与官方 Web UI 一致：模式随每条 prompt 下发（/profile 的 GET 在 v0.35.0 不回显）
            payload.put("plan_mode", modes.planMode)
            payload.put("swarm_mode", modes.swarmMode)
            // 权限档未知（2.7.0 GET /profile 404 且本地无记录）时不下发，避免把服务端实际的 auto/yolo 静默改写为 manual
            if (modes.permissionMode.isNotEmpty()) payload.put("permission_mode", modes.permissionMode)
        }
        val data = postData(server, token, "/api/v1/sessions/$sessionId/prompts", payload)
        return data.optString("status", "running")
    }

    /** 将排队 prompt 实时注入当前轮；仅服务端明确返回 steered=true 时视为成功 */
    fun steerPrompt(server: String, token: String, sessionId: String, promptId: String): Boolean {
        val payload = JSONObject().put("prompt_ids", JSONArray().put(promptId))
        val data = postData(server, token, "/api/v1/sessions/$sessionId/prompts:steer", payload)
        return data.optBoolean("steered", false)
    }

    /**
     * 上传文件：POST /api/v1/files（multipart/form-data，字段 file），返回 data.id（file_id）。
     * multipart 请求体按 MiniHttp 风格手写构造（无 OkHttp 可用）。
     */
    fun uploadFile(server: String, token: String, fileName: String, bytes: ByteArray, mimeType: String): String {
        val boundary = "----KimiDesktop" + java.util.UUID.randomUUID().toString().replace("-", "")
        // multipart 头是 ASCII/UTF-8 文本，文件字节原样拼接
        val head = (
            "--$boundary\r\n" +
                "Content-Disposition: form-data; name=\"file\"; filename=\"$fileName\"\r\n" +
                "Content-Type: $mimeType\r\n\r\n"
            ).toByteArray(java.nio.charset.StandardCharsets.UTF_8)
        val tail = "\r\n--$boundary--\r\n".toByteArray(java.nio.charset.StandardCharsets.US_ASCII)
        val body = ByteArray(head.size + bytes.size + tail.size)
        System.arraycopy(head, 0, body, 0, head.size)
        System.arraycopy(bytes, 0, body, head.size, bytes.size)
        System.arraycopy(tail, 0, body, head.size + bytes.size, tail.size)
        val resp = MiniHttp.postBytes(
            "$server/api/v1/files",
            authHeader(token),
            "multipart/form-data; boundary=$boundary",
            body,
            timeoutMs = 60_000
        )
        val data = checkAuth(resp.code, resp.body)
        return data.optString("id", "")
    }

    /** 拉回文件二进制（图片显示用）：GET /api/v1/files/{file_id}，带 Bearer；非 200 抛 ApiException */
    fun downloadFile(server: String, token: String, fileId: String): ByteArray {
        val resp = MiniHttp.getBytes("$server/api/v1/files/$fileId", authHeader(token), timeoutMs = 60_000)
        if (resp.code == 401 || resp.code == 403) throw ApiException(resp.code, "Token 无效或已过期（HTTP ${resp.code}）")
        if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: 下载文件失败")
        return resp.body
    }

    /** 中断当前会话正在运行的 turn。v2.7.0 服务端仅支持 :cancel（实测返回 {"cancelled":true}），旧服务端回退 :abort */
    fun abortSession(server: String, token: String, sessionId: String) {
        try {
            postData(server, token, "/api/v1/sessions/$sessionId:cancel", JSONObject())
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            AppLog.log("HTTP", ":cancel 不支持，回退 :abort（旧服务端）")
            postData(server, token, "/api/v1/sessions/$sessionId:abort", JSONObject())
        }
    }

    /** 压缩会话历史（空历史时服务端报业务错误，如实测 40910）。
     *  超时不再直接判失败（超时误报根治）：若请求本身超时，重拉一次历史复核——
     *  历史明显缩短（压缩已把长历史摘要成单条）则按成功返回 true，否则抛 ApiException。
     *  @return true=压缩完成或超时但复核确认已压缩；不抛 = 成功 */
    fun compactSession(server: String, token: String, sessionId: String, timeoutMs: Long = COMPACT_TIMEOUT_MS): Boolean {
        // 压缩前记录历史规模，作为"是否已压缩"的复核基线
        val before = runCatching { getMessages(server, token, sessionId).messages.size }.getOrNull()
        return try {
            postData(server, token, "/api/v1/sessions/$sessionId:compact", JSONObject(), timeoutMs)
            true
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            throw ApiException(e.httpCode, "当前服务端不支持压缩会话历史")
        } catch (e: IOException) {
            // 请求超时：不直接判失败，重拉历史确认压缩是否已实际完成
            val after = runCatching { getMessages(server, token, sessionId).messages.size }.getOrNull()
            if (before != null && after != null && after < before) {
                AppLog.log("SLASH", "压缩请求超时但历史已缩短（${before} 条 → ${after} 条），判定压缩已完成")
                return true
            }
            val msg = when {
                before == null || after == null -> "压缩请求超时，且无法复核历史状态，请稍后重试"
                else -> "压缩请求超时，历史未见缩短（$before 条 → $after 条），请稍后重试"
            }
            throw ApiException(0, msg)
        }
    }

    /** 归档会话：从活跃会话列表移除 */
    fun archiveSession(server: String, token: String, sessionId: String) {
        postData(server, token, "/api/v1/sessions/$sessionId:archive", JSONObject())
    }

    /** 删除会话（软删除，聊天记录不动，可经 restoreSession 恢复）；仅 bridge 服务端支持 */
    fun deleteSession(server: String, token: String, sessionId: String) {
        postData(server, token, "/api/v1/sessions/$sessionId:delete", JSONObject())
    }

    /** 恢复会话（清除软删除与归档标志，回到主列表）；仅 bridge 服务端支持 */
    fun restoreSession(server: String, token: String, sessionId: String) {
        postData(server, token, "/api/v1/sessions/$sessionId:restore", JSONObject())
    }

    /** 分叉会话：以当前会话为起点复制出新会话，返回新会话 id（data 为新会话对象或含 id 字段） */
    fun forkSession(server: String, token: String, sessionId: String): String {
        val data = try {
            postData(server, token, "/api/v1/sessions/$sessionId:fork", JSONObject())
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            throw ApiException(e.httpCode, "当前服务端不支持分叉会话")
        }
        return data.optJSONObject("session")?.optString("id") ?: data.optString("id", "")
    }

    /**
     * 撤销会话末尾 count 条 user 消息及其后内容。
     * v2.7.0 服务端 :undo 改为按 turn 截断（body {turn_id}，从该 turn 起连同其后全部移除，
     * 实测返回 {"removed_turn_ids":[...]}）；先经 turns 定位第 count 条（从后数）user turn 的 turn_id，
     * user turn 不足 count 条时截到最早一条；turns 路由或 :undo 新语义不可用（旧服务端）回退旧 {count} 形式（无可 undo 时报 40911）。
     */
    fun undoSession(server: String, token: String, sessionId: String, count: Int) {
        try {
            val turnId = findUndoTurnId(server, token, sessionId, count)
            if (turnId.isNotEmpty()) {
                postData(server, token, "/api/v1/sessions/$sessionId:undo", JSONObject().put("turn_id", turnId))
                return
            }
            AppLog.log("HTTP", "turns 未找到可撤销的 user turn（count=$count），回退旧 :undo count 形式")
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            AppLog.log("HTTP", "turns/:undo 新语义不支持，回退旧 :undo count 形式")
        }
        postData(server, token, "/api/v1/sessions/$sessionId:undo", JSONObject().put("count", count))
    }

    /** 定位 :undo turn_id 目标：从最新往前数第 count 个 user turn（origin.kind=user）；不足时取最早一个 */
    private fun findUndoTurnId(server: String, token: String, sessionId: String, count: Int): String {
        val data = getData(server, token, "/api/v1/sessions/$sessionId/agents/main/turns?page_size=200")
        var earliest = ""
        var seen = 0
        val turns = data.optJSONArray("turns") ?: JSONArray()
        for (i in turns.length() - 1 downTo 0) {
            val turn = turns.optJSONObject(i) ?: continue
            val items = turn.optJSONArray("items") ?: continue
            var isUserTurn = false
            for (j in 0 until items.length()) {
                val item = items.optJSONObject(j) ?: continue
                if (item.optString("type") == "user_message" &&
                    item.optJSONObject("origin")?.optString("kind") == "user"
                ) {
                    isUserTurn = true
                    break
                }
            }
            if (!isUserTurn) continue
            earliest = turn.optString("turn_id")
            seen++
            if (seen >= count) return earliest
        }
        return earliest
    }

    /** 会话改名：POST /sessions/{id}/profile，body 顶层 title 字段（服务端实测） */
    fun renameSession(server: String, token: String, sessionId: String, title: String) {
        postData(server, token, "/api/v1/sessions/$sessionId/profile", JSONObject().put("title", title))
    }

    /**
     * 用户显式重命名：PATCH /sessions/{id}/title，body {"title": "..."}。
     * 非空 → 服务端置 title_pinned=true（最高优先级，自动命名路径不再覆盖）；
     * 仅桥服务端支持该端点（官方 kimi 无，调用方按主机类型隐藏入口）。
     */
    fun renameSessionTitle(server: String, token: String, sessionId: String, title: String) {
        patchData(server, token, "/api/v1/sessions/$sessionId/title", JSONObject().put("title", title))
    }

    /** 恢复自动标题：PATCH title 空串 → 服务端解除 title_pinned，回落自动命名/重播种 native 标题 */
    fun restoreAutoTitle(server: String, token: String, sessionId: String) {
        patchData(server, token, "/api/v1/sessions/$sessionId/title", JSONObject().put("title", ""))
    }

    /** GET /sessions/{id} 详情：上下文用量兜底 + 服务端上次运行档（bridge-mode-truth） */
    data class SessionInfo(
        val contextTokens: Long,
        val maxContextTokens: Long,
        val serverPermissionMode: String = "",
        val serverModel: String = ""
    )

    /**
     * 会话详情（GET /sessions/{id}）：
     * usage.context_tokens/context_limit 作上下文用量兜底（实测可能全 0，全 0 视为无数据记 -1）；
     * permission_mode/model 为服务端记录的上次实际运行档（空串=未知，旧桥无此字段同样为空）。
     */
    fun getSessionInfo(server: String, token: String, sessionId: String): SessionInfo {
        val data = getData(server, token, "/api/v1/sessions/$sessionId")
        val usage = data.optJSONObject("usage")
        var ctx = usage?.optLong("context_tokens", -1) ?: -1
        var limit = usage?.optLong("context_limit", -1) ?: -1
        if (ctx <= 0 && limit <= 0) { ctx = -1; limit = -1 }
        return SessionInfo(
            contextTokens = ctx,
            maxContextTokens = limit,
            serverPermissionMode = data.optString("permission_mode", ""),
            serverModel = data.optString("model", "")
        )
    }

    /** 服务端元信息（GET /api/v1/meta）；失败返回 null，调用方按 kimi 文案回退，不得阻塞会话打开 */
    fun getMeta(server: String, token: String, timeoutMs: Long = 30_000): JSONObject? {
        return try {
            getData(server, token, "/api/v1/meta", timeoutMs)
        } catch (e: Throwable) {
            AppLog.error("HTTP", "GET /api/v1/meta 失败", e)
            null
        }
    }

    /** 待审批的工具调用（GET .../approvals?status=pending） */
    data class ApprovalItem(
        val id: String,
        val toolName: String,
        val action: String,
        val summary: String,
        /** tool_input_display.kind；plan_review 表示计划审批 */
        val displayKind: String = "",
        /** tool_input_display.plan：计划全文（计划审批时展示） */
        val plan: String = "",
        /** tool_input_display.options：批准可选项（与 QuestionCard 同一选项模型） */
        val options: List<QuestionOption> = emptyList()
    )

    /**
     * 待审批 + 待回答统一轮询。
     * v2.7.0 服务端以 GET /sessions/{id}/interactions?status=pending 取代旧 /approvals + /questions
     * （旧路由被移除且为真实 404）；items[] 按 kind=approval|question 拆回两套 UI 模型。
     * 旧服务端（/ 桥）无该路由时回退旧两端点。approval 的 tool_input_display 新版字段为 command（旧版 summary）。
     */
    fun listPendingInteractions(server: String, token: String, sessionId: String): Pair<List<ApprovalItem>, List<PendingQuestion>> {
        try {
            val data = getData(server, token, "/api/v1/sessions/$sessionId/interactions?status=pending")
            val items = data.optJSONArray("items") ?: JSONArray()
            val approvals = ArrayList<ApprovalItem>()
            val questions = ArrayList<PendingQuestion>()
            for (i in 0 until items.length()) {
                val it0 = items.optJSONObject(i) ?: continue
                val (approval, question) = parseInteraction(it0)
                approval?.let { approvals.add(it) }
                question?.let { questions.add(it) }
            }
            return approvals to questions
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            AppLog.log("HTTP", "/interactions 不支持，回退旧 /approvals + /questions")
        }
        return listPendingApprovals(server, token, sessionId) to listPendingQuestions(server, token, sessionId)
    }

    /**
     * 单条 interaction 条目 → UI 模型（items[] 元素 / WS interaction 推送同一形状：
     * kind=approval|question + interaction_id + request）。未知 kind 返回 null to null。
     */
    fun parseInteraction(item: JSONObject): Pair<ApprovalItem?, PendingQuestion?> {
        val id = item.optString("interaction_id")
        val request = item.optJSONObject("request") ?: JSONObject()
        return when (item.optString("kind")) {
            "approval" -> {
                val display = request.optJSONObject("tool_input_display") ?: JSONObject()
                ApprovalItem(
                    id = id,
                    toolName = request.optString("tool_name", ""),
                    action = request.optString("action", ""),
                    summary = display.optString("summary", "").ifEmpty { display.optString("command", "") },
                    displayKind = display.optString("kind", ""),
                    plan = display.optString("plan", ""),
                    options = parseOptions(display.optJSONArray("options"))
                ) to null
            }
            "question" -> {
                val qs = request.optJSONArray("questions") ?: JSONArray()
                val subs = ArrayList<SubQuestion>()
                for (j in 0 until qs.length()) {
                    val sq = qs.optJSONObject(j) ?: continue
                    subs.add(
                        SubQuestion(
                            id = sq.optString("id"),
                            question = sq.optString("question", ""),
                            header = sq.optString("header", ""),
                            options = parseOptions(sq.optJSONArray("options")),
                            allowOther = sq.optBoolean("allow_other", false)
                        )
                    )
                }
                null to PendingQuestion(id = id, questions = subs)
            }
            else -> null to null
        }
    }

    /** 选项数组 → QuestionOption（label 兼容 label/text/id） */
    private fun parseOptions(optArr: JSONArray?): List<QuestionOption> {
        if (optArr == null) return emptyList()
        val opts = ArrayList<QuestionOption>()
        for (k in 0 until optArr.length()) {
            val o = optArr.optJSONObject(k) ?: continue
            opts.add(
                QuestionOption(
                    id = o.optString("id"),
                    label = o.optString("label", o.optString("text", o.optString("id"))),
                    description = o.optString("description", "")
                )
            )
        }
        return opts
    }

    private fun listPendingApprovals(server: String, token: String, sessionId: String): List<ApprovalItem> {
        val data = getData(server, token, "/api/v1/sessions/$sessionId/approvals?status=pending")
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<ApprovalItem>()
        for (i in 0 until items.length()) {
            val a = items.optJSONObject(i) ?: continue
            val display = a.optJSONObject("tool_input_display")
            out.add(
                ApprovalItem(
                    id = a.optString("approval_id"),
                    toolName = a.optString("tool_name", ""),
                    action = a.optString("action", ""),
                    summary = display?.optString("summary", "") ?: "",
                    displayKind = display?.optString("kind", "") ?: "",
                    plan = display?.optString("plan", "") ?: "",
                    options = parseOptions(display?.optJSONArray("options"))
                )
            )
        }
        return out
    }

    /** 审批应答：v2.7.0 走 POST /interactions/{id}（body 带 kind）；旧服务端回退 /approvals/{id}。
     *  decision=approved/rejected；批准选中项带 selected_label，驳回附言带 feedback（均非空才带） */
    fun respondApproval(server: String, token: String, sessionId: String, approvalId: String, approved: Boolean, feedback: String = "", selectedLabel: String = "") {
        val payload = JSONObject().put("kind", "approval").put("decision", if (approved) "approved" else "rejected")
        if (selectedLabel.isNotEmpty()) payload.put("selected_label", selectedLabel)
        if (feedback.isNotEmpty()) payload.put("feedback", feedback)
        try {
            postData(server, token, "/api/v1/sessions/$sessionId/interactions/$approvalId", payload)
            return
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            AppLog.log("HTTP", "/interactions 应答不支持，回退旧 /approvals 应答")
            payload.remove("kind")
        }
        postData(server, token, "/api/v1/sessions/$sessionId/approvals/$approvalId", payload)
    }

    /** 待回答的问题（GET .../questions?status=pending）；旧服务端回退用（v2.7.0 走 /interactions），协议与 Android 一致 */
    data class QuestionOption(val id: String, val label: String, val description: String)
    data class SubQuestion(
        val id: String,
        val question: String,
        val header: String,
        val options: List<QuestionOption>,
        val allowOther: Boolean
    )
    data class PendingQuestion(val id: String, val questions: List<SubQuestion>)

    fun listPendingQuestions(server: String, token: String, sessionId: String): List<PendingQuestion> {
        val data = getData(server, token, "/api/v1/sessions/$sessionId/questions?status=pending")
        val items = data.optJSONArray("items") ?: JSONArray()
        val out = ArrayList<PendingQuestion>()
        for (i in 0 until items.length()) {
            val q = items.optJSONObject(i) ?: continue
            val qs = q.optJSONArray("questions") ?: continue
            val subs = ArrayList<SubQuestion>()
            for (j in 0 until qs.length()) {
                val sq = qs.optJSONObject(j) ?: continue
                val opts = ArrayList<QuestionOption>()
                val optArr = sq.optJSONArray("options")
                if (optArr != null) {
                    for (k in 0 until optArr.length()) {
                        val o = optArr.optJSONObject(k) ?: continue
                        opts.add(
                            QuestionOption(
                                id = o.optString("id"),
                                label = o.optString("label", o.optString("text", o.optString("id"))),
                                description = o.optString("description", "")
                            )
                        )
                    }
                }
                subs.add(
                    SubQuestion(
                        id = sq.optString("id"),
                        question = sq.optString("question", ""),
                        header = sq.optString("header", ""),
                        options = opts,
                        allowOther = sq.optBoolean("allow_other", false)
                    )
                )
            }
            out.add(PendingQuestion(id = q.optString("question_id"), questions = subs))
        }
        return out
    }

    /**
     * 问题应答：answers 是 问题id → 答案对象 的映射。
     * v2.7.0 走 POST /interactions/{id}（body 带 kind）；旧服务端回退 /questions/{id}。
     * kind=single 带 option_id；kind=other 带 text；kind=skipped 无额外字段（服务端 zod schema 还支持 multi/multi_with_other，本端问答 UI 仅单选，暂不产生）。
     */
    fun answerQuestion(server: String, token: String, sessionId: String, questionId: String, answers: JSONObject) {
        val payload = JSONObject().put("kind", "question").put("answers", answers)
        try {
            postData(server, token, "/api/v1/sessions/$sessionId/interactions/$questionId", payload)
            return
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
            AppLog.log("HTTP", "/interactions 问答应答不支持，回退旧 /questions 应答")
            payload.remove("kind")
        }
        postData(
            server, token,
            "/api/v1/sessions/$sessionId/questions/$questionId",
            payload
        )
    }
}
