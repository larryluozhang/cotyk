package com.kimi.mobile

import android.content.ClipboardManager
import android.content.ClipData
import android.content.Context
import android.content.Intent
import android.graphics.Typeface
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.Editable
import android.text.TextWatcher
import android.view.Gravity
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import android.widget.ToggleButton
import androidx.appcompat.app.AlertDialog
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import com.google.android.material.chip.ChipGroup
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit

/** 调度工作区是跨主机虚拟入口：各主机中 id 为此值的工作区合并展示为一个「🤖 调度任务」 */
private const val AGENT_DISPATCH_WORKSPACE_ID = "__agent_dispatch__"
private const val AGENT_DISPATCH_WORKSPACE_NAME = "🤖 调度任务"

class SessionsActivity : CotykActivity() {

    private data class ProfileSnapshot(
        val profile: HostProfile,
        val sessions: List<SessionItem>,
        val workspaces: List<WorkspaceItem>,
        val error: Exception? = null
    )

    /** 已归档入口对话框的条目：主机 + 会话 + 是否已删除（deleted=true 来自 deleted_only 列表） */
    private data class ArchiveEntry(
        val profile: HostProfile,
        val session: SessionItem,
        val serverType: String,
        val deleted: Boolean
    )

    private val handler = Handler(Looper.getMainLooper())
    private val searchExecutor = Executors.newCachedThreadPool()

    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var btnInbox: Button
    private lateinit var adapter: SessionAdapter
    private lateinit var tvNewTarget: TextView
    private lateinit var hostFilter: Spinner
    private lateinit var workspaceFilter: Spinner
    private lateinit var statusFilters: ChipGroup
    private lateinit var searchInput: EditText
    private lateinit var searchProgress: ProgressBar
    private lateinit var emptyView: TextView
    private lateinit var loadError: TextView
    private lateinit var tvDispatchCount: TextView
    private lateinit var viewDispatchDot: View
    private lateinit var tvDispatchArrow: TextView
    private lateinit var dispatchListContainer: FrameLayout
    private lateinit var dispatchAdapter: SessionAdapter
    private lateinit var dispatchEmptyView: TextView

    private var workspacesByProfile = emptyMap<String, List<WorkspaceItem>>()
    private var allSessions = ArrayList<SessionItem>()
    private var hostProfiles = emptyList<HostProfile>()
    private var hostFilterIds = listOf("")
    private var workspaceFilterIds = listOf("")
    private var selectedHostId = ""
    private var selectedWorkspaceFilter = ""
    /** 新建会话显式目标；null 表示从未选择，回落到当前主机 + 常用工作区 */
    private var targetHostId: String? = null
    private var targetWorkspaceId: String? = null
    private var activeQuery = ""
    /** 调度任务区展开状态（默认收起，点击标题行展开机器会话列表） */
    private var dispatchExpanded = false
    private var searchJob: Future<*>? = null
    @Volatile private var searchGeneration = 0
    @Volatile private var deepSearchPool: ExecutorService? = null
    @Volatile private var loadGeneration = 0
    @Volatile private var loadPool: ExecutorService? = null

    private val serverTypeCache = ConcurrentHashMap<String, String>()
    private val serverTypeLocks = ConcurrentHashMap<String, Any>()

    /** 上次成功拿到的各主机会话快照：某主机失败/超时时先沿用，避免目录条目凭空消失 */
    private val lastGoodByProfile = HashMap<String, ProfileSnapshot>()
    /** 失败主机冷却截止时刻：冷却期内跳过该主机（直接用上次快照），
     *  避免每轮刷新都为挂死的主机耗满预算（2026-12-13 mi-9 实证）。 */
    private val profileCooldownUntil = HashMap<String, Long>()
    private val profileFailStreak = HashMap<String, Int>()

    private val searchRunnable = Runnable {
        val query = searchInput.text.toString().trim()
        if (query.length >= 2) startSearch(query)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_sessions)

        swipeRefresh = findViewById(R.id.swipeRefresh)
        btnInbox = findViewById(R.id.btnInbox)
        tvNewTarget = findViewById(R.id.tvNewTarget)
        // 功能区（筛选+落点区块）折叠开关：状态持久化，收起时四块全部隐藏
        val filterBlocks = listOf<View>(
            findViewById(R.id.blockStatusFilters),
            findViewById(R.id.blockArchivedEntry),
            findViewById(R.id.blockHostWorkspace),
            findViewById(R.id.blockNewTarget)
        )
        val tvFilterToggleArrow = findViewById<TextView>(R.id.tvFilterToggleArrow)
        fun applyFilterCollapse(collapsed: Boolean) {
            filterBlocks.forEach { it.visibility = if (collapsed) View.GONE else View.VISIBLE }
            tvFilterToggleArrow.text = if (collapsed) "▸" else "▾"
        }
        applyFilterCollapse(Prefs.filtersCollapsed(this))
        findViewById<View>(R.id.btnFilterToggle).setOnClickListener {
            val collapsed = !Prefs.filtersCollapsed(this)
            Prefs.setFiltersCollapsed(this, collapsed)
            applyFilterCollapse(collapsed)
        }
        hostFilter = findViewById(R.id.spinnerHostFilter)
        workspaceFilter = findViewById(R.id.spinnerWorkspaceFilter)
        statusFilters = findViewById(R.id.statusFilters)
        searchInput = findViewById(R.id.etSearchSessions)
        searchProgress = findViewById(R.id.searchProgress)
        emptyView = findViewById(R.id.tvEmpty)
        loadError = findViewById(R.id.tvLoadError)
        tvDispatchCount = findViewById(R.id.tvDispatchCount)
        CotykTypography.numeric(tvDispatchCount)
        viewDispatchDot = findViewById(R.id.viewDispatchDot)
        tvDispatchArrow = findViewById(R.id.tvDispatchArrow)
        dispatchListContainer = findViewById(R.id.blockDispatchList)
        dispatchEmptyView = findViewById(R.id.tvDispatchEmpty)
        targetHostId = Prefs.targetHostId(this)
        targetWorkspaceId = Prefs.targetWorkspaceId(this)
        val recycler = findViewById<RecyclerView>(R.id.recyclerSessions)
        recycler.layoutManager = LinearLayoutManager(this)
        recycler.cotykRowDividers()
        adapter = SessionAdapter(
            { session -> openSession(session) },
            { session -> showSessionActions(session) }
        )
        adapter.selectedKey = Prefs.lastSessionKey(this)
        recycler.adapter = adapter

        // 调度列表与普通列表共用行渲染/点击/长按语义，各自拥有剩余空间内的滚动视口。
        val dispatchRecycler = findViewById<RecyclerView>(R.id.recyclerDispatchSessions)
        dispatchRecycler.layoutManager = LinearLayoutManager(this)
        dispatchRecycler.cotykRowDividers()
        dispatchAdapter = SessionAdapter(
            { session -> openSession(session) },
            { session -> showSessionActions(session) }
        )
        dispatchAdapter.selectedKey = adapter.selectedKey
        dispatchRecycler.adapter = dispatchAdapter
        findViewById<View>(R.id.btnDispatchToggle).setOnClickListener {
            dispatchExpanded = !dispatchExpanded
            renderDispatchSection()
        }

        swipeRefresh.setOnRefreshListener {
            RealmCapabilitiesFetcher.refreshAsync(this) { renderCapabilityGating(it) }
            loadAll()
        }
        // SwipeRefreshLayout 的直接子项是 FrameLayout，要显式查询真实滚动列表。
        swipeRefresh.setOnChildScrollUpCallback { _, _ -> recycler.canScrollVertically(-1) }
        swipeRefresh.setColorSchemeResources(R.color.primary)

