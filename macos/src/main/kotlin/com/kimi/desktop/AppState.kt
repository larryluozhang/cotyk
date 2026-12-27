package com.kimi.desktop

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.sync.Mutex
import org.json.JSONObject

data class CompactUiEffect(
    val compacting: Boolean,
    val operationId: String?,
    val notice: String? = null,
    val isSuccess: Boolean = false,
    val isError: Boolean = false,
    val refreshHistory: Boolean = false
)

private fun compactErrorReason(op: JSONObject, payload: JSONObject?): String {
    val candidates = listOfNotNull(op.optJSONObject("error"), payload?.optJSONObject("error"))
    for (err in candidates) {
        val msg = err.optString("message").ifEmpty { err.optString("msg") }
        if (msg.isNotBlank()) return msg
    }
    val stringErr = op.optString("error", "").takeIf { it.isNotBlank() && it != "null" }
        ?: payload?.optString("error", "")?.takeIf { it.isNotBlank() && it != "null" }
    if (stringErr != null) return stringErr
    return "未知原因"
}

/**
 * compact 异步终态纯函数归约：仅在收到明确终态时复位压缩中状态。
 * 非本 kind（kind 非空且非 compact）或明确不匹配的 operationId 返回 null 表示忽略。
 */
fun reduceCompactState(
    currentCompacting: Boolean,
    currentOpId: String?,
    op: JSONObject,
    sessionId: String = ""
): CompactUiEffect? {
    val p = op.optJSONObject("payload") ?: op
    val kind = (if (p.has("kind")) p else op).optString("kind", "")
    if (kind.isNotEmpty() && kind != "compact") return null
    val opSessionId = sequenceOf(
        p.optString("sessionId", ""),
        p.optString("session_id", ""),
        op.optString("sessionId", ""),
        op.optString("session_id", "")
    ).firstOrNull { it.isNotEmpty() }.orEmpty()
    if (sessionId.isNotEmpty() && opSessionId.isNotEmpty() && opSessionId != sessionId) return null
    val opId = sequenceOf(
        p.optString("operationId", ""),
        op.optString("operationId", "")
    ).firstOrNull { it.isNotEmpty() }.orEmpty()
    if (opId.isNotEmpty() && !currentOpId.isNullOrEmpty() && opId != currentOpId) return null

    val opState = sequenceOf(
        p.optString("state", ""),
        op.optString("state", "")
    ).firstOrNull { it.isNotEmpty() }.orEmpty()
    val nextOpId = opId.ifEmpty { currentOpId }
    return when (opState) {
        "accepted", "queued", "running" ->
            CompactUiEffect(compacting = true, operationId = nextOpId)
        "succeeded" -> {
            if (!currentCompacting && (currentOpId.isNullOrEmpty() || opId.isEmpty())) return null
            CompactUiEffect(
                compacting = false,
                operationId = null,
                notice = "✅ 会话历史已压缩",
                isSuccess = true,
                refreshHistory = true
            )
        }
        "failed" -> CompactUiEffect(
            compacting = false,
            operationId = null,
            notice = "压缩失败：${compactErrorReason(op, p)}",
            isError = true
        )
        "cancelled" -> CompactUiEffect(
            compacting = false,
            operationId = null,
            notice = "压缩已取消",
            isError = true
        )
        "unknown" -> CompactUiEffect(
            compacting = false,
            operationId = null,
            notice = "压缩结果待确认：请稍后检查会话或重试",
            isError = true
        )
        else -> null
    }
}

enum class Screen { Gate, Main, Inbox, Ideas, Plans }

/** 门控状态机（GateScreen 驱动）：connecting（探测中/5s 轮询）→ ok（放行主界面）
 *  | failed(reason)（连续失败达阈值或 URL 解析/fail-fast 异常，停止自动重试，留人工入口） */
sealed class GateState {
    object Connecting : GateState()
    object Ok : GateState()
    data class Failed(val reason: String) : GateState()
}

data class ChatMessage(
    val id: String,
    val role: String, // user / assistant / thinking
    val text: String,
    val queued: Boolean = false, // user 气泡：服务端排队中标记
    val executing: Boolean = false, // user 气泡：服务端正在执行（data.active，v0.37.2 起不在 queued[] 里）
    val undelivered: Boolean = false, // user 气泡：服务端已丢弃（幻影 busy 时排队 prompt 被静默丢弃，上游 #3127）
    val awaitingTurn: Boolean = false, // user 气泡：在服务端不可见队列排队（#3127），等当前任务完成后自动执行
    val timeMillis: Long = 0, // 排序用；0=未知（排到最后）
    /** 服务端历史消息中 image 块的 file_id 列表（气泡据此 GET /files/{id} 拉回显示） */
    val imageFileIds: List<String> = emptyList(),
    /** 本地回显的待发图片字节（发送后未上历史前直接显示本地图，不必回拉） */
    val localImageBytes: ByteArray? = null,
    /** 服务端排队 prompt id（排队气泡可用于实时注入） */
    val promptId: String = "",
    /** wire 历史直读：工具调用卡片（toolName 非空时气泡渲染为工具卡，对齐桥侧 ToolActivityRow 样式） */
    val toolName: String = "",
    /** wire 历史直读：工具卡是否已有结果回填 */
    val toolDone: Boolean = true,
    /** wire 历史直读：origin 注入/notify 来源消息弱化显示 */
    val muted: Boolean = false
)

