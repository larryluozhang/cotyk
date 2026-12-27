package com.kimi.mobile

import androidx.appcompat.app.AlertDialog
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.OpenableColumns
import android.text.Editable
import android.text.TextWatcher
import android.util.Log
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.ImageButton
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.widget.ListPopupWindow
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import org.json.JSONObject

class ChatActivity : CotykActivity(), WsClient.Listener {

    companion object {
        const val EXTRA_SESSION_ID = "session_id"
        const val EXTRA_SESSION_TITLE = "session_title"
        const val EXTRA_PROFILE_ID = "profile_id"
        const val EXTRA_SESSION_ORIGIN = "session_origin"
        const val EXTRA_SESSION_BUSY = "session_busy"
        /** 列表已下发的服务端会话值（bridge-mode-truth）；空串=未知，进会话后详情请求补齐 */
        const val EXTRA_SERVER_PERMISSION_MODE = "server_permission_mode"
        const val EXTRA_SERVER_MODEL = "server_model"
        private const val TAG = "Reconcile"

        /** AND-RT-06B：兜底退避曲线参数——起点 5s、步进 3s、封顶 15s（KPI 基线调整只动这里） */
        const val FALLBACK_POLL_START_MS = 5_000L
        const val FALLBACK_POLL_STEP_MS = 3_000L
        const val FALLBACK_POLL_MAX_MS = 15_000L
        /** 息屏降级短轮询：固定 15s；每次息屏时段最多 240 次（≈1h），防止 FGS 长挂时无限耗电 */
        const val BG_POLL_INTERVAL_MS = 15_000L
        const val BG_POLL_MAX_RUNS = 240

        /** 退避曲线提为纯函数，单测锁定；runs 从 1 计 */
        fun fallbackDelayMs(runs: Int): Long =
            (FALLBACK_POLL_START_MS + (runs - 1).coerceAtLeast(0) * FALLBACK_POLL_STEP_MS)
                .coerceAtMost(FALLBACK_POLL_MAX_MS)

        /** FIX-SCROLL-FOLLOW：滚动事件驱动的 auto-follow 锁转移（纯函数，单测锁定）。
         *  上滑（dy<0）即解锁——用户正在向上阅读，慢滑也即时；只有真正滑到最底部
         *  （dy>0 且严格贴底 atBottom，非 isNearBottom 容差）才重新锁定；其余保持现值。
         *  2026-12-15 复发修复：原重锁用 isNearBottom 倒数第 3 条容差，上滑解锁后稍往下滑
         *  （或内容追加触发的小幅合法滚动）仍在容差内就被重新钉回跟随态，下轮刷新又拽底。 */
        fun nextAutoFollow(autoFollow: Boolean, dy: Int, atBottom: Boolean): Boolean =
            if (dy < 0) false else if (dy > 0 && atBottom) true else autoFollow

        /**
         * 解析 operation.updated op（或 getSessionOperation 返回的 data）为 CompactAction。
         * 防御兼容平铺顶层与嵌套 payload；kind 非空且非 "compact" 忽略；
         * currentOperationId 与 op.operationId 均非空且不同则忽略（防旧任务干扰）。
         */
        internal fun reduceCompactOperation(
            op: JSONObject,
            currentOperationId: String?
        ): CompactAction {
            val p = op.optJSONObject("payload") ?: op
            val kind = if (p.isNull("kind")) "" else p.optString("kind", "")
            if (kind.isNotEmpty() && kind != "compact") return CompactAction.None
            val opId = if (p.isNull("operationId")) "" else p.optString("operationId", "")
            if (!currentOperationId.isNullOrEmpty() && opId.isNotEmpty() && currentOperationId != opId) {
                return CompactAction.None
            }
            val state = if (p.isNull("state")) "" else p.optString("state", "")
            return when (state) {
                "accepted", "queued", "running" -> CompactAction.Started
                "succeeded" -> CompactAction.Succeeded
                "failed" -> CompactAction.Failed(compactErrorReason(p))
                "cancelled" -> CompactAction.Cancelled
                "unknown" -> CompactAction.Unknown
                else -> CompactAction.None
            }
        }

        private fun compactErrorReason(p: JSONObject): String {
            val err = if (p.isNull("error")) null else p.opt("error")
            val fromErr = when (err) {
                is JSONObject -> if (err.isNull("message")) "" else err.optString("message", "")
                is String -> err
                else -> ""
            }.trim()
            if (fromErr.isNotEmpty()) return fromErr
            val msg = if (p.isNull("msg")) "" else p.optString("msg", "").trim()
            return msg.ifEmpty { "未知原因" }
        }
    }

    /** compact operation 归约动作（纯函数输出，供 UI 执行与单元测试锁定） */
    sealed class CompactAction {
        object None : CompactAction()
        object Started : CompactAction()
        object Succeeded : CompactAction()
        data class Failed(val message: String) : CompactAction()
        object Cancelled : CompactAction()
        object Unknown : CompactAction()
    }

    private val handler = Handler(Looper.getMainLooper())

    private lateinit var sessionId: String
    private lateinit var sessionTitle: String
    private lateinit var recycler: RecyclerView
    private lateinit var adapter: MessageAdapter
    private lateinit var tvTitle: TextView
    private lateinit var tvContext: TextView
    private lateinit var tvStatus: TextView
    private lateinit var statusBar: View
    private lateinit var btnStop: TextView
    private lateinit var tvLoadEarlier: TextView
    private lateinit var tvOrderBadge: TextView
    private lateinit var etInput: EditText
    private lateinit var btnPick: ImageButton
    private lateinit var btnSend: Button
    private lateinit var btnSteer: Button

    // ---------- 待发图片 ----------
    private lateinit var imagePreviewBar: LinearLayout
    private lateinit var ivImagePreview: ImageView
    private lateinit var tvImageState: TextView
    /** 上传完成待发送的图片 file_id（null=无待发图） */
    @Volatile private var pendingImageFileId: String? = null
    /** 待发图本地预览缩略图 */
    private var pendingImageBitmap: Bitmap? = null
    @Volatile private var imageUploading = false

    /** 系统 Photo Picker（ACTION_PICK_IMAGES，无需存储权限；旧设备自动回退 ACTION_OPEN_DOCUMENT） */
    private val pickImage =
        registerForActivityResult(ActivityResultContracts.PickVisualMedia()) { uri ->
            if (uri != null) onImagePicked(uri)
        }

    /** 向应用级 ConnectionManager 的会话订阅租约（AND-RT-02：连接所有权在管理器） */
    private var connSub: ConnectionManager.Subscription? = null

    private val messages: ArrayList<ChatMsg> get() = adapter.items
    /** 当前 turn 的文本帧（frameId -> 已累积文本），保持插入顺序 */
    private val textFrames = LinkedHashMap<String, StringBuilder>()
    /** WS 帧缓存（frameId -> 当前全量文本，到达序）：native kimi 双 404 无历史 API 时的
     *  消息兜底源（FIX-NATIVE-WIRE-A）；与 textFrames 同步更新，但 turn 结束不清空 */
    private val wsFrameCache = LinkedHashMap<String, String>()
    private var streamingIndex = -1
    /** turn 进行中标志；setter 统一联动停止/实时注入按钮显隐（所有赋值点免逐个处理；视图操作切主线程） */
    @Volatile private var turnActive = false
        set(value) {
            field = value
            if (::btnStop.isInitialized) handler.post { updateStopButton() }
            if (value) {
                // AND-RT-03：turn 启动即拉起前台服务——Service 持租约，Activity 退后台/锁屏连接不断
                ConversationForegroundService.ensure(this, sessionId, sessionTitle)
            }
        }
    /** 已发送但尚未在服务端历史中确认的乐观回显（id 以 "local-" 开头） */
    private val pendingLocal = ArrayList<ChatMsg>()
    /** 工具活动条目：frameId -> adapter 下标；不进历史，turn 结束后随 loadHistory 清除 */
    private val toolItems = HashMap<String, Int>()

    // ---------- 历史分页（加载更早消息） ----------
    /** 已通过 before_id 翻页加载的更早消息（时间正序），loadHistory 调和时前插合并 */
    private val earlierHistory = ArrayList<HistoryMessage>()
    /** 下一次 before_id 的锚点：已加载页中**最旧一条原始消息**的 id（含被过滤的 tool 消息） */
    private var oldestHistoryRawId: String? = null
    private var hasMoreHistory = false
    @Volatile private var loadingEarlier = false
    /** 加载更早消息后触发的刷新保持滚动位置（不跳到底部） */
    private var keepScrollOnNextRefresh = false
    /** 打开会话后的首次刷新无条件滚到底（空列表 isNearBottom=true 时首帧滚动与首布局竞态可能落空） */
    private var needInitialScrollToBottom = true
    /** FIX-SCROLL-FOLLOW：auto-follow 手势锁——true=用户停留在底部附近，新内容跟随滚到底；
     *  上滑（onScrolled dy<0）即解锁，刷新只保持锚点位置；滑回底部重新锁定。
     *  纯位置判定无法表达"用户正在向上阅读"，阅读最近几轮内容时 isNearBottom 恒为 true，
     *  每轮轮询都会把阅读位置拽回底部 */
    private var autoFollowBottom = true
    /** 上次 setAll 的内容指纹：本轮调和结果一致则跳过重建，避免无变化时整表重绘 */
    private var lastHistoryFingerprint: String? = null
    /** 进入 busy 会话后的首次调和（busy 首刷）：窗口只露尾部，滚到底展示最新内容，随后转正常逻辑 */
    private var busyFirstRenderDone = false
    /** history 首次到达标志：busy 保护只挡轮询轮，不得误伤首次 history 渲染（否则 busy 大会话首屏只剩回显 1-2 条） */
    private var historyFirstLoaded = false
    /** 「加载更早消息」翻页后的下一轮调和强制全量渲染：用户显式动作，与 busy 轮询轮无关 */
    @Volatile private var forceFullRender = false

    // ---------- 流式帧渲染节流 ----------
    /** 连续 append 帧去抖合并的窗口：200ms 内到达的帧只在窗口尾刷新一次气泡 */
    private val streamRefreshDebounceMs = 200L
    private var streamRefreshPending = false
    private var lastStreamRefreshAt = 0L
    private val streamRefreshRunnable = Runnable {
        streamRefreshPending = false
        lastStreamRefreshAt = System.currentTimeMillis()
        renderStreamingBubbleNow()
    }

    /** turn 结束/重置时撤掉未发的去抖刷新，避免气泡已被清掉后又被旧任务补一帧 */
    private fun cancelStreamRefresh() {
        handler.removeCallbacks(streamRefreshRunnable)
        streamRefreshPending = false
    }

    // ---------- 上下文用量 ----------
    /** 已用/上限 token（-1 表示未知）；用量以 WS 快照与 meta.merge 为优先来源，REST 仅兜底；
     *  上限展示时优先按当前模型的 max_context_size（listModels），见 updateContextView */
    @Volatile private var contextTokens = -1L
    @Volatile private var contextLimit = -1L

    // ---------- /compact 异步操作跟踪 ----------
    @Volatile private var compactOperationId: String? = null
    @Volatile private var compactHandledTerminalId: String? = null
    private var compactPollRunnable: Runnable? = null
    private var compactPollStartedAtMs = 0L

    // ---------- 会话模式栏 ----------
    @Volatile private var profile: SessionProfile? = null
    /** 服务端记录的会话权限模式（bridge-mode-truth；空串=未知：旧桥无字段或从未记录）。
     *  列表 intent 先行带入，GET /sessions/{id} 详情到达后覆盖；本地选择不改写它——
     *  漂移确认以它为「上次运行值」，发送成功后由下一轮刷新自然对齐 */
    @Volatile private var serverPermissionMode = ""
    /** 服务端记录的会话模型（同 serverPermissionMode 语义） */
    @Volatile private var serverModel = ""
    /** 服务端值是否已就位（详情请求成功过）：false 时概要条不标「默认」，避免旧桥误标 */
    @Volatile private var serverTruthLoaded = false
    /** 当前会话能力（HTTP 详情刷新为主通道，WS session.status 可覆盖；null=未知，按支持处理） */
    @Volatile private var currentCaps: Map<String, String>? = null
    /** 回显 profile 期间抑制控件回调，避免触发多余的 POST */
    private var suppressProfileCallbacks = false
    private lateinit var modeBar: LinearLayout
    private lateinit var modePanel: LinearLayout
    private lateinit var tvModeSummary: TextView
    private lateinit var swPlan: Switch
    private lateinit var swSwarm: Switch
    private lateinit var rgPermission: RadioGroup
    private lateinit var rbYolo: RadioButton
    /** 服务端类型（GET /api/v1/meta 的 data.server：kimi/claude/codex；缺席或拉取失败按 kimi 处理） */
    @Volatile private var serverType = "kimi"
    private lateinit var spinnerModel: Spinner
    private lateinit var goalCreate: LinearLayout
    private lateinit var goalActive: LinearLayout
    private lateinit var etGoal: EditText
    private lateinit var tvGoalSummary: TextView

    private val modelPresets = Api.MODEL_PRESETS
    /** Spinner 选项值（完整 model id）与展示名（服务端 display_name；预置去 provider 前缀） */
    private var modelChoices: List<String> = modelPresets
    private var modelLabels: List<String> = modelPresets.map { it.removePrefix("kimi-code/") }
    /** 服务端模型列表（含 max_context_size）；为空表示未拉取/拉取失败，回退预置 */
    @Volatile private var serverModels: List<ModelItem> = emptyList()
    /** 当前选择器数据源是否为账本模型池（false=桥 /models 回落或 CLI 默认可用态） */
    @Volatile private var poolSourceActive = false
    /** 最近一次池策略模式（""=未配置/open/allowlist），供拒绝提示语携带 */
    @Volatile private var poolPolicyMode = ""
    /** 选择器是否被锁定（ALLOWLIST 白名单为空）；锁定时 applyProfile 不得重建/重启用 */
    @Volatile private var modelSelectorLocked = false
    /** 模型加载代数：每次后台加载线程启动时捕获，回主线程 post / 写池缓存前校验；
     *  onDestroy 递增使在飞线程的迟到结果过期（丢弃过期写入，不污染本页/后续用例）。
     *  真机行为不变——只弃掉已被销毁页面或已重置数据的异步结果。 */
    @Volatile private var modelLoadGeneration: Long = 0L

    private fun nextModelLoadGeneration(): Long {
        modelLoadGeneration++
        return modelLoadGeneration
    }

    /** 校验某次加载的代数仍有效（期间未 onDestroy/未重新加载） */
    private fun isModelLoadCurrent(gen: Long): Boolean = gen == modelLoadGeneration
    /** 当前主机后端（kimi/claude/codex，见 [hostBackend]）：池选择器只显示该后端模型；
     *  空串 = 无桥后端（官方 kimi 主机或档案缺失），不过滤。
     *  native 会话另有 routable_scope 过滤，见 [Api.ModelPool.forSessionOrigin]。
     *  用计算属性而非 by lazy：serverType 默认 "kimi"（meta 未回的占位），若 lazy 在校验
     *  （loadModels）期间先求值会缓存成 ""，meta 回到 claude 后仍不过滤（Kimi 池模型残留），
     *  即 G0 反复抓到的 filteredOut/allowlistEmpty 随机失败。每次读都重算，meta 补刷
     *  refreshModelChoices 时能取到已就位的 claude。 */
    private val hostBackend: String get() = resolveHostBackend()
    /** 已选模型被后端过滤的警示行（当前值非本后端模型时显示，不静默切换） */
    private lateinit var tvModelWarn: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        intent.getStringExtra(EXTRA_PROFILE_ID)
            ?.takeIf { it.isNotEmpty() }
            ?.let { Prefs.setActiveProfile(this, it) }
        setContentView(R.layout.activity_chat)