        findViewById<Button>(R.id.btnNewSession).setOnClickListener { createSession() }
        // ADR-REALM-v1 D3：按服务端能力集显隐入口（无权不画，非报错）
        applyCapabilityGating()
        findViewById<Button>(R.id.btnIdeas).setOnClickListener {
            startActivity(Intent(this, IdeasActivity::class.java))
        }
        findViewById<Button>(R.id.btnPlans).setOnClickListener {
            startActivity(Intent(this, PlansActivity::class.java))
        }
        findViewById<Button>(R.id.btnSettings).setOnClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
        }
        tvNewTarget.setOnClickListener { showTargetPicker() }
        // MOB-1.4：顶栏显性入口（取代原主机筛选行旁的 15sp 小字 tvInboxEntry）
        btnInbox.setOnClickListener {
            startActivity(Intent(this, InboxActivity::class.java))
        }
        findViewById<TextView>(R.id.tvArchivedEntry).setOnClickListener { showArchiveBrowser() }
        // 搜索范围图标开关：沿用持久化及立即重搜，说明不再引用已移除的下方复选框。
        val toggleSearchContent = findViewById<ToggleButton>(R.id.toggleSearchContent)
        val searchBar = findViewById<View>(R.id.blockSearch)
        searchInput.setOnFocusChangeListener { _, focused -> searchBar.isActivated = focused }
        fun updateSearchHint(checked: Boolean) {
            searchInput.setHint(
                if (checked) R.string.search_sessions_hint_content else R.string.search_sessions_hint_title
            )
            toggleSearchContent.contentDescription = getString(
                if (checked) R.string.search_content_on else R.string.search_content_off
            )
        }
        toggleSearchContent.isChecked = Prefs.searchContent(this)
        updateSearchHint(toggleSearchContent.isChecked)
        toggleSearchContent.setOnCheckedChangeListener { _, checked ->
            Prefs.setSearchContent(this, checked)
            updateSearchHint(checked)
            if (activeQuery.length >= 2) {
                handler.removeCallbacks(searchRunnable)
                cancelSearch()
                searchRunnable.run()
            }
        }
        searchInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}

            override fun afterTextChanged(s: Editable?) {
                handler.removeCallbacks(searchRunnable)
                cancelSearch()
                activeQuery = s?.toString()?.trim().orEmpty()
                if (activeQuery.length >= 2) {
                    handler.postDelayed(searchRunnable, 600)
                } else {
                    activeQuery = ""
                    applyFilter()
                }
            }
        })

        statusFilters.setOnCheckedChangeListener { _, _ -> applyFilter() }
        hostFilter.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                val newHostId = hostFilterIds.getOrElse(position) { "" }
                if (selectedHostId == newHostId) return
                selectedHostId = newHostId
                // 级联：切主机后重建工作区选项；原工作区过滤若属于别的主机（会产生"主机A+工作区B"空结果冲突）则重置
                if (selectedWorkspaceFilter.isNotEmpty() && selectedHostId.isNotEmpty() &&
                    selectedWorkspaceFilter != AGENT_DISPATCH_WORKSPACE_ID &&
                    !selectedWorkspaceFilter.startsWith("$selectedHostId:")
                ) {
                    selectedWorkspaceFilter = ""
                }
                setupSecondaryFilters()
                applyFilter()
            }

            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }
        workspaceFilter.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                selectedWorkspaceFilter = workspaceFilterIds.getOrElse(position) { "" }
                applyFilter()
            }

            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }
    }

    /** resumed 期间按设置间隔自动刷新（默认 60s，0=关闭），避免状态徽标停留旧状态。 */
    private val autoRefresh = object : Runnable {
        override fun run() {
            loadAll()
            scheduleAutoRefresh()
        }
    }

    private fun scheduleAutoRefresh() {
        val sec = Prefs.refreshIntervalSec(this)
        if (sec > 0) handler.postDelayed(autoRefresh, sec * 1000L)
    }

    override fun onResume() {
        super.onResume()
        loadAll()
        handler.removeCallbacks(autoRefresh)
        scheduleAutoRefresh()
        // AND-RT-02：徽标接入 ConnectionManager 的事件流（轻量 status 帧），不再只靠轮询
        ;(application as CotykApp).connectionManager.addStatusListener(badgeStatusListener)
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(autoRefresh)
        ;(application as CotykApp).connectionManager.removeStatusListener(badgeStatusListener)
    }

    /** WS work_changed 事件驱动的徽标刷新：更新内存中会话 busy 态并重绘（轮询仍作兜底） */
    private val badgeStatusListener = object : ConnectionManager.StatusListener {
        override fun onSessionStatus(serverUrl: String, sessionId: String, busy: Boolean) {
            handler.post {
                var changed = false
                for (i in allSessions.indices) {
                    val s = allSessions[i]
                    if (s.id == sessionId && s.profileUrl == serverUrl.trim().trimEnd('/') && s.busy != busy) {
                        allSessions[i] = s.copy(busy = busy)
                        changed = true
                    }
                }
                if (changed) applyFilter()
            }
        }
    }

    override fun onDestroy() {
        handler.removeCallbacks(searchRunnable)
        loadGeneration++
        loadPool?.shutdownNow()
        loadPool = null
        cancelSearch()
        searchExecutor.shutdownNow()
        super.onDestroy()
    }

    /** 打开会话：切换当前主机，并把新建目标跟随到该会话的主机/工作区（指示器始终显示下一次新建的位置）。 */
    private fun openSession(session: SessionItem) {
        if (session.profileId.isNotEmpty()) {
            Prefs.setActiveProfile(this, session.profileId)
            targetHostId = session.profileId
            Prefs.setTargetHostId(this, session.profileId)
        }
        if (session.workspaceId.isNotEmpty() && session.workspaceId != AGENT_DISPATCH_WORKSPACE_ID) {
            targetWorkspaceId = session.workspaceId
            Prefs.setTargetWorkspaceId(this, session.workspaceId)
            Prefs.setLastWorkspaceId(this, session.workspaceId)
        }
        // 选中态持久化：返回列表时高亮最近打开的会话
        val key = sessionKey(session.profileId, session.id)
        Prefs.setLastSessionKey(this, key)
        adapter.selectedKey = key
        refreshNewTarget()
        val intent = Intent(this, ChatActivity::class.java)
        intent.putExtra(ChatActivity.EXTRA_SESSION_ID, session.id)
        intent.putExtra(ChatActivity.EXTRA_SESSION_TITLE, session.title)
        intent.putExtra(ChatActivity.EXTRA_PROFILE_ID, session.profileId)
        intent.putExtra(ChatActivity.EXTRA_SESSION_ORIGIN, session.origin)
        intent.putExtra(ChatActivity.EXTRA_SESSION_BUSY, session.busy)
        // 服务端会话值（bridge-mode-truth 列表已下发）随点击带入，进会话即显示真值
        intent.putExtra(ChatActivity.EXTRA_SERVER_PERMISSION_MODE, session.permissionMode)
        intent.putExtra(ChatActivity.EXTRA_SERVER_MODEL, session.model)
        startActivity(intent)
    }

    private fun cancelSearch() {
        searchGeneration++
        searchJob?.cancel(true)
        searchJob = null
        deepSearchPool?.shutdownNow()
        deepSearchPool = null
        searchProgress.visibility = View.GONE
    }

    private fun startSearch(query: String) {
        if (query != activeQuery) return
        val generation = searchGeneration
        val knownSessions = allSessions.associateBy { sessionKey(it.profileId, it.id) }
        val profiles = hostProfiles.ifEmpty { Prefs.profiles(this) }
        val searchContent = Prefs.searchContent(this)
        searchProgress.visibility = View.VISIBLE
        searchJob = searchExecutor.submit {
            val results = try {
                performSearch(query, generation, knownSessions, profiles, searchContent)
            } catch (e: Exception) {
                emptyList()
            }
            handler.post {
                if (generation != searchGeneration) return@post
                searchProgress.visibility = View.GONE
                searchJob = null
                showSearchResults(results)
            }
        }
    }

    private fun performSearch(
        query: String,
        generation: Int,
        knownSessions: Map<String, SessionItem>,
        profiles: List<HostProfile>,
        searchContent: Boolean
    ): List<SessionItem> {
        var nativeResults = searchNative(query, generation, profiles, searchContent)
        if (!isCurrentSearch(generation)) return emptyList()
        // 仅标题模式：官方 kimi 服务端不识别 scope 参数，内容命中在此过滤掉（bridge 已服务端过滤，此处为幂等兜底）
        if (!searchContent) {
            val q = query.trim()
            nativeResults = nativeResults.filter { it.title.contains(q, ignoreCase = true) }
        }

        val results = LinkedHashMap<String, SessionItem>()
        if (nativeResults.isNotEmpty()) {
            for (result in nativeResults) {
                val key = sessionKey(result.profileId, result.id)
                if (results.containsKey(key)) continue
                val known = knownSessions[key]
                results[key] = if (known == null) {
                    result
                } else {
                    known.copy(
                        title = result.title,
                        workspaceId = result.workspaceId.ifEmpty { known.workspaceId },
                    workspaceName = result.workspaceName.ifEmpty { known.workspaceName },
                    lastPrompt = result.lastPrompt.ifEmpty { result.title }
                )
            }
        }
        } else {
            // 所有主机原生搜索均无结果：走标题（+勾选内容时）兜底（旧行为）
            return fallbackSearch(query, generation, knownSessions, profiles, searchContent)
        }
        // 合并而非二选一：原生搜索有结果时，未覆盖的主机补标题匹配——
        // 此前 native 非空就整体返回，不支持 /search 的主机结果被静默丢弃
        val q = query.trim()
        for (session in allSessions) {
            val key = sessionKey(session.profileId, session.id)
            if (results.containsKey(key)) continue
            if (session.title.contains(q, ignoreCase = true)) {
                results[key] = session.copy(lastPrompt = makeSnippet(session.title, q))
            }
        }
        return sortSessions(results.values)
    }

    private fun searchNative(
        query: String,
        generation: Int,
        profiles: List<HostProfile>,
        searchContent: Boolean
    ): List<SessionItem> {
        val pool = Executors.newFixedThreadPool(3)
        deepSearchPool = pool
        try {
            val futures = profiles.map { profile ->
                pool.submit<List<SessionItem>> {
                    if (!isCurrentSearch(generation)) return@submit emptyList()
                    try {
                        // scope 仅对 bridge 主机下发（官方 kimi 服务端可能不识别该字段）；
                        // 未知后端类型（meta 未取到）不传，由 performSearch 客户端过滤兜底
                        val st = serverTypeCache[profile.id].orEmpty()
                        val scope = if (!searchContent && st.isNotEmpty() && st != "kimi") "title" else ""
                        Api.searchSessions(server(profile), token(profile), query, scope).map { session ->
                            bindSession(
                                session,
                                profile,
                                st,
                                workspacesByProfile[profile.id].orEmpty()
                            )
                        }
                    } catch (e: Exception) {
                        emptyList()
                    }
                }
            }
            val results = ArrayList<SessionItem>()
            for (future in futures) {
                if (!isCurrentSearch(generation)) return emptyList()
                results.addAll(try { future.get() } catch (e: Exception) { emptyList() })
            }
            return results
        } finally {
            pool.shutdownNow()
            if (deepSearchPool === pool) deepSearchPool = null
        }
    }

    private fun fallbackSearch(
        query: String,
        generation: Int,
        knownSessions: Map<String, SessionItem>,
        profiles: List<HostProfile>,
        searchContent: Boolean
    ): List<SessionItem> {
        val sessions = fetchFallbackSessions(generation, profiles, knownSessions)
            .sortedByDescending { it.updatedAt }
            .take(25)
        val results = LinkedHashMap<String, SessionItem>()
        val candidates = ArrayList<SessionItem>()
        for (session in sessions) {
            if (!isCurrentSearch(generation)) return emptyList()
            if (session.title.contains(query, ignoreCase = true)) {
                results[sessionKey(session.profileId, session.id)] =
                    session.copy(lastPrompt = makeSnippet(session.title, query))
            } else if (searchContent) {
                candidates.add(session)
            }
        }
        if (candidates.isEmpty() || !isCurrentSearch(generation)) return sortSessions(results.values)

        val profilesById = profiles.associateBy { it.id }
        val pool = Executors.newFixedThreadPool(3)
        deepSearchPool = pool
        try {
            val futures = candidates.map { session ->
                pool.submit<SessionItem?> {
                    if (!isCurrentSearch(generation)) return@submit null
                    val profile = profilesById[session.profileId] ?: return@submit null
                    try {
                        val messages = Api.getMessages(server(profile), token(profile), session.id).items
                        for (message in messages) {
                            if (message.text.contains(query, ignoreCase = true)) {
                                return@submit session.copy(lastPrompt = makeSnippet(message.text, query))
                            }
                        }
                        null
                    } catch (e: Exception) {
                        null
                    }
                }
            }
            for (future in futures) {
                if (!isCurrentSearch(generation)) return emptyList()
                val match = try {
                    future.get()
                } catch (e: Exception) {
                    null
                }
                if (match != null) results[sessionKey(match.profileId, match.id)] = match
            }
        } finally {
            pool.shutdownNow()
            if (deepSearchPool === pool) deepSearchPool = null
        }
        return sortSessions(results.values)
    }

    private fun fetchFallbackSessions(
        generation: Int,
        profiles: List<HostProfile>,
        knownSessions: Map<String, SessionItem>
    ): List<SessionItem> {
        val pool = Executors.newFixedThreadPool(3)
        deepSearchPool = pool
        try {
            val futures = profiles.map { profile ->
                pool.submit<List<SessionItem>> {
                    if (!isCurrentSearch(generation)) return@submit emptyList()
                    try {
                        Api.listSessions(server(profile), token(profile)).map { session ->
                            val bound = bindSession(
                                session,
                                profile,
                                serverTypeCache[profile.id].orEmpty(),
                                workspacesByProfile[profile.id].orEmpty()
                            )
                            val known = knownSessions[sessionKey(profile.id, session.id)]
                            if (known == null) bound else bound.copy(
                                workspaceName = bound.workspaceName.ifEmpty { known.workspaceName }
                            )
                        }
                    } catch (e: Exception) {
                        emptyList()
                    }
                }
            }
            val results = ArrayList<SessionItem>()
            for (future in futures) {
                if (!isCurrentSearch(generation)) return emptyList()
                results.addAll(try { future.get() } catch (e: Exception) { emptyList() })
            }
            return results
        } finally {
            pool.shutdownNow()
            if (deepSearchPool === pool) deepSearchPool = null
        }
    }

    private fun isCurrentSearch(generation: Int): Boolean =
        generation == searchGeneration && !Thread.currentThread().isInterrupted

    private fun makeSnippet(text: String, query: String): String {
        val match = text.indexOf(query, ignoreCase = true)
        if (match < 0) return text.take(120)
        val start = (match - 40).coerceAtLeast(0)
        val end = (start + 120).coerceAtMost(text.length)
        val body = text.substring(start, end).replace(Regex("\\s+"), " ").trim()
        return (if (start > 0) "…" else "") + body + (if (end < text.length) "…" else "")
    }

    private fun showSearchResults(results: List<SessionItem>) {
        adapter.submit(results)
        emptyView.text = "未找到相关对话"
        emptyView.visibility = if (results.isEmpty()) View.VISIBLE else View.GONE
    }

    // M4：代理档案 → proxy://{route} + client token；直连档案维持现状
    private fun server(profile: HostProfile) = Prefs.targetOf(profile)
    private fun token(profile: HostProfile) =
        if (profile.proxy && profile.route.isNotEmpty()) LedgerProxy.clientToken(this)
        else Prefs.sanitizeToken(profile.token)

    /** 单轮加载的总超时上限（毫秒）：某台主机挂死不得拖住整个目录。
     *  超出后该主机按失败处理，其余主机结果照常渲染。 */
    private val loadBudgetMs = 12_000L
    /** 失败冷却基数（毫秒）：连续失败按 2 倍递增，上限 10 分钟。
     *  冷却期内不发起该主机请求，直接用上次快照，避免每轮都白等一轮预算。 */
    private val cooldownBaseMs = 60_000L
    private val cooldownMaxMs = 600_000L

    private fun loadAll() {
        val generation = ++loadGeneration
        loadPool?.shutdownNow()
        val profiles = Prefs.profiles(this)
        swipeRefresh.isRefreshing = true
        Thread {
            val now = System.currentTimeMillis()
            // 冷却中的主机直接复用上次快照（不占线程、不占预算）
            val cooling = profiles.filter { (profileCooldownUntil[it.id] ?: 0L) > now }
            val active = profiles.filter { (profileCooldownUntil[it.id] ?: 0L) <= now }
            val pool = Executors.newFixedThreadPool(3)
            loadPool = pool
            val completion = java.util.concurrent.ExecutorCompletionService<Pair<HostProfile, ProfileSnapshot>>(pool)
            try {
                for (profile in active) {
                    completion.submit {
                        profile to loadProfile(profile)
                    }
                }
                // 完成即渲染（CompletionService）：此前是 futures 按序 future.get()，
                // 一台离线主机（readTimeout 30s）就把整个目录卡住 30s，且排序靠前的
                // 慢主机会连带拖住其后已就绪的主机。现在谁先回来先渲染谁，
                // 整轮再加 12s 总预算兜底（2026-12-13 mi-9 实证"一直在转"）。
                val snapshots = ArrayList<ProfileSnapshot>(profiles.size)
                for (profile in cooling) {
                    // 冷却期：沿用上次成功快照；从未成功过则只报一行失败
                    snapshots.add(
                        lastGoodByProfile[profile.id] ?: ProfileSnapshot(
                            profile, emptyList(), emptyList(),
                            java.net.SocketTimeoutException("主机不可达（冷却中）")
                        )
                    )
                }
                val pending = active.toMutableSet()
                val deadline = System.currentTimeMillis() + loadBudgetMs
                while (pending.isNotEmpty()) {
                    val remain = deadline - System.currentTimeMillis()
                    val future = if (remain > 0) completion.poll(remain, TimeUnit.MILLISECONDS)
                                 else completion.poll()
                    if (future == null) break  // 预算耗尽：剩余主机按失败收口
                    val pair = try {
                        future.get()
                    } catch (e: Exception) {
                        // 被新一轮 loadAll 打断（shutdownNow）/当前轮已过期：不是主机
                        // 的错，绝不记失败——否则打断会把冷却 streak 一路推高，冷却
                        // 形同失效（2026-12-13 mi-9 实测：记 240s 冷却却 18s 后又发请求）
                        future.cancel(true)
                        continue
                    }
                    if (generation != loadGeneration) return@Thread
                    pending.remove(pair.first)
                    snapshots.add(recordOutcome(pair.first, pair.second))
                    renderSnapshots(generation, profiles, snapshots, null)
                }
                if (generation != loadGeneration) return@Thread
                // 预算耗尽仍未回来的主机：取消在飞请求、记失败，其余照常渲染
                for (profile in pending) {
                    snapshots.add(
                        recordOutcome(
                            profile,
                            ProfileSnapshot(
                                profile, emptyList(), emptyList(),
                                java.net.SocketTimeoutException("主机响应超时")
                            )
                        )
                    )
                }
                // MOB-1.4：顺带拉待处理收件箱计数，high/medium 角标挂到顶栏 btnInbox（失败静默，不阻塞会话加载）
                val pendingCount = try {
                    Api.fetchInbox().items
                        .count { it.severity == "high" || it.severity == "medium" }
                } catch (e: Exception) { null }
                if (generation != loadGeneration) return@Thread
                renderSnapshots(generation, profiles, snapshots, pendingCount, done = true)
            } catch (e: Exception) {
                handler.post {
                    if (generation != loadGeneration) return@post
                    swipeRefresh.isRefreshing = false
                    loadError.text = "加载失败：${e.message}"
                    loadError.visibility = View.VISIBLE
                    Toast.makeText(this, "加载失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            } finally {
                pool.shutdownNow()
                if (loadPool === pool) loadPool = null
            }
        }.start()
    }

    /** 记一次主机结果：成功→清冷却、留快照；失败→升冷却，展示沿用上次快照的会话。 */
    private fun recordOutcome(profile: HostProfile, snapshot: ProfileSnapshot): ProfileSnapshot {
        if (snapshot.error == null) {
            profileFailStreak.remove(snapshot.profile.id)
            profileCooldownUntil.remove(snapshot.profile.id)
            lastGoodByProfile[snapshot.profile.id] = snapshot
            return snapshot
        }
        val streak = (profileFailStreak[snapshot.profile.id] ?: 0) + 1
        profileFailStreak[snapshot.profile.id] = streak
        val wait = (cooldownBaseMs shl (streak - 1).coerceAtMost(4))
            .coerceAtMost(cooldownMaxMs)
        profileCooldownUntil[snapshot.profile.id] = System.currentTimeMillis() + wait
        android.util.Log.w(
            "SessionsActivity",
            "${profile.name} 第 ${streak} 次失败，冷却 ${wait / 1000}s：${snapshot.error.message}"
        )
        // 展示层沿用上次成功快照（错误仍保留，顶部提示不丢）
        val last = lastGoodByProfile[snapshot.profile.id]
        return if (last != null) {
            last.copy(error = snapshot.error)
        } else snapshot
    }

    /** 已到手的各主机快照 → 合并列表并渲染；done=false 时保留刷新指示器。 */
    private fun renderSnapshots(
        generation: Int,
        profiles: List<HostProfile>,
        snapshots: List<ProfileSnapshot>,
        pendingCount: Int?,
        done: Boolean = false
    ) {
        if (generation != loadGeneration) return
        val merged = LinkedHashMap<String, SessionItem>()
        for (snapshot in snapshots) {
            for (session in snapshot.sessions) {
                merged[sessionKey(snapshot.profile.id, session.id)] = session
            }
        }
        val sessions = sortSessions(merged.values)
        val workspaceMap = snapshots.associate { it.profile.id to it.workspaces }
        val failures = snapshots.mapNotNull { snapshot ->
            snapshot.error?.let { snapshot.profile to it }
        }
        for (s in sessions) {
            ApprovalNotifier.sync(
                this@SessionsActivity, s.id, s.title,
                approvalIds = if (s.pendingInteraction == "approval") listOf("flag") else emptyList(),
                questionIds = if (s.pendingInteraction == "question") listOf("flag") else emptyList(),
                profileId = s.profileId
            )
        }
        if (generation != loadGeneration) return
        handler.post {
            if (generation != loadGeneration) return@post
            hostProfiles = profiles
            // 待处理角标：仅 high/medium 计数；pendingCount=null（增量渲染阶段
            // 还没拉到）时保持原样，避免中途把数字刷成纯文字再刷回来
            if (pendingCount != null) {
                btnInbox.text = if (pendingCount > 0) "待处理($pendingCount)" else "待处理"
            }
            workspacesByProfile = workspaceMap
            allSessions.clear()
            allSessions.addAll(sessions)
            setupSecondaryFilters()
            refreshNewTarget()
            showLoadErrors(failures)
            applyFilter()
            renderDispatchSection()
            if (done) {
                swipeRefresh.isRefreshing = false
                if (profiles.size == 1 && failures.size == 1) {
                    when (val error = failures[0].second) {
                        is ApiException -> handleError(error)
                        else -> Toast.makeText(
                            this,
                            "加载失败：${error.message}",
                            Toast.LENGTH_LONG
                        ).show()
                    }
                }
            }
        }
    }

    private fun loadProfile(profile: HostProfile): ProfileSnapshot {
        val type = serverType(profile)
        val sessions = try {
            Api.listSessions(server(profile), token(profile))
        } catch (e: Exception) {
            android.util.Log.e("SessionsActivity", "loadProfile ${profile.name} listSessions failed: ${e.javaClass.name}: ${e.message}", e)
            return ProfileSnapshot(profile, emptyList(), emptyList(), e)
        }
        val ws = loadWorkspaces(profile)
        return ProfileSnapshot(
            profile,
            sessions.map { bindSession(it, profile, type, ws) },
            ws
        )
    }

    private fun loadWorkspaces(profile: HostProfile): List<WorkspaceItem> = try {
        Api.listWorkspaces(server(profile), token(profile))
    } catch (e: Exception) {
        emptyList()
    }

    /** 主机类型探测。锁内**绝不发网络请求**：此前 synchronized 块里调 getMeta，
     *  同一轮其他主机的线程被串行卡住（mi-9 实测 11s "Long monitor
     *  contention"），叠加 hosts 多时等于按主机数倍增等待。 */
    private fun serverType(profile: HostProfile): String {
        serverTypeCache[profile.id]?.let { return it }
        val type = try {
            Api.getMeta(server(profile), token(profile))
                .optString("server", "")
                .trim()
                .lowercase()
                .ifEmpty { "kimi" }
        } catch (e: Exception) {
            ""
        }
        // 仅缓存写入加锁（并发探测同一主机最多重复一次请求，代价远小于串行化）
        synchronized(serverTypeLocks.computeIfAbsent(profile.id) { Any() }) {
            serverTypeCache.putIfAbsent(profile.id, type)
            return serverTypeCache[profile.id] ?: type
        }
    }

    private fun bindSession(
        session: SessionItem,
        profile: HostProfile,
        type: String,
        profileWorkspaces: List<WorkspaceItem>
    ): SessionItem = session.copy(
        profileId = profile.id,
        profileName = profile.name.ifEmpty { profile.url },
        profileUrl = server(profile),
        serverType = type,
        workspaceName = if (session.workspaceId == AGENT_DISPATCH_WORKSPACE_ID) {
            AGENT_DISPATCH_WORKSPACE_NAME
        } else {
            profileWorkspaces.firstOrNull { it.id == session.workspaceId }?.name.orEmpty()
        }
    )

    private fun sessionKey(profileId: String, sessionId: String) = "$profileId:$sessionId"

    private fun sortSessions(sessions: Collection<SessionItem>): List<SessionItem> =
        sessions.sortedWith(
            compareByDescending<SessionItem> { it.pendingInteraction != "none" }
                .thenByDescending { it.updatedAt }
        )

    /** 列表过滤：主机 + 级联工作区（仅过滤展示，不影响新建目标）。
     *  工作区选项跟随主机选择：指定主机时只列该主机工作区（标签不带主机前缀）；全部主机时列全部（带主机前缀） */
    private fun setupSecondaryFilters() {
        hostFilterIds = listOf("") + hostProfiles.map { it.id }
        if (selectedHostId !in hostFilterIds) selectedHostId = ""
        val hostNames = listOf("全部主机") + hostProfiles.map { it.name.ifEmpty { it.url } }
        hostFilter.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, hostNames)
        hostFilter.setSelection(hostFilterIds.indexOf(selectedHostId).coerceAtLeast(0))

        val wsHosts = if (selectedHostId.isEmpty()) hostProfiles else hostProfiles.filter { it.id == selectedHostId }
        val entries = ArrayList<Pair<String, String>>()
        var hasDispatch = false
        for (profile in wsHosts) {
            val hostLabel = profile.name.ifEmpty { profile.url }
            for (ws in workspacesByProfile[profile.id].orEmpty()) {
                // 调度工作区不按主机/工作区列出，合并为固定在首位的虚拟工作区
                if (ws.id == AGENT_DISPATCH_WORKSPACE_ID) {
                    hasDispatch = true
                    continue
                }
                val wsLabel = ws.name.ifEmpty { ws.root }
                entries.add(
                    "${profile.id}:${ws.id}" to
                        if (selectedHostId.isEmpty()) "$hostLabel / $wsLabel" else wsLabel
                )
            }
        }
        workspaceFilterIds = listOf("") +
            (if (hasDispatch) listOf(AGENT_DISPATCH_WORKSPACE_ID) else emptyList()) +
            entries.map { it.first }
        if (selectedWorkspaceFilter !in workspaceFilterIds) selectedWorkspaceFilter = ""
        val workspaceNames = listOf("全部工作区") +
            (if (hasDispatch) listOf(AGENT_DISPATCH_WORKSPACE_NAME) else emptyList()) +
            entries.map { it.second }
        workspaceFilter.adapter =
            ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, workspaceNames)
        workspaceFilter.setSelection(workspaceFilterIds.indexOf(selectedWorkspaceFilter).coerceAtLeast(0))
    }

    private fun showLoadErrors(failures: List<Pair<HostProfile, Exception>>) {
        if (failures.isEmpty()) {
            loadError.visibility = View.GONE
            return
        }
        loadError.text = failures.joinToString("\n") { (profile, error) ->
            "${profile.name.ifEmpty { profile.url }}加载失败：${error.message ?: "未知错误"}"
        }
        loadError.visibility = View.VISIBLE
    }

    private fun applyFilter() {
        updatePendingBanner()
        if (activeQuery.length >= 2) return
        var filtered = allSessions.filter { session ->
            val statusMatches = when (statusFilters.checkedChipId) {
                R.id.chipStatusPending -> session.pendingInteraction != "none"
                R.id.chipStatusBusy -> session.pendingInteraction == "none" && session.busy
                R.id.chipStatusIdle -> session.pendingInteraction == "none" && !session.busy
                else -> true
            }
            statusMatches &&
                (selectedHostId.isEmpty() || session.profileId == selectedHostId) &&
                when {
                    // 未选工作区：默认隔离，隐藏跨主机的调度会话
                    selectedWorkspaceFilter.isEmpty() ->
                        session.workspaceId != AGENT_DISPATCH_WORKSPACE_ID
                    // 选中调度虚拟工作区：只显示各主机的调度会话
                    selectedWorkspaceFilter == AGENT_DISPATCH_WORKSPACE_ID ->
                        session.workspaceId == AGENT_DISPATCH_WORKSPACE_ID
                    else -> "${session.profileId}:${session.workspaceId}" == selectedWorkspaceFilter
                }
        }
        filtered = sortSessions(filtered)
        adapter.submit(filtered)
        emptyView.setText(R.string.empty_sessions)
        emptyView.visibility = if (filtered.isEmpty()) View.VISIBLE else View.GONE
    }

    /** 调度任务常驻区：标题行显示进行中数量/圆点；展开时列出各主机调度会话（复用会话条目样式） */
    private fun updateDispatchHeader() {
        tvDispatchArrow.text = if (dispatchExpanded) "▾" else "▸"
        val busy = allSessions.count {
            it.workspaceId == AGENT_DISPATCH_WORKSPACE_ID && it.busy
        }
        tvDispatchCount.text = "$busy 运行中"
        CotykTypography.numeric(tvDispatchCount)
        tvDispatchCount.setTextColor(getColor(R.color.text_secondary))
        tvDispatchCount.visibility = if (busy > 0) View.VISIBLE else View.GONE
        viewDispatchDot.visibility = if (busy > 0) View.VISIBLE else View.GONE
    }

    private fun renderDispatchSection() {
        updateDispatchHeader()
        dispatchListContainer.visibility = if (dispatchExpanded) View.VISIBLE else View.GONE
        if (!dispatchExpanded) return
        val dispatchSessions = sortSessions(
            allSessions.filter { it.workspaceId == AGENT_DISPATCH_WORKSPACE_ID }
        )
        dispatchAdapter.selectedKey = adapter.selectedKey
        dispatchAdapter.submit(dispatchSessions)
        dispatchEmptyView.visibility = if (dispatchSessions.isEmpty()) View.VISIBLE else View.GONE
    }

    /** 全局待交互横幅：统计所有主机，点击跳到最近更新的一条并自动切换主机。 */
    private fun updatePendingBanner() {
        val banner = findViewById<TextView>(R.id.bannerPending)
        val pending = allSessions.filter { it.pendingInteraction != "none" }
        if (pending.isEmpty()) {
            banner.visibility = View.GONE
            return
        }
        val approvals = pending.count { it.pendingInteraction == "approval" }
        val questions = pending.count { it.pendingInteraction == "question" }
        val parts = ArrayList<String>()
        if (approvals > 0) parts.add("$approvals 个会话待审批")
        if (questions > 0) parts.add("$questions 个会话待回答")
        val other = pending.size - approvals - questions
        if (other > 0) parts.add("$other 个会话待处理")
        banner.text = "🔔 " + parts.joinToString("，")
        banner.visibility = View.VISIBLE
        banner.setOnClickListener {
            val target = pending.maxByOrNull { it.updatedAt } ?: return@setOnClickListener
            openSession(target)
        }
    }

    /** 新建目标主机：显式选择优先，否则当前主机。 */
    private fun resolveTargetHost(): HostProfile? {
        val profiles = hostProfiles.ifEmpty { Prefs.profiles(this) }
        targetHostId?.let { id -> profiles.firstOrNull { it.id == id } }?.let { return it }
        val active = Prefs.activeProfile(this)
        return profiles.firstOrNull { it.id == active?.id } ?: profiles.firstOrNull()
    }

    /** 新建目标工作区：显式选择/上次选择优先，否则该主机会话数最多的工作区。 */
    private fun resolveTargetWorkspace(host: HostProfile): WorkspaceItem? {
        val list = workspacesByProfile[host.id].orEmpty()
        val saved = targetWorkspaceId ?: Prefs.lastWorkspaceId(this)
        return list.firstOrNull { it.id == saved }
            ?: list.maxByOrNull { it.sessionCount }
            ?: list.firstOrNull()
    }

    /** 顶栏指示器：始终如实显示下一次新建会话落在哪个主机/工作区。 */
    private fun refreshNewTarget() {
        val host = resolveTargetHost()
        if (host == null) {
            tvNewTarget.text = "新建到：未配置主机"
            return
        }
        val hostLabel = host.name.ifEmpty { host.url }
        val ws = resolveTargetWorkspace(host)
        tvNewTarget.text = if (ws != null) {
            "新建到：$hostLabel / ${ws.name.ifEmpty { ws.root }}"
        } else {
            "新建到：$hostLabel / 无可用工作区"
        }
    }

    /** 点指示器：先选主机，再选该主机下的工作区；选择结果记忆为新建目标。 */
    private fun showTargetPicker() {
        val profiles = hostProfiles.ifEmpty { Prefs.profiles(this) }
        if (profiles.isEmpty()) {
            Toast.makeText(this, "请先在设置中添加主机", Toast.LENGTH_SHORT).show()
            return
        }
        val names = profiles.map { it.name.ifEmpty { it.url } }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("新建会话到哪个主机？")
            .setItems(names) { _, which -> showTargetWorkspacePicker(profiles[which]) }
            .show()
    }

    private fun showTargetWorkspacePicker(profile: HostProfile) {
        val list = workspacesByProfile[profile.id].orEmpty()
        // 「＋ 新建工作区」入口放列表最上面（更醒目），列表项下移；在主机目录上登记新工作区（POST /api/v1/workspaces）
        val labels = (listOf("＋ 新建工作区（输入主机目录）…") + list.map { it.name.ifEmpty { it.root } }).toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("${profile.name.ifEmpty { profile.url }} / 选择工作区")
            .setItems(labels) { _, which ->
                if (which == 0) {
                    showCreateWorkspaceDialog(profile)
                    return@setItems
                }
                val ws = list[which - 1]
                targetHostId = profile.id
                targetWorkspaceId = ws.id
                Prefs.setTargetHostId(this, profile.id)
                Prefs.setTargetWorkspaceId(this, ws.id)
                Prefs.setLastWorkspaceId(this, ws.id)
                refreshNewTarget()
            }
            .show()
    }

    /** 新建工作区：输入主机上的目录绝对路径（须已存在）→ 登记后设为新建目标并刷新「新建到」指示器。 */
    private fun showCreateWorkspaceDialog(profile: HostProfile) {
        val input = EditText(this)
        input.hint = "/abs/path/to/project（目录须已存在）"
        input.setSingleLine(true)
        AlertDialog.Builder(this)
            .setTitle("新建工作区 · ${profile.name.ifEmpty { profile.url }}")
            .setMessage("在主机目录上登记一个工作区；之后在该目录新建的会话自动归入。")
            .setView(input)
            .setPositiveButton("登记并设为新建目标") { _, _ ->
                val path = input.text.toString().trim()
                if (path.isEmpty() || !path.startsWith("/")) {
                    Toast.makeText(this, "请输入绝对路径（以 / 开头）", Toast.LENGTH_LONG).show()
                    return@setPositiveButton
                }
                Thread {
                    try {
                        val ws = Api.createWorkspace(server(profile), token(profile), path)
                        handler.post {
                            val old = workspacesByProfile[profile.id].orEmpty()
                            if (old.none { it.id == ws.id }) workspacesByProfile = workspacesByProfile + (profile.id to (old + ws))
                            targetHostId = profile.id
                            targetWorkspaceId = ws.id
                            Prefs.setTargetHostId(this, profile.id)
                            Prefs.setTargetWorkspaceId(this, ws.id)
                            Prefs.setLastWorkspaceId(this, ws.id)
                            refreshNewTarget()
                            Toast.makeText(this, "已登记工作区「${ws.name}」", Toast.LENGTH_SHORT).show()
                        }
                    } catch (e: ApiException) {
                        handler.post {
                            if (Api.isRouteUnsupported(e)) {
                                Toast.makeText(this, "登记失败：服务端不支持 POST /api/v1/workspaces（桥版本过旧，需 ≥1.7.8）", Toast.LENGTH_LONG).show()
                            } else {
                                Toast.makeText(this, "登记失败：${e.message}", Toast.LENGTH_LONG).show()
                            }
                        }
                    } catch (e: Exception) {
                        handler.post { Toast.makeText(this, "登记失败：${e.message}", Toast.LENGTH_LONG).show() }
                    }
                }.start()
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /** bridge-pin 契约下本地记录的"已显式命名"会话键（profileId:sessionId）。
     *  列表/详情端点均不下发 title_pinned，app 只能自记：PATCH 非空标题后置位，
     *  PATCH 空标题（恢复自动）或会话消失时清除。用于「恢复自动标题」菜单显隐。 */
    private fun pinnedSessionKeys(): MutableSet<String> =
        getSharedPreferences("kimi_prefs_pin", Context.MODE_PRIVATE)
            .getStringSet("pinned_session_keys", emptySet())!!.toMutableSet()

    private fun isSessionPinned(session: SessionItem): Boolean =
        pinnedSessionKeys().contains("${session.profileId}:${session.id}")

    private fun setSessionPinned(session: SessionItem, pinned: Boolean) {
        val keys = pinnedSessionKeys()
        val key = "${session.profileId}:${session.id}"
        if (pinned) keys.add(key) else keys.remove(key)
        getSharedPreferences("kimi_prefs_pin", Context.MODE_PRIVATE)
            .edit().putStringSet("pinned_session_keys", keys).apply()
    }

    /** 长按会话条目：复制标题/会话 ID（唯一性标志）；重命名（显式命名=pin，bridge-pin 契约）；
     *  已 pin 会话提供「恢复自动标题」（PATCH 空 title 解除锁定，回落 native/自动命名）；
     *  归档（所有主机）/ 删除（仅桥主机，官方 kimi 服务端无 delete 端点） */
    private fun showSessionActions(session: SessionItem) {
        val host = hostProfiles.firstOrNull { it.id == session.profileId }
            ?: Prefs.profiles(this).firstOrNull { it.id == session.profileId }
            ?: return
        val options = ArrayList<String>()
        options.add("复制标题")
        options.add("复制会话 ID")
        options.add("重命名")
        if (isSessionPinned(session)) options.add("恢复自动标题")
        options.add("归档")
        if (session.serverType != "kimi") options.add("删除")
        AlertDialog.Builder(this)
            .setTitle(session.title)
            .setItems(options.toTypedArray()) { _, which ->
                when (options[which]) {
                    "复制标题" -> copyToClipboard(session.title, "标题已复制")
                    "复制会话 ID" -> copyToClipboard(session.id, "会话 ID 已复制（主机：${host.name}）")
                    "重命名" -> showRenameDialog(host, session)
                    "恢复自动标题" -> unpinSessionTitle(host, session)
                    "归档" -> archiveSessionAction(host, session)
                    "删除" -> confirmDeleteSession(host, session)
                }
            }
            .show()
    }

    /** 重命名对话框：预填当前标题，确认后 PATCH /sessions/{id}/title（bridge-pin 契约） */
    private fun showRenameDialog(host: HostProfile, session: SessionItem) {
        val input = EditText(this)
        input.setText(session.title)
        input.setSelection(session.title.length)
        input.hint = "新标题"
        input.setSingleLine(true)
        AlertDialog.Builder(this)
            .setTitle("重命名会话")
            .setView(input)
            .setPositiveButton("确定") { _, _ ->
                val newTitle = input.text.toString().trim()
                if (newTitle.isEmpty()) {
                    Toast.makeText(this, "标题不能为空；如需恢复自动标题请用「恢复自动标题」", Toast.LENGTH_LONG).show()
                } else if (newTitle == session.title) {
                    Toast.makeText(this, "标题未变化", Toast.LENGTH_SHORT).show()
                } else {
                    renameSessionAction(host, session, newTitle)
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /** PATCH 显式命名：成功后本地记录 pinned（此后 CLI 改 native 标题 app 不跟随），刷新列表显示新名 */
    private fun renameSessionAction(host: HostProfile, session: SessionItem, newTitle: String) {
        Toast.makeText(this, "重命名中…", Toast.LENGTH_SHORT).show()
        Thread {
            try {
                val renamed = Api.patchSessionTitle(server(host), token(host), session.id, newTitle)
                handler.post {
                    setSessionPinned(session, renamed.pinned)
                    Toast.makeText(this, "已重命名为「${renamed.title}」", Toast.LENGTH_SHORT).show()
                    loadAll()
                }
            } catch (e: ApiException) {
                handler.post {
                    if (Api.isRouteUnsupported(e)) {
                        Toast.makeText(this, "重命名失败：服务端不支持 PATCH /sessions/{id}/title（桥版本过旧，请先升级 bridge-pin）", Toast.LENGTH_LONG).show()
                    } else {
                        Toast.makeText(this, "重命名失败：${e.message}", Toast.LENGTH_LONG).show()
                    }
                }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "重命名失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 恢复自动标题：PATCH 空 title 解除锁定；回落 native 当前标题/自动命名，下次刷新播种 */
    private fun unpinSessionTitle(host: HostProfile, session: SessionItem) {
        AlertDialog.Builder(this)
            .setTitle("恢复自动标题")
            .setMessage("将解除「${session.title}」的显式命名锁定，标题回落为 CLI/自动命名（下次刷新播种当前值）。")
            .setPositiveButton("恢复") { _, _ ->
                Thread {
                    try {
                        Api.patchSessionTitle(server(host), token(host), session.id, "")
                        handler.post {
                            setSessionPinned(session, false)
                            Toast.makeText(this, "已恢复自动标题", Toast.LENGTH_SHORT).show()
                            loadAll()
                        }
                    } catch (e: ApiException) {
                        handler.post {
                            if (Api.isRouteUnsupported(e)) {
                                Toast.makeText(this, "恢复失败：服务端不支持 PATCH /sessions/{id}/title（桥版本过旧）", Toast.LENGTH_LONG).show()
                            } else {
                                Toast.makeText(this, "恢复自动标题失败：${e.message}", Toast.LENGTH_LONG).show()
                            }
                        }
                    } catch (e: Exception) {
                        handler.post {
                            Toast.makeText(this, "恢复自动标题失败：${e.message}", Toast.LENGTH_LONG).show()
                        }
                    }
                }.start()
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun copyToClipboard(text: String, toast: String) {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(ClipData.newPlainText("session", text))
        Toast.makeText(this, toast, Toast.LENGTH_SHORT).show()
    }

    private fun archiveSessionAction(host: HostProfile, session: SessionItem) {
        Thread {
            try {
                Api.archiveSession(server(host), token(host), session.id)
                handler.post {
                    Toast.makeText(this, "已归档", Toast.LENGTH_SHORT).show()
                    loadAll()
                }
            } catch (e: ApiException) {
                handler.post { handleError(e) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "归档失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun confirmDeleteSession(host: HostProfile, session: SessionItem) {
        AlertDialog.Builder(this)
            .setTitle("删除会话")
            .setMessage(
                "确定删除「${session.title}」吗？删除后将不再出现在会话列表，" +
                    "但可在「已归档」入口的已删除列表中恢复。"
            )
            .setPositiveButton("删除") { _, _ -> deleteSessionAction(host, session) }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun deleteSessionAction(host: HostProfile, session: SessionItem) {
        Thread {
            try {
                Api.deleteSession(server(host), token(host), session.id)
                handler.post {
                    Toast.makeText(this, "已删除", Toast.LENGTH_SHORT).show()
                    loadAll()
                }
            } catch (e: ApiException) {
                handler.post { handleError(e) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "删除失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    /** 对话框当前内容容器（恢复成功后原位重载列表用） */
    private var archiveContainer: LinearLayout? = null
    private var archiveDialog: AlertDialog? = null

    /** 已归档入口：聚合各主机的已归档（全部主机）与已删除（仅桥主机）列表，桥主机会话可恢复 */
    private fun showArchiveBrowser() {
        val profiles = hostProfiles.ifEmpty { Prefs.profiles(this) }
        if (profiles.isEmpty()) {
            Toast.makeText(this, "请先在设置中添加主机", Toast.LENGTH_SHORT).show()
            return
        }
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(8), dp(20), dp(8))
        }
        container.addView(TextView(this).apply { text = "加载中…" })
        archiveContainer = container
        val dialog = AlertDialog.Builder(this)
            .setTitle("已归档")
            .setView(container)
            .setPositiveButton("关闭", null)
            .show()
        archiveDialog = dialog
        loadArchiveList(container)
    }

    /** 逐主机串行拉取已归档/已删除列表（量小，后台线程串行即可，不卡 UI），完成后回主线程渲染 */
    private fun loadArchiveList(container: LinearLayout) {
        val profiles = hostProfiles.ifEmpty { Prefs.profiles(this) }
        container.removeAllViews()
        container.addView(TextView(this).apply { text = "加载中…" })
        Thread {
            val entries = ArrayList<ArchiveEntry>()
            var failedHosts = 0
            for (profile in profiles) {
                val type = serverType(profile)
                try {
                    for (s in Api.listArchivedSessions(server(profile), token(profile))) {
                        entries.add(ArchiveEntry(profile, s, type, false))
                    }
                } catch (e: Exception) {
                    failedHosts++
                }
                // 已删除列表仅桥主机支持（官方 kimi 服务端无 delete/restore）
                if (type != "kimi") {
                    try {
                        for (s in Api.listDeletedSessions(server(profile), token(profile))) {
                            entries.add(ArchiveEntry(profile, s, type, true))
                        }
                    } catch (e: Exception) {
                        failedHosts++
                    }
                }
            }
            val hasBridge = profiles.any { serverType(it) != "kimi" }
            val allFailed = failedHosts > 0 && entries.isEmpty()
            handler.post {
                if (archiveDialog?.isShowing != true) return@post
                renderArchiveBrowser(container, entries, hasBridge, allFailed)
            }
        }.start()
    }

    private fun renderArchiveBrowser(
        container: LinearLayout,
        entries: List<ArchiveEntry>,
        hasBridge: Boolean,
        allFailed: Boolean
    ) {
        container.removeAllViews()
        if (allFailed) {
            container.addView(sectionHint("加载失败，请下拉列表页刷新后重试"))
            return
        }
        val archived = entries.filter { !it.deleted }
        val deleted = entries.filter { it.deleted }
        container.addView(sectionHeader("已归档"))
        if (archived.isEmpty()) {
            container.addView(sectionHint("无已归档会话"))
        } else {
            for (e in archived) container.addView(archiveRow(e))
        }
        // 已删除区块仅对桥主机显示（官方 kimi 服务端无删除能力）
        if (hasBridge) {
            container.addView(sectionHeader("已删除"))
            if (deleted.isEmpty()) {
                container.addView(sectionHint("无已删除会话"))
            } else {
                for (e in deleted) container.addView(archiveRow(e))
            }
        }
    }

    private fun archiveRow(entry: ArchiveEntry): View {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(6), 0, dp(6))
        }
        val hostLabel = entry.profile.name.ifEmpty { entry.profile.url }
        val label = TextView(this).apply {
            text = "${entry.session.title}\n$hostLabel · ${if (entry.deleted) "已删除" else "已归档"}"
            textSize = 14f
            setTextColor(getColor(R.color.text_primary))
            setLineSpacing(0f, 1.1f)
        }
        row.addView(
            label,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        )
        if (entry.serverType != "kimi") {
            row.addView(Button(this).apply {
                text = "恢复"
                setOnClickListener { restoreArchiveEntry(entry) }
            })
        } else {
            row.addView(TextView(this).apply {
                text = "官方服务端暂不支持恢复"
                textSize = 12f
                setTextColor(getColor(R.color.text_secondary))
            })
        }
        return row
    }

    /** 恢复会话（仅桥主机）：成功后原位重载对话框列表并刷新主列表 */
    private fun restoreArchiveEntry(entry: ArchiveEntry) {
        Thread {
            try {
                Api.restoreSession(server(entry.profile), token(entry.profile), entry.session.id)
                handler.post {
                    Toast.makeText(this, "已恢复", Toast.LENGTH_SHORT).show()
                    loadAll()
                    val container = archiveContainer ?: return@post
                    if (archiveDialog?.isShowing == true) loadArchiveList(container)
                }
            } catch (e: ApiException) {
                handler.post { handleError(e) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "恢复失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun sectionHeader(title: String): TextView = TextView(this).apply {
        text = title
        textSize = 15f
        setTypeface(typeface, Typeface.NORMAL)
        setTextColor(getColor(R.color.text_primary))
        setPadding(0, dp(12), 0, dp(4))
    }

    private fun sectionHint(content: String): TextView = TextView(this).apply {
        text = content
        textSize = 13f
        setTextColor(getColor(R.color.text_secondary))
        setPadding(0, dp(4), 0, dp(4))
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    private fun createSession() {
        val host = resolveTargetHost()
        if (host == null) {
            Toast.makeText(this, "请先在设置中添加主机", Toast.LENGTH_SHORT).show()
            return
        }
        val ws = resolveTargetWorkspace(host)
        if (ws == null) {
            Toast.makeText(this, "该主机没有可用工作区", Toast.LENGTH_SHORT).show()
            return
        }
        Thread {
            try {
                // 本机档案的 permission_mode/model 降级为「新建会话默认值」：随建会话 metadata 下发。
                // 模型值只认该主机自己下发的清单（/api/v1/models 的 model 字段），精确匹配；
                // 本地旧值（如 kimi-code/k3）不在清单内、或清单拉取失败（available == null），
                // 一律发空串=跟随 CLI/桥默认路由——不猜裸名、不去前缀（那会把带前缀的
                // kimi-code/kimi-for-coding 发给 ALLOWLIST 池 → 400 MODEL_NOT_ALLOWED → 代理转 502）。
                val savedModel = Prefs.defaultModel(this@SessionsActivity)
                var available: List<String>? = null
                if (savedModel.isNotEmpty()) {
                    try {
                        available = Api.listModels(server(host), token(host)).map { it.model }
                    } catch (_: Exception) {
                        // 拉不到清单：available 保持 null，下面按「跟随 CLI 默认」发空串
                    }
                }
                val effModel = Api.resolveRequestedModel(savedModel, available)
                val modelFallback = savedModel.isNotEmpty() && effModel.isEmpty()
                val s = Api.createSession(
                    server(host), token(host), ws,
                    permissionMode = Prefs.defaultPermissionMode(this@SessionsActivity),
                    model = effModel
                )
                handler.post {
                    val intent = Intent(this, ChatActivity::class.java)
                    intent.putExtra(ChatActivity.EXTRA_SESSION_ID, s.id)
                    intent.putExtra(ChatActivity.EXTRA_SESSION_TITLE, s.title)
                    intent.putExtra(ChatActivity.EXTRA_SERVER_PERMISSION_MODE, Prefs.defaultPermissionMode(this@SessionsActivity))
                    intent.putExtra(ChatActivity.EXTRA_SERVER_MODEL, effModel)
                    if (modelFallback) {
                        Toast.makeText(
                            this,
                            if (available == null) "模型清单拉取失败，本次会话跟随 CLI 默认模型"
                            else "默认模型不在该主机可用清单，本次会话跟随 CLI 默认模型",
                            Toast.LENGTH_LONG
                        ).show()
                    }
                    startActivity(intent)
                }
            } catch (e: ApiException) {
                handler.post { handleError(e) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "创建会话失败：${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun handleError(e: ApiException) {
        if (e.httpCode == 401 || e.httpCode == 403) {
            Toast.makeText(this, "Token 无效，请重新填写", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, SettingsActivity::class.java))
        } else {
            Toast.makeText(this, "请求失败：${e.message}", Toast.LENGTH_LONG).show()
        }
    }

    /**
     * ADR-REALM-v1 D3：按服务端能力集显隐入口（无权的入口不画而非报错）。
     * 无缓存（旧桥无 /me 端点）fail-open 保持旧行为；刷新完成后主线程重渲。
     */
    private fun applyCapabilityGating() {
        renderCapabilityGating(RealmCapabilitiesFetcher.cached(this))
        RealmCapabilitiesFetcher.refreshAsync(this) { renderCapabilityGating(it) }
    }

    private fun renderCapabilityGating(caps: RealmCapabilities?) {
        val canCreate = caps?.has("session.create") ?: true
        findViewById<Button>(R.id.btnNewSession).visibility =
            if (canCreate) View.VISIBLE else View.GONE
    }
}