/** ISO 时间戳（带偏移或 Z）转毫秒；失败返回 0 */
internal fun isoToMillis(s: String): Long {
    if (s.isEmpty()) return 0L
    return try {
        java.time.OffsetDateTime.parse(s).toInstant().toEpochMilli()
    } catch (e: Exception) {
        try { java.time.Instant.parse(s).toEpochMilli() } catch (e2: Exception) { 0L }
    }
}

/** 流式帧（WS transcript.ops 驱动）；kind=tool 时 name/state 有效，text 为摘要 */
data class StreamFrame(
    val frameId: String,
    val kind: String, // text / thinking / tool
    val role: String,
    val text: String,
    val name: String = "",
    val state: String = "" // tool: running / done
)

/** 本地乐观回显（待服务端历史确认）；按 sessionId 隔离，queued=true 表示服务端排队中 */
data class PendingEcho(
    val id: String,
    val sessionId: String,
    val text: String,
    val queued: Boolean,
    val createdAt: Long = System.currentTimeMillis(),
    val executing: Boolean = false, // 服务端正在执行（data.active 匹配）
    val undelivered: Boolean = false, // 超 60s 既不在历史也不在队列 → 服务端已丢弃
    val awaitingTurn: Boolean = false, // 超 60s 未确认但会话仍 busy → 在服务端不可见队列排队（#3127），等当前任务完成后自动执行
    /** 随本条 prompt 发送的图片 file_id（先经 uploadFile 上传）；历史确认时与 image 块 file_id 一并匹配 */
    val imageFileIds: List<String> = emptyList(),
    /** 待发图片本地字节（回显气泡直接显示，历史确认后由服务端 file_id 回拉替代） */
    val localImageBytes: ByteArray? = null
)

class AppState {
    var screen by mutableStateOf(Screen.Gate)
    var gateMessage by mutableStateOf("正在检测 Tailscale 连接…")
    var gateRetrying by mutableStateOf(false)

    /** 门控状态机当前态（gateTick 由 GateScreen 状态机循环写；failed 态显示诊断与重试/设置入口） */
    var gateState by mutableStateOf<GateState>(GateState.Connecting)

    /** 门控人工重试信号：failed 态点「重试」自增，状态机循环检测后归零重连 */
    var gateRetryNonce by mutableStateOf(0)

    var settingsOpen by mutableStateOf(false)
    var authError by mutableStateOf<String?>(null)

    /** 启动自动检查发现的新版本（非 null → 主界面上弹更新对话框） */
    var pendingUpdate by mutableStateOf<AppUpdater.UpdateInfo?>(null)

    var profiles by mutableStateOf(Prefs.profiles())
    var activeProfileId by mutableStateOf(Prefs.activeProfile()?.id ?: "")
    var model by mutableStateOf(Prefs.model())

    /** CP-SLIM-V2-D：设备配对态与可见主机清单（null=未配对或未拉取） */
    var visibleHosts by mutableStateOf<DevicePairing.VisibleHosts?>(null)
    var visibleHostsError by mutableStateOf<String?>(null)

    /** ADR-DEVICE-ENROLLMENT-001：cotyk:// 深链待消费配对链接（设置页 LaunchedEffect 消费后清空） */
    var pendingPairingDeepLink by mutableStateOf<String?>(null)

    /** 未配对时主机选择器空态引导：新装无档案/仅种子档案 且 未配对 → 引导去设置页配对。
     *  判定走 rawUrl 比较而非 serverUrl()：direct 档案空 url 会 fail-fast，空态判定绝不因配置缺失崩。 */
    val needsPairingGuidance: Boolean
        get() = !Prefs.devicePaired() && profiles.all {
            val url = it.url.trim().trimEnd('/')
            url.isEmpty() || url == Prefs.DEFAULT_SERVER
        }

    /** 各主机的全部工作区（loadSidebar 每次刷新；供工作区过滤与新会话目标选择） */
    var workspacesByProfile = mutableStateMapOf<String, List<WorkspaceItem>>()

    /** 显式选择的新会话目标（持久化；空串=从未选择，回退当前主机 + 其首个工作区） */
    var newTargetProfileId by mutableStateOf(Prefs.newTargetProfileId() ?: "")
    var newTargetWorkspaceId by mutableStateOf(Prefs.newTargetWorkspaceId() ?: "")

    var sessions = mutableStateListOf<SessionItem>()

    /** 各主机已归档会话（loadSidebar 每次刷新；供侧边栏「已归档」折叠区） */
    var archivedSessions = mutableStateListOf<SessionItem>()