        sessionId = intent.getStringExtra(EXTRA_SESSION_ID) ?: run { finish(); return }
        currentCaps = null
        sessionTitle = intent.getStringExtra(EXTRA_SESSION_TITLE) ?: "会话"
        // native 会话（kimi 原生服务持有）：WS 对 turn 静默（外部 CLI/cron/他端
        // 发起的 turn 无任何事件），必须保持低频轮询才能发现忙闲与回复
        // （2026-11-28 owner 实证"打开的对话看不到回复，切走切回才有"）
        sessionOrigin = intent.getStringExtra(EXTRA_SESSION_ORIGIN) ?: ""
        turnActive = intent.getBooleanExtra(EXTRA_SESSION_BUSY, false)
        // 列表已下发的服务端会话值先行就位（详情请求失败/慢时也能直接显示真值）
        serverPermissionMode = intent.getStringExtra(EXTRA_SERVER_PERMISSION_MODE) ?: ""
        serverModel = intent.getStringExtra(EXTRA_SERVER_MODEL) ?: ""
        serverTruthLoaded = serverPermissionMode.isNotEmpty() || serverModel.isNotEmpty()
        // 从未有本地档案（他端建的会话）：把列表真值种子进档案，plan/swarm 等本地字段
        // 维持默认；已有档案不动（updateModes POST 成功才落档，档案即最近已提交的选择）
        if (Prefs.sessionMode(this, sessionId) == null &&
            (serverPermissionMode.isNotEmpty() || serverModel.isNotEmpty())
        ) {
            Prefs.saveSessionMode(
                this, sessionId,
                SessionProfile(false, false, serverPermissionMode.ifEmpty { "manual" }, serverModel, "", "")
            )
        }

        tvTitle = findViewById(R.id.tvChatTitle)
        tvTitle.text = sessionTitle
        findViewById<Button>(R.id.btnBack).setOnClickListener { finish() }
        // 与 /fork 命令同一套代码路径
        findViewById<Button>(R.id.btnFork).setOnClickListener {
            runSessionAction("fork") { data -> openForkedSession(data) }
        }
        tvContext = findViewById(R.id.tvContext)
        CotykTypography.numeric(tvContext)
        tvStatus = findViewById(R.id.tvStatus)
        statusBar = findViewById(R.id.statusBar)
        btnStop = findViewById(R.id.btnStop)
        btnStop.setOnClickListener { abortTurn() }
        tvLoadEarlier = findViewById(R.id.tvLoadEarlier)
        tvLoadEarlier.setOnClickListener { loadEarlierHistory() }
        tvOrderBadge = findViewById(R.id.tvOrderBadge)
        etInput = findViewById(R.id.etInput)
        // 恢复本会话输入草稿（按会话持久化，见 Prefs.draft）
        etInput.setText(Prefs.draft(this, sessionId))
        btnPick = findViewById(R.id.btnPick)
        btnSend = findViewById(R.id.btnSend)
        btnSteer = findViewById(R.id.btnSteer)
        imagePreviewBar = findViewById(R.id.imagePreviewBar)
        ivImagePreview = findViewById(R.id.ivImagePreview)
        tvImageState = findViewById(R.id.tvImageState)
        btnPick.setOnClickListener {
            pickImage.launch(
                androidx.activity.result.PickVisualMediaRequest(
                    ActivityResultContracts.PickVisualMedia.ImageOnly
                )
            )
        }
        findViewById<Button>(R.id.btnRemoveImage).setOnClickListener { clearPendingImage() }

        recycler = findViewById(R.id.recyclerMessages)
        recycler.layoutManager = LinearLayoutManager(this).apply { stackFromEnd = true }
        adapter = MessageAdapter()
        adapter.onForkFrom = { msg -> forkFromMessage(msg) }
        adapter.onSteerPrompt = { msg -> steerQueuedPrompt(msg.queuedPromptId) }
        // 图片气泡加载所需（MessageAdapter.bindImage 子线程 GET /api/v1/files/{id}）
        adapter.serverUrl = Prefs.serverUrl(this)
        adapter.authToken = Prefs.token(this)
        recycler.adapter = adapter
        // FIX-SCROLL-FOLLOW：auto-follow 手势锁——用户上滑阅读（哪怕只滑到倒数第 2 条，
        // isNearBottom 容差内）后所有刷新只做锚点保持，不再拽底；滑回底部自动恢复跟随。
        // 默认 true：首进首刷/内容不足一屏（无滚动事件）行为同现状。
        recycler.addOnScrollListener(object : RecyclerView.OnScrollListener() {
            override fun onScrolled(rv: RecyclerView, dx: Int, dy: Int) {
                autoFollowBottom = nextAutoFollow(autoFollowBottom, dy, isAtBottom())
            }
        })

