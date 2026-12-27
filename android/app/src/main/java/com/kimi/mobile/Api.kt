package com.kimi.mobile

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

/** 模型池拒绝码（账本 enforce_model_allowed 下发）：发送被拒后 UI 引导重选，不静默换模型 */
const val MODEL_ERR_NOT_ALLOWED = "MODEL_NOT_ALLOWED"
const val MODEL_ERR_DISABLED = "MODEL_DISABLED"

class ApiException(
    val httpCode: Int,
    message: String,
    /** 服务端业务错误码（如 MODEL_NOT_ALLOWED/MODEL_DISABLED）；无则为空串 */
    val errorCode: String = "",
    /** HTTP 200 信封里的整数业务码（如 40910/40990/40991/40992）；非整数信封码或 HTTP 错误时为 null */
    val businessCode: Int? = null,
    /** 业务错误信封携带的 data（如 40990 转后台时含 operationId/state）；无则为 null */
    val data: JSONObject? = null
) : Exception(message)

data class SessionItem(
    val id: String,
    val title: String,
    val updatedAt: String,
    val busy: Boolean,
    val workspaceId: String,
    /** 待交互状态："none" / "approval" / "question"（kimi 原生服务端与桥均提供；缺席按 none） */
    val pendingInteraction: String = "none",
    /** 会话归属："native"（kimi 原生服务持有，WS 对 turn 静默）/ "bridge" / ""（未知） */
    val origin: String = "",
    val lastPrompt: String = "",
    val profileId: String = "",
    val profileName: String = "",
    val profileUrl: String = "",
    val workspaceName: String = "",
    /** GET /api/v1/meta 的 data.server；请求失败时为空 */
    val serverType: String = "",
    /** 服务端记录的会话权限模式（bridge-mode-truth：GET /sessions 列表/详情下发；
     *  空串=未知：旧桥无字段或从未记录），与「显示什么」无关的本地默认值不得混用 */
    val permissionMode: String = "",
    /** 服务端记录的会话模型（同 permissionMode 语义；空串=未知） */
    val model: String = "",
    /** 服务端下发的会话能力（可选字段；null=旧桥未知，调用方保持本地已知值） */
    val capabilities: Map<String, String>? = null
)

data class WorkspaceItem(
    val id: String,
    val name: String,
    val root: String,
    val sessionCount: Int = 0
)

/** 服务端模型条目（GET /api/v1/models）：model 为完整 id（provider/model），display_name 用于展示 */
data class ModelItem(
    val provider: String,
    val model: String,
    val displayName: String,
    val maxContextSize: Long
)

data class HistoryMessage(
    val id: String,
    val role: String,
    val text: String,
    val createdAt: String = "",
    /** 消息内首个图片块的 file_id（无图片块为 ""）；二进制经 GET /api/v1/files/{id} 拉回 */
    val imageFileId: String = ""
)

/** 一页历史消息：过滤后的可见消息 + 分页元信息。
 *  oldestRawId 是本页**原始**（含 tool 等被过滤角色）最旧一条的 id，用作 before_id 翻页锚点；
 *  hasMore 用原始 items 数是否达到 pageSize 粗判（服务端不回 total） */
data class MessagesPage(
    val items: List<HistoryMessage>,
    val oldestRawId: String?,
    val rawCount: Int,
    val hasMore: Boolean,
    /** false = 服务端无有序历史（双 404），列表顺序来自客户端到达序，UI 需标"顺序可能不准" */
    val orderingReliable: Boolean = true
)

/** 服务端队列中的单条 prompt：prompt_id + 文本 + 入队时间（created_at，ISO 格式，用于消息排序）。
 *  system=true：服务端 active 的文本是系统注入（<notification> 后台任务回调 / <system-reminder> /
 *  <cron-fire>，如 kimi 原生后台任务失败通知 task:bash-xxx:failed）。这是真实占用 turn 的 active，
 *  但文本不该显示成用户气泡（FIX-ACTIVE-SYSTEM，2026-12-16：此前 active 文本被滤空/为空 → active=null →
 *  轮询误判 busy 消失，对话页「工作中」被误清、忙闲两信号分叉）。 */
data class QueuedPrompt(
    val text: String,
    val createdAt: String = "",
    val id: String = "",
    val system: Boolean = false
)

/** 服务端 prompt 队列状态：queued 为排队中的 prompt，active 为当前正在执行的 prompt（不在 queued 里） */
data class PromptQueue(
    val queued: List<QueuedPrompt>,
    val active: QueuedPrompt?
)

data class ApprovalItem(
    val id: String,
    val toolName: String,
    val action: String,
    val summary: String,
    val createdAt: String,
    /** tool_input_display.kind（如 "plan_review"），缺席为 "" */
    val displayKind: String = "",
    /** tool_input_display.plan（计划全文，plan_review 场景），缺席为 "" */
    val plan: String = "",
    /** tool_input_display.options（与问答选项同构：id/label/description） */
    val options: List<QuestionOption> = emptyList()
)

/** 问答单个选项 */
data class QuestionOption(
    val id: String,
    val label: String,
    val description: String
)

/** 问答单题：id/question/header/options/allow_other（pending_interaction="question" 场景） */
data class QuestionEntry(
    val id: String,
    val question: String,
    val header: String,
    val options: List<QuestionOption>,
    val allowOther: Boolean
)

/** 一次待回答的问答请求：question_id + 题目列表 */
data class QuestionItem(
    val questionId: String,
    val questions: List<QuestionEntry>
)

/** G1.5 风险命中明细（risk_report.hits 前 3 条，FIX-27a app 卡展示用） */
data class RiskHit(
    val check: String = "",
    val severity: String = "",
    val detail: String = ""
)

/** CP-ANOMALY 交付异常启发式命中（g15_approval.anomaly_flags；服务端 approval-harden-01）。
 *  条目为纯字符串时按 flag 解析（detail 空），对象时取 flag/name/check + detail。 */