    // ---- FIX-SIDEBAR-ISOLATION（2026-12-17）：每主机独立拉取/发布 + 退避 + 快照保留 ----
    /** 每台主机的最后一次侧栏快照（成功或失效保留；失败时 isStale=true，不再把该主机会话从列表删光） */
    val hostSnapshots = mutableStateMapOf<String, HostSidebarSnapshot>()
    /** 每台主机连续失败次数（退避用：成功清零；BLOCKED 不计数，置 authBlocked 停自动重试） */
    val hostFailureCounts = mutableMapOf<String, Int>()
    /** 每台主机下次允许重试的时间（epoch ms；0/缺失 = 立即可试） */
    val hostNextRetryAt = mutableMapOf<String, Long>()
    /** 每台主机当前是否 authBlocked（手动刷新/凭据变更时清除） */
    val hostAuthBlocked = mutableMapOf<String, Boolean>()
    /** 侧栏过期主机的 profileId 集合（拉取失败/退避中，显示的是旧数据）——UI 变暗+标注「离线 · 数据截至…」 */
    var staleProfiles by mutableStateOf<Set<String>>(emptySet())
    /** 主机侧栏拉取进行中数量（用于 loading 指示：任一在拉即 true） */
    var hostFetchesInFlight by mutableStateOf(0)
    internal val hostFetchMutex = Mutex()

    var activeSessionId by mutableStateOf("")
    var sessionCapabilities by mutableStateOf<Map<String, String>>(emptyMap())
    var sessionCapabilitiesLoaded by mutableStateOf(false)
    var sessionsLoading by mutableStateOf(false)
    var sidebarError by mutableStateOf<String?>(null)
    internal val sidebarRefreshRequests = Channel<Unit>(Channel.CONFLATED)
    internal val sidebarLoadMutex = Mutex()
    var ledgerUrl by mutableStateOf(Prefs.inboxUrl().trimEnd('/'))
    val ideas = IdeasState { ledgerUrl }
    val plans = PlanState { ledgerUrl }
    val ownerInbox = OwnerInboxState(
        baseUrl = { ledgerUrl },
        attention = InboxAttentionTracker(Prefs.inboxReadKeys(), Prefs.inboxNotifiedKeys(), Prefs::saveInboxAttention)
    )

    var messages = mutableStateListOf<ChatMessage>()
    var frames = mutableStateListOf<StreamFrame>()
    /** 已发送但未在服务端历史中确认的本地回显（排队中的消息不进历史，刷新时要保留） */
    var pendingEchoes = mutableStateListOf<PendingEcho>()
    /** 各会话输入框草稿（按 sessionId 隔离，切走再切回时恢复未发送文本） */
    val drafts = mutableMapOf<String, String>()
    var historyLoading by mutableStateOf(false)

    /** FIX-SEND-SCROLL：发送后置底信号。doSend 自增，消息列表 LaunchedEffect 消费后强制滚到底——
     * 用户不在底部时发送，回显落在视口外，看起来像"发出后消息消失"（本字段修复该问题） */
    var scrollToBottomNonce by mutableStateOf(0)
    /** 上一页原始 items 数达到 page_size → 前面可能还有更早历史 */
    var historyHasMore by mutableStateOf(false)
    /** 「加载更早消息」进行中 */
    var olderLoading by mutableStateOf(false)
    /** 加载过至少一页更早历史（用于区分"没有更多了"与短会话不提示） */
    var olderLoadedOnce by mutableStateOf(false)
    /** native kimi-code 会话（本机存在 wire.jsonl）的直读 reader；null=走 HTTP 拉取 */
    /** 桥归一迁移：启动时检测到旧 "Native kimi-code" 档案并已自动清理 → 一次性提示 */
    var bridgeUnifiedNotice by mutableStateOf(false)

    /** 凭据守卫拦截事件（一次性，设置页横幅复用 authError 通道展示，不阻断操作） */
    var credentialGuardNotice by mutableStateOf<String?>(null)

    /** Keychain 迁移失败告警（一次性，设置页横幅）：迁移失败绝不静默——原值保留 Properties 兜底并留 .bak 副本 */
    var keychainMigrationNotice by mutableStateOf<String?>(null)

    /** 配对档案收敛提示（一次性，设置页横幅）：跨形态软删除告知 + 同名异 identity 待选择 */
    var profileConvergeNotice by mutableStateOf<String?>(null)

    init {
        Prefs.onCredentialGuardReject = { account, source ->
            credentialGuardNotice = "已拦截一次空值覆盖凭据（$account，来源 $source）：现有凭据保留不变。若非预期请检查配对/刷新来源。"
        }
        Prefs.onKeychainMigrationFailure = { account, source ->
            keychainMigrationNotice = "凭据迁移到 Keychain 失败（$account，来源 $source）：原值已保留（Properties 兜底 + .bak 副本），功能不受影响；钥匙串不可写时建议重启或检查系统钥匙串状态。"
        }
    }