        btnSend.setOnClickListener { sendCurrentText() }
        btnSteer.setOnClickListener { steerCurrentText() }
        // FIX-ENTRY-BUSY（2026-12-07 owner 实证）：进入已 busy 的会话（列表带
        // EXTRA_SESSION_BUSY=true）时 turnActive 初值即真、不存在闲→忙跳变，
        // 而 showStatus 此前只在跳变点调用——「工作中」状态条永不显示（实时注入
        // 按钮由 updateStopButton 驱动反而正常）。进入即忙直接补显示。
        if (turnActive) showStatus("工作中…")
        setupImeInsets()
        setupSlashCompletion()
        setupModeBar()
        loadHistory()
        loadProfile()
        loadServerTruth()
        loadServerMeta()
        loadModels()
        connectViaManager()
        compactOperationId?.let { reconcileCompactOperation(it) }
    }

    // AND-RT-02：不再在 onStart/onStop 建/断 WS。onCreate 末尾向 ConnectionManager 订阅
    // 当前会话状态流（强订阅 active_turn），连接由管理器持有，切 Activity/后台不误断。
    private fun connectViaManager() {
        connSub?.release()
        connSub = (application as CotykApp).connectionManager
            .subscribe(Prefs.serverUrl(this), Prefs.token(this), sessionId,
                ConnectionManager.Mode.ACTIVE_TURN, this)
    }

    // ---------- 审批轮询 ----------

    /** 轮询开关：仅 Activity resumed 时轮询 */
    @Volatile private var approvalsActive = false
    /** 弹窗展示期间不重复触发 */
    private var approvalDialogShowing = false

    private val approvalPoll = object : Runnable {
        override fun run() {
            pollApprovals()
            pollQuestions()
            if (approvalsActive) handler.postDelayed(this, 5000)
        }
    }

    override fun onResume() {
        super.onResume()
        approvalsActive = true
        handler.post(approvalPoll)
        stopBgPoll() // AND-RT-06B：回前台即停息屏短轮询（前台 5s→15s 兜底接管）
        startHistoryPoll() // AND-RT-06：WS 健康则零轮询，断连才 5s→15s 兜底；onPause 停止
    }

    override fun onPause() {
        super.onPause()
        approvalsActive = false
        handler.removeCallbacks(approvalPoll)
        cancelStreamRefresh()
        stopHistoryPoll()
        startBgPollIfDegraded() // AND-RT-06B：Push 降级通道 + turn 进行中 → 息屏高频短轮询
        // 保存本会话输入草稿（覆盖 finish/退栈/被杀路径）
        Prefs.saveDraft(this, sessionId, etInput.text.toString())
    }

    private fun pollApprovals() {
        Thread {
            try {
                val pending = Api.listPendingApprovals(server(), token(), sessionId)
                // 系统通知去重同步（含空列表：消失的 id 从去重集合移除，再次出现重新通知）
                ApprovalNotifier.sync(this@ChatActivity, sessionId, sessionTitle, pending.map { it.id }, emptyList())
                if (pending.isEmpty()) return@Thread
                handler.post {
                    if (approvalsActive && !approvalDialogShowing) {
                        showNextApproval(ArrayDeque(pending))
                    }
                }
            } catch (e: Exception) {
                // 轮询失败静默忽略，下轮重试
            }
        }.start()
    }

    /** 多条 pending 逐条弹窗处理 */
    private fun showNextApproval(queue: ArrayDeque<ApprovalItem>) {
        val a = queue.removeFirstOrNull() ?: return
        approvalDialogShowing = true
        if (a.toolName == "ExitPlanMode" || a.displayKind == "plan_review") {
            showPlanReviewApproval(a, queue)
            return
        }
        val detail = a.summary.ifEmpty { a.action }
        AlertDialog.Builder(this)
            .setTitle("工具审批：${a.toolName}")
            .setMessage(if (detail.isEmpty()) "是否允许执行 ${a.toolName}？" else detail)
            .setPositiveButton("批准") { _, _ -> respondApproval(a, "approved", queue) }
            .setNegativeButton("拒绝") { _, _ -> respondApproval(a, "rejected", queue) }
            .setOnDismissListener { approvalDialogShowing = false }
            .show()
    }

    /** 计划审批（ExitPlanMode / kind=plan_review）：计划全文 + 选项单选 + 驳回附言，
     *  布局模式与 showNextQuestion 一致（LinearLayout 套 ScrollView，限高 60%） */
    private fun showPlanReviewApproval(a: ApprovalItem, queue: ArrayDeque<ApprovalItem>) {
        val pad = (20 * resources.displayMetrics.density).toInt()
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }
        // 计划全文：代码段沿用消息气泡的等宽渲染；plan 缺席时回退 summary/action
        val planText = a.plan.ifEmpty { a.summary.ifEmpty { a.action } }
        container.addView(TextView(this).apply {
            text = adapter.decorateCode(this@ChatActivity, planText)
            textSize = 14f
        })
        // 服务端给的选项（如官方 ExitPlanMode 的批准方式）：单选，批准时随 selected_label 上报
        var rgOptions: RadioGroup? = null
        if (a.options.isNotEmpty()) {
            val rg = RadioGroup(this)
            for (opt in a.options) {
                rg.addView(RadioButton(this).apply {
                    text = if (opt.description.isEmpty()) opt.label else "${opt.label} — ${opt.description}"
                    tag = opt.label
                })
            }
            container.addView(rg)
            rgOptions = rg
        }
        val etFeedback = EditText(this).apply { hint = "驳回附言（可选）" }
        container.addView(etFeedback)

        // 内容区限高可滚动：计划长时底部按钮始终可达
        val scroll = ScrollView(this).apply { addView(container) }
        val maxH = (resources.displayMetrics.heightPixels * 0.6).toInt()
        container.post {
            scroll.layoutParams = scroll.layoutParams.apply {
                height = if (container.height > maxH) maxH else ViewGroup.LayoutParams.WRAP_CONTENT
            }
            scroll.requestLayout()
        }
        AlertDialog.Builder(this)
            .setTitle("计划审批")
            .setView(scroll)
            .setPositiveButton("批准") { _, _ ->
                val selId = rgOptions?.checkedRadioButtonId ?: -1
                val label = if (selId >= 0) rgOptions?.findViewById<RadioButton>(selId)?.tag?.toString() else null
                respondApproval(a, "approved", queue, selectedLabel = label)
            }
            .setNegativeButton("驳回") { _, _ ->
                // 无附言且无选项 → 纯驳回（对应官方 "Reject and Exit" 语义）
                val feedback = etFeedback.text.toString().trim().ifEmpty { null }
                respondApproval(a, "rejected", queue, feedback = feedback)
            }
            .setOnDismissListener { approvalDialogShowing = false }
            .show()
    }

    private fun respondApproval(a: ApprovalItem, decision: String, queue: ArrayDeque<ApprovalItem>, feedback: String? = null, selectedLabel: String? = null) {
        Thread {
            try {
                Api.respondApproval(server(), token(), sessionId, a.id, decision, feedback, selectedLabel)
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "审批响应失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
        // dismiss 监听器先把标记复位，这里再弹队列中下一条
        handler.post { if (approvalsActive) showNextApproval(queue) }
    }

    // ---------- 问答轮询（pending_interaction="question"） ----------

    /** 弹窗展示期间不重复触发 */
    private var questionDialogShowing = false

    private fun pollQuestions() {
        Thread {
            try {
                val pending = Api.listPendingQuestions(server(), token(), sessionId)
                // 系统通知去重同步（含空列表：消失的 id 从去重集合移除，再次出现重新通知）
                ApprovalNotifier.sync(this@ChatActivity, sessionId, sessionTitle, emptyList(), pending.map { it.questionId })
                if (pending.isEmpty()) return@Thread
                handler.post {
                    if (approvalsActive && !questionDialogShowing) {
                        showNextQuestion(ArrayDeque(pending))
                    }
                }
            } catch (e: Exception) {
                // 轮询失败静默忽略，下轮重试
            }
        }.start()
    }

    /** 多条 pending 逐条弹窗处理 */
    private fun showNextQuestion(queue: ArrayDeque<QuestionItem>) {
        val item = queue.removeFirstOrNull() ?: return
        questionDialogShowing = true

        val pad = (20 * resources.displayMetrics.density).toInt()
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }
        /** 每题的控件组：提交时据此组装 answers（entry/选项单选组/"其他"输入框） */
        val forms = ArrayList<Triple<QuestionEntry, RadioGroup, EditText?>>()
        for (q in item.questions) {
            val label = q.question.ifEmpty { q.header }
            if (label.isNotEmpty()) {
                container.addView(TextView(this).apply {
                    text = label
                    textSize = 16f
                })
            }
            val rg = RadioGroup(this)
            for (opt in q.options) {
                rg.addView(RadioButton(this).apply {
                    text = if (opt.description.isEmpty()) opt.label else "${opt.label} — ${opt.description}"
                    tag = opt.id
                })
            }
            var otherEdit: EditText? = null
            if (q.allowOther) {
                rg.addView(RadioButton(this).apply {
                    text = "其他（自定义回答）"
                    tag = "__other__"
                })
                otherEdit = EditText(this).apply { hint = "请输入自定义回答" }
            }
            container.addView(rg)
            if (otherEdit != null) container.addView(otherEdit)
            forms.add(Triple(q, rg, otherEdit))
        }

        val title = item.questions.firstOrNull()?.header?.takeIf { it.isNotEmpty() }
            ?: item.questions.firstOrNull()?.question?.takeIf { it.isNotEmpty() }
        // 内容区限高可滚动：题目/选项多时底部按钮始终可达
        val scroll = ScrollView(this).apply { addView(container) }
        val maxH = (resources.displayMetrics.heightPixels * 0.6).toInt()
        container.post {
            scroll.layoutParams = scroll.layoutParams.apply {
                height = if (container.height > maxH) maxH else android.view.ViewGroup.LayoutParams.WRAP_CONTENT
            }
            scroll.requestLayout()
        }
        val dialog = AlertDialog.Builder(this)
            .setTitle(if (title.isNullOrEmpty()) "请回答问题" else title)
            .setView(scroll)
            .setPositiveButton("提交", null)
            .setNegativeButton("跳过") { _, _ ->
                val answers = JSONObject()
                for (f in forms) answers.put(f.first.id, JSONObject().put("kind", "skipped"))
                submitQuestionAnswers(item.questionId, answers, queue)
            }
            .setOnDismissListener { questionDialogShowing = false }
            .create()

        // 手动接管提交按钮：校验未完成时不关闭弹窗
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val answers = JSONObject()
                var valid = true
                for (f in forms) {
                    val rg = f.second
                    val selId = rg.checkedRadioButtonId
                    if (selId < 0) {
                        valid = false
                        break
                    }
                    val sel = rg.findViewById<RadioButton>(selId)
                    if (sel.tag == "__other__") {
                        val text = f.third?.text?.toString()?.trim().orEmpty()
                        if (text.isNullOrEmpty()) {
                            Toast.makeText(this, "请填写“其他”的回答内容", Toast.LENGTH_SHORT).show()
                            valid = false
                            break
                        }
                        answers.put(f.first.id, JSONObject().put("kind", "other").put("text", text))
                    } else {
                        answers.put(f.first.id, JSONObject()
                            .put("kind", "single")
                            .put("option_id", sel.tag.toString()))
                    }
                }
                if (!valid) {
                    Toast.makeText(this, "请完成所有题目后再提交", Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
                dialog.dismiss()
                submitQuestionAnswers(item.questionId, answers, queue)
            }
        }

        dialog.show()
    }

    private fun submitQuestionAnswers(questionId: String, answers: JSONObject, queue: ArrayDeque<QuestionItem>) {
        Thread {
            try {
                Api.respondQuestion(server(), token(), sessionId, questionId, answers)
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "回答提交失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
        // dismiss 监听器先把标记复位，这里再弹队列中下一条
        handler.post { if (approvalsActive) showNextQuestion(queue) }
    }

    override fun onDestroy() {
        super.onDestroy()
        modelLoadGeneration++  // 使在飞加载线程的迟到结果过期，不污染销毁页/后续用例
        stopBgPoll() // AND-RT-06B：页面销毁不再兜底
        slashPopup?.dismiss()
        slashPopup = null
        // AND-RT-02：只释放本 Activity 的订阅租约；会话有活动任务时连接由管理器继续持有
        // （busy 期间保连，空闲宽限后才收），onDestroy 不误断被活动任务持有的连接
        stopCompactPolling()
        connSub?.release()
        connSub = null
    }

    private fun server() = Prefs.serverUrl(this)
    private fun token() = Prefs.token(this)

    /** 会话级模式状态（本地持久化为准）；发送时随 prompt 顶层下发 */
    private fun currentModes(): SessionProfile =
        profile ?: SessionProfile(false, false, "manual", "", "", "")

    // ---------- 会话模式栏 ----------

    private fun setupModeBar() {
        modeBar = findViewById(R.id.modeBar)
        modePanel = findViewById(R.id.modePanel)
        tvModeSummary = findViewById(R.id.tvModeSummary)
        swPlan = findViewById(R.id.swPlan)
        swSwarm = findViewById(R.id.swSwarm)
        rgPermission = findViewById(R.id.rgPermission)
        rbYolo = findViewById(R.id.rbYolo)
        spinnerModel = findViewById(R.id.spinnerModel)
        tvModelWarn = findViewById(R.id.tvModelWarn)
        goalCreate = findViewById(R.id.goalCreate)
        goalActive = findViewById(R.id.goalActive)
        etGoal = findViewById(R.id.etGoal)
        tvGoalSummary = findViewById(R.id.tvGoalSummary)

        tvModeSummary.text = "读取会话模式中…"

        findViewById<Button>(R.id.btnModeToggle).setOnClickListener {
            modePanel.visibility = if (modePanel.visibility == View.VISIBLE) View.GONE else View.VISIBLE
        }

        swPlan.setOnCheckedChangeListener { _, checked ->
            if (!suppressProfileCallbacks) {
                updateModes(JSONObject().put("plan_mode", checked), currentModes().copy(planMode = checked))
            }
        }
        swSwarm.setOnCheckedChangeListener { _, checked ->
            if (!suppressProfileCallbacks) {
                updateModes(JSONObject().put("swarm_mode", checked), currentModes().copy(swarmMode = checked))
            }
        }
        rgPermission.setOnCheckedChangeListener { _, checkedId ->
            if (suppressProfileCallbacks) return@setOnCheckedChangeListener
            val mode = when (checkedId) {
                R.id.rbAuto -> "auto"
                R.id.rbYolo -> "yolo"
                else -> "manual"
            }
            if (mode == "auto") {
                // 完全放权高危：每次选中都先弹确认（不记住选择），取消/点外部关闭则回退到原模式
                val previous = currentModes()
                if (previous.planMode) {
                    AlertDialog.Builder(this)
                        .setTitle("计划模式与完全放权")
                        .setMessage("计划模式会盖住完全放权：Claude 每步仍需审批。是否同时关闭计划模式？")
                        .setPositiveButton("同时关闭并放权") { _, _ ->
                            updateModes(
                                JSONObject()
                                    .put("plan_mode", false)
                                    .put("permission_mode", "auto"),
                                previous.copy(planMode = false, permissionMode = "auto")
                            )
                        }
                        .setNeutralButton("仅开启放权（保持计划模式）") { _, _ ->
                            updateModes(
                                JSONObject().put("permission_mode", "auto"),
                                previous.copy(permissionMode = "auto")
                            )
                        }
                        .setNegativeButton("取消") { _, _ -> revertPermissionRadio(previous.permissionMode) }
                        .setOnCancelListener { revertPermissionRadio(previous.permissionMode) }
                        .show()
                } else {
                    AlertDialog.Builder(this)
                        .setTitle("⚠️ 完全放权")
                        .setMessage("agent 可直接修改、删除文件并执行任意命令，不再逐条征求你的同意。确定开启？")
                        .setPositiveButton("确定开启") { _, _ ->
                            updateModes(
                                JSONObject().put("permission_mode", "auto"),
                                currentModes().copy(permissionMode = "auto")
                            )
                        }
                        .setNegativeButton("取消") { _, _ -> revertPermissionRadio(previous.permissionMode) }
                        .setOnCancelListener { revertPermissionRadio(previous.permissionMode) }
                        .show()
                }
                return@setOnCheckedChangeListener
            }
            updateModes(JSONObject().put("permission_mode", mode), currentModes().copy(permissionMode = mode))
        }
        spinnerModel.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                if (suppressProfileCallbacks) return
                val chosen = modelChoices.getOrNull(position) ?: return
                if (chosen != profile?.model) {
                    updateModes(JSONObject().put("model", chosen), currentModes().copy(model = chosen))
                }
            }

            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }

        findViewById<Button>(R.id.btnGoalCreate).setOnClickListener {
            val goal = etGoal.text.toString().trim()
            if (goal.isEmpty()) {
                Toast.makeText(this, "请先输入目标", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            etGoal.setText("")
            updateModes(JSONObject().put("goal_objective", goal), currentModes().copy(goalObjective = goal))
        }
        findViewById<Button>(R.id.btnGoalPause).setOnClickListener {
            postGoalControl("pause")
        }
        findViewById<Button>(R.id.btnGoalResume).setOnClickListener {
            postGoalControl("resume")
        }
        findViewById<Button>(R.id.btnGoalCancel).setOnClickListener {
            updateModes(JSONObject().put("goal_control", "cancel"), currentModes().copy(goalObjective = ""))
        }
    }

    /** 取消「完全放权」确认时把权限单选回退到原模式（抑制回调，避免再次触发 POST/弹窗） */
    private fun revertPermissionRadio(mode: String) {
        suppressProfileCallbacks = true
        rgPermission.check(
            when (mode) {
                "auto" -> R.id.rbAuto
                "yolo" -> R.id.rbYolo
                else -> R.id.rbManual
            }
        )
        suppressProfileCallbacks = false
    }

    /** yolo（常规自动）的展示文案：按服务端类型补充行为说明；缺席/未知按 kimi 语义 */
    private fun yoloModeLabel(): String = when (serverType) {
        "claude" -> "常规自动（只自动接受编辑）"
        "codex" -> "常规自动（失败才询问）"
        else -> "常规自动（敏感仍询问）"
    }

    /** 当前主机后端：优先从主机档案 route（host:backend）取 `:` 后段解析（显式配置，
     *  先于 type——serverType 默认 "kimi" 只是 meta 未回的未知占位）；route 无 `:` 按
     *  type（serverType）兜底；官方 kimi 主机或无档案返回空串（不过滤）。
     *  模型池选择器据此收敛显示（2026-12-02 立项：kimi 主机误显示 claude 池模型） */
    private fun resolveHostBackend(): String {
        val p = Prefs.activeProfile(this)
        val route = p?.route?.trim().orEmpty()
        val sep = route.lastIndexOf(':')
        if (sep >= 0 && sep < route.length - 1) return route.substring(sep + 1).trim().lowercase()
        return if (serverType == "kimi") "" else serverType
    }

    /** 进会话一次性拉取服务端元信息（data.server 区分 kimi/claude/codex 桥），仅用于权限模式文案；
     *  失败静默保持 kimi 默认文案，不阻塞进会话 */
    private fun loadServerMeta() {
        Thread {
            try {
                val meta = Api.getMeta(server(), token())
                val type = meta.optString("server", "").ifEmpty { "kimi" }
                handler.post {
                    serverType = type
                    rbYolo.text = yoloModeLabel()
                    // 桥主机身份就位后补刷模型下拉：确保「跟随 CLI 默认」首项及时出现
                    if (type != "kimi") {
                        suppressProfileCallbacks = true
                        if (modelSelectorLocked) {
                            // 锁定态下 refreshModelChoices 会提前返回；若锁定发生在 kimi 占位阶段
                            // （meta 未回），锁定标签被冻成 kimi 文案（空串）。到 claude 后需按
                            // 新 serverType 重挂一次锁定标签，否则选择器永远不显示「跟随 CLI 默认」。
                            relabelLockedSelector()
                        } else {
                            refreshModelChoices()
                        }
                        suppressProfileCallbacks = false
                    }
                }
            } catch (e: Exception) {
                // 旧服务端无此接口/网络抖动：保持 kimi 默认文案
            }
        }.start()
    }

    /** 目标暂停/恢复不改变本地目标状态，仅下发控制指令 */
    private fun postGoalControl(control: String) {
        Thread {
            try {
                Api.updateProfile(server(), token(), sessionId, JSONObject().put("goal_control", control))
            } catch (e: ApiException) {
                handler.post { handleApiError(e) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "目标控制失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 进会话回显：plan/swarm/目标维持本地持久化为准；权限/模型取服务端会话值，
     *  服务端值空（未知）回落本机档案默认值（概要条以「默认」弱化标注） */
    private fun loadProfile() {
        val local = Prefs.sessionMode(this, sessionId)
        if (local != null) {
            applyProfile(effectiveProfile(local))
            return
        }
        Thread {
            try {
                val p = Api.getProfile(server(), token(), sessionId)
                handler.post {
                    Prefs.saveSessionMode(this, sessionId, p)
                    applyProfile(effectiveProfile(p))
                }
            } catch (e: ApiException) {
                handler.post { handleApiError(e) }
            } catch (e: Exception) {
                handler.post {
                    tvModeSummary.text = "模式读取失败"
                    Toast.makeText(this, "读取会话模式失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 本机档案 + 服务端会话值合成展示真值；服务端值非空时覆盖档案中的权限/模型 */
    private fun effectiveProfile(local: SessionProfile): SessionProfile {
        val eff = ModeTruth.resolve(
            serverPermissionMode, serverModel,
            local.permissionMode, local.model
        )
        return local.copy(
            permissionMode = eff.permissionMode,
            model = eff.model
        )
    }

    /** 服务端会话值就位（详情/列表下发或发送后刷新）后重算显示：用户未改模式时直接覆盖；
     *  用户已改过（与当前显示不同）保留其选择，漂移确认在发送时兜底 */
    private fun reapplyServerTruth() {
        val local = Prefs.sessionMode(this, sessionId) ?: return
        val merged = effectiveProfile(local)
        val shown = profile ?: return
        if (shown.permissionMode == local.permissionMode && shown.model == local.model) {
            applyProfile(merged)
        } else {
            updateModeSummary(shown)
        }
    }

    /** 进会话拉一次会话详情（GET /sessions/{id}）：拿服务端 permission_mode/model。
     *  旧桥无字段解析为空=未知 → 整体回落本地档案行为，不弹漂移确认（兼容未升级桥）；
     *  请求失败静默，维持 intent/本地值。 */
    private fun loadServerTruth() {
        Thread {
            try {
                val s = Api.getSession(server(), token(), sessionId)
                handler.post {
                    s.capabilities?.let { currentCaps = it }
                    onServerTruth(s.permissionMode, s.model)
                }
            } catch (e: Exception) {
                // 旧桥 404/网络抖动：静默回落本地档案行为
            }
        }.start()
    }

    /** 发送成功后下一轮刷新自然对齐服务端新值（无需本地手动同步） */
    private fun refreshSessionTruth() {
        Thread {
            try {
                val s = Api.getSession(server(), token(), sessionId)
                handler.post {
                    s.capabilities?.let { currentCaps = it }
                    onServerTruth(s.permissionMode, s.model)
                }
            } catch (e: Exception) {
                // 静默：发送已成立，真值下次进会话/刷新再对齐
            }
        }.start()
    }

    private fun onServerTruth(permission: String, model: String) {
        serverPermissionMode = permission
        serverModel = model
        serverTruthLoaded = true
        reapplyServerTruth()
    }

    /** 修改即生效：本地乐观更新+持久化，再 POST 补丁；失败回滚到旧状态 */
    private fun updateModes(patch: JSONObject, updated: SessionProfile) {
        val previous = currentModes()
        applyProfile(updated)
        Thread {
            try {
                Api.updateProfile(server(), token(), sessionId, patch)
                // POST 成功才落本地档案：permission_mode/model 已降级为「新建会话默认值」语义，
                // 若点选即落档，误点（未发送）也会污染默认值；plan/swarm 等字段沿用档案回显，不受影响
                Prefs.saveSessionMode(this, sessionId, updated)
            } catch (e: ApiException) {
                handler.post {
                    handleApiError(e)
                    applyProfile(previous)
                }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "模式设置失败：${e.message}", Toast.LENGTH_LONG).show()
                    applyProfile(previous)
                }
            }
        }.start()
    }

    private fun applyProfile(p: SessionProfile) {
        profile = p
        suppressProfileCallbacks = true
        swPlan.isChecked = p.planMode
        swSwarm.isChecked = p.swarmMode
        rgPermission.check(
            when (p.permissionMode) {
                "auto" -> R.id.rbAuto
                "yolo" -> R.id.rbYolo
                else -> R.id.rbManual
            }
        )
        // 模型下拉：服务端动态列表（display_name）优先，回退预置；保留当前会话的非列表值
        refreshModelChoices()
        // 目标区：有目标显示摘要+控制，无目标显示创建行
        if (p.goalObjective.isEmpty()) {
            goalCreate.visibility = View.VISIBLE
            goalActive.visibility = View.GONE
        } else {
            goalCreate.visibility = View.GONE
            goalActive.visibility = View.VISIBLE
            tvGoalSummary.text = p.goalObjective
        }
        suppressProfileCallbacks = false
        updateModeSummary(p)
        // 模型切换后上下文上限按新模型 max_context_size 刷新
        updateContextView()
    }

    /** 重建模型下拉：服务端列表（display_name 展示，model id 为值）优先；空则回退预置。
     *  当前会话模型不在列表时追加保留（服务端已删/自定义值） */
    private fun refreshModelChoices() {
        // 锁定态（ALLOWLIST 白名单为空）下不得重建/重启用选择器
        if (modelSelectorLocked) return
        val current = profile?.model.orEmpty()
        // 桥主机固定首位插入「跟随 CLI 默认」（值为空串，恢复 CLI 自身默认路由）；官方 kimi 主机不受影响
        val cliDefault = if (cliDefaultAvailable()) Api.MODEL_CLI_DEFAULT else null
        val cliDefaultLabel = if (cliDefaultAvailable()) Api.MODEL_CLI_DEFAULT_LABEL else null
        // 只显示当前主机后端的池模型（backend 空条目保留，旧账本兼容）；
        // native 会话再剔网关路由别名（routable_scope=gateway 选了不生效，见 ModelPool.forSessionOrigin）；
        // 锁定/拒绝判定用的仍是未过滤池，不受显示收敛影响
        val pool = Api.ModelPoolCache.lastPool?.takeIf { poolSourceActive }
            ?.forSelector(sessionOrigin, hostBackend)
        if (pool != null) {
            // 三态选择器（OPEN/ALLOWLIST 由 Api.poolToChoices 单一决策；调用前已排除锁定态）
            val choices = Api.poolToChoices(pool, cliDefaultAvailable())
            modelChoices = choices.map { it.value }
            modelLabels = choices.map { it.label }
        } else if (serverModels.isNotEmpty()) {
            modelChoices = listOfNotNull(cliDefault) + serverModels.map { it.model }
            modelLabels = listOfNotNull(cliDefaultLabel) + serverModels.map { it.displayName }
        } else {
            modelChoices = listOfNotNull(cliDefault) + modelPresets
            modelLabels = listOfNotNull(cliDefaultLabel) + modelPresets.map { it.removePrefix("kimi-code/") }
        }
        // 兜底：已选模型被后端过滤/不在列表时不静默切换——保留当前值并标「自定义」警示
        val filteredOut = current.isNotEmpty() && current !in modelChoices
        if (filteredOut) {
            modelChoices = modelChoices + current
            modelLabels = modelLabels + "自定义（$current）"
        }
        tvModelWarn.visibility = if (filteredOut && pool != null) View.VISIBLE else View.GONE
        spinnerModel.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            modelLabels
        )
        spinnerModel.setSelection(modelChoices.indexOf(current).coerceAtLeast(0))
    }

    /** 「跟随 CLI 默认」是否可用：官方 kimi 主机不提供（模型必填） */
    private fun cliDefaultAvailable(): Boolean = serverType != "kimi"

    /** 进会话拉取模型数据源：账本模型池（GET /api/v1/model-pool）优先；
     *  池端点不可用（旧账本 404/网络）回落桥 /models；OPEN 空池同样回落。
     *  两路皆空 → 「跟随 CLI 默认」可用态（不锁死、可发送、model 传空）。
     *  仅 ALLOWLIST 零 enabled（白名单为空）才禁用选择器并提示锁定。 */
    private fun loadModels() {
        val gen = nextModelLoadGeneration()
        // 缓存代数独立于 Activity 代数：两个计数器各自递增，混用会让过期结果在数值偶然
        // 相等时写进当前缓存（跨 Activity/跨用例污染）。入缓存必须用启动时捕获的缓存代数。
        val cacheGen = Api.ModelPoolCache.generation
        // 账本基址在主线程捕获后传入：Api.inboxBaseUrl 是全局可变值，后台线程排队期间可能
        // 被别的页面/下一个用例改写，启动时读到的才是本页真正要访问的账本。
        val poolBaseUrl = Api.inboxBaseUrl
        Thread {
            // 1) 账本模型池（realm 绑定过滤；revision+policy_version 缓存比对）
            val pool = try {
                Api.fetchModelPoolForDevice(poolBaseUrl)
            } catch (e: Exception) {
                null
            }
            if (!isModelLoadCurrent(gen)) return@Thread  // 过期：本页已销毁/已重载
            if (pool != null) {
                // ③ 拒绝/锁定：仅 ALLOWLIST 白名单为空才锁选择器（其余空池一律回落，不锁死）
                if (Api.poolToChoices(pool, cliDefaultAvailable()).isEmpty() && pool.isAllowlist()) {
                    handler.post {
                        if (!isModelLoadCurrent(gen)) return@post
                        poolSourceActive = false
                        disableModelSelector("模型池已锁定（白名单为空）")
                    }
                    return@Thread
                }
                // ① OPEN 空池：无清单可展示 → 回落桥 /models（declared 池非空时直接用池）
                if (pool.models.isEmpty() && !pool.isAllowlist()) {
                    loadModelsFromBridge(gen)
                    return@Thread
                }
                val unchanged = Api.ModelPoolCache.store(pool, cacheGen)
                if (!isModelLoadCurrent(gen)) return@Thread  // 过期：入库结果被 reset 丢弃，不再 post
                handler.post {
                    if (!isModelLoadCurrent(gen)) return@post
                    poolSourceActive = true
                    poolPolicyMode = pool.policyMode
                    modelSelectorLocked = false
                    serverModels = pool.forSelector(sessionOrigin, hostBackend).toModelItems()
                    suppressProfileCallbacks = true
                    if (unchanged) {
                        // revision 与 policy_version 均未变：只校准选中项，不重建下拉（保留用户当前选择）
                        syncModelSelection()
                    } else {
                        refreshModelChoices()
                    }
                    suppressProfileCallbacks = false
                    updateContextView()
                }
                return@Thread
            }
            loadModelsFromBridge(gen)
        }.start()
    }

    /** 2) 回落桥 /models（旧桥/旧账本兼容、OPEN 空池回落）；两路皆空 → 「跟随 CLI 默认」可用态 */
    private fun loadModelsFromBridge(gen: Long = nextModelLoadGeneration()) {
        Thread {
            try {
                val models = Api.listModels(server(), token())
                if (!isModelLoadCurrent(gen)) return@Thread  // 过期：本页已销毁/已重载
                handler.post {
                    if (!isModelLoadCurrent(gen)) return@post
                    if (models.isEmpty()) {
                        applyCliDefaultOnlyState()
                    } else {
                        poolSourceActive = false
                        modelSelectorLocked = false
                        serverModels = models
                        suppressProfileCallbacks = true
                        refreshModelChoices()
                        suppressProfileCallbacks = false
                        updateContextView()
                    }
                }
            } catch (e: Exception) {
                // 桥 /models 也失败：不锁死，回落「跟随 CLI 默认」可用态
                handler.post {
                    if (!isModelLoadCurrent(gen)) return@post
                    applyCliDefaultOnlyState()
                }
            }
        }.start()
    }

    /** 两路皆空的可用态：桥主机仅「跟随 CLI 默认」一项（model 传空、可发送、不锁死）；
     *  官方 kimi 主机模型必填，无 CLI 默认路由可落 → 维持锁定提示 */
    private fun applyCliDefaultOnlyState() {
        if (!cliDefaultAvailable()) {
            disableModelSelector("模型列表拉取失败，已锁定当前模型")
            return
        }
        poolSourceActive = false
        modelSelectorLocked = false
        serverModels = emptyList()
        suppressProfileCallbacks = true
        modelChoices = listOf(Api.MODEL_CLI_DEFAULT)
        modelLabels = listOf(Api.MODEL_CLI_DEFAULT_LABEL)
        spinnerModel.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            modelLabels
        )
        spinnerModel.setSelection(0)
        spinnerModel.isEnabled = true
        suppressProfileCallbacks = false
        updateContextView()
    }

    /** 选择器降级：只保留当前真值一项并禁用切换（profile.model 为空时桥主机显示「跟随 CLI 默认」） */
    private fun disableModelSelector(reason: String) {
        modelSelectorLocked = true
        val current = profile?.model.orEmpty()
        val label = current.ifEmpty {
            if (serverType == "kimi") current else Api.MODEL_CLI_DEFAULT_LABEL
        }
        suppressProfileCallbacks = true
        modelChoices = listOf(current)
        modelLabels = listOf(label.ifEmpty { current })
        spinnerModel.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            modelLabels
        )
        spinnerModel.setSelection(0)
        spinnerModel.isEnabled = false
        suppressProfileCallbacks = false
        Toast.makeText(this, reason, Toast.LENGTH_LONG).show()
    }

    /** 锁定态下按当前 serverType 重挂标签（不解除锁定、不弹提示）；
     *  用于 meta 晚到把 kimi 占位标签纠正为 claude 的「跟随 CLI 默认」。 */
    private fun relabelLockedSelector() {
        val current = profile?.model.orEmpty()
        val label = current.ifEmpty {
            if (serverType == "kimi") current else Api.MODEL_CLI_DEFAULT_LABEL
        }
        modelChoices = listOf(current)
        modelLabels = listOf(label.ifEmpty { current })
        spinnerModel.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            modelLabels
        )
        spinnerModel.setSelection(0)
        spinnerModel.isEnabled = false
    }

    /** revision 未变时只校准选中项，不重建 adapter */
    private fun syncModelSelection() {
        val current = profile?.model.orEmpty()
        val idx = modelChoices.indexOf(current)
        if (idx >= 0) spinnerModel.setSelection(idx)
    }

    /** 常驻概要条；计划/Swarm/目标激活时高亮提示 */
    private fun updateModeSummary(p: SessionProfile) {
        val parts = ArrayList<String>()
        if (p.planMode) parts.add("计划模式")
        if (p.swarmMode) parts.add("Swarm")
        // 服务端值未知（旧桥无字段/从未记录）时回落本机档案默认值，并以「默认」弱化标注；
        // 服务端值就位前（详情请求未返回）不标注，避免旧桥被误标
        val permFromDefault = serverTruthLoaded && serverPermissionMode.isEmpty()
        val modelFromDefault = serverTruthLoaded && serverModel.isEmpty()
        parts.add(
            ModeTruth.summaryWithDefault(
                when (p.permissionMode) {
                    "auto" -> "权限·完全放权（危险）"
                    "yolo" -> "权限·常规自动"
                    "manual" -> "权限·每步确认"
                    else -> "权限·${p.permissionMode}"
                } + if (p.planMode) "（计划接管）" else "",
                permFromDefault
            )
        )
        parts.add(
            ModeTruth.summaryWithDefault(
                p.model.removePrefix("kimi-code/").ifEmpty {
                    // 未选模型：桥主机 CLI 走自身默认路由，如实标注（全局默认 k3 只对官方 kimi 主机生效）
                    if (serverType == "kimi") "默认模型" else "默认（CLI 自动路由）"
                },
                modelFromDefault && p.model.isNotEmpty()
            )
        )
        if (p.goalObjective.isNotEmpty()) parts.add("目标中")
        tvModeSummary.text = parts.joinToString(" · ")
        val highlight = p.planMode || p.swarmMode || p.goalObjective.isNotEmpty()
        modeBar.setBackgroundColor(getColor(if (highlight) R.color.primary_container else R.color.surface_variant))
        tvModeSummary.setTextColor(getColor(if (highlight) R.color.on_primary_container else R.color.text_secondary))
    }

    // ---------- 历史消息 ----------

    private fun loadHistory() {
        val kpiRec = KpiRecorder.begin("poll", "history", 0L)
        Thread {
            try {
                val page = Api.getMessages(server(), token(), sessionId)
                val history = page.items
                // 首次进入会话时初始化分页锚点/hasMore；之后由 loadEarlierHistory 推进，轮询不覆盖
                if (oldestHistoryRawId == null) {
                    oldestHistoryRawId = page.oldestRawId
                    hasMoreHistory = page.hasMore
                    handler.post { updateLoadEarlierView() }
                }
                // 上下文用量兜底（实测该字段可能全 0；WS 快照/meta.merge 为优先来源，非 0 才采纳）
                try {
                    val (used, max) = Api.getSessionUsage(server(), token(), sessionId)
                    if (used > 0) {
                        handler.post {
                            contextTokens = used
                            if (max > 0) contextLimit = max
                            updateContextView()
                        }
                    }
                } catch (e: Exception) {
                    // 旧服务端无此字段/网络抖动：静默忽略
                }
                // 以服务端队列为真相来源：busy 时 queued 的 prompt 不进历史，单独拉取。
                // 拉取失败（旧服务端无此接口/网络抖动）降级为 null → 保留全部未确认回显（旧行为）
                val pq: PromptQueue? = try {
                    Api.listQueuedPrompts(server(), token(), sessionId)
                } catch (e: Exception) {
                    null
                }
                handler.post {
                    Log.d(TAG, "reconcile: history=${history.size} queued=${pq?.queued?.size ?: -1} active=${pq?.active?.let { (if (it.system) "[system]" else "") + it.text.take(30) }} pendingEcho=${pendingLocal.size}")
                    // 闲→忙对称检测（2026-11-28 owner 实证"打开的对话看不到回复"）：
                    // 外部启动的 turn（CLI/cron/他端）无 WS 事件，靠轮询队列发现；
                    // 本轮不 early-return，走全量刷新让已有回复立即上屏
                    // FIX-ACTIVE-SYSTEM：忙闲只认 pq.active != null || queued 非空——system active（内部通知/
                    // system-reminder/cron-fire）同样是非空 QueuedPrompt，算忙，绝不因此误判空闲
                    var justActivated = false
                    if (!turnActive && pq != null && (pq.active != null || pq.queued.isNotEmpty())) {
                        turnActive = true
                        justActivated = true
                        showStatus("工作中…")
                        startHistoryPoll()
                    }
                    if (turnActive && !justActivated && historyFirstLoaded && !forceFullRender) {
                        // busy 轮询的 turn 完成兜底检测（v0.37.2 订阅中途加入收不到 turn.upsert）：
                        // active 消失且队列清空 → busy 已结束，落到下面统一刷新
                        if (pq != null && pq.active == null && pq.queued.isEmpty()) {
                            turnActive = false
                            cancelStreamRefresh()
                            textFrames.clear()
                            streamingIndex = -1
                            hideStatus()
                        } else {
                            // busy 轮询轮：禁止全量重渲（大会话 busy 时 setAll 全量重建 + Markwon 渲染会把
                            // 首屏渲染饿死）。本轮不触碰列表（不 setAll/不派发通知），仅同步"执行中"标记；
                            // turn 结束（上方分支）落到下面统一刷新一次性出屏。
                            // system active 的 text 为空，不拿来做本地回显文本匹配
                            markActiveEcho(pq?.active?.takeIf { !it.system }?.text)
                            return@post
                        }
                    }
                    // 服务端历史里已出现相同文本+图片的 user 消息 → 回显已确认，从 pendingLocal 移除
                    pendingLocal.removeAll { p ->
                        val confirmed = history.any {
                            it.role == "user" && it.text.trim() == p.text.trim() && it.imageFileId == p.imageFileId
                        }
                        if (confirmed) Log.d(TAG, "echo ${p.id} 已被历史确认: ${p.text.take(30)}")
                        confirmed
                    }
                    val queuedMsgs = ArrayList<ChatMsg>()
                    if (pq != null) {
                        // 执行中的 prompt（data.active）：与本地回显匹配 → 标"执行中"（不再是"排队中"）；
                        // 无本地回显（重进会话）→ 由服务端气泡渲染，排在 queued 气泡之前
                        val activePrompt = pq.active
                        var activeMatched = false
                        // FIX-ACTIVE-SYSTEM：system active 是真实占用 turn 的内部注入（<notification> 等），
                        // 只计忙；不匹配本地回显、不建「执行中」用户气泡（不显示幻影文本）
                        if (activePrompt != null && !activePrompt.system) {
                            pendingLocal.forEach { p ->
                                if (p.text.trim() == activePrompt.text.trim()) {
                                    activeMatched = true
                                    p.queued = false
                                    p.active = true
                                    p.undelivered = false
                                    p.awaitingTurn = false
                                    Log.d(TAG, "echo ${p.id} 执行中: ${p.text.take(30)}")
                                }
                            }
                            if (!activeMatched) {
                                queuedMsgs.add(ChatMsg("active-0", "user", activePrompt.text, active = true, timeMillis = parseIso(activePrompt.createdAt)))
                            }
                        }
                        // 已在服务端队列里的回显 → 交给服务端队列气泡渲染（同文本去重，只显示一份）
                        pendingLocal.removeAll { p ->
                            val inQueue = pq.queued.any { it.text.trim() == p.text.trim() }
                            if (inQueue) Log.d(TAG, "echo ${p.id} 在服务端队列: ${p.text.take(30)}")
                            inQueue
                        }
                        // 兜底（上游 bug #3127：幻影 busy 下排队 prompt 被服务端静默丢弃）：
                        // 既不在历史也不在服务端队列、且已存在超过 60s → 标记"未送达"，不再显示"排队中"；
                        // POST 在途（<60s）正常保留；active 执行中的消息不标"未送达"。
                        // queued-* 气泡每轮按队列重建，队列与历史都没有即自然消失。
                        // 语义修正（#3127）：60s 后未确认≠真丢——服务端 turn 运行期间新 prompt 进的是
                        // 对外不可见队列，turn 结束会自动执行。故仅当会话空闲（无 active/queued）才标
                        // "未送达"（那才是真丢）；会话 busy 时改标"排队中（当前任务完成后自动执行）"，
                        // 不清除该本地回显。
                        val now = System.currentTimeMillis()
                        val sessionBusy = pq.active != null || pq.queued.isNotEmpty()
                        pendingLocal.forEach { p ->
                            if (!p.active && p.timeMillis > 0L && now - p.timeMillis > 60_000) {
                                if (sessionBusy) {
                                    p.queued = false
                                    p.awaitingTurn = true
                                    p.undelivered = false
                                    Log.d(TAG, "echo ${p.id} 排队中(等当前任务完成, >60s 在不可见队列): ${p.text.take(30)}")
                                } else {
                                    p.queued = false
                                    p.awaitingTurn = false
                                    p.undelivered = true
                                    Log.d(TAG, "echo ${p.id} 未送达(>60s 不在历史/队列且会话空闲): ${p.text.take(30)}")
                                }
                            }
                        }
                        pq.queued.forEachIndexed { i, q ->
                            queuedMsgs.add(
                                ChatMsg(
                                    "queued-$i", "user", q.text,
                                    queued = true,
                                    timeMillis = parseIso(q.createdAt),
                                    queuedPromptId = q.id
                                )
                            )
                        }
                    }
                    pendingLocal.forEach { p ->
                        if (!p.active && !p.undelivered) Log.d(TAG, "echo ${p.id} 保留(POST 在途): ${p.text.take(30)}")
                    }
                    // 未确认的回显（POST 在途等）并入列表，防止被 setAll 抹掉；
                    // 按 timeMillis 升序排列（无时间戳的排最后），避免回显/排队/执行中气泡
                    // 无条件落在末尾、早于最新历史条目时顺序错乱。
                    // earlierHistory（before_id 翻页加载的更早消息）前插合并：时间戳更早，
                    // 排序后自然排在最前；与最新页按 id 去重（防 before_id 边界重叠）
                    val latestIds = history.mapTo(HashSet()) { it.id }
                    val latestTexts = history.mapTo(HashSet()) { it.text.trim() }
                    // FIX-NATIVE-WIRE-A：WS 帧与历史拼接处按消息 id（及同文本）去重；
                    // native 双 404（orderingReliable=false）时 WS 帧缓存是唯一消息来源，
                    // 帧无时间戳 → 保留到达序（LinkedHashMap），UI 标"顺序可能不准"
                    val wsFrameMsgs = if (!page.orderingReliable) wsFrameCache.mapNotNull { (frameId, text) ->
                        val t = text.trim()
                        if (t.isEmpty() || t in latestTexts) null
                        else HistoryMessage("wsframe-$frameId", "assistant", text)
                    } else emptyList()
                    val allHistory = earlierHistory.filter { it.id !in latestIds } + history + wsFrameMsgs
                    // FIX-HIST-DUP：native kimi-code wire.jsonl 中同一 user 消息落盘两次
                    // （turn.prompt 与 append_message 各一条，同文本不同 id），id 去重拦不住。
                    // 与桌面 WireHistory.kt dupByText 同思路：合并后列表做相邻同 role+同 trim
                    // 文本去重（保第一条）；工具卡（role "tool"）豁免。仅作用于最终进入列表的
                    // history，不影响 latestIds/latestTexts/wsFrameMsgs 去重与 queued/pendingLocal 回显路径。
                    val dedupedHistory = ArrayList<HistoryMessage>(allHistory.size)
                    for (m in allHistory) {
                        if (m.role != "tool" && dedupedHistory.isNotEmpty()) {
                            val prev = dedupedHistory.last()
                            if (prev.role == m.role && prev.text.trim() == m.text.trim()) continue
                        }
                        dedupedHistory.add(m)
                    }
                    val msgs = (dedupedHistory.map {
                        ChatMsg(it.id, it.role, it.text, timeMillis = parseIso(it.createdAt), imageFileId = it.imageFileId)
                    } + queuedMsgs + pendingLocal)
                        .sortedWith(compareBy({ it.timeMillis <= 0L }, { it.timeMillis }))
                    // 内容指纹：无变化（且非首次/非前插刷新）则跳过 setAll 与滚动逻辑，避免轮询整表重绘。
                    // 附加 size 校验：流式/工具/错误气泡等瞬态条目在列表中时指纹不覆盖它们，尺寸不同一律照常刷新
                    val fingerprint = msgs.joinToString("|") {
                        "${it.id}:${it.role}:${it.text.length}:${it.text.hashCode()}:${it.imageFileId}:${it.queued}:${it.active}:${it.undelivered}:${it.awaitingTurn}"
                    }
                    if (!needInitialScrollToBottom && !keepScrollOnNextRefresh &&
                        fingerprint == lastHistoryFingerprint && messages.size == msgs.size
                    ) {
                        return@post
                    }
                    toolItems.clear()
                    // setAll 前记录阅读锚点：首可见项消息 id + 其 view 距列表顶偏移，
                    // 用户不在底部时刷新后据此恢复位置（前插翻页也不漂）
                    val lm = recycler.layoutManager as LinearLayoutManager
                    val anchorPos = lm.findFirstVisibleItemPosition()
                    val anchorId = messages.getOrNull(anchorPos)?.id
                    val anchorOffset = if (anchorPos >= 0) lm.findViewByPosition(anchorPos)?.top ?: 0 else 0
                    val atBottom = isNearBottom()
                    KpiRecorder.markApplied(kpiRec)
                    adapter.setAll(msgs)
                    // 顺序诚实标注：仅 native 双 404 且确有 WS 帧兜底时显示；服务端有序（9102 桥）恒隐藏
                    tvOrderBadge.visibility =
                        if (!page.orderingReliable && wsFrameMsgs.isNotEmpty()) View.VISIBLE else View.GONE
                    KpiRecorder.markRendered("poll", "history")
                    lastHistoryFingerprint = fingerprint
                    historyFirstLoaded = true
                    forceFullRender = false
                    updateLoadEarlierView() // 历史调和后 hiddenCount 可能变化（首屏窗口外仍有已加载消息）
                    when {
                        // 首次进入会话：无条件滚到底，规避首帧 scrollToPosition 与首布局竞态落空后用户被钉在顶部
                        needInitialScrollToBottom -> {
                            needInitialScrollToBottom = false
                            busyFirstRenderDone = true
                            scrollToBottom()
                        }
                        // busy 首刷（进入 busy 大会话/闲→忙当轮，窗口只露尾部）：滚到底展示最新内容
                        turnActive && !busyFirstRenderDone && adapter.hiddenCount() > 0 -> {
                            busyFirstRenderDone = true
                            // FIX-SCROLL-ANCHOR（2026-12-07 owner 实证）：1.1.21 busy 重构引入的
                            // 无守卫滚底点——用户上滑读历史时被 15s 轮询拉回底部打断阅读；
                            // 补 isNearBottom 守卫，上滑阅读时不打断
                            if (isNearBottom()) scrollToBottom()
                        }
                        // 闲→忙当轮（justActivated）：若用户本就在底部，跟随滚到底看最新回复
                        keepScrollOnNextRefresh -> {
                            // 「加载更早消息」触发的前插刷新：保持当前阅读位置，不跳到底部
                            keepScrollOnNextRefresh = false
                        }
                        // FIX-SCROLL-FOLLOW：位置判定（atBottom）叠加手势锁——用户上滑阅读后
                        // autoFollowBottom=false，此分支不再触发；滑回底部（onScrolled dy>0
                        // 且 isNearBottom）或发送/turn 结束回到底部时自动恢复跟随
                        shouldFollowBottom(atBottom) -> scrollToBottom()
                        else -> {
                            // 用户正在阅读历史：按锚点 id 找新下标恢复位置，轮询不再把阅读位置顶掉
                            val newIdx = messages.indexOfFirst { it.id == anchorId }
                            if (newIdx >= 0) {
                                recycler.post { lm.scrollToPositionWithOffset(newIdx, anchorOffset) }
                            }
                        }
                    }
                }
            } catch (e: ApiException) {
                handler.post { handleApiError(e) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "加载消息失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 顶部「加载更早消息」入口的可见性与文案（加载中…/加载更早消息；无更多时隐藏） */
    private fun updateLoadEarlierView() {
        if (loadingEarlier) {
            tvLoadEarlier.text = "加载中…"
            tvLoadEarlier.isEnabled = false
            tvLoadEarlier.visibility = View.VISIBLE
        } else {
            tvLoadEarlier.text = "加载更早消息"
            tvLoadEarlier.isEnabled = true
            // 有更早分页（hasMoreHistory）或已加载但未显示（首屏窗口外）的消息时都提供入口
            tvLoadEarlier.visibility =
                if (hasMoreHistory || adapter.hiddenCount() > 0) View.VISIBLE else View.GONE
        }
    }

    /** 点击「加载更早消息」：以当前最旧原始消息 id 为 before_id 拉上一页，
     *  结果并入 earlierHistory（loadHistory 调和时前插，时间戳更早自然排在最前）；
     *  排队/执行中/未送达气泡由 loadHistory 统一调和，不受影响 */
    private fun loadEarlierHistory() {
        if (loadingEarlier) return
        // 首屏只渲染了最近 INITIAL_WINDOW_SIZE 条：已加载但未显示的更早消息先按窗口步进展开，
        // 不发起网络分页；窗口已全部显示后才向服务端翻页
        if (adapter.expandWindow() > 0) {
            keepScrollOnNextRefresh = true
            updateLoadEarlierView()
            return
        }
        val before = oldestHistoryRawId ?: return
        loadingEarlier = true
        updateLoadEarlierView()
        Thread {
            try {
                val page = Api.getMessages(server(), token(), sessionId, before)
                handler.post {
                    loadingEarlier = false
                    if (page.oldestRawId != null) oldestHistoryRawId = page.oldestRawId
                    hasMoreHistory = page.hasMore
                    val existing = earlierHistory.mapTo(HashSet()) { it.id }
                    earlierHistory.addAll(0, page.items.filter { it.id !in existing })
                    updateLoadEarlierView()
                    when {
                        page.rawCount == 0 ->
                            Toast.makeText(this, "没有更早的消息了", Toast.LENGTH_SHORT).show()
                        page.items.isEmpty() ->
                            // 整页都是 tool 等被过滤的消息：已翻页但无可渲染内容，提示并可继续再翻
                            Toast.makeText(this, "该页没有可显示的消息，可继续加载", Toast.LENGTH_SHORT).show()
                    }
                    if (page.items.isNotEmpty()) {
                        // 统一走 loadHistory 的排序/排队气泡调和逻辑做前插刷新，保持滚动位置
                        // 先展开窗口容纳新拉到的页，否则 setAll 仍只露尾部 INITIAL_WINDOW_SIZE 条
                        adapter.expandWindow(page.items.size)
                        keepScrollOnNextRefresh = true
                        forceFullRender = true
                        loadHistory()
                    }
                }
            } catch (e: ApiException) {
                handler.post {
                    loadingEarlier = false
                    updateLoadEarlierView()
                    handleApiError(e)
                }
            } catch (e: Exception) {
                handler.post {
                    loadingEarlier = false
                    updateLoadEarlierView()
                    Toast.makeText(this, "加载更早消息失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** turn 进行中（不刷新列表）仅把"执行中"标记同步到匹配的本地回显 */
    private fun markActiveEcho(activeText: String?) {
        if (activeText == null) return
        pendingLocal.forEach { p ->
            if (p.text.trim() == activeText.trim() && !p.active) {
                p.queued = false
                p.active = true
                p.undelivered = false
                p.awaitingTurn = false
                val idx = messages.indexOfFirst { it.id == p.id }
                if (idx >= 0) adapter.notifyItemChanged(idx)
            }
        }
    }

    // ---------- 历史轮询（AND-RT-06：WS 正常零轮询，断连兜底自适应退避） ----------
    // 2026-11-28 修订：上述零轮询仅适用 bridge 会话；native 会话 WS 对 turn 静默
    // （外部启动的 turn 无事件），保持低频轮询——忙 15s 跟进回复，闲 30s 发现外部 turn。

    /** WS 订阅健康：onOpen（subscribe_v2 ack OK）置真，onClosed 置假；degraded 由管理器探测决定 */
    @Volatile private var wsLive = false
    /** 兜底轮询连续次数：5s 起步自适应退避，封顶 15s；WS 恢复后归零 */
    private var fallbackPollRuns = 0
    /** 会话归属（"native"/"bridge"/""）：native 时 WS 健康也保持低频轮询 */
    private var sessionOrigin: String = ""

    private fun wsHealthy(): Boolean =
        wsLive && !(application as CotykApp).connectionManager.isSessionDegraded(server(), sessionId)

    /** 兜底轮询：WS 断/重连中/degraded 时启用；native 会话无视 WS 健康保持低频轮询 */
    private val historyPoll = object : Runnable {
        override fun run() {
            KpiRecorder.onPoll(sessionId)
            loadHistory()
            scheduleNextHistoryPoll()
        }
    }

    private fun scheduleNextHistoryPoll() {
        if (wsHealthy()) {
            if (sessionOrigin != "native") return // bridge 会话零轮询（AND-RT-06 原设计）
            handler.postDelayed(historyPoll, if (turnActive) 15_000L else 30_000L)
            return
        }
        fallbackPollRuns++
        handler.postDelayed(historyPoll, fallbackDelayMs(fallbackPollRuns))
    }

    private fun startHistoryPoll() {
        handler.removeCallbacks(historyPoll) // 防止叠加定时器
        scheduleNextHistoryPoll()
    }

    private fun stopHistoryPoll() {
        handler.removeCallbacks(historyPoll)
    }

    // ---------- 息屏降级短轮询（AND-RT-06B） ----------
    // Push 通道裁决为 DEGRADED_POLL 且 FGS 存活（turn 进行中）时，息屏也保 15s 固定短轮询，
    // 兜住审批/问答/工作区变更的送达；每次息屏时段封顶 BG_POLL_MAX_RUNS 次，防止无限耗电。

    private var bgPollRuns = 0
    private val bgPoll = object : Runnable {
        override fun run() {
            KpiRecorder.onPoll(sessionId)
            loadHistory()
            pollApprovals()
            pollQuestions()
            bgPollRuns++
            if (bgPollRuns <= BG_POLL_MAX_RUNS) handler.postDelayed(this, BG_POLL_INTERVAL_MS)
        }
    }

    private fun startBgPollIfDegraded() {
        if (PushChannelManager.channel(this) != PushChannelManager.Channel.DEGRADED_POLL) return
        if (!ConversationForegroundService.isRunning()) return // 无 turn 进行中不值得息屏轮询
        if (wsHealthy()) return // WS 还活着，FGS 已兜住，无需短轮询
        handler.removeCallbacks(bgPoll)
        bgPollRuns = 0
        handler.postDelayed(bgPoll, BG_POLL_INTERVAL_MS)
    }

    private fun stopBgPoll() {
        handler.removeCallbacks(bgPoll)
    }

    // ---------- 图片选择与上传（图文消息） ----------

    /** Photo Picker 回调：读字节 → 本地缩略图预览 → 子线程上传 /api/v1/files，成功暂存 file_id 待发送 */
    private fun onImagePicked(uri: Uri) {
        val bytes = try {
            contentResolver.openInputStream(uri)?.use { it.readBytes() }
        } catch (e: Exception) {
            null
        }
        if (bytes == null || bytes.isEmpty()) {
            Toast.makeText(this, "读取图片失败", Toast.LENGTH_LONG).show()
            return
        }
        val mime = contentResolver.getType(uri) ?: "image/jpeg"
        pendingImageBitmap = decodePreview(bytes)
        pendingImageFileId = null
        imageUploading = true
        showImagePreview("上传中…")
        Thread {
            try {
                val fid = Api.uploadFile(server(), token(), bytes, queryDisplayName(uri), mime)
                handler.post {
                    imageUploading = false
                    pendingImageFileId = fid
                    showImagePreview("待发送，随下一条消息发出")
                }
            } catch (e: ApiException) {
                handler.post {
                    imageUploading = false
                    clearPendingImage()
                    handleApiError(e)
                }
            } catch (e: Exception) {
                handler.post {
                    imageUploading = false
                    clearPendingImage()
                    Toast.makeText(this, "图片上传失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 输入区预览条：显示缩略图与状态文案（上传中…/待发送） */
    private fun showImagePreview(state: String) {
        ivImagePreview.setImageBitmap(pendingImageBitmap)
        tvImageState.text = state
        imagePreviewBar.visibility = View.VISIBLE
    }

    /** 移除/发送后清空待发图片状态并隐藏预览条 */
    private fun clearPendingImage() {
        pendingImageFileId = null
        pendingImageBitmap = null
        imageUploading = false
        ivImagePreview.setImageDrawable(null)
        imagePreviewBar.visibility = View.GONE
    }

    /** 取相册文件显示名（OpenableColumns），取不到回退 image.jpg */
    private fun queryDisplayName(uri: Uri): String {
        try {
            contentResolver.query(uri, null, null, null, null)?.use { c ->
                val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                if (idx >= 0 && c.moveToFirst()) {
                    val name = c.getString(idx)
                    if (!name.isNullOrEmpty()) return name
                }
            }
        } catch (e: Exception) {
            // 回退默认名
        }
        return "image.jpg"
    }

    /** 本地预览缩略图解码（降采样到长边 ~256px），失败返回 null（预览条仅显示状态文案） */
    private fun decodePreview(bytes: ByteArray): Bitmap? {
        return try {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
            var sample = 1
            val maxDim = maxOf(bounds.outWidth, bounds.outHeight)
            while (maxDim / (sample * 2) > 256) sample *= 2
            val opts = BitmapFactory.Options().apply { inSampleSize = sample }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
        } catch (e: Exception) {
            null
        }
    }

    // ---------- 发送 ----------

    private fun sendCurrentText(onSent: ((String, String) -> Unit)? = null) {
        if (imageUploading) {
            Toast.makeText(this, "图片仍在上传中，请稍候", Toast.LENGTH_SHORT).show()
            return
        }
        val text = etInput.text.toString().trim()
        val imageId = pendingImageFileId
        if (text.isEmpty() && imageId.isNullOrEmpty()) return
        etInput.setText("")
        // 发送成功后清空本会话草稿
        Prefs.saveDraft(this, sessionId, "")
        // 斜杠命令拦截：未命中的 / 开头文本按普通 prompt 发送（与官方一致）
        if (text.startsWith("/") && handleSlash(text)) return
        // 漂移确认（bridge-mode-truth）：选择器当前值 ≠ 服务端记录的该会话上次值（且服务端值非空）时
        // 先确认再发；服务端值未知（旧桥无字段）不弹，整体回落现状行为
        val current = currentModes()
        if (ModeTruth.permissionDrift(current.permissionMode, serverPermissionMode) ||
            ModeTruth.modelDrift(current.model, serverModel)
        ) {
            AlertDialog.Builder(this)
                .setTitle("运行方式有变化")
                .setMessage(
                    ModeTruth.driftMessage(
                        serverPermissionMode, current.permissionMode,
                        serverModel, current.model
                    )
                )
                .setPositiveButton("仍要发送") { _, _ -> dispatchPrompt(text, imageId, onSent) }
                .setNegativeButton("取消", null)
                .show()
            return
        }
        dispatchPrompt(text, imageId, onSent)
    }

    /** 漂移确认通过（或无漂移）后的实际发送：乐观回显 + POST prompt + 下一轮刷新对齐服务端真值 */
    private fun dispatchPrompt(text: String, imageId: String?, onSent: ((String, String) -> Unit)?) {
        val local = ChatMsg(
            "local-" + System.currentTimeMillis(), "user", text,
            timeMillis = System.currentTimeMillis(),
            imageFileId = imageId.orEmpty()
        )
        clearPendingImage()
        pendingLocal.add(local)
        adapter.add(local)
        scrollToBottom()
        // 发送即明确回到跟随态：即便此前上滑解锁，自己的消息+后续回复都跟着滚到底
        engageAutoFollow()
        showStatus("正在思考…")
        Thread {
            try {
                // 桥主机（claude/codex）无会话级模型时不下发全局默认 k3：model 留空让 bridge 省略
                // --model 参数，CLI 走自身默认路由（auto:cc-main / auto:codex）；官方 kimi 主机维持全局默认
                val effectiveModel = if (serverType == "kimi") Prefs.model(this@ChatActivity) else profile?.model.orEmpty()
                val status = Api.sendPrompt(server(), token(), sessionId, text, effectiveModel, profile, imageId)
                // 发送成功后服务端已记录本次运行值：下一轮刷新自然拿到新值（不在本地手动改写 serverXxx）
                refreshSessionTruth()
                handler.post {
                    if (status == "queued") {
                        showStatus("排队中，等待当前任务完成…")
                        adapter.markQueued(local.id)
                    }
                    onSent?.invoke(status, text)
                }
            } catch (e: ApiException) {
                if (Api.isModelRejected(e)) {
                    // 模型池拒绝（MODEL_NOT_ALLOWED/MODEL_DISABLED）：明确提示+自动刷新池
                    // +选择器回默认；不静默换模型重发
                    handler.post {
                        removePendingEcho(local)
                        hideStatus()
                        onModelRejected()
                    }
                } else {
                    handler.post {
                        removePendingEcho(local)
                        handleApiError(e)
                    }
                }
            } catch (e: Exception) {
                handler.post {
                    removePendingEcho(local)
                    hideStatus()
                    Toast.makeText(this, "发送失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 实时注入仍先走普通发送；确认已排队后，再按文本找到刚入队的 prompt */
    private fun steerCurrentText() {
        sendCurrentText { status, text ->
            if (status == "queued") {
                handler.postDelayed({ steerLatestQueuedPrompt(text) }, 300)
            } else {
                // 等待发送期间当前 turn 已结束：消息直接执行，无需再注入
                loadHistory()
            }
        }
    }

    /** 同文本重复排队时取 created_at 最新的一条；查不到/无 id 统一走保留排队提示 */
    private fun steerLatestQueuedPrompt(text: String) {
        Thread {
            val prompt = try {
                Api.listQueuedPrompts(server(), token(), sessionId).queued
                    .filter { it.text.trim() == text.trim() }
                    .maxByOrNull { parseIso(it.createdAt) }
            } catch (e: Exception) {
                null
            }
            handler.post { steerQueuedPrompt(prompt?.id.orEmpty()) }
        }.start()
    }

    /** 注入只移动 queued prompt，不调用 abort；失败不得删除本地或服务端排队消息 */
    private fun steerQueuedPrompt(promptId: String) {
        if (promptId.isEmpty()) {
            showSteerFallback()
            return
        }
        Thread {
            val steered = try {
                Api.steerPrompt(server(), token(), sessionId, promptId)
            } catch (e: Exception) {
                false
            }
            handler.post {
                if (steered) {
                    Toast.makeText(this, "已注入当前轮", Toast.LENGTH_SHORT).show()
                    loadHistory()
                } else {
                    showSteerFallback()
                }
            }
        }.start()
    }

    private fun showSteerFallback() {
        Toast.makeText(this, "该后端不支持实时注入，已保留排队", Toast.LENGTH_LONG).show()
    }

    /** 发送失败撤回乐观回显：从 pendingLocal 与列表中移除，并修正工具条目下标 */
    private fun removePendingEcho(local: ChatMsg) {
        pendingLocal.remove(local)
        val idx = adapter.removeById(local.id)
        if (idx >= 0) {
            toolItems.entries.forEach { if (it.value > idx) it.setValue(it.value - 1) }
        }
    }

    // ---------- 斜杠命令 ----------

    /** 命令补全候选：命令名 + 一行说明（与 handleSlash 支持的命令保持一致） */
    private val slashCommands = listOf(
        "/compact" to "压缩当前会话历史",
        "/archive" to "归档会话",
        "/fork" to "分叉当前会话",
        "/rename" to "重命名会话（/rename 新标题）",
        "/abort" to "中止本轮执行",
        "/stop" to "同 /abort",
        "/new" to "新建会话",
        "/help" to "命令帮助",
    )
    /** "/" 命令补全弹窗（锚定在输入框上方，无候选时收起） */
    private var slashPopup: ListPopupWindow? = null

    /** 输入 "/" 时在输入框上方弹出命令补全列表：前缀过滤（大小写不敏感），选中填入 "/cmd " 并把光标移到末尾 */
    private fun setupSlashCompletion() {
        val cmdAdapter = object : ArrayAdapter<Pair<String, String>>(this, R.layout.item_slash_command) {
            override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
                val v = convertView ?: LayoutInflater.from(parent.context)
                    .inflate(R.layout.item_slash_command, parent, false)
                val (name, desc) = getItem(position)!!
                v.findViewById<TextView>(R.id.tvSlashName).text = name
                v.findViewById<TextView>(R.id.tvSlashDesc).text = desc
                return v
            }
        }
        val popup = ListPopupWindow(this)
        popup.anchorView = etInput
        popup.setAdapter(cmdAdapter)
        popup.setOnItemClickListener { _, _, position, _ ->
            val name = cmdAdapter.getItem(position)?.first ?: return@setOnItemClickListener
            // 补全为 "/cmd "（带尾随空格，/rename 后可直接接标题），光标移到末尾
            etInput.setText("$name ")
            etInput.setSelection(etInput.text.length)
            popup.dismiss()
        }
        slashPopup = popup
        etInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                updateSlashPopup(cmdAdapter, popup, s?.toString() ?: "")
            }
        })
    }

    /** 仅当文本以 "/" 开头且尚未输入空格（仍在敲命令 token）时按前缀过滤弹出；
     *  无候选、不再以 "/" 开头或已输入空格（含发送清空）时收起 */
    private fun updateSlashPopup(
        cmdAdapter: ArrayAdapter<Pair<String, String>>,
        popup: ListPopupWindow,
        text: String
    ) {
        val filtered = if (text.startsWith("/") && !text.contains(' ') && !text.contains('\n')) {
            SessionCapabilities.filterCompactInList(slashCommands, currentCaps)
                .filter { it.first.startsWith(text, ignoreCase = true) }
        } else {
            emptyList()
        }
        if (filtered.isEmpty()) {
            popup.dismiss()
            return
        }
        cmdAdapter.clear()
        cmdAdapter.addAll(filtered)
        popup.width = etInput.width
        popup.show()
    }

    /** 命中内置命令返回 true（已处理）；未命中返回 false，由调用方当普通 prompt 发送 */
    private fun handleSlash(text: String): Boolean {
        // 按首 token 匹配命令（/fork xxx 也算 /fork），与 CLI 行为一致
        when (text.lowercase().substringBefore(' ').substringBefore('\n')) {
            "/compact" -> runCompactAction()
            "/archive" -> runSessionAction("archive") {
                Toast.makeText(this, "会话已归档", Toast.LENGTH_SHORT).show()
                finish() // 返回会话列表
            }
            "/fork" -> runSessionAction("fork") { data -> openForkedSession(data) }
            "/rename", "/title" -> {
                // 取首个空格后的全部剩余文本作为新标题（允许标题内含空格）
                val newTitle = text.substringAfter(' ', "").trim()
                if (newTitle.isEmpty()) {
                    Toast.makeText(this, "用法：/rename 新标题", Toast.LENGTH_SHORT).show()
                } else {
                    renameSession(newTitle)
                }
            }
            "/abort", "/stop" -> abortTurn() // 走 abort→cancel 回退的统一中止路径（斜杠直打 :abort 在 2.7.0 native 下 404）
            "/new" -> createSessionFromSlash()
            "/help" -> showSlashHelp()
            else -> return false
        }
        return true
    }

    /** /compact：body 传 {"async":true} 立即受理，成功/失败以 operation.updated 终态（或 GET 对账）为准 */
    private fun runCompactAction() {
        if (!SessionCapabilities.isCompactSupported(currentCaps)) {
            Toast.makeText(this, "当前会话类型不支持压缩上下文", Toast.LENGTH_SHORT).show()
            return
        }
        val existing = compactOperationId
        if (!existing.isNullOrEmpty()) {
            showStatus("压缩中…")
            Toast.makeText(this, "压缩中…", Toast.LENGTH_SHORT).show()
            reconcileCompactOperation(existing)
            return
        }
        showStatus("正在压缩会话历史…")
        Thread {
            try {
                val data = Api.sessionAction(
                    server(), token(), sessionId, "compact", JSONObject().put("async", true)
                )
                handler.post {
                    if (isFinishing || isDestroyed) return@post
                    val opId = if (data.isNull("operationId")) "" else data.optString("operationId", "")
                    val state = if (data.isNull("state")) "" else data.optString("state", "")
                    if (opId.isNotEmpty()) {
                        compactOperationId = opId
                        if (state in setOf("succeeded", "failed", "cancelled", "unknown")) {
                            handleCompactTerminal(state, data)
                        } else {
                            showStatus("压缩中…")
                            Toast.makeText(this, "压缩中…", Toast.LENGTH_SHORT).show()
                            startCompactPolling(opId)
                        }
                    } else {
                        // 旧桥兼容：HTTP code=0 且无 operationId（旧桥同步压完直接返回）
                        compactOperationId = null
                        hideStatus()
                        Toast.makeText(this, "历史已压缩", Toast.LENGTH_SHORT).show()
                        loadHistory()
                        updateContextView()
                    }
                }
            } catch (e: ApiException) {
                handler.post {
                    if (isFinishing || isDestroyed) return@post
                    val bgData = e.data
                    val bgOpId = if (bgData != null && !bgData.isNull("operationId")) bgData.optString("operationId", "") else ""
                    if (e.businessCode == 40990 && bgOpId.isNotEmpty()) {
                        compactOperationId = bgOpId
                        showStatus("压缩中…")
                        Toast.makeText(this, "压缩中…", Toast.LENGTH_SHORT).show()
                        startCompactPolling(bgOpId)
                        return@post
                    }
                    compactOperationId = null
                    stopCompactPolling()
                    hideStatus()
                    when {
                        e.httpCode == 401 || e.httpCode == 403 -> handleApiError(e)
                        e.businessCode == 40992 -> {
                            Toast.makeText(this, "压缩结果待确认，请稍后刷新查看", Toast.LENGTH_LONG).show()
                        }
                        e.businessCode == 40991 && (e.message ?: "").contains("已取消") -> {
                            Toast.makeText(this, "压缩已取消", Toast.LENGTH_LONG).show()
                        }
                        else -> handleApiError(e)
                    }
                }
            } catch (e: Exception) {
                handler.post {
                    if (isFinishing || isDestroyed) return@post
                    compactOperationId = null
                    stopCompactPolling()
                    hideStatus()
                    Toast.makeText(this, "压缩失败：${e.message ?: e.toString()}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 处理 compact 终态（或进行态）快照：幂等防重（同一 operationId 终态只提示/刷新一次） */
    private fun handleCompactTerminal(state: String, data: JSONObject) {
        val opId = if (data.isNull("operationId")) "" else data.optString("operationId", "")
        val snapshot = if (data.optString("state", "") == state) data else JSONObject(data.toString()).put("state", state)
        applyCompactAction(reduceCompactOperation(snapshot, compactOperationId), opId)
    }

    private fun applyCompactAction(action: CompactAction, opId: String) {
        if (isFinishing || isDestroyed) return
        if (action !is CompactAction.Started && action !is CompactAction.None) {
            val terminalKey = opId.ifEmpty { "anonymous" }
            if (compactHandledTerminalId == terminalKey && compactOperationId == null) return
            compactHandledTerminalId = terminalKey
        }
        when (action) {
            is CompactAction.None -> Unit
            is CompactAction.Started -> {
                if (opId.isNotEmpty() && compactHandledTerminalId == opId) return
                if (opId.isNotEmpty() && compactOperationId != opId) {
                    compactOperationId = opId
                    startCompactPolling(opId)
                }
                showStatus("压缩中…")
            }
            is CompactAction.Succeeded -> {
                compactOperationId = null
                stopCompactPolling()
                hideStatus()
                Toast.makeText(this, "历史已压缩", Toast.LENGTH_SHORT).show()
                loadHistory()
                updateContextView()
            }
            is CompactAction.Failed -> {
                compactOperationId = null
                stopCompactPolling()
                hideStatus()
                Toast.makeText(this, "压缩失败：" + action.message, Toast.LENGTH_LONG).show()
            }
            is CompactAction.Cancelled -> {
                compactOperationId = null
                stopCompactPolling()
                hideStatus()
                Toast.makeText(this, "压缩已取消", Toast.LENGTH_LONG).show()
            }
            is CompactAction.Unknown -> {
                compactOperationId = null
                stopCompactPolling()
                hideStatus()
                Toast.makeText(this, "压缩结果待确认，请稍后刷新查看", Toast.LENGTH_LONG).show()
            }
        }
    }

    override fun onOperationUpdated(op: JSONObject) {
        handler.post {
            if (isFinishing || isDestroyed) return@post
            val action = reduceCompactOperation(op, compactOperationId)
            val p = op.optJSONObject("payload") ?: op
            val opId = if (p.isNull("operationId")) "" else p.optString("operationId", "")
            applyCompactAction(action, opId)
        }
    }

    /** 后台对账一次 GET /operations/{opId}（重连、重进会话或 WS 漏帧兜底） */
    private fun reconcileCompactOperation(opId: String) {
        Thread {
            val data = try {
                Api.getSessionOperation(server(), token(), sessionId, opId)
            } catch (e: Exception) {
                null
            } ?: return@Thread
            handler.post {
                if (isFinishing || isDestroyed || compactOperationId != opId) return@post
                applyCompactAction(reduceCompactOperation(data, compactOperationId), opId)
            }
        }.start()
    }

    /** 轻量轮询兜底：WS 在线时终态先到并自清；WS 断连时最长 240s 内靠 REST 收敛终态 */
    private fun startCompactPolling(opId: String) {
        stopCompactPolling()
        compactPollStartedAtMs = System.currentTimeMillis()
        val r = object : Runnable {
            override fun run() {
                if (isFinishing || isDestroyed || compactOperationId != opId) return
                Thread {
                    val data = try {
                        Api.getSessionOperation(server(), token(), sessionId, opId)
                    } catch (e: Exception) {
                        null
                    }
                    handler.post {
                        if (isFinishing || isDestroyed || compactOperationId != opId) return@post
                        if (data != null) {
                            applyCompactAction(reduceCompactOperation(data, compactOperationId), opId)
                            if (compactOperationId != opId) return@post
                        }
                        if (System.currentTimeMillis() - compactPollStartedAtMs < 240_000L) {
                            compactPollRunnable?.let { handler.postDelayed(it, 3_000L) }
                        }
                    }
                }.start()
            }
        }
        compactPollRunnable = r
        handler.postDelayed(r, 3_000L)
    }

    private fun stopCompactPolling() {
        compactPollRunnable?.let { handler.removeCallbacks(it) }
        compactPollRunnable = null
    }

    /** 子线程执行会话动作（POST /sessions/{id}:{action}），成功回调在主线程 */
    private fun runSessionAction(action: String, onSuccess: (JSONObject) -> Unit) {
        showStatus("执行 /$action …")
        Thread {
            try {
                val data = Api.sessionAction(server(), token(), sessionId, action)
                handler.post {
                    hideStatus()
                    onSuccess(data)
                }
            } catch (e: ApiException) {
                handler.post {
                    hideStatus()
                    handleApiError(e)
                }
            } catch (e: Exception) {
                handler.post {
                    hideStatus()
                    Toast.makeText(this, "/$action 失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 「从这里分叉」：:fork 全量克隆 → 对新会话 :undo {"count":n} 裁掉该消息之后的 n 条 user 消息 → 跳转新会话 */
    private fun forkFromMessage(msg: ChatMsg) {
        val idx = messages.indexOfFirst { it.id == msg.id }
        if (idx < 0) return
        // 只统计已进入服务端历史的 user 消息（本地回显/排队中/执行中的气泡不在历史里，:undo 裁不到）
        val n = messages.subList(idx + 1, messages.size).count {
            it.role == "user" &&
                !it.id.startsWith("local-") && !it.id.startsWith("queued-") && !it.id.startsWith("active-")
        }
        showStatus("分叉中…")
        Thread {
            try {
                val data = Api.sessionAction(server(), token(), sessionId, "fork")
                val newId = data.optString("id").ifEmpty {
                    data.optJSONObject("session")?.optString("id").orEmpty()
                }
                if (newId.isEmpty()) {
                    handler.post {
                        hideStatus()
                        Toast.makeText(this, "fork 成功但未返回新会话 ID", Toast.LENGTH_LONG).show()
                    }
                    return@Thread
                }
                var undoFailed: String? = null
                if (n > 0) {
                    try {
                        Api.undoSession(server(), token(), newId, n)
                    } catch (e: Exception) {
                        // 新会话已建但裁剪失败：保留新会话，提示用户内容未裁剪
                        undoFailed = e.message ?: e.toString()
                    }
                }
                val newTitle = data.optString("title").ifEmpty {
                    data.optJSONObject("session")?.optString("title").orEmpty()
                }.ifEmpty { "Fork 会话" }
                handler.post {
                    hideStatus()
                    if (undoFailed != null) {
                        Toast.makeText(this, "新会话已创建，但内容未裁剪（undo 失败：$undoFailed）", Toast.LENGTH_LONG).show()
                    }
                    startActivity(Intent(this, ChatActivity::class.java).apply {
                        putExtra(EXTRA_SESSION_ID, newId)
                        putExtra(EXTRA_SESSION_TITLE, newTitle)
                    })
                }
            } catch (e: ApiException) {
                handler.post {
                    hideStatus()
                    handleApiError(e)
                }
            } catch (e: Exception) {
                handler.post {
                    hideStatus()
                    Toast.makeText(this, "分叉失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** :fork 返回新会话（data 内含 id，兼容嵌套 session 对象），跳转到新会话 */
    private fun openForkedSession(data: JSONObject) {
        val newId = data.optString("id").ifEmpty {
            data.optJSONObject("session")?.optString("id").orEmpty()
        }
        if (newId.isEmpty()) {
            Toast.makeText(this, "fork 成功但未返回新会话 ID", Toast.LENGTH_LONG).show()
            return
        }
        val newTitle = data.optString("title").ifEmpty {
            data.optJSONObject("session")?.optString("title").orEmpty()
        }.ifEmpty { "Fork 会话" }
        startActivity(Intent(this, ChatActivity::class.java).apply {
            putExtra(EXTRA_SESSION_ID, newId)
            putExtra(EXTRA_SESSION_TITLE, newTitle)
        })
    }

    /** /rename（/title）：优先 PATCH /sessions/{id}/title（bridge-pin 显式命名=锁定，
     *  CLI 改 native 标题后 app 不跟随）；旧桥无端点（404/unsupported action）回退
     *  POST /sessions/{id}/profile 顶层 title。成功同步顶部标题。 */
    private fun renameSession(newTitle: String) {
        showStatus("重命名会话…")
        Thread {
            try {
                try {
                    Api.patchSessionTitle(server(), token(), sessionId, newTitle)
                } catch (e: ApiException) {
                    if (!Api.isRouteUnsupported(e)) throw e
                    Api.renameSession(server(), token(), sessionId, newTitle)
                }
                handler.post {
                    hideStatus()
                    tvTitle.text = newTitle
                    sessionTitle = newTitle
                    Toast.makeText(this, "已重命名为「$newTitle」", Toast.LENGTH_SHORT).show()
                }
            } catch (e: ApiException) {
                handler.post {
                    hideStatus()
                    handleApiError(e)
                }
            } catch (e: Exception) {
                handler.post {
                    hideStatus()
                    Toast.makeText(this, "重命名失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** /new：复用列表页同款建会话流程（工作区选择策略与 SessionsActivity 一致） */
    private fun createSessionFromSlash() {
        showStatus("创建新会话…")
        Thread {
            try {
                val list = Api.listWorkspaces(server(), token())
                val lastId = Prefs.lastWorkspaceId(this)
                val ws = list.firstOrNull { it.id == lastId }
                    ?: list.maxByOrNull { it.sessionCount }
                if (ws == null) {
                    handler.post {
                        hideStatus()
                        Toast.makeText(this, "没有可用工作区", Toast.LENGTH_LONG).show()
                    }
                    return@Thread
                }
                val s = Api.createSession(server(), token(), ws)
                handler.post {
                    hideStatus()
                    startActivity(Intent(this, ChatActivity::class.java).apply {
                        putExtra(EXTRA_SESSION_ID, s.id)
                        putExtra(EXTRA_SESSION_TITLE, s.title)
                    })
                }
            } catch (e: ApiException) {
                handler.post {
                    hideStatus()
                    handleApiError(e)
                }
            } catch (e: Exception) {
                handler.post {
                    hideStatus()
                    Toast.makeText(this, "创建会话失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun showSlashHelp() {
        AlertDialog.Builder(this)
            .setTitle("支持的命令")
            .setMessage(
                """
                /compact — 压缩当前会话历史
                /archive — 归档当前会话并返回会话列表
                /fork — 复制当前会话并跳转到新会话
                /rename（或 /title）— 重命名当前会话，用法：/rename 新标题
                /abort（或 /stop）— 中止当前正在执行的任务
                /new — 新建会话
                /help — 显示本帮助

                其他 / 开头的文本按普通消息发送。
                """.trimIndent()
            )
            .setPositiveButton("知道了", null)
            .show()
    }

    // ---------- WsClient.Listener（回调在 WS 线程，统一切主线程） ----------

    /** WS 断连标记：重连成功（onOpen）时据它清掉"连接断开，正在重连…"横幅——
     *  之前 onOpen 不隐横幅，一次瞬时断网后横幅永久残留，看起来"总是断" */
    private var wsDisconnected = false

    override fun onOpen() {
        handler.post {
            wsLive = true
            fallbackPollRuns = 0
            if (wsDisconnected) {
                wsDisconnected = false
                if (!turnActive) hideStatus()
            }
            stopHistoryPoll() // AND-RT-06：WS 恢复即停兜底轮询
            loadHistory()
            compactOperationId?.let { reconcileCompactOperation(it) }
        }
    }

    override fun onClosed() {
        handler.post {
            wsLive = false
            wsDisconnected = true
            showStatus("连接断开，正在重连…")
            startHistoryPoll() // AND-RT-06：断连即启动兜底轮询（5s→15s 退避）
        }
    }

    override fun onAuthError() {
        handler.post {
            Toast.makeText(this, "Token 无效，请重新填写", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, SettingsActivity::class.java))
        }
    }

    override fun onError(message: String) {
        handler.post {
            Toast.makeText(this, message, Toast.LENGTH_LONG).show()
        }
    }

    override fun onWorkChanged(busy: Boolean) {
        handler.post {
            if (busy) {
                turnActive = true
                if (textFrames.isEmpty()) showStatus("工作中…")
                startHistoryPoll()
            } else {
                turnActive = false
                cancelStreamRefresh()
                hideStatus()
                startHistoryPoll() // AND-RT-06：健康则零轮询，断连才兜底
                loadHistory() // busy 消失最后刷一次（收不到 turn.upsert 时也能看到回复）
            }
        }
    }

    override fun onSessionStatus(statusJson: JSONObject) {
        handler.post {
            val statusSessionId = statusJson.optString("sessionId").ifEmpty {
                statusJson.optString("session_id").ifEmpty { statusJson.optString("session") }
            }
            if (statusSessionId != sessionId) return@post
            SessionCapabilities.parseFromStatusOp(statusJson)?.let { currentCaps = it }
        }
    }

    override fun onPhase(kind: String, stream: String) {
        handler.post {
            when (kind) {
                "running" -> {
                    turnActive = true
                    startHistoryPoll()
                    showStatus(if (stream == "thinking") "正在思考…" else "工作中…")
                }
                "tool_call" -> {
                    // reset 快照里的实时阶段（订阅中途加入时唯一能拿到的工作状态）
                    turnActive = true
                    startHistoryPoll()
                    showStatus("工作中…")
                }
                "streaming" -> {
                    turnActive = true
                    startHistoryPoll()
                    if (stream == "thinking") showStatus("正在思考…") else hideStatus()
                }
                "ended", "interrupted" -> {
                    turnActive = false
                    cancelStreamRefresh()
                    hideStatus()
                    startHistoryPoll() // AND-RT-06：健康则零轮询，断连才兜底
                    loadHistory()
                }
            }
        }
    }

    override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) {
        handler.post {
            when (kind) {
                "text" -> {
                    // 只渲染 assistant 正文：user 帧（含系统注入的 <system-reminder>/<cron-fire>）一律不进气泡，
                    // 历史消息里的注入块由 Api.getMessages 过滤
                    if (role != "assistant") return@post
                    if (!textFrames.containsKey(frameId)) {
                        textFrames[frameId] = StringBuilder(text)
                        wsFrameCache[frameId] = text
                        refreshStreamingBubble()
                        KpiRecorder.markRendered("bridge", "frame.upsert")
                    } else {
                        wsFrameCache[frameId] = textFrames[frameId]!!.toString()
                    }
                }
                // thinking 帧只更新状态条，不当正文渲染
                "thinking" -> showStatus("正在思考…")
            }
        }
    }

    override fun onFrameAppend(frameId: String, offset: Long, text: String) {
        handler.post {
            val sb = textFrames[frameId] ?: return@post
            sb.append(text)
            wsFrameCache[frameId] = sb.toString()
            refreshStreamingBubble()
            KpiRecorder.markRendered("bridge", "frame.append")
        }
    }

    override fun onToolFrame(frameId: String, name: String, state: String, summary: String) {
        handler.post {
            if (frameId.isEmpty()) return@post
            // running 用 🔧，done 标记 ✓；临时条目不进历史，turn 结束后随 loadHistory 清除
            val mark = if (state == "done") "✓" else "🔧"
            val text = if (summary.isEmpty()) "$mark $name" else "$mark $name: $summary"
            val idx = toolItems[frameId]
            if (idx != null && idx in messages.indices && messages[idx].id == "tool-$frameId") {
                adapter.updateText(idx, text)
            } else {
                toolItems[frameId] = adapter.add(ChatMsg("tool-$frameId", "tool", text, timeMillis = System.currentTimeMillis()))
                // FIX-SCROLL-FOLLOW：工具帧新增同样受手势锁门控（用户上滑阅读后即便在
                // isNearBottom 容差内也不得拽底，只按锚点保持阅读位置）
                if (shouldFollowBottom(isNearBottom())) scrollToBottom()
            }
            if (state == "running") showStatus("工作中：$name")
        }
    }

    override fun onTurnState(state: String, error: String?) {
        handler.post {
            when (state) {
                "running" -> {
                    turnActive = true
                    cancelStreamRefresh()
                    textFrames.clear()
                    streamingIndex = -1
                    startHistoryPoll()
                }
                "completed" -> {
                    turnActive = false
                    cancelStreamRefresh()
                    textFrames.clear()
                    streamingIndex = -1
                    hideStatus()
                    startHistoryPoll() // AND-RT-06：健康则零轮询，断连才兜底
                    loadHistory()
                    KpiRecorder.markRendered("bridge", "turn.state")
                    // FIX-SCROLL-FOLLOW：turn 结束内容归历史走 poll 轮渲染。此处不再按位置强制
                    // engageAutoFollow——isNearBottom 是倒数第 3 条容差，用户上滑阅读最近 2~3 条时
                    // 也恒为 true，若在此重锁会把上一轮解锁顶掉（复发根因）。用户真正滑回底部由
                    // onScrolled dy>0 && isNearBottom 同步锁上，无需这里补锁。
                }
                "failed", "cancelled" -> {
                    turnActive = false
                    cancelStreamRefresh()
                    textFrames.clear()
                    streamingIndex = -1
                    hideStatus()
                    startHistoryPoll() // AND-RT-06：健康则零轮询，断连才兜底
                    val msg = if (error.isNullOrEmpty()) "本轮对话失败（$state）" else "出错了：$error"
                    adapter.add(ChatMsg("err-" + System.currentTimeMillis(), "assistant", msg, isError = true, timeMillis = System.currentTimeMillis()))
                    // FIX-SCROLL-FOLLOW：失败/取消回显同样受手势锁门控，用户上滑阅读后不拽底
                    if (shouldFollowBottom(isNearBottom())) scrollToBottom()
                }
            }
        }
    }

    override fun onTranscriptReset() {
        handler.post {
            cancelStreamRefresh()
            textFrames.clear()
            streamingIndex = -1
        }
    }

    override fun onContextUsage(tokens: Long, maxTokens: Long) {
        handler.post {
            if (tokens > 0) contextTokens = tokens
            if (maxTokens > 0) contextLimit = maxTokens
            updateContextView()
        }
    }

    // ---------- 上下文用量显示 ----------

    private fun updateContextView() {
        if (contextTokens < 0) {
            tvContext.visibility = View.GONE
            return
        }
        // limit 优先级：当前模型的 max_context_size > WS maxContextTokens > 兜底 1M（实测服务端快照值）
        val limit = currentModelLimit() ?: if (contextLimit > 0) contextLimit else 1048576L
        tvContext.text = "上下文 ${fmtTokens(contextTokens)}/${fmtTokens(limit)} (${contextTokens * 100 / limit}%)"
        tvContext.visibility = View.VISIBLE
    }

    /** 当前会话模型（会话级模式档 model，空则全局设置）映射到的 max_context_size；未匹配/未拉取返回 null */
    private fun currentModelLimit(): Long? {
        // 桥主机未选会话级模型时不映射全局默认（全局默认是 kimi 系模型，桥上 CLI 走自身路由）
        val modelId = profile?.model?.ifEmpty { null }
            ?: Prefs.model(this).takeIf { serverType == "kimi" }
            ?: return null
        return serverModels.firstOrNull { it.model == modelId }?.maxContextSize?.takeIf { it > 0 }
    }

    /** token 数格式化：≥1000 用 k（23.5k / 1000k），否则原样；固定 US locale 避免小数点本地化 */
    private fun fmtTokens(n: Long): String =
        if (n >= 1000) {
            val k = n / 1000.0
            if (k % 1.0 == 0.0) "${k.toLong()}k" else String.format(java.util.Locale.US, "%.1fk", k)
        } else "$n"

    // ---------- 流式气泡 ----------

    /** 流式帧入口：200ms 内连续到达的帧去抖合并，只在窗口尾刷新一次气泡（避免高频 notify 打断布局） */
    private fun refreshStreamingBubble() {
        val now = System.currentTimeMillis()
        val sinceLast = now - lastStreamRefreshAt
        if (sinceLast >= streamRefreshDebounceMs) {
            lastStreamRefreshAt = now
            renderStreamingBubbleNow()
        } else if (!streamRefreshPending) {
            streamRefreshPending = true
            handler.postDelayed(streamRefreshRunnable, streamRefreshDebounceMs - sinceLast)
        }
        // 已挂起去抖任务：后续帧只更新数据，等窗口尾统一刷新
    }

    /** 立即把 textFrames 的累积文本落到流式气泡（去抖窗口到期/新帧首刷/兜底调用） */
    private fun renderStreamingBubbleNow() {
        val full = textFrames.values.joinToString("") { it.toString() }
        if (streamingIndex < 0) {
            streamingIndex = adapter.add(ChatMsg("stream", "assistant", full, streaming = true, timeMillis = System.currentTimeMillis()))
        } else {
            adapter.updateText(streamingIndex, full)
        }
        // 在底部附近才跟随新帧；手势锁门控——用户上翻阅读（含容差内）时不打断
        if (shouldFollowBottom(isNearBottom())) scrollToBottom()
    }

    // ---------- UI 辅助 ----------

    /** 解析服务端 ISO 时间戳（带时区偏移或 Z），失败返回 0（不显示时间） */
    private fun parseIso(s: String): Long {
        if (s.isEmpty()) return 0L
        return try {
            java.time.OffsetDateTime.parse(s).toInstant().toEpochMilli()
        } catch (e: Exception) {
            try {
                java.time.Instant.parse(s).toEpochMilli()
            } catch (e2: Exception) {
                0L
            }
        }
    }

    private fun showStatus(text: String) {
        tvStatus.text = text
        statusBar.visibility = View.VISIBLE
        updateStopButton()
    }

    private fun hideStatus() {
        // compact 未完成期间收到普通 busy=false / turn 结束信号不抹掉「压缩中…」状态条；
        // 所有 compact 终态分支均已先把 compactOperationId 置 null 再调 hideStatus()。
        if (compactOperationId != null) {
            tvStatus.text = "压缩中…"
            statusBar.visibility = View.VISIBLE
            updateStopButton()
            return
        }
        statusBar.visibility = View.GONE
    }

    /** 停止与实时注入按钮仅在 turn 进行中可见 */
    private fun updateStopButton() {
        btnStop.visibility = if (turnActive) View.VISIBLE else View.GONE
        if (::btnSteer.isInitialized) {
            btnSteer.visibility = if (turnActive) View.VISIBLE else View.GONE
        }
    }

    /** 中止当前 turn：POST :abort；中止中临时禁用按钮防重复点击，结果由 WS turn 状态回推 */
    private fun abortTurn() {
        btnStop.isEnabled = false
        Thread {
            try {
                try {
                    Api.sessionAction(server(), token(), sessionId, "abort")
                } catch (e: ApiException) {
                    // v2.7.0 改名 :cancel（API27-A）；200+unsupported action 同视为路由不支持（桌面 isRouteUnsupported 同款）
                    if (!Api.isRouteUnsupported(e)) throw e
                    Api.sessionAction(server(), token(), sessionId, "cancel")
                }
                handler.post { Toast.makeText(this, "已发送中止指令", Toast.LENGTH_SHORT).show() }
            } catch (e: Exception) {
                handler.post { Toast.makeText(this, "中止失败：${e.message}", Toast.LENGTH_LONG).show() }
            } finally {
                handler.post { btnStop.isEnabled = true }
            }
        }.start()
    }

    private fun scrollToBottom() {
        if (messages.isEmpty()) return
        val last = messages.size - 1
        // post 延迟到新 item 完成布局测量后再滚，避免落点不足导致最后一条半截留在列表下边界外
        recycler.post {
            recycler.scrollToPosition(last)
            // 再补一帧兜底：scrollToPosition 与首布局竞态可能未贴底，
            // 末项底边超出可视区（含 paddingBottom）时按差值补滚
            recycler.post {
                val lm = recycler.layoutManager as? LinearLayoutManager ?: return@post
                val v = lm.findViewByPosition(last) ?: return@post
                val visibleBottom = recycler.height - recycler.paddingBottom
                if (v.bottom > visibleBottom) recycler.scrollBy(0, v.bottom - visibleBottom)
            }
        }
    }

    /** 用户是否停留在底部附近（2 条容差）：轮询刷新/流式新帧只在底部时跟随到底 */
    private fun isNearBottom(): Boolean {
        val last = messages.size - 1
        if (last < 0) return true
        val lm = recycler.layoutManager as? LinearLayoutManager ?: return true
        return lm.findLastVisibleItemPosition() >= last - 2
    }

    /** 严格贴底（仅用于 auto-follow 重新锁定）：末条消息可见且底边不超出可视区。
     *  与 isNearBottom() 的倒数第 3 条容差不同——容差只适合"是否该跟随"的宽判，
     *  用作重新锁定会把上滑后仍停在尾部的阅读状态误判回跟随态。 */
    private fun isAtBottom(): Boolean {
        val last = messages.size - 1
        if (last < 0) return true
        val lm = recycler.layoutManager as? LinearLayoutManager ?: return true
        if (lm.findLastVisibleItemPosition() < last) return false
        val v = lm.findViewByPosition(last) ?: return false
        return v.bottom <= recycler.height - recycler.paddingBottom + 1
    }

    /** FIX-SCROLL-FOLLOW 语义判据：用户当前是否"跟随底部"（手势锁 + 位置双重条件）。
     *  autoFollowBottom 默认 true（含内容不足一屏/无滚动事件），与 atBottom 组合后等价旧行为；
     *  上滑解锁后即便仍在 isNearBottom 容差内也不再跟随，直到滑回底部。atBottom 取本轮已算的
     *  isNearBottom()（见调和块），避免重复布局查询 */
    private fun shouldFollowBottom(atBottom: Boolean): Boolean = autoFollowBottom && atBottom

    /** 用户回到底部时（滑回/发送）恢复 auto-follow 锁，后续新内容恢复跟随滚底 */
    private fun engageAutoFollow() {
        autoFollowBottom = true
    }

    /** 键盘遮挡加固（adjustResize 之上再兜底，兼容 MIUI 等第三方输入法 insets 异常）：
     *  IME 可见时滚到底保证最后消息+输入框不被遮；
     *  IME 底边盖过输入栏时给输入栏手动补 paddingBottom（差值>0 才加），IME 关闭复位 */
    private fun setupImeInsets() {
        val inputBar = findViewById<LinearLayout>(R.id.inputBar)
        val basePaddingBottom = inputBar.paddingBottom
        ViewCompat.setOnApplyWindowInsetsListener(inputBar) { v, insets ->
            val imeBottom = insets.getInsets(WindowInsetsCompat.Type.ime()).bottom
            val sysBottom = insets.getInsets(WindowInsetsCompat.Type.systemBars()).bottom
            val diff = imeBottom - sysBottom
            v.setPadding(
                v.paddingLeft, v.paddingTop, v.paddingRight,
                basePaddingBottom + if (diff > 0) diff else 0
            )
            if (insets.isVisible(WindowInsetsCompat.Type.ime())) {
                // FIX-SCROLL-FOLLOW：键盘弹出也受手势锁门控——用户上滑阅读历史时打开键盘
                // 不再被拽回底部，阅读位置按锚点保持；发送/滑回底部仍由 onScrolled/engage 恢复跟随
                if (shouldFollowBottom(isNearBottom())) scrollToBottom()
            }
            insets
        }
    }

    private fun handleApiError(e: ApiException) {
        if (e.httpCode == 401 || e.httpCode == 403) {
            Toast.makeText(this, "Token 无效，请重新填写", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, SettingsActivity::class.java))
        } else {
            Toast.makeText(this, "请求失败：${e.message}", Toast.LENGTH_LONG).show()
        }
    }

    /** 发送被模型池拒绝：明确提示用户重新选择；后台强制刷新池并回默认，
     *  不静默改用其他模型重发 */
    private fun onModelRejected() {
        val modeHint = when (poolPolicyMode) {
            "allowlist" -> "（白名单策略）"
            "open" -> "（开放策略）"
            else -> ""
        }
        Toast.makeText(this, "该模型已不可用$modeHint，请重新选择", Toast.LENGTH_LONG).show()
        val gen = nextModelLoadGeneration()
        Thread {
            val pool = try {
                Api.fetchModelPoolForDevice()
            } catch (e: Exception) {
                null
            }
            if (!isModelLoadCurrent(gen)) return@Thread  // 过期：本页已销毁/已重载
            handler.post {
                if (!isModelLoadCurrent(gen)) return@post
                Api.ModelPoolCache.reset()
                if (pool != null && pool.models.isNotEmpty() &&
                    !(pool.isAllowlist() && Api.poolToChoices(pool, cliDefaultAvailable()).isEmpty())
                ) {
                    poolSourceActive = true
                    poolPolicyMode = pool.policyMode
                    modelSelectorLocked = false
                    Api.ModelPoolCache.store(pool)
                    serverModels = pool.forSelector(sessionOrigin, hostBackend).toModelItems()
                    suppressProfileCallbacks = true
                    refreshModelChoices()
                    suppressProfileCallbacks = false
                } else {
                    poolSourceActive = false
                    if (pool != null && pool.isAllowlist()) {
                        // 白名单刷新后仍为空：锁定
                        disableModelSelector("模型池已锁定（白名单为空）")
                    } else {
                        disableModelSelector("模型池刷新失败，已锁定当前模型")
                    }
                }
                // 选择器回默认：池 default_model（在列时）→ 桥主机「跟随 CLI 默认」→ 首项
                val defaultModel = pool?.defaultModel.orEmpty()
                val target = when {
                    defaultModel.isNotEmpty() && defaultModel in modelChoices -> defaultModel
                    serverType != "kimi" && Api.MODEL_CLI_DEFAULT in modelChoices -> Api.MODEL_CLI_DEFAULT
                    else -> modelChoices.firstOrNull() ?: ""
                }
                if (target.isNotEmpty() && target != profile?.model.orEmpty()) {
                    updateModes(JSONObject().put("model", target), currentModes().copy(model = target))
                } else if (target.isNotEmpty()) {
                    spinnerModel.setSelection(modelChoices.indexOf(target).coerceAtLeast(0))
                }
            }
        }.start()
    }
}