data class AnomalyFlag(
    val flag: String = "",
    val detail: String = ""
) {
    val display: String
        get() = when {
            flag.isNotEmpty() && detail.isNotEmpty() -> "$flag：$detail"
            flag.isNotEmpty() -> flag
            else -> detail
        }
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

/** 待处理收件箱条目（GET /api/v1/inbox；读请求带 Bearer token，未配置 token 时无鉴权） */
data class InboxItem(
    val kind: String,
    val severity: String,
    val attemptId: String = "",
    val taskId: String = "",
    val taskTitle: String = "",
    val status: String = "",
    val hostId: String = "",
    /** merge_approval 关联会话（桥内 session_id）；inbox 响应缺席时为空 → 证据页走兜底文案 */
    val sessionId: String = "",
    /** merge_approval 的 head_sha，展示取前 12 位 */
    val headSha: String = "",
    /** merge_approval 目标分支，缺席为空 */
    val targetBranch: String = "",
    /** merge_approval 的 MR 短码前缀（POST /api/v1/approve 用），缺席回退 task_id */
    val mrPrefix: String = "",
    /** merge_approval 关联会话（桥外层 session_key） */
    val sessionKey: String = "",
    /** merge_approval 一次性批准凭证（approve 请求的 token） */
    val approvalToken: String = "",
    /** 批准凭证过期时间（ISO，展示/判断用） */
    val approvalExpiresAt: String = "",
    // ---- G1.5 二次确认卡（g15_approval，FIX-27a/b）----
    /** 风险分级（critical/high/medium/low），决定卡正文分级色 */
    val riskTier: String = "",
    /** risk_report.hits 前 3 条明细 */
    val riskHits: List<RiskHit> = emptyList(),
    /** g15_approval：LLM 预审意见（llm_review；null 时 UI 不变） */
    val llmReview: LlmReview? = null,
    /** G1.5 二次批准凭证（POST /approve kind=g15_approval 的 token） */
    val g15Token: String = "",
    /** G1.5 批准过期时间（ISO，过期置灰） */
    val g15ExpiresAt: String = "",
    /** CP-ANOMALY 交付异常启发式命中（approval-harden-01；非空时批2 批准须先弹异常确认框，
     *  请求带 confirm_anomaly=true + confirm_note，否则服务端 409） */
    val anomalyFlags: List<AnomalyFlag> = emptyList(),
    // ---- 计划卡（plan_approval/plan_item/batch_merge）与通用卡字段 ----
    val planId: String = "",
    val objective: String = "",
    val runMode: String = "",
    val runAt: String = "",
    val assignedRoute: String = "",
    val reason: String = "",
    val stageCount: Int = 0,
    val count: Int = 0,
    val blocked: Boolean = false,
    /** 原始 JSON（未知 kind 通用卡兜底展示用） */
    val raw: JSONObject? = null
)

/** 待处理收件箱各类计数汇总 */
data class InboxCounts(
    val mergeApprovals: Int = 0,
    val g15Approvals: Int = 0,
    val blockedTasks: Int = 0,
    val lostAttempts: Int = 0,
    val leaseExpiredAttempts: Int = 0
)

/** 待处理收件箱响应：counts 汇总 + items 列表 */
data class InboxResponse(
    val counts: InboxCounts,
    val items: List<InboxItem>
)

/** 自动合并放量状态（GET /api/v1/auto-merge/status 的 shadow_gate_status 全量） */
data class AutoMergeStatus(
    val shadowTrueCount: Int = 0,
    val shadowTarget: Int = 0,
    val wrongCount: Int = 0,
    val eligible: Boolean = false,
    val canaryEnabled: Boolean = false
)

/** 创意箱条目（GET /api/v1/ideas）：原文留档，不改写 */
data class IdeaItem(
    val id: String,
    val content: String,
    val source: String,
    val createdAt: String = "",
    val status: String = "inbox"
)

/** 创意详情（GET /api/v1/ideas/{id}，IDEA-CORE-01 最小集：锚/讨论/dossier/就绪/linked_plan） */
data class IdeaDetail(
    val id: String,
    val content: String,
    val source: String,
    val createdAt: String = "",
    val status: String = "inbox",
    /** 活跃讨论（锚热列）；为空表示尚未开讨论 */
    val discussionId: String = "",
    /** 讨论桥会话 id，可跳 ChatActivity */
    val discussionSessionId: String = "",
    /** 已定稿 Dossier 的 artifact id（非空即可转 Plan） */
    val latestDossierArtifactId: String = "",
    /** 就绪评估（dossier 定稿后服务端确定性计算；无 dossier 为 null） */
    val readiness: IdeaReadiness? = null,
    /** 七节 Dossier 全文（服务端透出则渲染，缺席为 null） */
    val dossier: JSONObject? = null,
    /** 关联的 FIX-26 计划 id */
    val linkedPlanId: String = ""
)

/** Dossier 就绪评估结果：ready / partial / blocked（确定性规则，非独立状态） */
data class IdeaReadiness(
    val level: String,
    val constraintsSourced: Boolean,
    val blockingOpenQuestions: Boolean
)

/** 开讨论结果：discussion_id + 桥会话 session_id（幂等复用时 idempotent=true） */
data class IdeaDiscussionResult(
    val discussionId: String,
    val sessionId: String,
    val idempotent: Boolean
)

/** 转 Plan 结果：FIX-26 计划草稿（未批不产生 Task） */
data class IdeaPlanResult(
    val planId: String,
    val planStatus: String
)

/** 计划节点（GET /api/v1/plans 的 nodes 数组项；stages 提供 repo 映射） */
data class PlanNode(
    val nodeId: String = "",
    val stageKey: String = "",
    val title: String = "",
    val status: String = "",
    val host: String = "",
    val backend: String = "",
    val assignedRoute: String = "",
    val repo: String = ""
)

/** 计划卡条目：GET /api/v1/plans 列表项；端点缺席时由 /inbox 计划卡（plan_approval/plan_item）降级合成 */
data class PlanItem(
    val planId: String,
    val revision: Int = 0,
    val objective: String = "",
    val status: String = "",
    val statusLabel: String = "",
    val runMode: String = "",
    val runAt: String = "",
    val startedAt: String = "",
    val completedAt: String = "",
    val assignedRoute: String = "",
    val stageCount: Int = 0,
    val mode: String = "",
    val risk: String = "",
    val gateOverall: String = "",
    val blocked: Boolean = false,
    val reason: String = "",
    val approvalToken: String = "",
    val nodes: List<PlanNode> = emptyList()
)

/** 定时计划已过期：run_mode=scheduled 且 run_at 已过、未启动、未完成 */
fun PlanItem.isExpired(now: java.time.ZonedDateTime = java.time.ZonedDateTime.now()): Boolean {
    if (runMode != "scheduled" || startedAt.isNotEmpty() || completedAt.isNotEmpty()) return false
    if (status in listOf("done", "completed", "failed", "expired")) return false
    val at = parseIsoTime(runAt) ?: return false
    return at.isBefore(now)
}

/** ISO8601 时间解析（容错带/不带时区），失败返回 null */
fun parseIsoTime(s: String): java.time.ZonedDateTime? = try {
    java.time.ZonedDateTime.parse(s)
} catch (_: Exception) {
    try {
        java.time.LocalDateTime.parse(s).atZone(java.time.ZoneId.systemDefault())
    } catch (_: Exception) {
        null
    }
}

/** 计划启动结果：409 缺项时 missing 非空，弹给用户 */
data class PlanStartResult(
    val ok: Boolean,
    val message: String = "",
    val missing: List<String> = emptyList()
)

data class SessionProfile(
    val planMode: Boolean,
    val swarmMode: Boolean,
    val permissionMode: String, // "manual" / "auto" / "yolo"
    val model: String,
    val thinking: String,
    val goalObjective: String
)

object Api {
    /** turns 消息 id 游标："{ordinal}:{item_id}"（ordinal 用于 before_ordinal 向前翻页） */
    private fun turnCursor(id: String): Int? {
        val sep = id.indexOf(':')
        if (sep <= 0) return null
        return id.substring(0, sep).toIntOrNull()
    }

    /** v2.7.0 服务端历史读取：GET /agents/main/turns（before_ordinal 翻页；整页工具消息自动续翻） */
    private fun getMessagesTurns(server: String, token: String, sessionId: String, beforeId: String?): MessagesPage {
        var beforeOrdinal: Int? = beforeId?.let { turnCursor(it) }
        val out = ArrayList<HistoryMessage>()
        var hasMoreOut = false
        var rawCount = 0
        var guard = 0
        // 首载（beforeId=null，无游标）必须至少拉一页；只有整页被过滤光时才用 before_ordinal 续翻。
        // 此前 while(beforeOrdinal!=null) 首载直接跳过 → 首页恒空 → 初始滚到底落空（重进会话钉在顶部）
        while (guard == 0 || beforeOrdinal != null) {
            var url = "/api/v1/sessions/$sessionId/agents/main/turns?page_size=200"
            val bo = beforeOrdinal
            if (bo != null && bo > 0) url += "&before_ordinal=$bo"
            val req = builder(server, token, url).build()
            var nextOrdinal = 0
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string() ?: ""
                val data = checkAuth(resp.code, body)
                val turns = data.optJSONArray("turns") ?: JSONArray()
                hasMoreOut = data.optBoolean("has_more", false)
                var minOrdinal = -1
                for (i in 0 until turns.length()) {
                    val turn = turns.getJSONObject(i)
                    val ordinal = turn.optInt("ordinal", -1)
                    if (minOrdinal < 0 || (ordinal in 0 until minOrdinal)) minOrdinal = ordinal
                    val tItems = turn.optJSONArray("items") ?: continue
                    for (j in 0 until tItems.length()) {
                        val item = tItems.optJSONObject(j) ?: continue
                        val role = when (item.optString("type")) {
                            "user_message" -> "user"
                            "assistant_message" -> "assistant"
                            else -> continue
                        }
                        if (role == "user") {
                            val kind = item.optJSONObject("origin")?.optString("kind") ?: ""
                            if (kind != "user") continue
                        }
                        val text = item.optString("text", "")
                        if (text.isNotEmpty() && role == "user" && isSystemInjected(text)) continue
                        var imageFileId = ""
                        val atts = item.optJSONArray("attachments")
                        if (atts != null) for (k in 0 until atts.length()) {
                            val a = atts.optJSONObject(k) ?: continue
                            if (a.optString("kind") == "image") {
                                val fid = a.optString("file_id", "")
                                if (fid.isNotEmpty()) { imageFileId = fid; break }
                            }
                        }
                        if (text.isNotEmpty() || imageFileId.isNotEmpty()) {
                            rawCount++
                            out.add(HistoryMessage(
                                "$ordinal:${item.optString("item_id")}", role, text,
                                item.optString("created_at", ""), imageFileId
                            ))
                        }
                    }
                }
                nextOrdinal = if (minOrdinal >= 0) minOrdinal else 0
            }
            guard++
            beforeOrdinal = if (out.isNotEmpty() || !hasMoreOut || nextOrdinal <= 0 || guard >= 20) null else nextOrdinal
        }
        val oldestRawId = out.firstOrNull()?.id
        return MessagesPage(out, oldestRawId, rawCount, hasMoreOut)
    }


    /** 出厂兜底：仅当从未初始化（CotykApp.onCreate 未跑）时使用，
     *  产品化不留私有地址；正常路径一律走 [Prefs.inboxUrl]。 */
    const val DEFAULT_INBOX_URL = "http://127.0.0.1:9300"

    /** 运行时账本基址：CotykApp.onCreate 用 Prefs.inboxUrl 初始化，
     *  之后所有 inbox/账本 API 的默认 baseUrl。 */
    var inboxBaseUrl: String = DEFAULT_INBOX_URL

    /** 应用上下文（CotykApp.onCreate 注入）：bridge-proxy 派发取 client token 用。
     *  单测未注入时 proxy 目标在 LedgerProxy.execute 内按缺 token 直连账本（必 401，
     *  单测只断言 URL 改写，不发真实请求）。 */
    var appContext: android.content.Context? = null

    /** 账本写操作鉴权 token 提供者（FIX-AUTH-2A 热生效）：每次请求调用，
     *  CotykApp.onCreate 注入为"读 SharedPreferences"（prefs_inbox_token →
     *  prefs_registry_token → ledger_token 链）。未设置时不带 Authorization
     *  （旧部署无鉴权），401 时由 UI 提示配置。 */
    var ledgerTokenProvider: () -> String = { "" }

    /** 账本读操作（inbox/ideas/plans 列表与详情）鉴权 token 提供者，每次请求现读：
     *  CotykApp.onCreate 注入为 ①配对设备 deviceToken（PairingManager，proxy 档案场景）
     *  → ②Prefs 账本 token 统一读取链（prefs_inbox_token → prefs_registry_token →
     *  ledger_token）。都为空时不带 Authorization（旧部署无鉴权，服务端回落 default 库）。 */
    var ledgerReadTokenProvider: () -> String = { "" }

    private val JSON = "application/json; charset=utf-8".toMediaType()

    /** 账本写操作请求：设置了 token 才带 Authorization（CP-AUTH-01），token 每次请求现读（热生效） */
    private fun ledgerWrite(url: String): Request.Builder {
        val b = Request.Builder().url(url)
        val token = sanitizeLedgerToken(ledgerTokenProvider())
        if (token.isNotBlank()) b.header("Authorization", "Bearer $token")
        return b
    }

    private fun sanitizeLedgerToken(s: String): String = s.filter { !it.isWhitespace() }

    /** 账本读请求：设置了 token 才带 Authorization（Bearer），token 每次请求现读（热生效） */
    private fun ledgerRead(url: String): Request.Builder {
        val b = Request.Builder().url(url)
        val token = sanitizeLedgerToken(ledgerReadTokenProvider())
        if (token.isNotBlank()) b.header("Authorization", "Bearer $token")
        return b
    }

    /** 历史消息每页条数（原始消息，含 tool 角色） */
    const val MESSAGES_PAGE_SIZE = 100

    private fun builder(server: String, token: String, path: String): Request.Builder =
        Request.Builder()
            .url(if (LedgerProxy.isProxyTarget(server)) LedgerProxy.bridgeUrl(server, path) else "$server$path")
            .header("Authorization", "Bearer $token")

    /** 直连 client（无拦截器）：bridge-proxy 转发与直连共用的底层传输 */
    val rawClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .build()

    /** 业务 client：proxy:// 目标的请求被拦截改走账本 bridge-proxy（拆信封还原
     *  桥响应），直连目标原样放行——54 处 call-site 零改动。 */
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .addInterceptor { chain ->
            val req = chain.request()
            if (LedgerProxy.isProxyRequest(req)) {
                LedgerProxy.execute(appContext ?: CotykApp.instance, req)
            } else chain.proceed(req)
        }
        .build()

    /** 返回 HTTP code；200 以外由调用方处理 */
    fun healthz(server: String, path: String = "/api/v1/healthz"): Int {
        return try {
            val c = OkHttpClient.Builder()
                .connectTimeout(3, TimeUnit.SECONDS)
                .readTimeout(3, TimeUnit.SECONDS)
                .build()
            c.newCall(Request.Builder().url("$server$path").build()).execute().use { it.code }
        } catch (e: Exception) {
            -1
        }
    }

    /** 桥主机模型下拉首项：跟随 CLI 默认路由（空 model，桥侧不下发 --model） */
    const val MODEL_CLI_DEFAULT = ""
    const val MODEL_CLI_DEFAULT_LABEL = "跟随 CLI 默认"

    /** 会话归属值（GET /sessions[].origin / EXTRA_SESSION_ORIGIN）：native=kimi 原生服务持有 */
    const val SESSION_ORIGIN_NATIVE = "native"

    /** 池条目 routable_scope 值（model-pool-routable-scope-01）：仅网关路由别名（auto:*），
     *  native 会话不可用；"native"/"both" 均可，空串=旧服务端未下发（不过滤） */
    const val ROUTABLE_SCOPE_GATEWAY = "gateway"

    /** 模型清单可用性判定：只有主机**精确**下发的 model id 才可用，空清单表示拉取失败
     *  （旧服务端无端点 / 网络 / 鉴权失败）——返回 null 让调用方区分「拉不到」与「拉到空清单」。
     *  拉不到时不得发猜出来的 id，一律发 [MODEL_CLI_DEFAULT]（空串，桥侧不下发 --model）。
     *
     *  红线（owner 2026-12-26）：cotyk 管理的 harness（kimi/claude/codex）统一通用规则，
     *  严禁客户端按 provider 写死前缀或做字符串切割去猜模型名——「池 model_id → CLI 原生可执行
     *  模型名」的解析是各 harness 自己的事。旧兜底常量 `MODEL_PRESETS`（写死带 `kimi-code/`
     *  前缀的一组 id）已删除：它无法与任何主机的 ALLOWLIST 对齐，选中即 400
     *  MODEL_NOT_ALLOWED（经代理转 502）。 */
    fun resolveRequestedModel(
        saved: String, availableModelIds: List<String>?
    ): String = when {
        saved.isEmpty() -> MODEL_CLI_DEFAULT
        availableModelIds == null -> MODEL_CLI_DEFAULT
        availableModelIds.contains(saved) -> saved
        else -> MODEL_CLI_DEFAULT
    }

    private fun checkAuth(code: Int, body: String): JSONObject {
        if (code == 401 || code == 403) throw ApiException(code, "Token 无效或已过期（HTTP $code）")
        // 模型池拒绝码识别：信封 code 字段（字符串）或正文任意位置（HTTP 错误 detail 等）
        val errCode = modelRejectCodeIn(body)
        if (code != 200) throw ApiException(code, "HTTP $code: ${body.take(200)}", errCode)
        val obj = JSONObject(body)
        val strCode = (obj.opt("code") as? String).orEmpty()
        val ec = if (strCode in MODEL_REJECT_CODES) strCode else errCode
        val code0 = if (strCode.isEmpty()) obj.optInt("code", 0) else 0
        if (code0 != 0) {
            throw ApiException(
                200,
                obj.optString("msg", "服务器返回错误 code=$code0"),
                ec,
                businessCode = code0,
                data = obj.optJSONObject("data")
            )
        }
        // 仅信封 code 字段明确为拒绝码字符串时才判模型拒绝；不得用 body.contains 在成功响应上误判
        // （会话正文/标题提到 MODEL_NOT_ALLOWED 等词属正常内容，曾因 codex 桥发版任务合同文本误杀整主机）
        if (strCode in MODEL_REJECT_CODES) throw ApiException(200, obj.optString("msg", "模型不可用，请重新选择"), strCode)
        return obj.optJSONObject("data") ?: JSONObject()
    }

    /** 正文/信封里识别模型池拒绝码；无则空串 */
    private fun modelRejectCodeIn(body: String): String =
        MODEL_REJECT_CODES.firstOrNull { body.contains(it) } ?: ""

    /** ApiException 是否模型池拒绝（MODEL_NOT_ALLOWED / MODEL_DISABLED） */
    fun isModelRejected(e: ApiException): Boolean = e.errorCode in MODEL_REJECT_CODES

    private val MODEL_REJECT_CODES = listOf(MODEL_ERR_NOT_ALLOWED, MODEL_ERR_DISABLED)

    fun listSessions(server: String, token: String): List<SessionItem> {
        // 不带 busy 过滤：busy=true（运行中/待审批）的会话也必须可见
        val req = builder(server, token, "/api/v1/sessions?page_size=50&include_archive=false&exclude_empty=false&archived_only=false").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            return parseSessionItems(checkAuth(resp.code, body))
        }
    }

    /** 解析会话列表 data.items[]（listSessions / listArchivedSessions / listDeletedSessions 共用） */
    private fun parseSessionItems(data: JSONObject): List<SessionItem> {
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
                    busy = s.optBoolean("busy", false),
                    workspaceId = s.optString("workspace_id", ""),
                    pendingInteraction = s.optString("pending_interaction", "none"),
                    origin = s.optString("origin", ""),
                    permissionMode = s.optString("permission_mode", ""),
                    model = s.optString("model", "")
                )
            )
        }
        return out
    }

    /** 已归档会话列表：GET /api/v1/sessions?archived_only=true（官方 kimi 服务端与桥均支持） */
    fun listArchivedSessions(server: String, token: String): List<SessionItem> {
        val req = builder(server, token, "/api/v1/sessions?page_size=50&archived_only=true").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            return parseSessionItems(checkAuth(resp.code, body))
        }
    }

    /** 已删除会话列表：GET /api/v1/sessions?deleted_only=true（仅桥主机支持，可 :restore 恢复） */
    fun listDeletedSessions(server: String, token: String): List<SessionItem> {
        val req = builder(server, token, "/api/v1/sessions?page_size=50&deleted_only=true").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            return parseSessionItems(checkAuth(resp.code, body))
        }
    }

    /** scope 非空时随请求下发（bridge 支持 "title"=仅标题；官方 kimi 服务端不传该字段，由调用方过滤结果） */
    fun searchSessions(server: String, token: String, query: String, scope: String = ""): List<SessionItem> {
        val payload = JSONObject()
            .put("query", query)
            .put("page_size", 20)
        if (scope.isNotEmpty()) payload.put("scope", scope)
        val req = builder(server, token, "/api/v1/search")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val items = data.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<SessionItem>()
            for (i in 0 until items.length()) {
                val s = items.optJSONObject(i) ?: continue
                val id = s.optString("session_id", "")
                if (id.isEmpty()) continue
                val title = s.optString("session_title", "").ifEmpty { "（未命名会话）" }
                out.add(
                    SessionItem(
                        id = id,
                        title = title,
                        updatedAt = s.optString("updated_at", ""),
                        busy = false,
                        workspaceId = s.optString("workspace_id", ""),
                        lastPrompt = s.optString("snippet", "").ifEmpty { title }
                    )
                )
            }
            return out
        }
    }

    /** 拉取服务端模型列表：GET /api/v1/models → data.items[]（provider/model/display_name/max_context_size） */
    fun listModels(server: String, token: String): List<ModelItem> {
        val req = builder(server, token, "/api/v1/models").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val items = data.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<ModelItem>()
            for (i in 0 until items.length()) {
                val m = items.optJSONObject(i) ?: continue
                val id = m.optString("model", "")
                if (id.isEmpty()) continue
                out.add(
                    ModelItem(
                        provider = m.optString("provider", ""),
                        model = id,
                        displayName = m.optString("display_name", "").ifEmpty { id },
                        maxContextSize = m.optLong("max_context_size", 0)
                    )
                )
            }
            return out
        }
    }

    /** 模型池条目：GET /api/v1/model-pool → data.models[]（model_id/display_name/cost_tier/backend/routable_scope）。
     *  backend（model-pool-backend-field-01）：条目归属的后端（kimi/claude/codex），
     *  空串 = 旧账本未下发，选择器按「账本未标注」保留显示 */
    data class ModelPoolEntry(
        val modelId: String,
        val displayName: String,
        val costTier: String,
        val backend: String = "",
        /** 可路由范围（model-pool-routable-scope-01）："gateway"=仅网关路由别名（auto:*）、
         *  "native"=仅原生真名、"both"=皆可；
         *  空串 = 旧服务端未下发该字段，客户端一律不做范围过滤（向后兼容） */
        val routableScope: String = ""
    )

    /** 池授权条目：grants[]（decision=allow/deny）；deny 模型客户端选择器不展示 */
    data class ModelPoolGrant(
        val modelId: String,
        val decision: String
    ) {
        companion object {
            /** grant 行 → 裸 model_id。账本下发的是
             *  `{realm_id, model_key, decision, enabled}`，没有 model_id 字段；
             *  只读 model_id 会把每行丢弃 → Deny 在选择器上完全失效
             *  （2026-12-12 实证）。归一顺序：model_id → model → model_key 去 backend 前缀 */
            fun modelIdOf(g: JSONObject): String {
                val direct = g.optString("model_id", "").ifEmpty { g.optString("model", "") }.trim()
                if (direct.isNotEmpty()) return direct
                val key = g.optString("model_key", "").trim()
                return if (key.contains(':')) key.substringAfter(':').trim() else key
            }
        }
    }

    /** 账本模型池快照：revision 供缓存比对，default_model 供「回默认」落点 */
    data class ModelPool(
        val revision: String,
        val defaultModel: String,
        val models: List<ModelPoolEntry>,
        /** 授权策略模式：""（未配置，按 OPEN）/ "open" / "allowlist"（大小写不敏感归一为小写） */
        val policyMode: String = "",
        /** 策略版本：与 revision 一并参与缓存比对，变化即重建选择器 */
        val policyVersion: String = "",
        val grants: List<ModelPoolGrant> = emptyList()
    ) {
        /** 解析 model-pool data 对象；无 models 列表 = 空池 */
        companion object {
            fun parse(data: JSONObject): ModelPool = ModelPool(
                revision = data.optString("revision", ""),
                defaultModel = data.optString("default_model", ""),
                policyMode = data.optString("policy_mode", "").lowercase(),
                policyVersion = data.optString("policy_version", ""),
                grants = buildList {
                    val items = data.optJSONArray("grants") ?: JSONArray()
                    for (i in 0 until items.length()) {
                        val g = items.optJSONObject(i) ?: continue
                        val id = ModelPoolGrant.modelIdOf(g)
                        if (id.isEmpty()) continue
                        add(
                            ModelPoolGrant(
                                modelId = id,
                                decision = g.optString("decision", "").lowercase()
                            )
                        )
                    }
                },
                models = buildList {
                    val items = data.optJSONArray("models") ?: JSONArray()
                    for (i in 0 until items.length()) {
                        val m = items.optJSONObject(i) ?: continue
                        val id = m.optString("model_id", "")
                        if (id.isEmpty()) continue
                        add(
                            ModelPoolEntry(
                                modelId = id,
                                displayName = m.optString("display_name", "").ifEmpty { id },
                                costTier = m.optString("cost_tier", "unknown"),
                                backend = m.optString("backend", "").lowercase(),
                                routableScope = m.optString("routable_scope", "").lowercase()
                            )
                        )
                    }
                }
            )
        }

        /** 当前主机后端：只显示该后端模型；空串 = 不过滤（官方 kimi 主机等无桥后端场景）。
         *  backend 空串条目（旧账本未下发，model-pool-backend-field-01 前）一律保留显示；
         *  服务端授权仍是权威，客户端过滤只做展示收敛 */
        fun forBackend(backend: String): ModelPool {
            if (backend.isEmpty()) return this
            return copy(models = models.filter { it.backend.isEmpty() || it.backend == backend })
        }

        /** 会话归属过滤（model-pool-routable-scope-01）：native 会话（kimi 原生服务持有，
         *  CLI 原生进程直连）只能落到原生真名——routable_scope=gateway 的条目是网关路由别名
         *  （auto:*），桥边界会被剥离，选了不生效还会在选择器显示不实模型名，故剔除。
         *  origin 非 native（bridge/空=未知）与新建会话不过滤；
         *  routable_scope 空串（旧服务端未下发字段）一律保留，向后兼容 */
        fun forSessionOrigin(origin: String): ModelPool {
            if (origin != SESSION_ORIGIN_NATIVE) return this
            return copy(models = models.filter { it.routableScope != ROUTABLE_SCOPE_GATEWAY })
        }

        /** 展示/选择用的会话视角池：先后端收敛，再按会话归属剔网关别名 */
        fun forSelector(origin: String, backend: String): ModelPool =
            forBackend(backend).forSessionOrigin(origin)

        /** 池条目 → 桥 /models 同构 ModelItem（选择器零改动复用） */
        fun toModelItems(): List<ModelItem> = models.map {
            ModelItem(
                provider = "",
                model = it.modelId,
                displayName = it.displayName,
                maxContextSize = 0
            )
        }

        /** 显式 Deny 的模型集合（grants 中 decision=deny） */
        fun deniedModelIds(): Set<String> =
            grants.filter { it.decision == "deny" }.map { it.modelId }.toSet()

        /** 是否白名单策略（policy_mode=allowlist；其余含未配置一律按 OPEN） */
        fun isAllowlist(): Boolean = policyMode == "allowlist"
    }

    /** 选择器选项（值/展示文案）；三态决策的单一来源，UI 只做渲染 */
    data class ModelChoice(val value: String, val label: String)

    /**
     * 模型池 → 选择器三态选项（纯函数，客户端只做展示，服务端授权仍是权威）：
     * ① OPEN/未配置：池清单（declared 回流）+ 桥主机「跟随 CLI 默认」首项；
     * ② ALLOWLIST：仅白名单（池内已剔显式 Deny；deny 兜底再过滤一次）；
     *    「跟随 CLI 默认」仅当默认解析（default_model）落在白名单内才提供；
     * ③ 锁定：ALLOWLIST 且白名单为空 → 空列表（UI 禁用选择器并提示）。
     */
    fun poolToChoices(pool: ModelPool, cliDefaultAvailable: Boolean): List<ModelChoice> {
        val cliDefaultChoice = ModelChoice(MODEL_CLI_DEFAULT, MODEL_CLI_DEFAULT_LABEL)
        return if (pool.isAllowlist()) {
            val denied = pool.deniedModelIds()
            val allowed = pool.models.filter { it.modelId !in denied }
            if (allowed.isEmpty()) {
                emptyList()
            } else {
                // 「跟随 CLI 默认」仅在默认解析落在白名单内时提供（桥主机才有 CLI 默认路由）
                val cliAllowed = cliDefaultAvailable &&
                    pool.defaultModel.isNotEmpty() &&
                    allowed.any { it.modelId == pool.defaultModel }
                (if (cliAllowed) listOf(cliDefaultChoice) else emptyList()) +
                    allowed.map { ModelChoice(it.modelId, it.displayName) }
            }
        } else {
            (if (cliDefaultAvailable) listOf(cliDefaultChoice) else emptyList()) +
                pool.models.map { ModelChoice(it.modelId, it.displayName) }
        }
    }

    /** 模型池 revision 缓存：revision 未变时跳过 UI 重建；发送被拒后 force 刷新 */
    object ModelPoolCache {
        @Volatile var lastRevision: String = ""
            private set
        @Volatile var lastPolicyVersion: String = ""
            private set
        @Volatile var lastPool: ModelPool? = null
            private set

        /** reset 代数：reset() 递增；在飞线程携带的代数与当前不一致，说明结果是 reset 前
         *  的过期请求，应丢弃写入（防止跨用例/跨 Activity 的迟到结果污染全局缓存） */
        @Volatile var generation: Long = 0L
            private set

        /** 拉取结果入缓存；返回是否与上次相同（revision 与 policy_version 均未变，
         *  调用方据此跳过重建；任一变化即重建选择器）。
         *  [gen] 为调用方线程启动时捕获的代数，与当前不一致则丢弃本次写入并返回 false。 */
        fun store(pool: ModelPool, gen: Long = generation): Boolean {
            if (gen != generation) return false
            val unchanged = pool.revision.isNotEmpty() && pool.revision == lastRevision &&
                pool.policyVersion == lastPolicyVersion
            lastPool = pool
            lastRevision = pool.revision
            lastPolicyVersion = pool.policyVersion
            return unchanged
        }

        fun reset() {
            generation++
            lastRevision = ""
            lastPolicyVersion = ""
            lastPool = null
        }
    }

    /** 设备视角拉取模型池：账本基址 + 配对 client token（realm 绑定过滤）；
     *  失败（旧账本无端点 404 / 网络 / 401）返回 null，由调用方回落桥 /models */
    fun fetchModelPoolForDevice(baseUrl: String = inboxBaseUrl): ModelPool? {
        val token = appContext?.let { LedgerProxy.clientToken(it) } ?: ledgerTokenProvider()
        return fetchModelPool(baseUrl, token)
    }

    /** GET /api/v1/model-pool：成功返回池快照；HTTP 非 2xx（含旧账本 404）或解析失败返回 null */
    fun fetchModelPool(baseUrl: String, token: String): ModelPool? {
        val req = Request.Builder()
            .url("$baseUrl/api/v1/model-pool")
            .header("Authorization", "Bearer ${sanitizeLedgerToken(token)}")
            .build()
        return try {
            rawClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return null
                val obj = JSONObject(resp.body?.string() ?: "")
                if (obj.optInt("code", 0) != 0) return null
                ModelPool.parse(obj.optJSONObject("data") ?: obj)  // 信封/裸 JSON 双兼容（对齐桌面端；服务端 10a7b1a 前为裸格式）
            }
        } catch (e: Exception) {
            null
        }
    }

    /** 服务端元信息：GET /api/v1/meta → 返回 data 对象原样（含 server 字段标识 kimi/claude/codex 桥）。
     *  checkAuth 已容忍 data 缺席/非对象（返回空 JSONObject）；旧服务端无此接口时抛异常，由调用方兜底 */
    fun getMeta(server: String, token: String): JSONObject {
        val req = builder(server, token, "/api/v1/meta").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            return checkAuth(resp.code, body)
        }
    }

    fun listWorkspaces(server: String, token: String): List<WorkspaceItem> {
        val req = builder(server, token, "/api/v1/workspaces").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val items = data.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<WorkspaceItem>()
            for (i in 0 until items.length()) {
                val w = items.getJSONObject(i)
                out.add(
                    WorkspaceItem(
                        id = w.optString("id"),
                        name = w.optString("name", "").ifEmpty { w.optString("root", "") },
                        root = w.optString("root", ""),
                        sessionCount = w.optInt("session_count", 0)
                    )
                )
            }
            return out
        }
    }

    /** 登记新工作区（主机目录）：POST /api/v1/workspaces {path}。目录不存在抛 ApiException。 */
    fun createWorkspace(server: String, token: String, path: String): WorkspaceItem {
        val payload = JSONObject().put("path", path.trim())
        val req = builder(server, token, "/api/v1/workspaces")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return WorkspaceItem(
                id = data.optString("id"),
                name = data.optString("name", "").ifEmpty { data.optString("root", "") },
                root = data.optString("root", ""),
                sessionCount = data.optInt("session_count", 0)
            )
        }
    }

    fun createSession(
        server: String, token: String, workspace: WorkspaceItem,
        permissionMode: String = "", model: String = ""
    ): SessionItem {
        val md = JSONObject().put("cwd", workspace.root)
        // 本机档案里的 permission_mode/model 降级为「新建会话默认值」：随建会话 metadata 下发，
        // 空串（未知）不下发，由服务端/CLI 默认决定
        if (permissionMode.isNotEmpty()) md.put("permission_mode", permissionMode)
        if (model.isNotEmpty()) md.put("model", model)
        val payload = JSONObject()
            .put("metadata", md)
            .put("workspace_id", workspace.id)
        val req = builder(server, token, "/api/v1/sessions")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return SessionItem(
                id = data.getString("id"),
                title = data.optString("title", "").ifEmpty { "（新会话）" },
                updatedAt = data.optString("updated_at", ""),
                busy = false,
                workspaceId = data.optString("workspace_id", workspace.id)
            )
        }
    }

    /** 拉一页历史消息；beforeId 非空时向前翻页。
     * 优先 v2.7.0 turns 端点（GET /agents/main/turns，before_ordinal 翻页）；
     * 服务端无该路由（旧版服务端 / 桥）时回退旧 GET /messages（before_id 翻页）。
     * 与桌面 470f847 同款（API27-A）。 */
    fun getMessages(server: String, token: String, sessionId: String, beforeId: String? = null): MessagesPage {
        try {
            return getMessagesTurns(server, token, sessionId, beforeId)
        } catch (e: ApiException) {
            if (e.httpCode != 404) throw e
        }
        try {
            var url = "/api/v1/sessions/$sessionId/messages?page_size=$MESSAGES_PAGE_SIZE"
            if (beforeId != null) url += "&before_id=" + URLEncoder.encode(beforeId, "UTF-8")
            val req = builder(server, token, url).build()
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string() ?: ""
                val data = checkAuth(resp.code, body)
            val items = data.optJSONArray("items") ?: JSONArray()
                // API 返回最新在前，最旧一条原始消息在末尾，作为下一次 before_id 的锚点
                val oldestRawId = if (items.length() > 0) items.getJSONObject(items.length() - 1).optString("id") else null
                val out = ArrayList<HistoryMessage>()
                for (i in 0 until items.length()) {
                    val m = items.getJSONObject(i)
                    val role = m.optString("role", "")
                    if (role != "user" && role != "assistant") continue
                    val content = m.optJSONArray("content") ?: continue
                    val sb = StringBuilder()
                    var imageFileId = ""
                    for (j in 0 until content.length()) {
                        val block = content.optJSONObject(j) ?: continue
                        when (block.optString("type")) {
                            // 只渲染 text 块；thinking 等其余块不进入正文
                            "text" -> {
                                val text = block.optString("text", "")
                                // 隐藏系统注入的用户消息块（日期提醒、cron 信封等），与官方 web UI 一致
                                if (role == "user" && isSystemInjected(text)) continue
                                if (text.isEmpty()) continue
                                if (sb.isNotEmpty()) sb.append('\n')
                                sb.append(text)
                            }
                            // image 块单独提取 file_id（取首个非空；source.kind="file"）
                            "image" -> {
                                if (imageFileId.isEmpty()) {
                                    val fid = block.optJSONObject("source")?.optString("file_id", "").orEmpty()
                                    if (fid.isNotEmpty()) imageFileId = fid
                                }
                            }
                        }
                    }
                    // 所有块都被过滤的消息整条不显示；纯图片消息（无 text 块）保留
                    if (sb.isNotEmpty() || imageFileId.isNotEmpty()) {
                        out.add(HistoryMessage(m.optString("id"), role, sb.toString(), m.optString("created_at", ""), imageFileId))
                    }
                }
                // API 返回最新在前，反转为时间正序（最旧在上）再渲染
                return MessagesPage(
                    items = out.asReversed(),
                    oldestRawId = oldestRawId,
                    rawCount = items.length(),
                    hasMore = items.length() >= MESSAGES_PAGE_SIZE
                )
            }
        } catch (e: ApiException) {
            if (e.httpCode != 404) throw e
            // native kimi（:58627）无 turns 也无 messages 历史路由（双 404）：
            // 不抛错中断会话页，返回空页降级；历史由客户端 WS 帧缓存兜底
            // （ChatActivity.wsFrameCache），顺序为到达序 → orderingReliable=false
            return MessagesPage(emptyList(), null, 0, false, orderingReliable = false)
        }
    }

    /** 系统注入内容特征：以 <system-reminder>、<cron-fire 或 <notification 开头（允许前导空白） */
    private fun isSystemInjected(text: String): Boolean {
        val t = text.trimStart()
        return t.startsWith("<system-reminder>") || t.startsWith("<cron-fire") || t.startsWith("<notification")
    }

    /** 读取会话 profile（agent_config） */
    fun getProfile(server: String, token: String, sessionId: String): SessionProfile {
        val req = builder(server, token, "/api/v1/sessions/$sessionId/profile").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val ac = data.optJSONObject("agent_config") ?: JSONObject()
            return SessionProfile(
                planMode = ac.optBoolean("plan_mode", false),
                swarmMode = ac.optBoolean("swarm_mode", false),
                permissionMode = ac.optString("permission_mode", "manual"),
                model = ac.optString("model", ""),
                thinking = ac.optString("thinking", ""),
                goalObjective = ac.optString("goal_objective", "")
            )
        }
    }

    /** 更新会话 agent_config（只传需要修改的字段），失败抛 ApiException。
     *  注意 v0.35.0 服务端不回显（GET 恒返回 model:""），仅确认接受；
     *  真实状态由客户端本地持久化为准（Prefs.sessionMode）。 */
    fun updateProfile(server: String, token: String, sessionId: String, agentConfig: JSONObject) {
        val payload = JSONObject().put("agent_config", agentConfig)
        val req = builder(server, token, "/api/v1/sessions/$sessionId/profile")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            checkAuth(resp.code, body)
        }
    }

    /** 上传文件：POST /api/v1/files（multipart/form-data，字段名 file），返回 data.id（file_id） */
    fun uploadFile(server: String, token: String, bytes: ByteArray, fileName: String, mimeType: String): String {
        val body = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart("file", fileName, bytes.toRequestBody(mimeType.toMediaType()))
            .build()
        val req = builder(server, token, "/api/v1/files").post(body).build()
        client.newCall(req).execute().use { resp ->
            val respBody = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, respBody)
            return data.getString("id")
        }
    }

    /** 拉取文件二进制：GET /api/v1/files/{file_id}（历史消息图片块显示用），非 2xx 抛 ApiException */
    fun fetchFile(server: String, token: String, fileId: String): ByteArray {
        val req = builder(server, token, "/api/v1/files/$fileId").build()
        client.newCall(req).execute().use { resp ->
            if (resp.code == 401 || resp.code == 403) throw ApiException(resp.code, "Token 无效或已过期（HTTP ${resp.code}）")
            if (!resp.isSuccessful) throw ApiException(resp.code, "HTTP ${resp.code}")
            return resp.body?.bytes() ?: ByteArray(0)
        }
    }

    /** 发送 prompt，返回服务端 status（"running" / "queued"；busy 时服务端排队，消息暂不进入历史）。
     *  imageFileId 非空时 content 数组前插 image 块（source.kind="file"），与 text 块混排；纯图片（text 为空）也可发 */
    fun sendPrompt(server: String, token: String, sessionId: String, text: String, model: String, modes: SessionProfile? = null, imageFileId: String? = null): String {
        val content = JSONArray()
        if (!imageFileId.isNullOrEmpty()) {
            content.put(
                JSONObject().put("type", "image")
                    .put("source", JSONObject().put("kind", "file").put("file_id", imageFileId))
            )
        }
        content.put(JSONObject().put("type", "text").put("text", text))
        val payload = JSONObject()
            .put("content", content)
            // 模式栏有会话级模型时优先；否则用全局设置
            .put("model", modes?.model?.ifEmpty { null } ?: model)
        if (modes != null) {
            // 与官方 Web UI / macOS 版一致：模式随每条 prompt 顶层下发
            // （v0.35.0 的 GET /profile 不回显 agent_config）
            payload.put("plan_mode", modes.planMode)
            payload.put("swarm_mode", modes.swarmMode)
            payload.put("permission_mode", modes.permissionMode)
        }
        val req = builder(server, token, "/api/v1/sessions/$sessionId/prompts")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return data.optString("status", "running")
        }
    }

    /** 会话动作：POST /api/v1/sessions/{id}:{action}（compact/archive/fork/abort），返回 data；
     *  业务错误（如空历史 compact 的 40910）抛 ApiException */
    fun sessionAction(
        server: String,
        token: String,
        sessionId: String,
        action: String,
        body: JSONObject? = null
    ): JSONObject {
        val payload = (body ?: JSONObject()).toString()
        val req = builder(server, token, "/api/v1/sessions/$sessionId:$action")
            .post(payload.toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val respBody = resp.body?.string() ?: ""
            return checkAuth(resp.code, respBody)
        }
    }

    /** 查询会话异步操作状态：GET /api/v1/sessions/{sessionId}/operations/{operationId} */
    fun getSessionOperation(server: String, token: String, sessionId: String, operationId: String): JSONObject {
        val req = builder(server, token, "/api/v1/sessions/$sessionId/operations/$operationId").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            return checkAuth(resp.code, body)
        }
    }

    /** 归档会话：POST /api/v1/sessions/{id}:archive（官方 kimi 服务端与桥均支持） */
    fun archiveSession(server: String, token: String, sessionId: String) {
        sessionAction(server, token, sessionId, "archive")
    }

    /** 删除会话：POST /api/v1/sessions/{id}:delete（仅桥主机支持，可 :restore 恢复） */
    fun deleteSession(server: String, token: String, sessionId: String) {
        sessionAction(server, token, sessionId, "delete")
    }

    /** 恢复会话：POST /api/v1/sessions/{id}:restore（仅桥主机支持，回到主列表） */
    fun restoreSession(server: String, token: String, sessionId: String) {
        sessionAction(server, token, sessionId, "restore")
    }

    /**
     * 裁剪会话：v2.7.0 服务端 :undo 改为按 turn 截断（body {turn_id}，从该 turn 起连同其后全部移除）；
     * 先经 turns 定位第 count 条（从后数）user turn 的 turn_id（user turn 不足 count 条时截到最早一条）；
     * turns/:undo 新语义不可用（旧服务端，路由 404 或 200+unsupported action）回退旧 {count} 形式
     * （无可 undo 时 40911）。与桌面 470f847（API27-D）同款。 */
    fun undoSession(server: String, token: String, sessionId: String, count: Int) {
        try {
            val turnId = findUndoTurnId(server, token, sessionId, count)
            if (turnId.isNotEmpty()) {
                val req = builder(server, token, "/api/v1/sessions/$sessionId:undo")
                    .post(JSONObject().put("turn_id", turnId).toString().toRequestBody(JSON))
                    .build()
                client.newCall(req).execute().use { resp ->
                    checkAuth(resp.code, resp.body?.string() ?: "")
                }
                return
            }
        } catch (e: ApiException) {
            if (!isRouteUnsupported(e)) throw e
        }
        val payload = JSONObject().put("count", count)
        val req = builder(server, token, "/api/v1/sessions/$sessionId:undo")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            checkAuth(resp.code, resp.body?.string() ?: "")
        }
    }

    /** 定位 :undo turn_id 目标：从最新往前数第 count 个 user turn（origin.kind=user）；不足时取最早一个 */
    private fun findUndoTurnId(server: String, token: String, sessionId: String, count: Int): String {
        val req = builder(server, token, "/api/v1/sessions/$sessionId/agents/main/turns?page_size=200").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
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
    }

    /** v2.7.0 断代判定（与桌面 isRouteUnsupported 同款）：路由不存在（HTTP 404），
     *  或动作端点不识别该动作（HTTP 200 包业务错误 "unsupported action"） */
    fun isRouteUnsupported(e: ApiException): Boolean {
        if (e.httpCode == 404) return true
        return e.httpCode == 200 && (e.message ?: "").contains("unsupported action")
    }

    /** 会话详情兜底取上下文用量：usage.context_tokens / context_limit（实测该字段可能全 0，仅作兜底） */
    fun getSessionUsage(server: String, token: String, sessionId: String): Pair<Long, Long> {
        val req = builder(server, token, "/api/v1/sessions/$sessionId").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val usage = data.optJSONObject("usage") ?: return 0L to 0L
            return usage.optLong("context_tokens", 0) to usage.optLong("context_limit", 0)
        }
    }

    /** 会话详情（GET /api/v1/sessions/{id}）：bridge-mode-truth 起下发服务端记录的
     *  permission_mode/model（空串=未知；旧桥无字段同样解析为空=未知，调用方整体回落本地档案行为）。
     *  404/网络失败抛异常由调用方静默降级。 */
    fun getSession(server: String, token: String, sessionId: String): SessionItem {
        val req = builder(server, token, "/api/v1/sessions/$sessionId").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return SessionItem(
                id = data.optString("id", sessionId),
                title = data.optString("title", ""),
                updatedAt = data.optString("updated_at", ""),
                busy = data.optBoolean("busy", false),
                workspaceId = data.optString("workspace_id", ""),
                permissionMode = data.optString("permission_mode", ""),
                model = data.optString("model", ""),
                capabilities = SessionCapabilities.parseFromSessionDetail(data)
            )
        }
    }

    /** 重命名会话：POST /sessions/{id}/profile，body 为顶层 title 字段（不是 metadata.title，已实测） */
    fun renameSession(server: String, token: String, sessionId: String, title: String) {
        val payload = JSONObject().put("title", title)
        val req = builder(server, token, "/api/v1/sessions/$sessionId/profile")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            checkAuth(resp.code, body)
        }
    }

    /** bridge-pin 显式重命名结果：回显服务端落定的 title 与 title_pinned */
    data class RenamedTitle(val title: String, val pinned: Boolean)

    /**
     * 显式重命名（bridge-pin 契约）：PATCH /sessions/{id}/title，body {"title": "..."}。
     * 非空 title → 写 meta.title 并置 title_pinned=true（最高优先级，CLI 改 native 标题不再跟随）；
     * 空 title（空白串）→ 解除锁定回落自动（native 会话下次列表重新播种当时 native 标题）。
     * 端点不存在（旧桥，HTTP 404 / 200+unsupported action）抛 ApiException 由 isRouteUnsupported 判定，
     * 调用方可回退 POST /sessions/{id}/profile。
     */
    fun patchSessionTitle(server: String, token: String, sessionId: String, title: String): RenamedTitle {
        val payload = JSONObject().put("title", title)
        val req = builder(server, token, "/api/v1/sessions/$sessionId/title")
            .patch(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return RenamedTitle(
                title = data.optString("title", title),
                pinned = data.optBoolean("title_pinned", title.isNotEmpty())
            )
        }
    }

    /** 拉取服务端 prompt 队列状态（busy 时 POST 返回 queued，消息暂不进历史）。
     *  以服务端队列为真相来源，用于重进会话/重启后恢复“排队中”气泡；
     *  data.active 是当前正在执行的 prompt（v0.37.2，不在 queued[] 里）。异常向上抛，由调用方降级。 */
    fun listQueuedPrompts(server: String, token: String, sessionId: String): PromptQueue {
        val req = builder(server, token, "/api/v1/sessions/$sessionId/prompts?status=queued").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return parsePromptQueue(data)
        }
    }

    /**
     * 纯函数（FIX-ACTIVE-SYSTEM，与桌面端 Api.parsePromptQueue 对等）：解析 GET /sessions/{id}/prompts?status=queued
     * 的 data 负载 → PromptQueue。规则：
     * - queued[]：跳过系统注入幻影条目（isSystemInjected，保持旧行为不显示），其余按 promptText → QueuedPrompt；
     * - active：**存在即忙**——只要 active 是 JSON 对象，即使文本为空或全为幻影系统注入，也产出
     *   QueuedPrompt(system=true)（text 置空，调用方不得显示成用户气泡），绝不因文本被滤空而返回 null
     *   （忙闲判定的真相来源是 active 对象是否存在）；active 缺席/null/非对象 → null（空闲）。
     */
    fun parsePromptQueue(data: JSONObject): PromptQueue {
        val queued = data.optJSONArray("queued") ?: JSONArray()
        val out = ArrayList<QueuedPrompt>()
        for (i in 0 until queued.length()) {
            val q = queued.optJSONObject(i) ?: continue
            val text = promptText(q)
            if (text.isEmpty() || isSystemInjected(text)) continue
            val id = q.optString("prompt_id").ifEmpty { q.optString("id") }
            out.add(QueuedPrompt(text, q.optString("created_at", ""), id))
        }
        val activeObj = if (data.isNull("active")) null else data.optJSONObject("active")
        val activeId = activeObj?.let { it.optString("prompt_id").ifEmpty { it.optString("id") } }.orEmpty()
        val activeText = promptText(activeObj)
        val active = when {
            activeObj == null -> null
            activeText.isNotEmpty() && !isSystemInjected(activeText) ->
                QueuedPrompt(activeText, activeObj.optString("created_at", ""), activeId)
            else -> QueuedPrompt("", activeObj.optString("created_at", ""), activeId, system = true)
        }
        return PromptQueue(out, active)
    }

    /** 将排队 prompt 移入当前 turn（不中止当前 turn）；仅服务端明确返回 steered=true 时成功 */
    fun steerPrompt(server: String, token: String, sessionId: String, promptId: String): Boolean {
        val payload = JSONObject().put("prompt_ids", JSONArray().put(promptId))
        val req = builder(server, token, "/api/v1/sessions/$sessionId/prompts:steer")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            return data.optBoolean("steered", false)
        }
    }

    /** 从 prompt 对象的 content 数组提取全部 text 块（换行连接）；content 为纯字符串（旧/异构队列契约）时直接取 */
    private fun promptText(q: JSONObject?): String {
        if (q == null) return ""
        val content = q.optJSONArray("content") ?: return q.optString("content", "")
        val sb = StringBuilder()
        for (j in 0 until content.length()) {
            val block = content.optJSONObject(j) ?: continue
            if (block.optString("type") == "text") {
                val text = block.optString("text", "")
                if (text.isEmpty()) continue
                if (sb.isNotEmpty()) sb.append('\n')
                sb.append(text)
            }
        }
        return sb.toString()
    }

    /** 轮询待审批项（status=pending），异常向上抛 */
    /** v2.7.0：GET /interactions?status=pending 取代 /approvals+/questions（404 回退旧端点，API27-A） */
    private fun fetchInteractions(server: String, token: String, sessionId: String): Pair<List<ApprovalItem>, List<QuestionItem>>? {
        val req = builder(server, token, "/api/v1/sessions/$sessionId/interactions?status=pending").build()
        try {
            client.newCall(req).execute().use { resp ->
                val body = resp.body?.string() ?: ""
                if (resp.code == 404) return null
                val data = checkAuth(resp.code, body)
                val items = data.optJSONArray("items") ?: JSONArray()
                val approvals = ArrayList<ApprovalItem>()
                val questions = ArrayList<QuestionItem>()
                for (i in 0 until items.length()) {
                    val it0 = items.optJSONObject(i) ?: continue
                    val id = it0.optString("interaction_id")
                    val request = it0.optJSONObject("request") ?: JSONObject()
                    when (it0.optString("kind")) {
                        "approval" -> {
                            val display = request.optJSONObject("tool_input_display") ?: JSONObject()
                            val optArr = display.optJSONArray("options") ?: JSONArray()
                            val options = ArrayList<QuestionOption>()
                            for (j in 0 until optArr.length()) {
                                val o = optArr.optJSONObject(j) ?: continue
                                options.add(QuestionOption(o.optString("id"), o.optString("label", ""), o.optString("description", "")))
                            }
                            approvals.add(ApprovalItem(
                                id = id,
                                toolName = request.optString("tool_name", ""),
                                action = request.optString("action", ""),
                                summary = display.optString("summary", "").ifEmpty { display.optString("command", "") },
                                createdAt = it0.optString("created_at", ""),
                                displayKind = display.optString("kind", ""),
                                plan = display.optString("plan", ""),
                                options = options
                            ))
                        }
                        "question" -> {
                            val qs = request.optJSONArray("questions") ?: JSONArray()
                            val entries = ArrayList<QuestionEntry>()
                            for (j in 0 until qs.length()) {
                                val q = qs.optJSONObject(j) ?: continue
                                val opts = q.optJSONArray("options") ?: JSONArray()
                                val options = ArrayList<QuestionOption>()
                                for (k in 0 until opts.length()) {
                                    val o = opts.optJSONObject(k) ?: continue
                                    options.add(QuestionOption(o.optString("id"), o.optString("label", ""), o.optString("description", "")))
                                }
                                entries.add(QuestionEntry(q.optString("id"), q.optString("question", ""), q.optString("header", ""), options, q.optBoolean("allow_other", false)))
                            }
                            if (entries.isNotEmpty()) questions.add(QuestionItem(id, entries))
                        }
                    }
                }
                return approvals to questions
            }
        } catch (e: ApiException) {
            if (e.httpCode == 404) return null
            throw e
        }
    }

    fun listPendingApprovals(server: String, token: String, sessionId: String): List<ApprovalItem> {
        fetchInteractions(server, token, sessionId)?.let { return it.first }
        val req = builder(server, token, "/api/v1/sessions/$sessionId/approvals?status=pending").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val items = data.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<ApprovalItem>()
            for (i in 0 until items.length()) {
                val a = items.getJSONObject(i)
                val display = a.optJSONObject("tool_input_display")
                val optArr = display?.optJSONArray("options") ?: JSONArray()
                val options = ArrayList<QuestionOption>()
                for (j in 0 until optArr.length()) {
                    val o = optArr.optJSONObject(j) ?: continue
                    options.add(
                        QuestionOption(
                            id = o.optString("id"),
                            label = o.optString("label", ""),
                            description = o.optString("description", "")
                        )
                    )
                }
                out.add(
                    ApprovalItem(
                        id = a.optString("approval_id"),
                        toolName = a.optString("tool_name", ""),
                        action = a.optString("action", ""),
                        summary = display?.optString("summary", "") ?: "",
                        createdAt = a.optString("created_at", ""),
                        displayKind = display?.optString("kind", "") ?: "",
                        plan = display?.optString("plan", "") ?: "",
                        options = options
                    )
                )
            }
            return out
        }
    }

    /** 响应审批：decision 为 approved / rejected；
     *  feedback（驳回附言）与 selectedLabel（批准时选中的选项 label，plan_review 场景）非空才随请求下发 */
    fun respondApproval(server: String, token: String, sessionId: String, approvalId: String, decision: String, feedback: String? = null, selectedLabel: String? = null) {
        val payload = JSONObject().put("decision", decision)
        if (!feedback.isNullOrEmpty()) payload.put("feedback", feedback)
        if (!selectedLabel.isNullOrEmpty()) payload.put("selected_label", selectedLabel)
        // v2.7.0：POST /interactions/{id}（body 带 kind）优先，404 回退旧 /approvals/{id}
        val p2 = JSONObject(payload.toString()).put("kind", "approval")
        val req2 = builder(server, token, "/api/v1/sessions/$sessionId/interactions/$approvalId")
            .post(p2.toString().toRequestBody(JSON)).build()
        try {
            client.newCall(req2).execute().use { resp ->
                val body = resp.body?.string() ?: ""
                if (resp.code != 404) { checkAuth(resp.code, body); return }
            }
        } catch (e: ApiException) { if (e.httpCode != 404) throw e }
        val req = builder(server, token, "/api/v1/sessions/$sessionId/approvals/$approvalId")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            checkAuth(resp.code, body)
        }
    }

    /** 轮询待回答问答（status=pending，pending_interaction="question" 场景），异常向上抛 */
    fun listPendingQuestions(server: String, token: String, sessionId: String): List<QuestionItem> {
        fetchInteractions(server, token, sessionId)?.let { return it.second }
        val req = builder(server, token, "/api/v1/sessions/$sessionId/questions?status=pending").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val items = data.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<QuestionItem>()
            for (i in 0 until items.length()) {
                val item = items.optJSONObject(i) ?: continue
                val qs = item.optJSONArray("questions") ?: JSONArray()
                val entries = ArrayList<QuestionEntry>()
                for (j in 0 until qs.length()) {
                    val q = qs.optJSONObject(j) ?: continue
                    val opts = q.optJSONArray("options") ?: JSONArray()
                    val options = ArrayList<QuestionOption>()
                    for (k in 0 until opts.length()) {
                        val o = opts.optJSONObject(k) ?: continue
                        options.add(
                            QuestionOption(
                                id = o.optString("id"),
                                label = o.optString("label", ""),
                                description = o.optString("description", "")
                            )
                        )
                    }
                    entries.add(
                        QuestionEntry(
                            id = q.optString("id"),
                            question = q.optString("question", ""),
                            header = q.optString("header", ""),
                            options = options,
                            allowOther = q.optBoolean("allow_other", false)
                        )
                    )
                }
                if (entries.isNotEmpty()) {
                    out.add(QuestionItem(item.optString("question_id"), entries))
                }
            }
            return out
        }
    }

    /** 提交问答回答：answers 形如 {"<问题id>":{"kind":"single","option_id":"..."} / {"kind":"other","text":"..."} / {"kind":"skipped"} */
    fun respondQuestion(server: String, token: String, sessionId: String, questionId: String, answers: JSONObject) {
        val payload = JSONObject().put("answers", answers)
        val p2 = JSONObject(payload.toString()).put("kind", "question")
        val req2 = builder(server, token, "/api/v1/sessions/$sessionId/interactions/$questionId")
            .post(p2.toString().toRequestBody(JSON)).build()
        try {
            client.newCall(req2).execute().use { resp ->
                val body = resp.body?.string() ?: ""
                if (resp.code != 404) { checkAuth(resp.code, body); return }
            }
        } catch (e: ApiException) { if (e.httpCode != 404) throw e }
        val req = builder(server, token, "/api/v1/sessions/$sessionId/questions/$questionId")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            checkAuth(resp.code, body)
        }
    }

    /** 拉取待处理收件箱：GET {baseUrl}/api/v1/inbox（带 Bearer 读 token，未配置 token 时维持无鉴权），
     *  响应顶层为 {counts, items}（非 checkAuth 的 {code,data} 包裹）。
     *  kind ∈ merge_approval|blocked_task|lost_attempt|lease_expired；severity ∈ high|medium|low */
    fun fetchInbox(baseUrl: String = inboxBaseUrl): InboxResponse {
        val req = ledgerRead("$baseUrl/api/v1/inbox").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${body.take(200)}")
            val obj = JSONObject(body)
            val c = obj.optJSONObject("counts") ?: JSONObject()
            val counts = InboxCounts(
                mergeApprovals = c.optInt("merge_approvals", 0),
                blockedTasks = c.optInt("blocked_tasks", 0),
                lostAttempts = c.optInt("lost_attempts", 0),
                leaseExpiredAttempts = c.optInt("lease_expired_attempts", 0)
            )
            val items = obj.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<InboxItem>()
            for (i in 0 until items.length()) {
                val e = items.optJSONObject(i) ?: continue
                out.add(
                    InboxItem(
                        kind = e.optString("kind"),
                        severity = e.optString("severity", "low"),
                        attemptId = e.optString("attempt_id", ""),
                        taskId = e.optString("task_id", ""),
                        taskTitle = e.optString("task_title", ""),
                        status = e.optString("status", ""),
                        hostId = e.optString("host_id", ""),
                        sessionId = e.optString("session_id", ""),
                        headSha = e.optString("head_sha", ""),
                        targetBranch = e.optString("target_branch", ""),
                        mrPrefix = e.optString("mr_prefix", "").ifEmpty { e.optString("task_id", "") },
                        sessionKey = e.optString("session_key", ""),
                        approvalToken = e.optString("approval_token", ""),
                        approvalExpiresAt = e.optString("approval_expires_at", ""),
                        riskTier = e.optString("risk_tier", ""),
                        riskHits = parseRiskHits(e.optJSONObject("risk_report")),
                        llmReview = parseLlmReview(e),
                        g15Token = e.optString("g15_token", ""),
                        g15ExpiresAt = e.optString("g15_expires_at", ""),
                        anomalyFlags = parseAnomalyFlags(e),
                        planId = e.optString("plan_id", "").ifEmpty { e.optString("plan_prefix", "") },
                        objective = e.optString("objective", ""),
                        runMode = e.optString("run_mode", ""),
                        runAt = e.optString("run_at", ""),
                        assignedRoute = e.optString("assigned_route", ""),
                        reason = e.optString("reason", ""),
                        stageCount = e.optInt("stage_count", 0),
                        count = e.optInt("count", 0),
                        blocked = e.optBoolean("blocked", false),
                        raw = e
                    )
                )
            }
            return InboxResponse(counts, out)
        }
    }

    /** g15_approval 的 llm_review → LlmReview（只取 verdict/reason/model_id/elapsed_s/is_precheck；空视为 null） */
    private fun parseLlmReview(entry: JSONObject): LlmReview? {
        val review = entry.optJSONObject("llm_review") ?: return null
        val parsed = LlmReview(
            verdict = review.optString("verdict", ""),
            reason = review.optString("reason", ""),
            modelId = review.optString("model_id", "").ifEmpty { review.optString("model", "") },
            elapsedS = review.optString("elapsed_s", "").ifEmpty { review.optString("elapsed", "") },
            isPrecheck = review.optBoolean("is_precheck", false)
        )
        return parsed.takeIf { it.present }
    }

    /** risk_report {hits:[{check,severity,detail}]} → 列表（服务端已截前 3 条，这里只取字段） */
    private fun parseRiskHits(report: JSONObject?): List<RiskHit> {
        val hits = report?.optJSONArray("hits") ?: return emptyList()
        val out = ArrayList<RiskHit>()
        for (i in 0 until hits.length()) {
            val h = hits.optJSONObject(i) ?: continue
            out.add(
                RiskHit(
                    check = h.optString("check", ""),
                    severity = h.optString("severity", ""),
                    detail = h.optString("detail", "")
                )
            )
        }
        return out
    }

    /** g15_approval 的 anomaly_flags → 列表（服务端 approval-harden-01 / CP-ANOMALY 门槛）。
     *  兼容两种载荷：字符串数组（纯 flag 名）与对象数组（{flag|name|check, detail}）；
     *  条目缺席时兜底查 risk_report.anomaly_flags；解析不出任何有效条目一律按空（无弹窗直批）。 */
    private fun parseAnomalyFlags(entry: JSONObject): List<AnomalyFlag> {
        val arr = entry.optJSONArray("anomaly_flags")
            ?: entry.optJSONObject("risk_report")?.optJSONArray("anomaly_flags")
            ?: return emptyList()
        val out = ArrayList<AnomalyFlag>()
        for (i in 0 until arr.length()) {
            when (val e = arr.opt(i)) {
                is String -> if (e.isNotEmpty()) out.add(AnomalyFlag(flag = e))
                is JSONObject -> out.add(
                    AnomalyFlag(
                        flag = e.optString("flag", "").ifEmpty { e.optString("name", "") }
                            .ifEmpty { e.optString("check", "") },
                        detail = e.optString("detail", "")
                    )
                )
            }
        }
        return out.filter { it.flag.isNotEmpty() || it.detail.isNotEmpty() }
    }

    /** 从错误响应体提取服务端 msg（兼容 {"msg"} 与 FastAPI {"detail"} 两种包裹）。
     *  非 2xx 时 detail/msg 原样返回（服务端提示即用户指引）；detail 为对象/数组
     *  时原样序列化（FastAPI 422 校验错误为数组），不裸显 "HTTP 500"。 */
    internal fun serverMsg(code: Int, body: String): String {
        if (code != 200) {
            return try {
                val obj = JSONObject(body)
                val msg = when (val m = obj.opt("msg")) {
                    is String -> m
                    null, JSONObject.NULL -> ""
                    else -> m.toString()
                }
                if (msg.isNotEmpty()) return msg
                val detail = obj.opt("detail")
                when (detail) {
                    is String -> if (detail.isNotEmpty()) return detail
                    null, JSONObject.NULL -> Unit
                    // 422 校验错误 detail 为对象/数组：原样序列化展示，不吞
                    else -> return detail.toString()
                }
                "HTTP $code"
            } catch (e: Exception) {
                "HTTP $code: ${body.take(200)}"
            }
        }
        return try {
            val obj = JSONObject(body)
            val code0 = obj.optInt("code", 0)
            if (code0 != 0) obj.optString("msg", "服务器返回错误 code=$code0") else ""
        } catch (e: Exception) {
            ""
        }
    }

    /** 批准合并：POST {baseUrl}/api/v1/approve {"mr_prefix","token"}（token 为 inbox 下发的一次性批准凭证） */
    fun approveInbox(mrPrefix: String, token: String, baseUrl: String = inboxBaseUrl) {
        val payload = JSONObject().put("mr_prefix", mrPrefix).put("token", token)
        val req = ledgerWrite("$baseUrl/api/v1/approve")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val msg = serverMsg(resp.code, body)
            if (msg.isNotEmpty()) throw ApiException(resp.code, msg)
        }
    }

    /** G1.5 二次批准（FIX-27a）：POST /api/v1/approve {mr_prefix, token, kind:"g15_approval"}，成功返回 {"ok":true,"g15":true}。
     *  CP-ANOMALY（approval-harden-01）：命中 anomaly_flags 时批2 必须显式确认，
     *  带 confirm_anomaly=true + confirm_note（≥10字），否则服务端 409「批2须显式确认:confirm_anomaly=true」。 */
    fun approveG15(
        mrPrefix: String,
        token: String,
        confirmAnomaly: Boolean = false,
        confirmNote: String = "",
        baseUrl: String = inboxBaseUrl
    ) {
        // kind 必须为 g15_approval（批2）：服务端对 approved 态 MR 收到 merge_approval 会 409
        val payload = JSONObject()
            .put("mr_prefix", mrPrefix)
            .put("token", token)
            .put("kind", "g15_approval")
        if (confirmAnomaly) {
            payload.put("confirm_anomaly", true)
            payload.put("confirm_note", confirmNote)
        }
        val req = ledgerWrite("$baseUrl/api/v1/approve")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val msg = serverMsg(resp.code, body)
            if (msg.isNotEmpty()) throw ApiException(resp.code, msg)
        }
    }

    /** 任务动作：POST {baseUrl}/api/v1/tasks/{prefix}/action {"action":..., "note"?:...}
     *  动作约定：blocked_task → redispatch/cancel；lost_attempt/lease_expired → takeover
     *  note：人工重派附言，服务端注入工人下一轮 prompt（FIX-NOTE-REPLAY） */
    fun taskAction(taskPrefix: String, action: String, note: String = "", baseUrl: String = inboxBaseUrl) {
        val payload = JSONObject().put("action", action)
        if (note.isNotBlank()) payload.put("note", note.trim())
        val req = ledgerWrite("$baseUrl/api/v1/tasks/$taskPrefix/action")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val msg = serverMsg(resp.code, body)
            if (msg.isNotEmpty()) throw ApiException(resp.code, msg)
        }
    }

    /** 自动合并放量状态：GET /api/v1/auto-merge/status（shadow_gate_status 全量，供卡面展示） */
    fun fetchAutoMergeStatus(baseUrl: String = inboxBaseUrl): AutoMergeStatus {
        val req = Request.Builder().url("$baseUrl/api/v1/auto-merge/status").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${body.take(200)}")
            val obj = JSONObject(body)
            // shadow_gate_status 可能内嵌为子对象，也可能直接平铺在顶层
            val g = obj.optJSONObject("shadow_gate_status") ?: obj
            val target = g.optInt("shadow_target", 0).let { if (it == 0) g.optInt("target", 0) else it }
            return AutoMergeStatus(
                shadowTrueCount = g.optInt("shadow_true_count", 0),
                shadowTarget = target,
                wrongCount = g.optInt("wrong_count", 0),
                eligible = g.optBoolean("eligible", false),
                canaryEnabled = g.optBoolean("canary_enabled", false)
            )
        }
    }

    /** 开关自动合并 canary：POST /api/v1/auto-merge/canary {enabled, force}（bearer 链鉴权） */
    fun setAutoMergeCanary(enabled: Boolean, force: Boolean = false, baseUrl: String = inboxBaseUrl) {
        val payload = JSONObject().put("enabled", enabled).put("force", force)
        val req = ledgerWrite("$baseUrl/api/v1/auto-merge/canary")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val msg = serverMsg(resp.code, body)
            if (msg.isNotEmpty()) throw ApiException(resp.code, msg)
        }
    }

    // ---- 创意箱（deck ledger API；读请求带 Bearer 读 token，未配置 token 时无鉴权） ----

    /** 拉取创意列表：GET /api/v1/ideas?status=inbox|triaged|planned|rejected */
    fun fetchIdeas(status: String? = null, baseUrl: String = inboxBaseUrl): List<IdeaItem> {
        val url = buildString {
            append("$baseUrl/api/v1/ideas")
            if (!status.isNullOrEmpty()) append("?status=$status")
        }
        val req = ledgerRead(url).build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${body.take(200)}")
            val arr = JSONObject(body).optJSONArray("items") ?: JSONArray()
            val out = ArrayList<IdeaItem>()
            for (i in 0 until arr.length()) {
                val e = arr.optJSONObject(i) ?: continue
                out.add(
                    IdeaItem(
                        id = e.optString("id"),
                        content = e.optString("content"),
                        source = e.optString("source"),
                        createdAt = e.optString("created_at"),
                        status = e.optString("status", "inbox")
                    )
                )
            }
            return out
        }
    }

    /** 新增创意：POST /api/v1/ideas {content, source}，原文不改写 */
    fun createIdea(content: String, source: String, baseUrl: String = inboxBaseUrl): IdeaItem {
        val payload = JSONObject().put("content", content).put("source", source)
        val req = ledgerWrite("$baseUrl/api/v1/ideas")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            val idea = JSONObject(body).optJSONObject("idea") ?: JSONObject()
            return IdeaItem(
                id = idea.optString("id"),
                content = idea.optString("content"),
                source = idea.optString("source"),
                createdAt = idea.optString("created_at"),
                status = idea.optString("status", "inbox")
            )
        }
    }

    /** 批量分诊：POST /api/v1/ideas/triage {ids, action: keep|merge|plan|reject, task_title?}
     *  action=plan 同步生成 draft 任务；返回 task_id（无任务时为 null） */
    fun triageIdeas(ids: List<String>, action: String, taskTitle: String? = null, baseUrl: String = inboxBaseUrl): String? {
        val payload = JSONObject().put("ids", JSONArray(ids)).put("action", action)
        if (!taskTitle.isNullOrBlank()) payload.put("task_title", taskTitle.trim())
        val req = ledgerWrite("$baseUrl/api/v1/ideas/triage")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            return JSONObject(body).optString("task_id", "").ifEmpty { null }
        }
    }

    /** 创意详情：GET /api/v1/ideas/{id}（IDEA-CORE-01；老账本无此端点抛 ApiException 404） */
    fun fetchIdeaDetail(ideaId: String, baseUrl: String = inboxBaseUrl): IdeaDetail {
        val req = ledgerRead("$baseUrl/api/v1/ideas/$ideaId").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            val idea = JSONObject(body).optJSONObject("idea") ?: JSONObject()
            val readiness = idea.optJSONObject("readiness_assessment")
            return IdeaDetail(
                id = idea.optString("id"),
                content = idea.optString("content"),
                source = idea.optString("source"),
                createdAt = idea.optString("created_at"),
                status = idea.optString("status", "inbox"),
                discussionId = idea.optString("discussion_id", ""),
                discussionSessionId = idea.optString("discussion_session_id", ""),
                latestDossierArtifactId = idea.optString("latest_dossier_artifact_id", ""),
                readiness = readiness?.let {
                    IdeaReadiness(
                        level = it.optString("readiness", "partial"),
                        constraintsSourced = it.optBoolean("constraints_sourced"),
                        blockingOpenQuestions = it.optBoolean("blocking_open_questions")
                    )
                },
                dossier = idea.optJSONObject("dossier"),
                linkedPlanId = idea.optString("linked_plan_id", "")
            )
        }
    }

    /** 开讨论：POST /api/v1/ideas/{id}/discussion {project_id?, steering_wait_seconds?}；幂等（重复点击复用现有讨论会话） */
    fun startIdeaDiscussion(
        ideaId: String,
        projectId: String? = null,
        steeringWaitSeconds: Int = 120,
        baseUrl: String = inboxBaseUrl
    ): IdeaDiscussionResult {
        val payload = JSONObject().put("steering_wait_seconds", steeringWaitSeconds)
        if (!projectId.isNullOrBlank()) payload.put("project_id", projectId.trim())
        val req = ledgerWrite("$baseUrl/api/v1/ideas/$ideaId/discussion")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            val o = JSONObject(body)
            return IdeaDiscussionResult(
                discussionId = o.optString("discussion_id", ""),
                sessionId = o.optString("session_id", ""),
                idempotent = o.optBoolean("idempotent_reuse")
            )
        }
    }

    /** Dossier 定稿：POST /api/v1/ideas/{id}/discussion/finalize {dossier}；版本化不可覆盖，同内容幂等 */
    fun finalizeIdeaDossier(ideaId: String, dossier: JSONObject, baseUrl: String = inboxBaseUrl): String {
        val payload = JSONObject().put("dossier", dossier)
        val req = ledgerWrite("$baseUrl/api/v1/ideas/$ideaId/discussion/finalize")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            return JSONObject(body).optString("dossier_artifact_id", "")
        }
    }

    /** 转 Plan：POST /api/v1/ideas/{id}/plan {owner_confirmed}；Owner 未确认绝不产生 Task（FIX-26） */
    fun ideaToPlan(ideaId: String, ownerConfirmed: Boolean = true, baseUrl: String = inboxBaseUrl): IdeaPlanResult {
        val payload = JSONObject().put("owner_confirmed", ownerConfirmed)
        val req = ledgerWrite("$baseUrl/api/v1/ideas/$ideaId/plan")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            val o = JSONObject(body)
            return IdeaPlanResult(
                planId = o.optString("plan_id", ""),
                planStatus = o.optString("plan_status", "")
            )
        }
    }

    // ---- 计划区 ----

    private fun parsePlanNodes(e: JSONObject): List<PlanNode> {
        val repoByKey = HashMap<String, String>()
        val stages = e.optJSONArray("stages")
        if (stages != null) {
            for (i in 0 until stages.length()) {
                val s = stages.optJSONObject(i) ?: continue
                repoByKey[s.optString("key", "")] = s.optString("repo", "")
            }
        }
        val arr = e.optJSONArray("nodes") ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            val o = arr.optJSONObject(i) ?: return@mapNotNull null
            PlanNode(
                nodeId = o.optString("node_id", o.optString("id", "")),
                stageKey = o.optString("stage_key", ""),
                title = o.optString("title", o.optString("id", "")),
                status = o.optString("status", ""),
                host = o.optString("host", ""),
                backend = o.optString("backend", o.optString("agent", "")),
                assignedRoute = o.optString("assigned_route", ""),
                repo = o.optString("repo", "").ifEmpty { repoByKey[o.optString("stage_key", "")] ?: "" }
            )
        }
    }

    private fun parsePlanItem(e: JSONObject): PlanItem = PlanItem(
        planId = e.optString("plan_id", "").ifEmpty { e.optString("id", "") },
        revision = e.optInt("revision", 0),
        objective = e.optString("objective", "").ifEmpty { e.optString("title", "") },
        status = e.optString("status", ""),
        statusLabel = e.optString("status_label", ""),
        runMode = e.optString("run_mode", ""),
        runAt = e.optString("run_at", ""),
        startedAt = e.optString("started_at", ""),
        completedAt = e.optString("completed_at", ""),
        assignedRoute = e.optString("assigned_route", ""),
        stageCount = if (e.has("stage_count")) e.optInt("stage_count", 0) else e.optInt("node_count", 0),
        mode = e.optString("mode", ""),
        risk = e.optString("risk", ""),
        gateOverall = e.optString("gate_overall", ""),
        blocked = e.optBoolean("blocked", false),
        reason = e.optString("reason", ""),
        approvalToken = e.optString("approval_token", ""),
        nodes = parsePlanNodes(e)
    )

    /** 计划列表：GET /api/v1/plans；端点未部署（404）抛 ApiException(404)，调用方降级到 /inbox 计划卡 */
    fun fetchPlans(baseUrl: String = inboxBaseUrl): List<PlanItem> {
        val req = ledgerRead("$baseUrl/api/v1/plans").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code == 404) throw ApiException(404, "端点未部署")
            if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${body.take(200)}")
            val arr = JSONObject(body).optJSONArray("items") ?: JSONArray()
            return (0 until arr.length()).mapNotNull { arr.optJSONObject(it)?.let(::parsePlanItem) }
        }
    }

    /** 从 /inbox 响应合成计划列表（GET /api/v1/plans 404 时的降级数据源） */
    fun plansFromInbox(resp: InboxResponse): List<PlanItem> {
        val order = mapOf("awaiting_approval" to 0, "materialized" to 1)
        return resp.items.filter { it.kind == "plan_approval" || it.kind == "plan_item" || it.kind == "batch_merge" }
            .map { e ->
                PlanItem(
                    planId = e.planId,
                    objective = e.objective.ifEmpty { e.taskTitle },
                    status = if (e.kind == "plan_approval" || e.kind == "batch_merge") "awaiting_approval" else "materialized",
                    runMode = e.runMode,
                    runAt = e.runAt,
                    assignedRoute = e.assignedRoute,
                    stageCount = e.stageCount,
                    blocked = e.blocked,
                    reason = e.reason,
                    approvalToken = e.approvalToken
                )
            }
            .sortedBy { order[it.status] ?: 2 }
    }

    /** 计划详情原始 JSON：GET /api/v1/plans/{prefix}；端点未部署返回 null（详情页只读展示列表卡字段） */
    fun fetchPlanDetail(prefix: String, baseUrl: String = inboxBaseUrl): JSONObject? {
        val req = ledgerRead("$baseUrl/api/v1/plans/$prefix").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code == 404) return null
            if (resp.code != 200) throw ApiException(resp.code, "HTTP ${resp.code}: ${body.take(200)}")
            return JSONObject(body).optJSONObject("plan") ?: JSONObject(body).optJSONObject("data") ?: JSONObject(body)
        }
    }

    /** 计划审批：POST /api/v1/plans/{prefix}/action {action: approve|reject|revise, token, reason?} */
    fun planAction(prefix: String, action: String, token: String, reason: String? = null, baseUrl: String = inboxBaseUrl) {
        val payload = JSONObject().put("action", action).put("token", token)
        if (!reason.isNullOrBlank()) payload.put("reason", reason.trim())
        val req = ledgerWrite("$baseUrl/api/v1/plans/$prefix/action")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val msg = serverMsg(resp.code, body)
            if (msg.isNotEmpty()) throw ApiException(resp.code, msg)
        }
    }

    /** 整批批准：POST /api/v1/plans/{prefix}/merge-batch {action: approve, token} */
    fun mergeBatch(prefix: String, token: String, baseUrl: String = inboxBaseUrl) {
        val payload = JSONObject().put("action", "approve").put("token", token)
        val req = ledgerWrite("$baseUrl/api/v1/plans/$prefix/merge-batch")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val msg = serverMsg(resp.code, body)
            if (msg.isNotEmpty()) throw ApiException(resp.code, msg)
        }
    }

    /** 启动计划：POST /api/v1/plans/{prefix}/start；409 缺项解析为 PlanStartResult(missing) 弹给用户 */
    fun startPlan(prefix: String, baseUrl: String = inboxBaseUrl): PlanStartResult {
        val req = ledgerWrite("$baseUrl/api/v1/plans/$prefix/start").post("{}"
            .toRequestBody(JSON)).build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code == 409) {
                var message = "启动被拦"
                val missing = ArrayList<String>()
                try {
                    val detail = JSONObject(body).opt("detail")
                    when (detail) {
                        is JSONObject -> {
                            message = detail.optString("message", message)
                            val m = detail.optJSONArray("missing") ?: JSONArray()
                            for (i in 0 until m.length()) missing.add(m.optString(i))
                        }
                        is String -> message = detail
                        else -> message = detail?.toString() ?: message
                    }
                } catch (_: Exception) {
                }
                return PlanStartResult(ok = false, message = message, missing = missing)
            }
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
            return PlanStartResult(ok = true)
        }
    }

    /** 定时/发布配置：POST /plans/{prefix}/schedule {run_mode?, run_at?, assigned_route?}
     *  （FIX-13a）；run_at 传 ISO（含时区偏移）。成功返回 null，失败抛 ApiException。 */
    fun schedulePlan(prefix: String, runMode: String?, runAt: String?, assignedRoute: String? = null,
                     baseUrl: String = inboxBaseUrl) {
        if (runMode == null && runAt == null && assignedRoute == null) return
        val payload = JSONObject()
        if (runMode != null) payload.put("run_mode", runMode)
        if (runAt != null) payload.put("run_at", runAt)
        if (assignedRoute != null && assignedRoute.isNotBlank()) payload.put("assigned_route", assignedRoute)
        val req = ledgerWrite("$baseUrl/api/v1/plans/$prefix/schedule")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code == 404) throw ApiException(404, "端点未部署")
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
        }
    }

    /** 节点改派：POST /plans/{prefix}/nodes/{node_prefix}/reassign {host, backend}
     *  （FIX-35 旧客户端 host+backend 归一为 assigned_route）。404=节点不存在/端点未部署。 */
    fun reassignPlanNode(prefix: String, nodePrefix: String, host: String, backend: String,
                         baseUrl: String = inboxBaseUrl) {
        val payload = JSONObject().put("host", host).put("backend", backend)
        val req = ledgerWrite("$baseUrl/api/v1/plans/$prefix/nodes/$nodePrefix/reassign")
            .post(payload.toString().toRequestBody(JSON))
            .build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (resp.code == 404) throw ApiException(404, "端点未部署或节点不存在")
            if (resp.code != 200) throw ApiException(resp.code, serverMsg(resp.code, body))
        }
    }

    /** 派工目录：GET /eligible-targets（ADR-REALM-v1 D2，需 Bearer token）。
     *  返回 (host, backend) 对列表；无 token 或 401 返回 null（调用方降级）。 */
    fun fetchEligibleTargets(baseUrl: String = inboxBaseUrl): List<Pair<String, String>>? {
        if (ledgerTokenProvider().isBlank()) return null
        val req = ledgerWrite("$baseUrl/api/v1/eligible-targets").build()
        return try {
            client.newCall(req).execute().use { resp ->
                if (resp.code != 200) return null
                val body = resp.body?.string() ?: return null
                val obj = JSONObject(body)
                val data = obj.optJSONObject("data") ?: obj
                val arr = data.optJSONArray("targets") ?: data.optJSONArray("items") ?: return null
                val out = ArrayList<Pair<String, String>>()
                for (i in 0 until arr.length()) {
                    val t = arr.optJSONObject(i) ?: continue
                    val host = t.optString("host", "")
                    val backend = t.optString("backend", "").ifEmpty { t.optString("agent", "") }
                    if (host.isNotEmpty() && backend.isNotEmpty()) out.add(host to backend)
                }
                out
            }
        } catch (_: Exception) {
            null
        }
    }

    /** worktree 变更清单中的单个文件：路径 + 增删行数 */
    data class ChangedFile(
        val path: String,
        val add: Int,
        val del: Int
    )

    /** worktree 变更摘要（GET /api/v1/sessions/{sid}/worktree?files_only=true 的 summary） */
    data class WorktreeSummary(
        val changedFiles: List<ChangedFile>,
        val totalAdd: Int,
        val totalDel: Int
    )

    /** 拉取会话 worktree 变更摘要（复用现有桥调用 server/token，当前活跃 profile） */
    fun fetchWorktreeSummary(server: String, token: String, sessionId: String): WorktreeSummary {
        val req = builder(server, token, "/api/v1/sessions/$sessionId/worktree?files_only=true").build()
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            val data = checkAuth(resp.code, body)
            val summary = data.optJSONObject("summary") ?: JSONObject()
            val files = summary.optJSONArray("changed_files") ?: JSONArray()
            val out = ArrayList<ChangedFile>()
            for (i in 0 until files.length()) {
                val f = files.optJSONObject(i) ?: continue
                out.add(
                    ChangedFile(
                        path = f.optString("path"),
                        add = f.optInt("add", 0),
                        del = f.optInt("del", 0)
                    )
                )
            }
            return WorktreeSummary(
                changedFiles = out,
                totalAdd = summary.optInt("total_add", 0),
                totalDel = summary.optInt("total_del", 0)
            )
        }
    }
}