    /** 配对/刷新清单后消费一次收敛报告（PairingEnrollment.lastApplyReport → 设置页横幅）。 */
    fun consumeProfileConvergeReport() {
        val report = PairingEnrollment.consumeApplyReport()
        if (report.retiredDuplicates.isEmpty() && report.nameConflicts.isEmpty()) return
        val parts = ArrayList<String>()
        if (report.retiredDuplicates.isNotEmpty()) {
            parts.add("已将 ${report.retiredDuplicates.joinToString("、")} 的旧直连档案并入账本代理（旧档案已备份可恢复）")
        }
        if (report.nameConflicts.isNotEmpty()) {
            parts.add("检测到同名主机「${report.nameConflicts.joinToString("、")}」对应多台设备，请在下方主机档案中选择保留哪台")
        }
        profileConvergeNotice = parts.joinToString("；")
    }
    var wireReader: WireHistory.SessionReader? = null
    /** wire 直读已加载到的最早消息索引（向上翻页游标）；0=已到文件头 */
    var wireLoadedFromIndex by mutableStateOf(0)
    /** 空会话提示文案（wire 直读无本地历史时给「该会话暂无本地历史」） */
    var chatEmptyHint by mutableStateOf("")
    /** 分页加载的更早历史（比首页最旧消息还早）；reconcileHistory 全量刷新时保留在头部 */
    private val olderHistory = ArrayList<ChatMessage>()
    /** 各会话最近一次调和结果的内容指纹（无变化不刷新，见 reconcileHistory）；切会话时随 resetOlderHistory 清空 */
    private val historyFingerprints = HashMap<String, String>()
    var busy by mutableStateOf(false)
    /** 本地正执行 /compact 压缩会话历史（进行中在顶部状态条回显「压缩中…」，不另造 UI） */
    var compacting by mutableStateOf(false)
    /** 当前会话进行中的 compact operationId（用于忽略迟到/串会话的 operation.updated） */
    var compactOperationId by mutableStateOf<String?>(null)
    /** 最近一次 reconcileHistory 是否应用了变化（busy 轮询据此做 15s→30s 退避） */
    var lastReconcileChanged by mutableStateOf(false)
    var phase by mutableStateOf("")
    var wsConnected by mutableStateOf(false)
    var chatError by mutableStateOf<String?>(null)
    /** 本轮 turn / llm 失败摘要（对话流内联错误条与顶部横幅共用；切会话/新成功轮次清空） */
    var turnFailure by mutableStateOf<String?>(null)

    /** 当前会话上下文使用量（token）；<0 表示未知。来源优先级：WS reset 快照/meta.merge > GET session usage 兜底 */
    var contextTokens by mutableStateOf(-1L)
    var maxContextTokens by mutableStateOf(-1L)

    /** 待审批的工具调用 / 待回答的问题（轮询每 5s 更新；agent 在 manual 权限下发起需审批工具调用时挂起，等本端决策后继续 */
    var pendingApprovals = mutableStateListOf<Api.ApprovalItem>()
    var pendingQuestions = mutableStateListOf<Api.PendingQuestion>()

    /** 有待审批/待回答的会话数（列表 pending_interaction ∪ 当前会话轮询结果）；>0 时窗口标题加前缀、macOS Dock 显示角标 */
    var pendingAttentionCount by mutableStateOf(0)

    /** 由会话列表与当前会话审批/问答轮询结果重算待处理会话数（两来源按主机 + 会话 id 去重） */
    fun recomputePendingAttention() {
        val ids = sessions.filter { it.pendingInteraction != "none" }.mapTo(HashSet()) { it.consoleKey }
        if (activeSessionId.isNotEmpty() && (pendingApprovals.isNotEmpty() || pendingQuestions.isNotEmpty())) {
            ids.add("$activeProfileId:$activeSessionId")
        }
        pendingAttentionCount = ids.size + ownerInbox.unreadCount
    }

    var wsClient: WsClient? = null

    /** Stage 2：会话级子代理状态（按 "$profileId:$sessionId" 隔离；turn 结束 refreshHistory 不清空） */
    val subagents = SubagentSessionStore(cache = SubagentDiskCache())

    /** 当前会话的模式档（agent_config）；null=未加载 */
    var sessionProfile by mutableStateOf<Api.SessionProfile?>(null)
    var profileLoading by mutableStateOf(false)

    /** 服务端模型列表（账本 model-pool；旧桥回落 GET /api/v1/models）；空=未加载，UI 回退内置预设 */
    var modelItems = mutableStateListOf<Api.ModelItem>()

    /** 模型列表缓存（profileId → 列表 + 拉取时间戳），TTL 见 ModeBar.MODEL_LIST_TTL_MS：
     *  进会话不再每次重复拉取，切主机时用对应缓存刷新 modelItems 避免串台 */
    val modelItemsCache = HashMap<String, Pair<List<Api.ModelItem>, Long>>()

    /** 账本模型池 revision 缓存（profileId → 池 revision + 策略版本）：两者都未变时复用本地列表；
     *  policy_version 独立自增（策略切换不一定动池 revision），必须参与比对 */
    val modelPoolRevision = HashMap<String, Pair<Long, Long>>()

    /** 账本模型池默认模型（GET /api/v1/model-pool 的 default_model）；空=池不可用或未加载 */
    var modelPoolDefaultModel by mutableStateOf("")

    /** 账本模型池拉到但为空（真空池）：UI 降级显示「跟随 CLI 默认」并提示，不回退内置预设 */
    var modelPoolEmpty by mutableStateOf(false)

    /** 账本模型池策略模式（open/allowlist）；空=旧账本无字段（未配置），行为同 open */
    var modelPoolPolicyMode by mutableStateOf("")

    /** 账本模型池策略版本（策略切换自增）；与池 revision 一起参与缓存比对 */
    var modelPoolPolicyVersion by mutableStateOf(0L)

    /** 显式 Deny 的模型（grants decision=deny 的 model_id）：任何模式下选择器不展示 */
    var modelPoolDenied by mutableStateOf<Set<String>>(emptySet())

    /** ALLOWLIST 显式锁定：白名单零 enabled 授权——选择器禁用并提示「模型池已锁定」 */
    var modelPoolLocked by mutableStateOf(false)

    /** 后端类型（GET /api/v1/meta 的 data.server）：kimi/claude/codex；拉取失败或字段缺失保持 kimi */
    var serverType by mutableStateOf("kimi")
    /** steer 调用被后端明确拒绝（返回 steered=false 或报错）后置 true：实时注入入口置灰（能力兜底探测） */
    var steerUnsupportedByBackend by mutableStateOf(false)
    val serverTypes = mutableMapOf<String, String>()

    /** 活动档案基址；direct 档案缺 url 时 Prefs.serverUrl fail-fast——吞成空串返回
     *  （URL 为空时各 Api 调用自然失败，门控状态机已先行给诊断；主界面不崩）。
     *  纯函数：不写任何 Compose 状态——它常在 withContext(Dispatchers.IO) 里被调用，
     *  后台线程写状态会与 EDT 重组抢快照崩窗（2026-12-27 实证）。诊断横幅见 [serverUrlDiagnostic]。 */
    fun server(): String = try {
        Prefs.serverUrl()
    } catch (e: IllegalStateException) {
        ""
    }

    /** 活动档案 URL 解析异常（direct 缺 url fail-fast）的可读诊断；非 null → 主界面顶部横幅。
     *  同样纯读：调用方自行决定在哪个线程渲染。 */
    fun serverUrlDiagnostic(): String? = try {
        Prefs.serverUrl()
        null
    } catch (e: IllegalStateException) {
        e.message
    }

    fun token() = Prefs.token()
    /** 指定档案基址；fail-fast 异常不吞（调用方按上下文给可读提示，门控路径转 failed 态）。 */
    fun server(profile: HostProfile) = Prefs.serverUrl(profile)
    fun token(profile: HostProfile) = Prefs.token(profile)

    fun activeProfile(): HostProfile? = profiles.firstOrNull { it.id == activeProfileId }

    /** 本次发送生效的会话级模型（漂移确认与实际发送共用同一口径）：
     *  桥主机：选择器值（服务端上次运行档 > 本地会话级 > 档案默认，见 applyServerLastRun），
     *  为空时不下发全局默认 k3，让 bridge 省略 --model 走 CLI 默认路由；官方 kimi 主机维持全局默认 */
    fun sessionModel(): String =
        if (serverType == "kimi") model else sessionProfile?.model.orEmpty()
    fun activeSession(): SessionItem? = sessions.firstOrNull {
        it.profileId == activeProfileId && it.id == activeSessionId
    }

    fun requestSidebarRefresh() {
        sidebarRefreshRequests.trySend(Unit)
    }

    /**
     * 对话页轮询/WS 得到的实时忙闲，同步回侧栏会话项：
     * 此前侧栏 SessionItem.busy 只由整表 loadSidebar 覆盖，launch 一受慢主机拖雷
     * （beelink 离线 4×30s 超时 ≈121s）就跑在实时状态后面 → 侧栏徽标跟对话页不一致。
     * 只改 busy；不改排序/其他字段。找不到该会话（未加载）时无操作。
     */
    fun setSessionBusy(sessionId: String, busy: Boolean) {
        val idx = sessions.indexOfFirst { it.id == sessionId && it.profileId == activeProfileId }
        if (idx >= 0 && sessions[idx].busy != busy) {
            sessions[idx] = sessions[idx].copy(busy = busy)
        }
    }

    fun updateLedgerUrl(url: String) {
        val normalized = url.trim().trimEnd('/')
        if (normalized == ledgerUrl) return
        ledgerUrl = normalized
        ideas.clearLedgerData()
        plans.clearLedgerData()
        ownerInbox.clearLedgerData()
        recomputePendingAttention()
    }

    /** 必须在本协程的原线程（EDT）上调用：内部写 SnapshotStateList。
     *  曾在后台线程包 Snapshot.withMutableSnapshot 提交，apply 的失效通知与 EDT 重组抢快照，
     *  抛 SnapshotApplyConflict / "Reading a state that was created after the snapshot was taken"（2026-12-27 实证）。 */
    fun reconcileSessions(updated: List<SessionItem>) {
        val keys = updated.mapTo(HashSet()) { it.consoleKey }
        sessions.removeAll { it.consoleKey !in keys }
        for ((index, session) in updated.withIndex()) {
            if (index >= sessions.size || sessions[index].consoleKey != session.consoleKey) {
                val existingIndex = sessions.indexOfFirst { it.consoleKey == session.consoleKey }
                val existing = if (existingIndex >= 0) sessions.removeAt(existingIndex) else null
                sessions.add(index, existing ?: session)
            }
            if (sessions[index] != session) sessions[index] = session
        }
    }

    /** 新会话目标主机：显式选择 > 当前主机 > 首个主机 */
    fun newTargetProfile(): HostProfile? =
        profiles.firstOrNull { it.id == newTargetProfileId } ?: activeProfile() ?: profiles.firstOrNull()

    /** 新会话目标工作区：目标主机下取显式选择，缺省其首个；该主机无工作区时返回 null（服务端落默认目录） */
    fun newTargetWorkspace(): WorkspaceItem? {
        val pid = newTargetProfile()?.id ?: return null
        val list = workspacesByProfile[pid].orEmpty()
        return list.firstOrNull { it.id == newTargetWorkspaceId } ?: list.firstOrNull()
    }

    /** 显式设置并记住新会话目标（持久化，重启保留） */
    fun setNewTarget(profileId: String, workspaceId: String) {
        newTargetProfileId = profileId
        newTargetWorkspaceId = workspaceId
        Prefs.setNewTarget(profileId, workspaceId)
    }

    /** 拉取可见主机清单并应用主机选择器门禁（配对完成或设置页手动刷新后调用；网络调用，须在协程中） */
    fun refreshVisibleHosts() {
        visibleHostsError = null
        try {
            visibleHosts = DevicePairing.fetchVisibleHosts()
            if (visibleHosts == null) return
        } catch (e: Exception) {
            AppLog.error("PAIRING", "可见主机清单拉取失败", e)
            visibleHostsError = e.message
            return
        }
        reloadPrefs()
    }

    /** 配置（主机档案/模型）在设置窗口被修改后调用 */
    fun reloadPrefs() {
        val previous = profiles
        val stored = Prefs.profiles()
        // CP-SLIM-V2-D：已配对时按服务端可见清单收敛主机选择器；清单对不上整组回退（老用户降级不锁空）
        val gate = DevicePairing.selectorProfiles(stored, visibleHosts)
        profiles = if (gate.constrained || gate.fellBack) gate.profiles else stored
        activeProfileId = Prefs.activeProfile()?.id ?: ""
        if (activeProfileId.isNotEmpty() && profiles.none { it.id == activeProfileId }) {
            activeProfileId = profiles.firstOrNull()?.id ?: ""
        }
        model = Prefs.model()
        serverTypes.keys.retainAll(profiles.mapTo(HashSet()) { it.id })
        for (profile in profiles) {
            val old = previous.firstOrNull { it.id == profile.id }
            if (old != null && (old.url != profile.url || old.token != profile.token)) {
                serverTypes.remove(profile.id)
            }
        }
    }

    fun onAuthFailure(message: String) {
        authError = message
        settingsOpen = true
    }

    /**
     * 用服务端全量历史刷新消息列表，并以服务端队列为真相来源调和本地回显：
     * - 历史中已出现相同文本的 user 消息 → 回显确认移除；
     * - 服务端队列里有的 → 回显标记为排队中；本地没有回显的队列条目（其他端提交/重启后）→ 直接显示为排队中气泡；
     * - activePrompt（data.active，当前执行中）匹配的回显 → 标记"执行中"（不再是排队中）；执行中的消息绝不标"未送达"；
     *   active 为系统注入文本（system=true）时仍计为会话忙（sessionBusy），但不参与回显文本匹配/不建气泡；
     *   无本地回显的 active 条目 → 重建为"执行中"气泡；
     * - 既不在历史也不在队列/执行中的本地回显：存在未超 60s（POST 在途）→ 原样保留；
     *   超 60s → 视为被服务端丢弃（幻影 busy 丢队列 prompt，上游 MoonshotAI/kimi-code#3127），标记"未送达"；
     * - 队列重建气泡（queued-$sessionId-hash）无本地时间戳：本轮队列与历史都没有 → 直接消失（若真在队列下轮会重建）。
     * - 调和结果与上轮内容指纹一致 → 跳过 messages 替换（无变化不刷新）；首次加载必然应用。
     * 只处理 sessionId 对应会话的回显；其他会话的回显不受影响。
     */
    /** @return true=本轮调和结果有变化并已应用；false=与上轮指纹一致被跳过 */
    fun reconcileHistory(history: List<ChatMessage>, sessionId: String, queuedPrompts: List<Api.QueuedPrompt>, activePrompt: Api.QueuedPrompt? = null): Boolean {
        fun sameText(a: String, b: String) = a.trim() == b.trim()
        val now = System.currentTimeMillis()
        // 诊断日志（2026-08-20 徽标错乱排查）：记录调和输入与每个回显的判定
        AppLog.log(
            "RECONCILE",
            "session=${sessionId.take(24)} history=${history.size} queued=${queuedPrompts.map { it.text.take(15) }} " +
                "active=${activePrompt?.text?.take(15)} echoes=${pendingEchoes.filter { it.sessionId == sessionId }.map { it.text.take(15) }}"
        )
        // 输出按时间排序（旧→新；无时间戳的未知项排最后），修复回显/排队/执行中气泡
        // 无条件堆在列表末尾导致的对话顺序错乱
        // 分页加载的更早历史保留在头部（时间戳更早，排序后自然在最前；按 id 去重防页边界重叠）
        val out = ArrayList((olderHistory + history).distinctBy { it.id })
        // 历史已确认 → 移除（仅限本会话回显）；带图回显要求 file_id 列表也一致，避免空文本图文消息被纯文本历史误确认
        pendingEchoes.removeAll { p ->
            p.sessionId == sessionId && history.any {
                it.role == "user" && sameText(it.text, p.text) && it.imageFileIds == p.imageFileIds
            }
        }
        // FIX-ECHO-FRAME：回显确认进历史时，移除其过渡帧（帧只在"未被历史确认"期间顶替显示）
        frames.removeAll { f -> pendingEchoes.none { p -> p.sessionId == sessionId && f.frameId == "local-echo-" + p.id } && f.frameId.startsWith("local-echo-") }
        // 队列确认 → 更新 queued 标记（本地回显与队列条目同文本时只显示这一份）；
        // active 匹配 → 标记执行中（替代排队中）；active 中的消息绝不标未送达；
        // 不在队列/执行中且超 60s → 语义修正（#3127）：服务端 turn 运行期间新 prompt 进的是对外
        // 不可见队列，turn 结束会自动执行，60s 未确认≠真丢。故仅当会话空闲（无 active/queued）才标
        // "未送达"（那才是真丢）；会话 busy 时改标 awaitingTurn（排队中，等当前任务完成），不清除回显。
        val mine = pendingEchoes.filter { it.sessionId == sessionId }
        val sessionBusy = activePrompt != null || queuedPrompts.isNotEmpty()
        for (p in mine) {
            val inQueue = queuedPrompts.any { sameText(it.text, p.text) }
            val isActive = activePrompt != null && !activePrompt.system && sameText(activePrompt.text, p.text)
            val awaitingTurn = !inQueue && !isActive && now - p.createdAt > 60_000 && sessionBusy
            val undelivered = !inQueue && !isActive && now - p.createdAt > 60_000 && !sessionBusy
            val queued = inQueue && !isActive && !undelivered && !awaitingTurn
            val executing = isActive
            if (queued != p.queued || executing != p.executing || undelivered != p.undelivered || awaitingTurn != p.awaitingTurn) {
                AppLog.log("RECONCILE", "echo「${p.text.take(15)}」→ queued=$queued executing=$executing undelivered=$undelivered awaitingTurn=$awaitingTurn")
                val idx = pendingEchoes.indexOfFirst { it.id == p.id }
                if (idx >= 0) pendingEchoes[idx] = p.copy(queued = queued, executing = executing, undelivered = undelivered, awaitingTurn = awaitingTurn)
            }
        }
        for (p in pendingEchoes.filter { it.sessionId == sessionId }) {
            // FIX-ECHO-FRAME：过渡帧在显示期间不再把回显塞进 messages（该气泡有渲染不可见病灶，
            // 帧路径=用户已验证可靠的渲染通道）；帧确认后由历史版本接管
            if (frames.any { it.frameId == "local-echo-" + p.id }) continue
            val promptId = if (p.queued) queuedPrompts.firstOrNull { sameText(it.text, p.text) }?.id.orEmpty() else ""
            out.add(ChatMessage(p.id, "user", p.text, queued = p.queued, executing = p.executing, undelivered = p.undelivered, awaitingTurn = p.awaitingTurn, timeMillis = p.createdAt, imageFileIds = p.imageFileIds, localImageBytes = p.localImageBytes, promptId = promptId))
        }
        // active 里有、历史与本地回显都没有的条目（其他端提交的执行中 prompt）→ 执行中气泡
        // FIX-ACTIVE-SYSTEM：system=true 的 active（后台任务通知等幻影注入文本）不重建用户气泡，只参与忙闲判定
        if (activePrompt != null && !activePrompt.system) {
            val confirmed = history.any { it.role == "user" && sameText(it.text, activePrompt.text) }
            val echoed = pendingEchoes.any { it.sessionId == sessionId && sameText(it.text, activePrompt.text) }
            if (!confirmed && !echoed) {
                out.add(ChatMessage("active-$sessionId-${activePrompt.text.hashCode()}", "user", activePrompt.text, executing = true, timeMillis = isoToMillis(activePrompt.createdAt)))
            }
        }
        // 队列里有、历史与本地回显都没有的条目 → 排队中气泡
        for (q in queuedPrompts) {
            val confirmed = history.any { it.role == "user" && sameText(it.text, q.text) }
            val echoed = pendingEchoes.any { it.sessionId == sessionId && sameText(it.text, q.text) }
            if (!confirmed && !echoed) {
                out.add(ChatMessage("queued-$sessionId-${q.text.hashCode()}", "user", q.text, queued = true, timeMillis = isoToMillis(q.createdAt), promptId = q.id))
            }
        }
        val sorted = out.sortedBy { if (it.timeMillis > 0) it.timeMillis else Long.MAX_VALUE }
        // 内容指纹（无变化不刷新）：每条消息的 id + 文本长度 + 文本 hash + 图片 id + prompt id + 排队/执行中/未送达标记。
        // 与上次一致说明本轮调和结果完全相同，跳过 messages 替换，避免轮询每次触发整屏重组。
        // 首次加载（无指纹记录）必然应用；回显标记翻转会改变指纹，不会被吞掉。
        val fp = buildString(sorted.size * 32) {
            for (m in sorted) {
                append(m.id).append('|')
                    .append(m.text.length).append('|')
                    .append(m.text.hashCode()).append('|')
                    .append(m.imageFileIds.joinToString(",")).append('|')
                    .append(m.promptId).append('|')
                    .append(m.queued).append(m.executing).append(m.undelivered).append(m.awaitingTurn)
                    .append(';')
            }
        }
        if (historyFingerprints[sessionId] == fp) {
            AppLog.log("RECONCILE", "session=${sessionId.take(24)} 指纹未变（${sorted.size} 条），跳过列表替换")
            return false
        }
        historyFingerprints[sessionId] = fp
        applyReconciled(sorted)
        return true
    }

    /**
     * 增量应用调和结果，避免 busy 会话轮询触发整屏重组（闪烁根因：busy 时末条 assistant 消息
     * 文本持续增长 → 指纹每轮必变 → clear+addAll 使 LazyColumn 全部 key 失效重组）。
     * - id 序列完全一致：只原地 set 内容变化的项（key 稳定，仅该气泡重组）；
     * - 纯尾部追加（busy 轮询常见：新增消息/末条增长）：逐条 add + 原地更新已有项；
     * - 其余（删除/中间插入/乱序）：回退全量替换（偶发，可接受）。
     */
    private fun applyReconciled(sorted: List<ChatMessage>) {
        val samePrefix = sorted.size >= messages.size && messages.indices.all { messages[it].id == sorted[it].id }
        if (messages.size == sorted.size && samePrefix) {
            for (i in sorted.indices) if (messages[i] != sorted[i]) messages[i] = sorted[i]
        } else if (samePrefix) {
            for (i in messages.indices) if (messages[i] != sorted[i]) messages[i] = sorted[i]
            for (i in messages.size until sorted.size) messages.add(sorted[i])
        } else {
            messages.clear()
            messages.addAll(sorted)
        }
    }

    /** 发送失败：移除本地回显 */
    fun removeEcho(id: String) {
        pendingEchoes.removeAll { it.id == id }
        messages.removeAll { it.id == id }
    }

    /**
     * 前插一页更早历史（时间戳均早于当前列表首条，直接插到头部即可，无需重排）；
     * 按 id 去重（before_id 页边界或服务端包含式返回时不产生重复气泡）。
     */
    fun prependOlderHistory(older: List<ChatMessage>) {
        val known = HashSet<String>(olderHistory.size + messages.size)
        olderHistory.forEach { known.add(it.id) }
        messages.forEach { known.add(it.id) }
        val fresh = older.filter { it.id.isNotEmpty() && known.add(it.id) }
        if (fresh.isEmpty()) return
        olderHistory.addAll(fresh)
        messages.addAll(0, fresh)
    }

    /** 切换会话时重置分页状态（不清 pendingEchoes，按 sessionId 隔离）；同时清内容指纹——切走再切回时
     * messages 已被清空，若指纹仍命中会跳过替换导致空白列表，因此切会话视为新的首次加载 */
    fun resetOlderHistory() {
        olderHistory.clear()
        historyFingerprints.clear()
        historyHasMore = false
        olderLoading = false
        olderLoadedOnce = false
        wireReader = null
        wireLoadedFromIndex = 0
        chatEmptyHint = ""
    }

    fun updateSessionCapabilities(caps: Map<String, String>?) {
        if (caps == null) return
        sessionCapabilities = caps
        sessionCapabilitiesLoaded = true
    }

    fun resetSessionCapabilities() {
        sessionCapabilities = emptyMap()
        sessionCapabilitiesLoaded = false
    }

    fun stopWs() {
        wsClient?.stop()
        wsClient = null
        wsConnected = false
    }
}
