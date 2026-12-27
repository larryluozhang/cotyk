package com.kimi.desktop

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.foundation.Image
import androidx.compose.foundation.ContextMenuArea
import androidx.compose.foundation.ContextMenuItem
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.scrollBy
import androidx.compose.foundation.hoverable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.interaction.collectIsHoveredAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Email
import androidx.compose.material.icons.filled.Star
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.FloatingActionButton
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.LocalMinimumInteractiveComponentSize
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.VerticalDivider
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.boundsInParent
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.isMetaPressed
import androidx.compose.ui.input.key.isShiftPressed
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.res.loadImageBitmap
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.window.Dialog
import java.io.ByteArrayInputStream
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject

/** 输入区待发图片：选中后立即上传拿到 file_id（发送时图文一起走）；本地字节用于预览与回显 */
private data class PendingImage(val fileId: String, val bytes: ByteArray, val name: String)

/** 常见图片扩展名 → MIME（FileDialog 选图后推断，未知按 png 处理） */
private fun imageMime(name: String): String = when (name.substringAfterLast('.', "").lowercase()) {
    "jpg", "jpeg" -> "image/jpeg"
    "gif" -> "image/gif"
    "webp" -> "image/webp"
    "bmp" -> "image/bmp"
    else -> "image/png"
}

/** / 命令补全候选：与 handleSlash 拦截的命令保持一致（desc 用于补全列表展示） */
private data class SlashCommand(val name: String, val desc: String)

private val slashCommands = listOf(
    SlashCommand("/compact", "压缩当前会话历史"),
    SlashCommand("/archive", "归档会话"),
    SlashCommand("/fork", "分叉当前会话"),
    SlashCommand("/rename", "重命名会话"),
    SlashCommand("/abort", "中止本轮执行"),
    SlashCommand("/stop", "同 /abort"),
    SlashCommand("/new", "新建会话"),
    SlashCommand("/help", "命令帮助")
)

/**
 * 滚到列表最底部：scrollToItem 只保证条目可见（比视口高的条目只露出顶部），
 * 等一帧布局落定后按溢出量补滚，保证末尾完整露出（历史会话最后一条常是多行长回复）
 */
private suspend fun scrollListToEnd(listState: LazyListState, lastIndex: Int) {
    if (lastIndex < 0) return
    listState.scrollToItem(lastIndex)
    withFrameNanos { }
    val info = listState.layoutInfo
    val last = info.visibleItemsInfo.lastOrNull() ?: return
    val overflow = last.offset + last.size - info.viewportEndOffset
    if (overflow > 0) listState.scrollBy(overflow.toFloat())
}

/**
 * 是否应当自动跟随滚底（纯逻辑，便于单测）：跟随锁已开且用户位于底部附近时才跟随。
 * 用户上滑离开底部 → autoFollowBottom=false，即使 listNearBottom 因新内容暂归真也不会被拽回；
 * 用户滑回底部 / 发消息 / 点回底钮 → autoFollowBottom=true 重新跟随。
 */
internal fun shouldFollowBottom(autoFollowBottom: Boolean, listNearBottom: Boolean): Boolean =
    autoFollowBottom && listNearBottom

/** 滚动方向判定（纯逻辑，便于单测）：返回 1=向下滚向底部、-1=向上滚开底部、0=位置未变 */
internal fun scrollDirection(fromIndex: Int, fromOffset: Int, toIndex: Int, toOffset: Int): Int = when {
    toIndex != fromIndex -> if (toIndex > fromIndex) 1 else -1
    toOffset != fromOffset -> if (toOffset > fromOffset) 1 else -1
    else -> 0
}

/** 运行方式漂移确认内容：权限/模型漂移文案（已合并）+ 本次待发送负载 */
private data class RunDriftConfirm(
    val drifts: List<String>,
    val steer: Boolean,
    val text: String,
    val image: PendingImage?
)

/** 模型 id 展示名解析（MainScreen 内引用，供漂移文案使用） */
private fun modelDisplayNameLabel(state: AppState, modelId: String): String =
    state.modelItems.firstOrNull { it.model == modelId }?.displayName
        ?: modelId.removePrefix("kimi-code/")

private fun openSession(state: AppState, session: SessionItem) {
    if (session.profileId.isNotEmpty() && state.activeProfileId != session.profileId) {
        Prefs.setActiveProfile(session.profileId)
        state.activeProfileId = session.profileId
    }
    state.serverType = session.serverType ?: "kimi"
    state.activeSessionId = session.id
    // 打开会话即记住其主机/工作区，作为下一次「新会话」的落点（指示器永远显示真实落点）
    if (session.profileId.isNotEmpty()) {
        state.setNewTarget(session.profileId, session.workspaceId)
    }
}

/**
 * 在显式目标主机/工作区上新建会话并切换过去（侧边栏「新会话」按钮与 /new 共用）。
 * 目标主机与当前主机不同则先切主机，ChatPane 才能正确订阅新会话。
 */
private fun createSessionAtTarget(state: AppState, scope: kotlinx.coroutines.CoroutineScope, onError: (String) -> Unit) {
    val profile = state.newTargetProfile() ?: return
    scope.launch {
        try {
            if (state.activeProfileId != profile.id) {
                Prefs.setActiveProfile(profile.id)
                state.activeProfileId = profile.id
            }
            val workspace = state.newTargetWorkspace()
            val server = state.server(profile)
            val token = state.token(profile)
            val s = withContext(Dispatchers.IO) {
                Api.createSession(server, token, workspace)
            }
            loadSidebar(state)
            state.activeSessionId = s.id
        } catch (e: ApiException) {
            if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
            else onError(e.message ?: "新建会话失败")
        } catch (e: Exception) {
            onError(e.message ?: "新建会话失败")
        }
    }
}

/**
 * 侧边栏会话操作（右键归档/删除、已归档对话框恢复）的统一入口：
 * IO 线程调 bridge 端点 → 成功后回调 onSuccess 并刷新侧边栏；失败走 chatError/onAuthFailure 模式。
 */
private fun runSessionAction(
    state: AppState,
    scope: kotlinx.coroutines.CoroutineScope,
    profileId: String,
    sessionId: String,
    fallbackError: String,
    onSuccess: () -> Unit = {},
    op: suspend (HostProfile) -> Unit
) {
    val profile = state.profiles.firstOrNull { it.id == profileId }
    if (profile == null) {
        state.chatError = fallbackError
        return
    }
    scope.launch {
        try {
            withContext(Dispatchers.IO) { op(profile) }
            AppLog.log("SESSION-OP", "会话操作成功 session=${sessionId.take(24)}")
            onSuccess()
            loadSidebar(state)
        } catch (e: CancellationException) {
            throw e
        } catch (e: ApiException) {
            if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
            else state.chatError = e.message ?: fallbackError
        } catch (e: Exception) {
            AppLog.error("SESSION-OP", "$fallbackError 失败", e)
            state.chatError = e.message ?: fallbackError
        }
    }
}

/** 当前打开的会话被归档/删除后回到会话列表（与 /archive 命令行为一致） */
private fun exitIfCurrent(state: AppState, s: SessionItem) {
    if (state.activeSessionId == s.id && state.activeProfileId == s.profileId) {
        state.activeSessionId = ""
    }
}

@Composable
fun MainScreen(state: AppState) {
    val scope = rememberCoroutineScope()

    // CP-SLIM-V2-D：启动拉取可见主机清单（已配对才发请求），随后经 reloadPrefs 应用主机门禁
    LaunchedEffect(Unit) { state.refreshVisibleHosts() }

    // cotyk:// 深链 App 级消费：任何界面收到深链统一弹配对确认（码 + realm/主机数），
    // 确认后走 enroll；配对面板不再自行消费（面板打开时同样经此对话框，行为一致）。
    PairingDeepLinkDialog(state)

    // 初始加载所有主机会话；新会话落点取显式目标，从未选择时回退当前主机 + 其首个工作区。
    LaunchedEffect(state.profiles) {
        if (state.activeSessionId.isNotEmpty() && state.activeSession() == null) {
            state.activeSessionId = ""
        }
        loadSidebar(state)
        // 自动选中当前主机最近会话；当前主机无会话时才回退到全局列表。
        if (state.activeSessionId.isEmpty()) {
            val next = state.sessions.firstOrNull { it.profileId == state.activeProfileId }
                ?: state.sessions.firstOrNull()
            next?.let {
                AppLog.log("MAIN", "自动选中会话 ${it.consoleKey}")
                openSession(state, it)
            }
        }
    }

    LaunchedEffect(state) {
        while (true) {
            state.sidebarRefreshRequests.receive()
            delay(2_000)
            state.sidebarRefreshRequests.tryReceive()
            loadSidebar(state, silent = true)
        }
    }

    // FIX-SIDEBAR-ISOLATION：桌面窗口重新获得焦点即唤醒刷新（对齐 T3 的 wakeup/network-changed 立即打断退避）。
    // 切回 app 最常见的场景是"刚在别处操作完回来"或"睡醒后恢复"，此时退避/过期主机应立即重试而非等 60s。
    // 用 LocalWindowInfo.isWindowFocused 边沿检测（false→true）；命中即 manual 刷新（无视退避/authBlocked），防抖 5s。
    val windowFocused = LocalWindowInfo.current.isWindowFocused
    val focusWakeup = remember { longArrayOf(0L) }
    LaunchedEffect(windowFocused) {
        if (!windowFocused) return@LaunchedEffect
        val now = System.currentTimeMillis()
        if (now - focusWakeup[0] < 5_000L) return@LaunchedEffect
        focusWakeup[0] = now
        AppLog.log("MAIN", "窗口重新获得焦点，唤醒侧栏刷新（manual）")
        loadSidebar(state, silent = true, manual = true)
    }

    // 定时刷新侧边栏（间隔取设置「空闲自动刷新」，默认 60s；0=关闭）：其他会话的 busy 徽标需要周期对齐
    // 服务端状态，否则已停止的会话会一直显示"运行中"。historyLoading/会话加载中途跳过，避免打断当前 UI。
    // 每轮重读 Prefs：设置页改动即时生效；关闭期间低频回读设置以便重新打开后生效
    LaunchedEffect(Unit) {
        while (true) {
            val sec = Prefs.refreshIntervalSec()
            if (sec <= 0) {
                delay(10_000)
                continue
            }
            delay(sec * 1_000L)
            if (!state.historyLoading && !state.sessionsLoading) {
                loadSidebar(state)
            }
        }
    }

    // 有待审批/待回答的会话数变化时同步 macOS Dock 角标（0 清除；Windows 无 com.apple.eawt，静默跳过）
    LaunchedEffect(state.pendingAttentionCount) {
        PendingNotifier.updateDockBadge(state.pendingAttentionCount)
    }

    LaunchedEffect(state.ledgerUrl) {
        while (true) {
            state.ownerInbox.reload(visible = state.screen == Screen.Inbox)
            state.recomputePendingAttention()
            delay(30_000)
        }
    }

    LaunchedEffect(state.ownerInbox.unreadCount) {
        state.recomputePendingAttention()
    }

    LaunchedEffect(state.ledgerUrl) {
        while (true) {
            state.ideas.reload()
            state.plans.reload()
            delay(60_000)
        }
    }

    // 速记弹层全局状态（灯泡图标 / ⌘⇧Space 唤起）：不占常驻高度，Enter 留档、Esc 关闭
    var ideaPopupOpen by remember { mutableStateOf(false) }
    Column(
        modifier = Modifier.fillMaxSize().background(CanvasBg)
            // 应用内快捷键 ⌘⇧Space 唤起速记弹层（无冲突：现有快捷键仅会话内 Enter/Shift+Enter）
            .onPreviewKeyEvent { event ->
                if (event.type == KeyEventType.KeyDown && event.key == Key.Spacebar &&
                    event.isMetaPressed && event.isShiftPressed
                ) {
                    ideaPopupOpen = true
                    true
                } else false
            }
    ) {
        // 配置异常横幅：direct 档案缺 url（serverUrl fail-fast）→ 可读诊断 + 打开设置，不静默回落
        // 诊断在组合期按当前档案现算（不依赖后台线程写状态）
        val serverUrlError = remember(state.activeProfileId, state.profiles) { state.serverUrlDiagnostic() }
        serverUrlError?.let { err ->
            Surface(color = SurfaceDefault) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clickable { state.settingsOpen = true }
                        .padding(horizontal = 24.dp, vertical = 8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    StatusDot(StatusDanger)
                    Spacer(Modifier.width(8.dp))
                    Text(
                        "$err（点击打开设置）",
                        color = TextSecondary,
                        style = MaterialTheme.typography.labelLarge,
                        modifier = Modifier.weight(1f)
                    )
                }
            }
        }

        // 全局待处理横幅：统计所有主机；点击自动切换主机并跳到最近更新的待处理会话。
        val pendingSessions = state.sessions.filter { it.pendingInteraction != "none" }
        if (pendingSessions.isNotEmpty()) {
            Surface(color = SurfaceDefault) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clickable {
                            state.screen = Screen.Main
                            pendingSessions.maxWithOrNull(
                                compareBy<SessionItem> { isoToMillis(it.updatedAt) }.thenBy { it.updatedAt }
                            )?.let { openSession(state, it) }
                        }
                        .padding(horizontal = 24.dp, vertical = 8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    StatusDot(StatusWarning)
                    Spacer(Modifier.width(8.dp))
                    Text(
                        "${pendingSessions.size} 个会话待审批/待回答",
                        color = TextSecondary,
                        style = MaterialTheme.typography.labelLarge,
                        modifier = Modifier.weight(1f)
                    )
                }
            }
        }

        Row(modifier = Modifier.fillMaxWidth().weight(1f)) {
            Sidebar(
                state, scope,
                modifier = Modifier.width(280.dp).fillMaxHeight(),
                ideaPopupOpen = ideaPopupOpen,
                onIdeaPopupOpenChange = { ideaPopupOpen = it }
            )
            VerticalDivider(color = BorderSubtle, thickness = Dp.Hairline)
            when (state.screen) {
                Screen.Inbox -> Box(Modifier.weight(1f).fillMaxHeight()) { InboxScreen(state) }
                Screen.Ideas -> Box(Modifier.weight(1f).fillMaxHeight()) { IdeasScreen(state.ideas, onBack = { state.screen = Screen.Main }) }
                Screen.Plans -> PlansScreen(state.plans, modifier = Modifier.weight(1f).fillMaxHeight())
                else -> ChatPane(state, scope, modifier = Modifier.weight(1f).fillMaxHeight())
            }
        }
    }
}

/** WS 与模型列表都不可用时上下文上限兜底：1M */
private const val FALLBACK_CONTEXT_LIMIT = 1048576L

/** token 数格式化：>=1000 显示为 k（23500 → "23.5k"，1000000 → "1000k"）；小数固定 Locale.US，避免某些 locale 下出现 "690,k"/"690.k" */
private fun formatTokenCount(n: Long): String =
    if (n >= 1000) {
        val k = n / 1000.0
        if (k == k.toLong().toDouble()) "${k.toLong()}k" else "%.1fk".format(java.util.Locale.US, k)
    } else "$n"

/**
 * 上下文上限：当前模型（会话级 profile.model，空则全局默认 model——仅官方 kimi 主机）在服务端模型列表中的
 * max_context_size > WS maxContextTokens（>0 才用）> 兜底 1M。读 snapshot 状态，模型切换后随重组自动更新。
 */
private fun contextLimit(state: AppState): Long {
    // 桥主机（claude/codex）未选会话级模型时不映射全局默认 k3：CLI 走自身路由，用量交给 WS 上报
    val current = state.sessionProfile?.model?.ifEmpty { null }
        ?: state.model.takeIf { state.serverType == "kimi" }
    val byModel = current?.let { c -> state.modelItems.firstOrNull { it.model == c }?.maxContextSize } ?: -1
    return when {
        byModel > 0 -> byModel
        state.maxContextTokens > 0 -> state.maxContextTokens
        else -> FALLBACK_CONTEXT_LIMIT
    }
}

/** 上下文使用量展示：固定 "用量/上限 (百分比)"（如 "23.5k/1000k (2%)"）；上限取 contextLimit(state) */
private fun formatContextUsage(contextTokens: Long, limit: Long): String {
    val pct = contextTokens * 100 / limit
    return "${formatTokenCount(contextTokens)}/${formatTokenCount(limit)} ($pct%)"
}

/** epoch ms → 本地 HH:mm（过期主机「数据截至」标注用） */
private fun fmtHm(ms: Long): String =
    java.text.SimpleDateFormat("HH:mm", java.util.Locale.getDefault()).format(java.util.Date(ms))

internal val sessionOrder = compareByDescending<SessionItem> { it.pendingInteraction != "none" }
    .thenByDescending { isoToMillis(it.updatedAt) }
    .thenByDescending { it.updatedAt }
    .thenBy { it.consoleKey }

/**
 * 侧栏刷新（FIX-SIDEBAR-ISOLATION，2026-12-17）。
 *
 * 旧实现一轮拉全部主机 + awaitAll 等最慢一台（beelink 离线 4×30s 超时 ≈121s；6 主机
 * limitedParallelism(3) 分 2 波最坏 ~240s），且失败主机的会话被 reconcileSessions 删光。
 * 新实现：每台主机独立拉取（8s 单请求超时 / 12s 主机预算 / 全并行）、**先完成先发布**
 * （不等 awaitAll）；失败保留上次成功快照并标 isStale/authBlocked；
 * 连续失败按 2s→60s ±25% 抖动退避（BLOCKED=401/403 不再自动重试，等手动刷新/凭据变更）。
 * 数据源 = state.hostSnapshots 合并（mergeSidebarSnapshots）。
 */
private suspend fun loadSidebar(state: AppState, silent: Boolean = false, manual: Boolean = false) {
    // 同一时刻只允许一轮 loadSidebar（旧行为保留：避免定时+事件重入），但轮内不等所有主机
    state.sidebarLoadMutex.withLock {
        if (!silent) state.sessionsLoading = true
        val profiles = state.profiles.toList()
        val knownTypes = state.serverTypes.toMap()
        AppLog.log("MAIN", "loadSidebar 开始: profiles=${profiles.size}")
        try {
            // 网络在 IO，Compose 状态只在本协调程的原线程（EDT）读写：此前整段包在
            // withContext(Dispatchers.IO) 里，多主机并发在 IO 线程排序 SnapshotStateList
            // 并 apply 可变快照，与 EDT 重组抢快照 → ConcurrentModification /
            // SnapshotApplyConflict / "Reading a state that was created after the snapshot
            // was taken" 崩窗（2026-12-27 实证）。
            coroutineScope {
                profiles.map { profile ->
                    async(Dispatchers.IO.limitedParallelism(SidebarBackoff.HOST_CONCURRENCY)) {
                        val gates = withContext(Dispatchers.Main) {
                            val now = System.currentTimeMillis()
                            val blocked = state.hostAuthBlocked[profile.id] == true
                            val nextRetry = state.hostNextRetryAt[profile.id] ?: 0L
                            // 退避中（未到期）或 authBlocked：本轮跳过，不发请求；manual=用户显式刷新则无视退避
                            if (!manual && (blocked || nextRetry > now)) {
                                AppLog.log("MAIN", "主机 ${profile.name} 退避中（${if (blocked) "authBlocked" else "${nextRetry - now}ms 后重试"}），本轮跳过")
                                null
                            } else {
                                if (manual) {
                                    state.hostAuthBlocked.remove(profile.id)
                                    state.hostNextRetryAt.remove(profile.id)
                                }
                                state.hostFetchesInFlight += 1
                                HostFetchGates(
                                    previous = state.hostSnapshots[profile.id],
                                    workspacesFallback = state.workspacesByProfile[profile.id].orEmpty(),
                                    archivedFallback = state.hostSnapshots[profile.id]?.archived.orEmpty()
                                )
                            }
                        } ?: return@async
                        try {
                            val result: Result<FetchedHostData> = try {
                                Result.success(
                                    fetchProfileSidebar(
                                        profile,
                                        knownTypes[profile.id] ?: gates.previous?.serverType,
                                        gates.workspacesFallback,
                                        gates.archivedFallback
                                    )
                                )
                            } catch (e: CancellationException) {
                                throw e
                            } catch (e: Throwable) {
                                Result.failure(e)
                            }
                            withContext(Dispatchers.Main) {
                                val snap = applyHostFetchResult(profile.id, gates.previous, System.currentTimeMillis(), result)
                                state.hostSnapshots[profile.id] = snap
                                if (result.isSuccess) {
                                    state.hostFailureCounts[profile.id] = 0
                                    state.hostNextRetryAt.remove(profile.id)
                                    state.hostAuthBlocked.remove(profile.id)
                                    snap.serverType?.let { state.serverTypes[profile.id] = it }
                                } else {
                                    val err = result.exceptionOrNull()!!
                                    AppLog.error("MAIN", "主机 ${profile.name} 加载失败", err)
                                    when (HostFailureKind.classify(err)) {
                                        HostFailureKind.BLOCKED -> {
                                            state.hostAuthBlocked[profile.id] = true
                                            if (profile.id == state.activeProfileId) {
                                                state.onAuthFailure(err.message ?: "认证失败")
                                            }
                                        }
                                        HostFailureKind.TRANSIENT -> {
                                            val n = (state.hostFailureCounts[profile.id] ?: 0) + 1
                                            state.hostFailureCounts[profile.id] = n
                                            val delayMs = SidebarBackoff.delayMs(n, SidebarBackoff.randomJitter())
                                            state.hostNextRetryAt[profile.id] = System.currentTimeMillis() + delayMs
                                            AppLog.log("MAIN", "主机 ${profile.name} 连续失败 $n 次，退避 ${delayMs}ms")
                                        }
                                    }
                                }
                                // 先到先发布：每台主机完成即合并全部快照上屏（不等其余主机）
                                publishSidebar(state, profiles)
                            }
                        } finally {
                            withContext(NonCancellable + Dispatchers.Main) {
                                state.hostFetchesInFlight = (state.hostFetchesInFlight - 1).coerceAtLeast(0)
                            }
                        }
                    }
                }.awaitAll()
            }
            // 本轮结束后清理已删除主机的状态
            withContext(Dispatchers.Main) {
                val alive = profiles.mapTo(HashSet()) { it.id }
                state.hostSnapshots.keys.retainAll(alive)
                state.hostFailureCounts.keys.retainAll(alive)
                state.hostNextRetryAt.keys.retainAll(alive)
                state.hostAuthBlocked.keys.retainAll(alive)
                publishSidebar(state, profiles)
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Throwable) {
            AppLog.error("MAIN", "loadSidebar 异常", e)
            state.sidebarError = e.message ?: "加载失败"
        } finally {
            if (!silent) state.sessionsLoading = false
        }
    }
}

/**
 * 单主机一轮拉取（8s 超时 / 12s 总预算 / 任一核心接口失败即抛异常，不用空列表冒充成功）。
 * workspaces 失败不影响主列表（旧行为：警告而已）；sessions 失败视为本轮失败。
 * 纯 IO：不读写 Compose 状态，回退用的旧数据由调用方在 UI 线程取好后传入。
 */
private suspend fun fetchProfileSidebar(
    profile: HostProfile,
    knownServerType: String?,
    workspacesFallback: List<WorkspaceItem>,
    archivedFallback: List<SessionItem>
): FetchedHostData {
    val server = Prefs.serverUrl(profile)
    val token = Prefs.token(profile)
    val t = SidebarBackoff.REQUEST_TIMEOUT_MS
    val budget = withTimeoutOrNull(SidebarBackoff.HOST_BUDGET_MS) {
        coroutineScope {
            val sessionsDef = async(Dispatchers.IO) { Api.listSessions(server, token, timeoutMs = t) }
            val wsDef = async(Dispatchers.IO) {
                try {
                    Api.listWorkspaces(server, token, timeoutMs = t)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Throwable) {
                    AppLog.error("MAIN", "主机 ${profile.name} 工作区加载失败（继续）", e)
                    workspacesFallback
                }
            }
            val archivedDef = async(Dispatchers.IO) {
                try {
                    Api.listArchivedSessions(server, token, timeoutMs = t)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Throwable) {
                    archivedFallback
                }
            }
            val metaDef = async(Dispatchers.IO) {
                if (knownServerType != null) null
                else Api.getMeta(server, token, timeoutMs = t)?.optString("server", "")?.ifEmpty { "kimi" }
            }
            val sessions = sessionsDef.await()
            val workspaces = wsDef.await()
            val archived = archivedDef.await()
            val serverType = knownServerType ?: metaDef.await()
            FetchedHostData(sessions, workspaces, serverType, archived)
        }
    }
    if (budget == null) throw java.util.concurrent.TimeoutException("单主机本轮预算 ${SidebarBackoff.HOST_BUDGET_MS}ms 超时")
    return budget
}

/** loadSidebar 派单前在 UI 线程取好的只读快照：退避判定 + 回退用的旧数据 */
internal data class HostFetchGates(
    val previous: HostSidebarSnapshot?,
    val workspacesFallback: List<WorkspaceItem>,
    val archivedFallback: List<SessionItem>
)

/** 用当前全部主机快照重建侧栏（先到先发布/退避跳过时都会调用；幂等、轻量） */
private fun publishSidebar(state: AppState, profiles: List<HostProfile>) {
    if (state.profiles != profiles) return
    val byId = profiles.associateBy { it.id }
    val snapshots = state.hostSnapshots.filterKeys { it in byId }
    // 只保留当前在册主机的快照（主机被删 → 其会话自然从合并结果消失）
    // 会话补齐 profile 信息 / workspace 名（快照里存的是原始条目）
    val merged = LinkedHashMap<String, SessionItem>()
    for (snap in snapshots.values) {
        val profile = byId[snap.profileId] ?: continue
        val workspaceNames = snap.workspaces.associate { it.id to it.name }
        for (session in snap.sessions) {
            val item = session.copy(
                profileId = profile.id,
                profileName = profile.name,
                profileUrl = state.server(profile),
                workspaceName = workspaceNames[session.workspaceId].orEmpty(),
                serverType = snap.serverType ?: state.serverTypes[profile.id] ?: session.serverType
            )
            merged[item.consoleKey] = item
        }
    }
    val sessions = hideNativeDispatchDuplicates(merged.values).sortedWith(sessionOrder)
    state.reconcileSessions(sessions)
    PendingNotifier.onSessionList(sessions)
    state.recomputePendingAttention()
    // 工作区表（跨主机工作区过滤与新会话目标选择共用）
    for (snap in snapshots.values) {
        if (!snap.isStale || snap.workspaces.isNotEmpty()) state.workspacesByProfile[snap.profileId] = snap.workspaces
    }
    // 已归档会话
    state.archivedSessions.clear()
    for (snap in snapshots.values) {
        val profile = byId[snap.profileId] ?: continue
        val workspaceNames = snap.workspaces.associate { it.id to it.name }
        for (session in snap.archived) {
            state.archivedSessions.add(
                session.copy(
                    profileId = profile.id,
                    profileName = profile.name,
                    profileUrl = state.server(profile),
                    workspaceName = workspaceNames[session.workspaceId].orEmpty(),
                    serverType = snap.serverType ?: state.serverTypes[profile.id] ?: session.serverType
                )
            )
        }
    }
    state.archivedSessions.sortWith(sessionOrder)
    // 过期主机标注（断网/射 timeout 的主机保留旧数据，横幅提示 + UI 变暗）
    state.staleProfiles = staleProfileIds(snapshots)
    val err = sidebarErrorText(snapshots) { byId[it]?.name ?: it }
    state.sidebarError = err
    // 已成功过的主机重新可用时清掉 authBlocked 横幅（错误文案由 snapshots 决定）
}

/** 服务端/wire 历史条目统一转气泡模型（wire 直读条目 createdAt 为空，时间已在 timeMillis） */
private fun HistoryMessage.toChatMessage() = ChatMessage(
    id, role, text,
    timeMillis = if (createdAt.isNotEmpty()) isoToMillis(createdAt) else timeMillis,
    imageFileIds = imageFileIds,
    toolName = toolName, toolDone = toolDone, muted = muted
)

/** 会话子代理历史回补（Stage 3）：
 * 1. 若桥提供会话子代理列表端点则优先使用；
 * 2. 否则从主会话原始 turns（或 canonical /messages）中的 Agent / Task / collabAgentToolCall 工具帧提取；
 * 3. HTTP 不可达或旧桥未透出工具字段时，回退本地 WireHistory 原始行 + 当前内存 frames；
 * 4. 对候选 agentId 并发探测 `/agents/{aid}/turns` meta 校验 Running / Finished / 描述 / 用量。
 * 全程在 IO 线程执行，返回前由调用方校验 activeSessionId/activeProfileId，切会话丢弃慢回调。 */
private suspend fun backfillSessionSubagents(
    state: AppState,
    sessionKey: String,
    profileId: String,
    sessionId: String,
    server: String,
    token: String
) {
    val frameSnapshot = state.frames.toList()
    val candidates = withContext(Dispatchers.IO) {
        val listed = runCatching { Api.fetchSessionSubagents(server, token, sessionId) }.getOrNull()
        if (listed != null) return@withContext listed
        val fromRest = runCatching {
            val raw = Api.fetchMainTurnsRaw(server, token, sessionId)
            SubagentHistoryParser.fromTurnsJson(raw.optJSONArray("turns"))
        }.getOrElse { err ->
            if (err is ApiException && err.httpCode == 404) {
                runCatching {
                    SubagentHistoryParser.fromCanonicalJson(Api.fetchCanonicalMessagesRaw(server, token, sessionId).optJSONArray("items"))
                }.getOrDefault(emptyList())
            } else emptyList()
        }
        val fromWire = if (fromRest.isEmpty()) {
            runCatching {
                SubagentHistoryParser.fromWireFiles(WireHistory.locateAll(sessionId))
            }.getOrDefault(emptyList())
        } else emptyList()
        val fromFrames = SubagentHistoryParser.fromStreamFrames(frameSnapshot)
        (fromRest + fromWire + fromFrames).distinctBy { it.agentId }
    }
    if (candidates.isEmpty()) return
    if (state.activeSessionId != sessionId || state.activeProfileId != profileId) return
    state.subagents.onHistory(sessionKey, candidates)

    // 对尚未确认终态的候选探测 REST meta（最多前 8 个，避免长会话突发大量请求）
    val toProbe = candidates.filter { !state.subagents.isResolved(sessionKey, it.agentId) }.take(8)
    if (toProbe.isEmpty()) return
    val resolved = withContext(Dispatchers.IO) {
        toProbe.map { c ->
            val page = runCatching { Api.probeSubagentMeta(server, token, sessionId, c.agentId) }.getOrNull()
            c to Api.subagentRunFromMeta(c.agentId, page)
        }
    }
    if (state.activeSessionId != sessionId || state.activeProfileId != profileId) return
    for ((candidate, probed) in resolved) {
        state.subagents.markResolved(sessionKey, listOf(candidate.agentId))
        if (probed != null) {
            state.subagents.onResolved(
                sessionKey,
                probed.copy(
                    subagentType = probed.subagentType.ifEmpty { candidate.subagentType },
                    description = probed.description.ifEmpty { candidate.description }
                )
            )
        } else if (candidate.finished) {
            // 40404：同步完成的子代理转录尚未落盘时按已完成展示，点击面板仍走 40404 优雅空态
            state.subagents.onResolved(sessionKey, SubagentRun(candidate.agentId, status = SubagentStatus.Finished))
        }
    }
}

/**
 * 拉一页历史：统一走桥 API（桥归一后本机会话亦由 9102 桥档案下发）。
 * WireHistory 直读保留为桥不可达（HTTP 拉取失败且本机存在 wire.jsonl）时的兜底。
 * 返回 null 表示 HTTP 拉取失败且 wire 兜底不可用（由调用方处理）。
 */
private suspend fun loadHistoryPage(state: AppState, sessionId: String, server: String, token: String, older: Boolean = false): Api.MessagesPage? {
    val page = withContext(Dispatchers.IO) {
        try {
            Api.getMessages(server, token, sessionId)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Throwable) {
            AppLog.error("MAIN", "HTTP 历史拉取失败，尝试 wire 兜底", e)
            null
        }
    }
    if (page != null) {
        // 本函数可能被 withContext(Dispatchers.IO) 的调用方（进会话并发拉取）间接调用，
        // 状态一律回到 EDT 写，避免后台线程写 Compose 状态
        withContext(Dispatchers.Main) {
            state.wireReader = null
            state.chatEmptyHint = ""
        }
        return page
    }
    // 桥不可达兜底：本机 wire.jsonl 直读（仅本机会话可用，远端会话无 wire 文件自然落 null）
    try {
        val cachedReader = withContext(Dispatchers.Main) { state.wireReader }
        val reader = cachedReader ?: WireHistory.locateAll(sessionId).takeIf { it.isNotEmpty() }?.let {
            WireHistory.SessionReader(it).also { r -> withContext(Dispatchers.Main) { state.wireReader = r } }
        }
        if (reader != null) {
            // FIX-SLIDING-TAIL：刷新走锚定 readFrom（起点=上次锚点，不随新行滑动），
            // 否则忙碌轮询期间尾窗持续前移，olderHistory 未覆盖的部分整段消失（用户消息"凭空不见"根因）
            val anchor = withContext(Dispatchers.Main) { state.wireLoadedFromIndex }
            val wirePage = withContext(Dispatchers.IO) { if (older) reader.readBefore(anchor) else reader.readFrom(anchor) }
            withContext(Dispatchers.Main) {
                if (!older) state.wireLoadedFromIndex = wirePage.startIndex
                state.chatEmptyHint = if (wirePage.messages.isEmpty() && !older) "该会话暂无本地历史" else ""
            }
            return Api.MessagesPage(
                wirePage.messages.map {
                    HistoryMessage(it.id, it.role, it.text, "", it.imageFileIds, it.toolName, it.toolDone, it.muted, it.timeMillis)
                },
                wirePage.hasMore
            )
        }
    } catch (e: Exception) {
        AppLog.error("WIRE", "wire 兜底直读失败", e)
        withContext(Dispatchers.Main) { state.wireReader = null }
    }
    return null
}

/** 重拉服务端历史与排队/执行中列表并调和本地回显（失败静默，不打扰当前界面）；返回队列快照供 busy 轮询判活 */
private suspend fun refreshHistory(state: AppState, sessionId: String, profile: HostProfile? = null): Api.PromptQueue? {
    val profileId = profile?.id ?: state.activeProfileId
    val server = profile?.let { state.server(it) } ?: state.server()
    val token = profile?.let { state.token(it) } ?: state.token()
    return try {
        val page = loadHistoryPage(
            state, sessionId, server, token
        ) ?: return null
        val prompts = fetchPromptQueue(state, sessionId, profile)
        // 跨会话竞态防护：拉取期间用户已切走则丢弃本次结果，别把别的会话内容写进当前视图
        if (state.activeSessionId != sessionId || state.activeProfileId != profileId) {
            AppLog.log("RECONCILE", "拉取完成时已切到 ${state.activeSessionId.take(24)}，丢弃 ${sessionId.take(24)} 的结果")
            return null
        }
        state.historyHasMore = page.hasMore
        state.lastReconcileChanged = state.reconcileHistory(
            page.messages.map { it.toChatMessage() },
            sessionId,
            prompts.queued,
            prompts.active
        )
        if (state.lastReconcileChanged) {
            (profile ?: state.activeProfile())?.let { p -> runCatching { backfillSessionSubagents(state, "$profileId:$sessionId", profileId, sessionId, state.server(p), state.token(p)) } }
        }
        prompts
    } catch (e: Exception) {
        AppLog.error("MAIN", "refreshHistory 失败", e)
        null
    }
}

private suspend fun applyCompactUiEffect(
    state: AppState,
    sessionId: String,
    effect: CompactUiEffect
) {
    if (state.activeSessionId != sessionId) return
    state.compacting = effect.compacting
    state.compactOperationId = effect.operationId
    val notice = effect.notice ?: return
    if (effect.refreshHistory) {
        refreshHistory(state, sessionId)
    }
    if (state.activeSessionId != sessionId) return
    if (effect.isError) {
        state.chatError = notice
        state.messages.add(ChatMessage("err-compact-" + System.nanoTime(), "error", notice))
    } else {
        state.messages.add(ChatMessage("sys-compact-" + System.nanoTime(), "assistant", notice))
    }
}

internal suspend fun handleCompactOperationUpdate(
    state: AppState,
    sessionId: String,
    op: JSONObject,
    @Suppress("UNUSED_PARAMETER") scope: kotlinx.coroutines.CoroutineScope
) {
    val effect = reduceCompactState(state.compacting, state.compactOperationId, op, sessionId) ?: return
    applyCompactUiEffect(state, sessionId, effect)
}

private fun launchCompactReconcileFallback(
    state: AppState,
    sessionId: String,
    operationId: String,
    scope: kotlinx.coroutines.CoroutineScope
) {
    scope.launch {
        delay(240_000)
        if (state.activeSessionId != sessionId || !state.compacting) return@launch
        if (operationId.isNotEmpty() && !state.compactOperationId.isNullOrEmpty() && state.compactOperationId != operationId) return@launch
        val data = if (operationId.isNotEmpty()) {
            val server = state.server()
            val token = state.token()
            runCatching {
                withContext(Dispatchers.IO) { Api.getSessionOperation(server, token, sessionId, operationId) }
            }.getOrNull()
        } else null
        if (state.activeSessionId != sessionId || !state.compacting) return@launch
        if (data != null && data.optString("state") in setOf("succeeded", "failed", "cancelled", "unknown")) {
            handleCompactOperationUpdate(state, sessionId, data, scope)
        } else {
            state.compacting = false
            state.compactOperationId = null
            state.messages.add(ChatMessage("sys-compact-" + System.nanoTime(), "assistant", "压缩仍在后台执行，请稍后查看"))
        }
    }
}

/**
 * 加载上一页更早历史并前插（reconcileHistory 按时间排序天然兼容，pendingEchoes/queued/active 调和不受影响）。
 * 游标取当前列表首条真实服务端消息 id（跳过 queued-/active- 等本地合成气泡）。
 */
private fun loadOlderMessages(state: AppState, scope: kotlinx.coroutines.CoroutineScope, sessionId: String) {
    if (state.olderLoading || !state.historyHasMore || sessionId.isEmpty()) return
    val oldest = state.messages.firstOrNull {
        it.id.isNotEmpty() && !it.id.startsWith("queued-") && !it.id.startsWith("active-")
    }?.id ?: return
    scope.launch {
        state.olderLoading = true
        try {
            val server = state.server()
            val token = state.token()
            val page = loadHistoryPage(state, sessionId, server, token, older = true) ?:
                withContext(Dispatchers.IO) { Api.getMessages(server, token, sessionId, oldest) }
            if (state.activeSessionId != sessionId) return@launch // 拉取期间已切走
            if (state.wireReader != null) state.wireLoadedFromIndex -= page.messages.size
            state.prependOlderHistory(
                page.messages.map { it.toChatMessage() }
            )
            state.historyHasMore = page.hasMore
            state.olderLoadedOnce = true
            AppLog.log("MAIN", "加载更早历史 +${page.messages.size} 条 hasMore=${page.hasMore}")
        } catch (e: Exception) {
            AppLog.error("MAIN", "加载更早消息失败", e)
            state.chatError = e.message
        } finally {
            state.olderLoading = false
        }
    }
}

/** 拉服务端排队/执行中的 prompt 快照；失败返回空快照（不影响历史调和） */
private suspend fun fetchPromptQueue(state: AppState, sessionId: String, profile: HostProfile? = null): Api.PromptQueue {
    val server = profile?.let { state.server(it) } ?: state.server()
    val token = profile?.let { state.token(it) } ?: state.token()
    return withContext(Dispatchers.IO) {
        try {
            Api.listQueuedPrompts(server, token, sessionId)
        } catch (e: Exception) {
            AppLog.error("MAIN", "拉取排队列表失败", e)
            Api.PromptQueue(emptyList(), null)
        }
    }
}

private const val STEER_FAILURE = "注入失败，消息已保留排队，将在当前轮结束后发送"

private fun latestQueuedPrompt(queue: Api.PromptQueue, text: String): Api.QueuedPrompt? =
    queue.queued
        .filter { it.text.trim() == text.trim() }
        .maxWithOrNull(compareBy<Api.QueuedPrompt> { isoToMillis(it.createdAt) }.thenBy { it.createdAt })

private fun showSteerFailure(state: AppState, sessionId: String) {
    if (state.activeSessionId == sessionId) state.chatError = STEER_FAILURE
}

private suspend fun steerPromptWithFeedback(state: AppState, sessionId: String, promptId: String) {
    val server = state.server()
    val token = state.token()
    val steered = if (promptId.isEmpty()) false else try {
        withContext(Dispatchers.IO) { Api.steerPrompt(server, token, sessionId, promptId) }
    } catch (e: Throwable) {
        AppLog.error("STEER", "实时注入失败 prompt=${promptId.take(24)}", e)
        false
    }
    if (state.activeSessionId != sessionId) return
    if (!steered) state.steerUnsupportedByBackend = true // 后端明确拒绝/报错 → 入口置灰（能力兜底探测）
    if (steered) {
        state.chatError = "已注入当前轮"
        refreshHistory(state, sessionId)
    } else {
        state.chatError = STEER_FAILURE
    }
}

/** 发送后按文本定位刚入队的 prompt；同文本多条时取 created_at 最新的一条 */
private suspend fun steerLatestQueuedPrompt(state: AppState, sessionId: String, text: String, waitMs: Long = 0) {
    try {
        if (waitMs > 0) delay(waitMs)
        val server = state.server()
        val token = state.token()
        val queue = withContext(Dispatchers.IO) {
            Api.listQueuedPrompts(server, token, sessionId)
        }
        val prompt = latestQueuedPrompt(queue, text)
        if (prompt == null) {
            AppLog.log("STEER", "未找到刚入队的 prompt len=${text.length}")
            showSteerFailure(state, sessionId)
        } else {
            steerPromptWithFeedback(state, sessionId, prompt.id)
        }
    } catch (e: Throwable) {
        AppLog.error("STEER", "定位排队 prompt 失败", e)
        showSteerFailure(state, sessionId)
    }
}

private fun searchSnippet(text: String, query: String): String? {
    val index = text.indexOf(query, ignoreCase = true)
    if (index < 0) return null
    val start = (index - 40).coerceAtLeast(0)
    val end = (start + 120).coerceAtMost(text.length)
    val adjustedStart = (end - 120).coerceAtLeast(0)
    return buildString {
        if (adjustedStart > 0) append('…')
        append(text.substring(adjustedStart, end))
        if (end < text.length) append('…')
    }
}

private suspend fun searchSessionRows(state: AppState, query: String, searchContent: Boolean): List<SessionItem> {
    val profiles = state.profiles.toList()
    val knownSessions = state.sessions.associateBy { it.consoleKey }
    val knownTypes = state.serverTypes.toMap()
    // 凭据在 UI 线程一次性取好（state.server(profile) 会抛 fail-fast，也有纯 IO 线程上不该碰的状态访问）
    val endpoints = profiles.associate { p -> p.id to (Prefs.serverUrl(p) to Prefs.token(p)) }
    val primary = withContext(Dispatchers.IO.limitedParallelism(3)) {
        profiles.map { profile ->
            async {
                try {
                    // scope 仅对 bridge 主机下发（官方 kimi 服务端可能不识别该字段）；未知类型不传，客户端过滤兜底
                    val st = knownTypes[profile.id].orEmpty()
                    val scope = if (!searchContent && st.isNotEmpty() && st != "kimi") "title" else ""
                    val (server, token) = endpoints.getValue(profile.id)
                    Api.searchSessions(server, token, query, scope).map { item ->
                        val key = "${profile.id}:${item.id}"
                        val known = knownSessions[key]
                        item.copy(
                            profileId = profile.id,
                            profileName = profile.name,
                            profileUrl = server,
                            workspaceId = item.workspaceId.ifEmpty { known?.workspaceId.orEmpty() },
                            dispatchId = item.dispatchId.ifEmpty { known?.dispatchId.orEmpty() },
                            workspaceName = known?.workspaceName.orEmpty(),
                            serverType = knownTypes[profile.id]
                        )
                    }
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Throwable) {
                    AppLog.error("SEARCH", "主机 ${profile.name} 服务端搜索失败", e)
                    emptyList()
                }
            }
        }.awaitAll().flatten()
    }
    // 仅标题模式：官方 kimi 服务端不识别 scope，内容命中在此过滤掉（bridge 已服务端过滤，幂等兜底）
    val scopedPrimary = if (searchContent) primary
        else primary.filter { it.title.contains(query.trim(), ignoreCase = true) }
    val latest = state.sessions
        .sortedWith(compareByDescending<SessionItem> { isoToMillis(it.updatedAt) }.thenByDescending { it.updatedAt })
        .take(25)
    // 合并而非二选一：任一主机原生搜索成功时，其余主机仍补标题匹配——
    // 此前 primary 非空就直接返回，bridge 不支持 /search 的主机（claude/codex）结果被整体丢弃
    val matches = LinkedHashMap<String, SessionItem>()
    for (r in scopedPrimary) matches[r.consoleKey] = r
    for (session in latest) {
        val snippet = searchSnippet(session.title, query)
        if (snippet != null && session.consoleKey !in matches) matches[session.consoleKey] = session.copy(lastPrompt = snippet)
    }
    if (query.length < 2 || matches.isNotEmpty() || !searchContent) return matches.values.toList()

    val profilesById = profiles.associateBy { it.id }
    val contentMatches = withContext(Dispatchers.IO.limitedParallelism(3)) {
        latest.filter { it.consoleKey !in matches }.map { session ->
            async {
                val profile = profilesById[session.profileId] ?: return@async null
                val (server, token) = endpoints.getValue(profile.id)
                try {
                    val page = Api.getMessages(server, token, session.id)
                    currentCoroutineContext().ensureActive()
                    val snippet = page.messages.firstNotNullOfOrNull { searchSnippet(it.text, query) }
                    snippet?.let { session.copy(lastPrompt = it) }
                } catch (e: Throwable) {
                    if (e is CancellationException) throw e
                    AppLog.error("SEARCH", "搜索会话内容失败 session=${session.consoleKey.take(32)}", e)
                    null
                }
            }
        }.awaitAll().filterNotNull()
    }
    for (session in contentMatches) matches[session.consoleKey] = session
    return matches.values.toList()
}

/** X-ALIGN s1：本地索引命中 → 会话行。已知会话吸附其主机/工作区归属；索引里有而服务端列表没有的
 * （归档、掉线主机历史会话）落到 kimi 类型主机上，点击仍可经 wire 直读打开。 */
private fun localSearchRows(state: AppState, query: String): List<SessionItem> {
    val entries = SessionIndex.search(SessionIndex.scan(), query)
    if (entries.isEmpty()) return emptyList()
    val known = (state.sessions.asSequence() + state.archivedSessions.asSequence())
        .associateBy { it.id }
    val kimiProfile = state.profiles.firstOrNull { (state.serverTypes[it.id] ?: "kimi") == "kimi" }
        ?: state.profiles.firstOrNull()
    val q = query.trim()
    return entries.map { e ->
        val knownSession = known[e.id]
        val profile = state.profiles.firstOrNull { it.id == knownSession?.profileId } ?: kimiProfile
        SessionItem(
            id = e.id,
            title = e.title.ifEmpty { e.firstUser.take(60) },
            updatedAt = e.updatedAtText,
            busy = knownSession?.busy ?: false,
            workspaceId = knownSession?.workspaceId.orEmpty(),
            lastPrompt = searchSnippet(e.firstUser, q) ?: e.firstUser.take(120),
            profileId = profile?.id.orEmpty(),
            profileName = profile?.name.orEmpty(),
            profileUrl = profile?.let { state.server(it) }.orEmpty(),
            workspaceName = knownSession?.workspaceName.orEmpty(),
            serverType = knownSession?.serverType ?: "kimi",
            origin = knownSession?.origin.orEmpty()
        )
    }
}

private enum class SessionStatusFilter(val label: String) {
    All("全部"), Pending("待处理"), Running("运行中"), Idle("空闲")
}

private fun matchesStatus(session: SessionItem, filter: SessionStatusFilter): Boolean = when (filter) {
    SessionStatusFilter.All -> true
    SessionStatusFilter.Pending -> session.pendingInteraction != "none"
    SessionStatusFilter.Running -> session.pendingInteraction == "none" && session.busy
    SessionStatusFilter.Idle -> session.pendingInteraction == "none" && !session.busy
}

private const val AGENT_DISPATCH_WORKSPACE_ID = "__agent_dispatch__"
private const val AGENT_DISPATCH_WORKSPACE_NAME = "调度任务"
private val agentDispatchWorkspace = WorkspaceItem(
    id = AGENT_DISPATCH_WORKSPACE_ID,
    name = AGENT_DISPATCH_WORKSPACE_NAME,
    root = ""
)

internal fun isDispatchSession(session: SessionItem): Boolean =
    session.workspaceId == AGENT_DISPATCH_WORKSPACE_ID || session.dispatchId.isNotEmpty()

internal fun hideNativeDispatchDuplicates(
    sessions: Collection<SessionItem>,
    knownSessions: Collection<SessionItem> = emptyList()
): List<SessionItem> {
    val dispatchSessionIds = (knownSessions.asSequence() + sessions.asSequence())
        .filter { it.serverType != null && it.serverType != "kimi" && isDispatchSession(it) }
        .map { it.id }
        .filter { it.isNotEmpty() }
        .toHashSet()
    return sessions.filterNot {
        it.serverType == "kimi" && !isDispatchSession(it) && it.id in dispatchSessionIds
    }
}

/** 调度工作区是跨主机虚拟入口；普通工作区仍按（主机, 工作区）精确匹配。 */
internal fun workspaceFilterEntries(
    profiles: List<HostProfile>,
    workspacesByProfile: Map<String, List<WorkspaceItem>>,
    selectedHostId: String = ""
): List<Pair<String, String>> {
    val hosts = if (selectedHostId.isEmpty()) profiles else profiles.filter { it.id == selectedHostId }
    val entries = hosts.flatMap { profile ->
        workspacesByProfile[profile.id].orEmpty()
            .filterNot { it.id == AGENT_DISPATCH_WORKSPACE_ID }
            .map { profile.id to it.id }
    }
    val hasDispatch = hosts.any {
        workspacesByProfile[it.id].orEmpty().any { ws -> ws.id == AGENT_DISPATCH_WORKSPACE_ID }
    }
    return if (hasDispatch) listOf("" to AGENT_DISPATCH_WORKSPACE_ID) + entries else entries
}

/** 调度任务常驻区点击逻辑：未选中→选中（跨主机只看调度会话）；已选中→恢复「全部工作区」 */
internal fun dispatchFilterAfterClick(current: Pair<String, String>?): Pair<String, String>? =
    if (current?.second == AGENT_DISPATCH_WORKSPACE_ID) null else "" to AGENT_DISPATCH_WORKSPACE_ID

/** 调度区进行中计数圆点：统计 __agent_dispatch__ 工作区内 busy 会话数 */
internal fun dispatchBusyCount(sessions: List<SessionItem>): Int =
    sessions.count { isDispatchSession(it) && it.busy }

/** 角标计数 99+ 封顶：>99 显示 "99+"，避免 9→10→100 位宽跳动 */
private fun badgeCount(n: Int): String = if (n > 99) "99+" else n.toString()

internal fun matchesWorkspaceFilter(session: SessionItem, filter: Pair<String, String>?): Boolean = when {
    filter == null -> !isDispatchSession(session)
    filter.second == AGENT_DISPATCH_WORKSPACE_ID -> isDispatchSession(session)
    else -> !isDispatchSession(session) && session.profileId == filter.first && session.workspaceId == filter.second
}

/** 工作区过滤按钮文案："主机名 / 工作区名"；选项已不存在（主机删除/工作区改名）时返回 null 回退「全部工作区」 */
private fun workspaceFilterLabel(state: AppState, filter: Pair<String, String>?): String? {
    if (filter == null) return null
    if (filter.second == AGENT_DISPATCH_WORKSPACE_ID) return agentDispatchWorkspace.name
    val host = state.profiles.firstOrNull { it.id == filter.first } ?: return null
    val ws = state.workspacesByProfile[filter.first]?.firstOrNull { it.id == filter.second } ?: return null
    return "${host.name} / ${ws.name}"
}

/** 速记弹层：灯泡图标 / ⌘⇧Space 唤起；自动聚焦、Enter 留档、Esc 关闭；保存失败保留已输入文本 */
@Composable
private fun IdeaCapturePopup(ideas: IdeasState, scope: kotlinx.coroutines.CoroutineScope, onDismiss: () -> Unit) {
    val focusRequester = remember { FocusRequester() }
    Dialog(
        onDismissRequest = onDismiss,
        properties = androidx.compose.ui.window.DialogProperties(dismissOnBackPress = true, dismissOnClickOutside = true)
    ) {
        Column(
            modifier = Modifier.width(360.dp).background(SurfaceOverlay, ShapeMd)
                .border(1.dp, BorderDefault, ShapeMd)
                .onPreviewKeyEvent { event ->
                    if (event.type == KeyEventType.KeyDown && event.key == Key.Escape) {
                        onDismiss()
                        true
                    } else false
                },
            verticalArrangement = Arrangement.spacedBy(4.dp)
        ) {
            Text(
                "记个创意",
                style = MaterialTheme.typography.labelLarge,
                color = TextSecondary,
                modifier = Modifier.padding(start = 16.dp, top = 12.dp)
            )
            IdeaCaptureField(ideas, scope, focusRequester)
        }
    }
    LaunchedEffect(Unit) { focusRequester.requestFocus() }
}

@Composable
private fun SidebarSearchField(value: String, onValueChange: (String) -> Unit, searchContent: Boolean) {
    val interactionSource = remember { MutableInteractionSource() }
    val focused by interactionSource.collectIsFocusedAsState()
    BasicTextField(
        value = value,
        onValueChange = onValueChange,
        singleLine = true,
        textStyle = MaterialTheme.typography.labelLarge.copy(color = TextPrimary),
        cursorBrush = SolidColor(InteractionAccent),
        interactionSource = interactionSource,
        modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp).heightIn(min = 36.dp)
            .background(SurfaceRaised, ShapeMd)
            .border(if (focused) 2.dp else 1.dp, if (focused) BorderFocus else BorderDefault, ShapeMd),
        decorationBox = { innerTextField ->
            Row(
                modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Icon(Icons.Default.Search, contentDescription = null, tint = TextTertiary, modifier = Modifier.size(16.dp))
                Box(Modifier.weight(1f)) {
                    if (value.isEmpty()) Text(if (searchContent) "搜索标题和消息" else "搜索会话标题", style = MetadataTextStyle)
                    innerTextField()
                }
            }
        }
    )
}

@Composable
private fun SidebarFrame(modifier: Modifier, content: @Composable ColumnScope.() -> Unit) {
    CompositionLocalProvider(LocalMinimumInteractiveComponentSize provides 36.dp) {
        Column(modifier = modifier.background(SidebarBg), content = content)
    }
}

@Composable
private fun SidebarNavigationRow(
    label: String,
    onClick: () -> Unit,
    selected: Boolean = false,
    icon: ImageVector? = null,
    metadata: String? = null,
    runningCount: Int = 0
) {
    val interactionSource = remember { MutableInteractionSource() }
    val hovered by interactionSource.collectIsHoveredAsState()
    val focused by interactionSource.collectIsFocusedAsState()
    Row(
        // heightIn 而非固定 height：文字放大 130% 时行高随内容增长，不裁切
        modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp)
            .glassRow(selected, hovered, focused)
            .hoverable(interactionSource)
            .selectable(selected = selected, interactionSource = interactionSource, indication = null, onClick = onClick)
            .padding(horizontal = 16.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        val contentColor = if (selected) TextPrimary else TextSecondary
        if (icon != null) {
            val iconRotation by animateFloatAsState(
                targetValue = if (selected) 90f else 0f,
                label = "sidebar-group-arrow"
            )
            Icon(
                icon,
                contentDescription = null,
                tint = contentColor,
                modifier = Modifier.size(16.dp).rotate(iconRotation)
            )
        }
        Text(label, style = MaterialTheme.typography.labelLarge, color = contentColor, modifier = Modifier.weight(1f))
        if (runningCount > 0) RunStatus("$runningCount 运行中", StatusSuccess, breathing = true)
        if (metadata != null) {
            // 角标固定最小宽度 + 右对齐 + 99+ 封顶：9→10 不引起水平位移（Quiet Precision 零跳动）
            Text(
                metadata,
                style = NumericTextStyle,
                maxLines = 1,
                textAlign = TextAlign.End,
                modifier = Modifier.widthIn(min = 24.dp)
            )
        }
    }
}

@Composable
private fun Sidebar(
    state: AppState,
    scope: kotlinx.coroutines.CoroutineScope,
    modifier: Modifier,
    ideaPopupOpen: Boolean,
    onIdeaPopupOpenChange: (Boolean) -> Unit
) {
    var hostMenuOpen by remember { mutableStateOf(false) }
    var wsFilterMenuOpen by remember { mutableStateOf(false) }
    var targetPickerOpen by remember { mutableStateOf(false) }
    var targetPickerHostId by remember { mutableStateOf("") } // 目标选择对话框：空=选主机步，非空=选该主机工作区步
    // 新建工作区（在主机目录上登记）：对话框内输入绝对路径 → POST /api/v1/workspaces
    var newWsDialogOpen by remember { mutableStateOf(false) }
    var newWsPath by remember { mutableStateOf("") }
    var newWsError by remember { mutableStateOf<String?>(null) }
    var newWsBusy by remember { mutableStateOf(false) }
    var statusFilter by remember { mutableStateOf(SessionStatusFilter.All) }
    /** 功能区（落点指示/状态筛选/主机·工作区筛选）折叠状态，持久化 */
    var filtersCollapsed by remember { mutableStateOf(Prefs.filtersCollapsed()) }
    var hostFilter by remember { mutableStateOf("") }
    // 工作区过滤（主机 id, 工作区 id）；null=全部工作区。只过滤列表展示，绝不影响新会话创建
    var workspaceFilter by remember { mutableStateOf<Pair<String, String>?>(null) }
    var searchQuery by remember { mutableStateOf("") }
    var searchResults by remember { mutableStateOf<List<SessionItem>>(emptyList()) }
    var searching by remember { mutableStateOf(false) }
    // 会话归档/删除：已归档/已删除管理对话框 + 删除确认对话框
    var archiveManagerOpen by remember { mutableStateOf(false) }
    var confirmDelete by remember { mutableStateOf<SessionItem?>(null) }
    // 侧边栏「已归档」折叠区（默认收起，展开状态持久化）
    var archivedExpanded by remember { mutableStateOf(Prefs.archivedExpanded()) }

    // 搜索范围：false=仅标题（默认，快），true=标题+消息内容；切换后按当前关键词立即重搜
    var searchContent by remember { mutableStateOf(Prefs.searchContent()) }

    LaunchedEffect(searchQuery, searchContent, state.profiles) {
        val query = searchQuery.trim()
        if (query.isEmpty()) {
            searchResults = emptyList()
            searching = false
            return@LaunchedEffect
        }
        // X-ALIGN s1：本地索引（标题+首条用户消息+最近活动）先即时过滤出结果，不等网络；
        // 随后服务端搜索（150ms 防抖）合并补充，本地独有命中（归档/离线历史）保留在尾部
        val localRows = localSearchRows(state, query)
        searchResults = localRows
        searching = true
        delay(150)
        try {
            val serverRows = searchSessionRows(state, query, searchContent)
            val merged = LinkedHashMap<String, SessionItem>()
            for (r in serverRows) merged[r.consoleKey] = r
            for (r in localRows) if (r.consoleKey !in merged) merged[r.consoleKey] = r
            searchResults = merged.values.toList()
            searching = false
        } catch (e: CancellationException) {
            throw e
        } catch (e: Throwable) {
            AppLog.error("SEARCH", "搜索失败", e)
            searchResults = emptyList()
            searching = false
        }
    }

    SidebarFrame(modifier) {
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Box(
                modifier = Modifier
                    .size(28.dp)
                    .background(BrandGradientBrush, ShapeMd),
                contentAlignment = Alignment.Center
            ) {
                Text(AppVersion.BRAND.take(1), color = Color.White, style = MaterialTheme.typography.titleMedium)
            }
            Spacer(Modifier.width(8.dp))
            Text(
                AppVersion.BRAND,
                style = MaterialTheme.typography.titleMedium,
                color = TextSecondary,
                modifier = Modifier.weight(1f)
            )
            QuietButton(onClick = { state.settingsOpen = true }, modifier = Modifier.size(36.dp), contentPadding = PaddingValues(8.dp)) {
                Icon(Icons.Default.Settings, contentDescription = "设置", tint = TextSecondary, modifier = Modifier.size(16.dp))
            }
        }

        SidebarSearchField(
            value = searchQuery,
            onValueChange = { searchQuery = it },
            searchContent = searchContent
        )
        // 功能区头：折叠态独立显示 Owner Inbox 待审批（点击展开并跳转 Inbox）；「消息内容」开关与功能区折叠开关
        val inboxPending = state.ownerInbox.unreadCount
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            QuietButton(
                onClick = {
                    searchContent = !searchContent
                    Prefs.setSearchContent(searchContent)
                },
                modifier = Modifier.weight(1f).heightIn(min = 36.dp).clip(ShapeSm).glassRow(searchContent)
            ) {
                Text("消息内容")
            }
            QuietButton(
                onClick = {
                    filtersCollapsed = !filtersCollapsed
                    Prefs.setFiltersCollapsed(filtersCollapsed)
                },
                modifier = Modifier.heightIn(min = 36.dp)
            ) {
                Text("功能区")
                Spacer(Modifier.width(8.dp))
                CollapseChevron(expanded = !filtersCollapsed)
            }
            // 折叠态审批提醒独立显示（不合并且不与其他入口计数相加，语义=仅待审批）
            if (filtersCollapsed && inboxPending > 0) {
                QuietButton(
                    onClick = {
                        filtersCollapsed = false
                        Prefs.setFiltersCollapsed(false)
                        state.screen = Screen.Inbox
                    },
                    modifier = Modifier.heightIn(min = 36.dp).testTag("sidebar-inbox-pending")
                ) {
                    RunStatus("$inboxPending 待审批", StatusWarning)
                }
            }
        }
        if (!filtersCollapsed) {
        // 新会话目标指示器：明确显示下一次「新会话」落在哪个主机/工作区；点击可改目标（不影响列表过滤）
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            QuietButton(
                onClick = {
                    targetPickerHostId = ""
                    targetPickerOpen = true
                },
                modifier = Modifier.weight(1f).heightIn(min = 36.dp),
                contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)
            ) {
                Text(
                    buildString {
                        append("新建到：")
                        append(state.newTargetProfile()?.name ?: "（无主机）")
                        state.newTargetWorkspace()?.name?.let { append(" / ").append(it) }
                    },
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
            QuietButton(
                onClick = {
                    // 直达：在当前「新建到」的主机上新建工作区（登记主机目录）
                    targetPickerHostId = state.newTargetProfile()?.id ?: ""
                    newWsError = null
                    newWsPath = ""
                    newWsDialogOpen = true
                },
                modifier = Modifier.heightIn(min = 36.dp)
            ) {
                Text("＋ 工作区")
            }
            QuietButton(onClick = { archiveManagerOpen = true }, modifier = Modifier.heightIn(min = 36.dp)) {
                Text("已归档")
            }
        }
        if (targetPickerOpen) {
            AlertDialog(
                modifier = Modifier.dialogShadow(),
                shape = ShapeXl,
                containerColor = SurfaceOverlay,
                tonalElevation = 0.dp,
                onDismissRequest = { targetPickerOpen = false },
                title = {
                    Text(if (targetPickerHostId.isEmpty()) "新会话目标：选择主机" else "新会话目标：选择工作区")
                },
                text = {
                    // FIX-PICKER-SCROLL：工作区/主机多时必须限高 + 纵向滚动（滚轮/拖动），
                    // 否则长列表把对话框撑出屏幕，后面的工作区看不到也点不到。
                    Column(
                        modifier = Modifier.heightIn(max = dialogTextMaxHeight(fraction = 0.65f, cap = 460.dp)).verticalScroll(rememberScrollState())
                    ) {
                        if (targetPickerHostId.isEmpty()) {
                            // CP-SLIM-V2-D：未配对新装 App → 主机选择器空态引导配对
                            if (state.needsPairingGuidance) {
                                Text(
                                    "尚未配对设备：主机清单由服务端按设备授权下发。请到「设置 → 配对设备」输入配对码完成配对。",
                                    fontSize = 12.sp,
                                    color = TextSecondary,
                                    modifier = Modifier.padding(bottom = 8.dp)
                                )
                            }
                            for (p in state.profiles) {
                                QuietButton(onClick = { targetPickerHostId = p.id }, modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp)) {
                                    Text(p.name, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                }
                                HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                            }
                        } else {
                            val host = state.profiles.firstOrNull { it.id == targetPickerHostId }
                            Text(
                                host?.name ?: targetPickerHostId,
                                style = MetadataTextStyle,
                                modifier = Modifier.padding(bottom = 4.dp)
                            )
                            val list = state.workspacesByProfile[targetPickerHostId].orEmpty()
                            // 新建工作区入口放最上面、带强调色：在主机目录上登记新工作区（POST /api/v1/workspaces）
                            QuietButton(
                                modifier = Modifier.fillMaxWidth().heightIn(min = 40.dp),
                                onClick = {
                                    newWsError = null
                                    newWsPath = ""
                                    newWsDialogOpen = true
                                }
                            ) {
                                Text("＋ 新建工作区（输入主机目录）…", color = InteractionAccent, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            }
                            HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                            if (list.isEmpty()) {
                                QuietButton(
                                    modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp),
                                    onClick = {
                                        state.setNewTarget(targetPickerHostId, "")
                                        targetPickerOpen = false
                                    }
                                ) {
                                    Text("（无工作区，使用默认目录）")
                                }
                            }
                            for (w in list) {
                                QuietButton(
                                    modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp),
                                    onClick = {
                                        state.setNewTarget(targetPickerHostId, w.id)
                                        targetPickerOpen = false
                                    }
                                ) {
                                    Text(w.name, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                }
                                HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                            }
                        }
                    }
                },
                confirmButton = {
                    if (targetPickerHostId.isEmpty()) {
                        QuietButton(onClick = { targetPickerOpen = false }, accent = true) { Text("取消") }
                    } else {
                        QuietButton(onClick = { targetPickerHostId = "" }, accent = true) { Text("返回") }
                    }
                }
            )
        }
        } // if (!filtersCollapsed) 结束（新建到指示器/已归档入口区块）

        // 操作行：新会话（主按钮）/ 速记灯泡 / 刷新（弱化小图标）
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            PrimaryButton(
                onClick = {
                    state.screen = Screen.Main
                    createSessionAtTarget(state, scope) { state.sidebarError = it }
                },
                modifier = Modifier.weight(1f).heightIn(min = 36.dp)
            ) {
                Icon(Icons.Default.Add, contentDescription = null, modifier = Modifier.size(16.dp))
                Spacer(Modifier.width(4.dp))
                Text("新会话")
            }
            QuietButton(
                onClick = { onIdeaPopupOpenChange(true) },
                modifier = Modifier.size(36.dp).testTag("idea-capture-open"),
                contentPadding = PaddingValues(8.dp)
            ) {
                Icon(Icons.Default.Star, contentDescription = "速记创意", tint = TextSecondary, modifier = Modifier.size(16.dp))
            }
            QuietButton(
                onClick = { scope.launch { loadSidebar(state, manual = true) } },
                modifier = Modifier.size(36.dp).testTag("sidebar-refresh"),
                contentPadding = PaddingValues(8.dp)
            ) {
                Icon(Icons.Default.Refresh, contentDescription = "刷新", tint = TextSecondary, modifier = Modifier.size(16.dp))
            }
        }
        // 功能区内容（四导航行）：折叠时整组收起，展开态维持现状
        AnimatedVisibility(
            visible = !filtersCollapsed,
            enter = expandVertically(tween(160)) + fadeIn(tween(160)),
            exit = shrinkVertically(tween(160)) + fadeOut(tween(160))
        ) {
        Column(Modifier.fillMaxWidth()) {
        SidebarNavigationRow(
            label = "计划区",
            selected = state.screen == Screen.Plans,
            icon = Icons.Default.PlayArrow,
            metadata = state.plans.parkedCount.takeIf { it > 0 }?.let(::badgeCount),
            onClick = { state.screen = Screen.Plans }
        )
        SidebarNavigationRow(
            label = "创意箱",
            selected = state.screen == Screen.Ideas,
            icon = Icons.Default.Star,
            metadata = state.ideas.items.count { it.status == "inbox" }.takeIf { it > 0 }?.let(::badgeCount),
            onClick = { state.screen = Screen.Ideas }
        )
        SidebarNavigationRow(
            label = "Owner Inbox",
            selected = state.screen == Screen.Inbox,
            icon = Icons.Default.Email,
            metadata = state.ownerInbox.items.size.takeIf { it > 0 }?.let(::badgeCount),
            onClick = { state.screen = Screen.Inbox }
        )
        // 调度任务常驻区：跨主机 __agent_dispatch__ 会话入口；有运行中会话时显示圆点+计数；点击即筛选主列表只看调度会话
        val dispatchSelected = state.screen == Screen.Main && workspaceFilter?.second == AGENT_DISPATCH_WORKSPACE_ID
        val dispatchSessions = state.sessions.filter(::isDispatchSession)
        val dispatchBusy = dispatchBusyCount(state.sessions)
        SidebarNavigationRow(
            label = AGENT_DISPATCH_WORKSPACE_NAME,
            selected = dispatchSelected,
            icon = Icons.Default.PlayArrow,
            metadata = badgeCount(dispatchSessions.size),
            runningCount = dispatchBusy,
            onClick = {
                    state.screen = Screen.Main
                    // 再次点击恢复「全部工作区」；选中时清空主机过滤以保持跨主机语义
                    workspaceFilter = dispatchFilterAfterClick(if (dispatchSelected) workspaceFilter else null)
                    hostFilter = ""
            }
        )
        }
        }
        if (ideaPopupOpen) {
            IdeaCapturePopup(ideas = state.ideas, scope = scope, onDismiss = { onIdeaPopupOpenChange(false) })
        }
        val selectedHost = state.profiles.firstOrNull { it.id == hostFilter }
        // 搜索范围开关：默认仅标题；勾选后标题+消息内容一起搜（切换即重搜，见上方 LaunchedEffect）
        AnimatedVisibility(
            visible = !filtersCollapsed,
            enter = expandVertically(tween(160)) + fadeIn(tween(160)),
            exit = shrinkVertically(tween(160)) + fadeOut(tween(160))
        ) {
        Column(Modifier.fillMaxWidth()) {
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
            horizontalArrangement = Arrangement.spacedBy(4.dp)
        ) {
            for (filter in SessionStatusFilter.entries) {
                QuietButton(
                    onClick = { statusFilter = filter },
                    contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp),
                    modifier = Modifier.weight(1f).heightIn(min = 36.dp).clip(ShapeSm).glassRow(statusFilter == filter)
                ) {
                    Text(filter.label, maxLines = 1)
                }
            }
        }
        Row(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            Box(modifier = Modifier.weight(1f)) {
                QuietButton(onClick = { hostMenuOpen = true }, modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp)) {
                    Text(selectedHost?.name ?: "全部主机", maxLines = 1, overflow = TextOverflow.Ellipsis)
                }
                QuietMenu(expanded = hostMenuOpen, onDismissRequest = { hostMenuOpen = false }) {
                    QuietMenuItem(text = { Text("全部主机") }, onClick = { hostFilter = ""; hostMenuOpen = false })
                    for (profile in state.profiles) {
                        QuietMenuItem(
                            text = { Text(profile.name, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                            onClick = {
                                hostFilter = profile.id
                                // 级联：普通工作区切主机后清空冲突过滤；跨主机调度入口保持选中。
                                val wf = workspaceFilter
                                if (wf != null && wf.second != AGENT_DISPATCH_WORKSPACE_ID && wf.first != profile.id) {
                                    workspaceFilter = null
                                }
                                hostMenuOpen = false
                            }
                        )
                    }
                }
            }
            Box(modifier = Modifier.weight(1f)) {
                QuietButton(
                    onClick = { wsFilterMenuOpen = true },
                    modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp).clip(ShapeSm)
                        .glassRow(state.screen == Screen.Main && workspaceFilter != null)
                ) {
                    Text(
                        workspaceFilterLabel(state, workspaceFilter) ?: "全部工作区",
                        color = if (state.screen == Screen.Main && workspaceFilter != null) TextPrimary else TextSecondary,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
                QuietMenu(expanded = wsFilterMenuOpen, onDismissRequest = { wsFilterMenuOpen = false }) {
                    QuietMenuItem(
                        text = { Text("全部工作区") },
                        onClick = { workspaceFilter = null; wsFilterMenuOpen = false }
                    )
                    // 调度任务固定第一且跨主机汇总；其余工作区保留原主机归属。
                    val wsEntries = workspaceFilterEntries(
                        state.profiles,
                        state.workspacesByProfile,
                        selectedHost?.id.orEmpty()
                    )
                    for (entry in wsEntries) {
                        val isDispatch = entry.second == AGENT_DISPATCH_WORKSPACE_ID
                        val profile = state.profiles.firstOrNull { it.id == entry.first }
                        val workspace = if (isDispatch) agentDispatchWorkspace else
                            state.workspacesByProfile[entry.first]?.firstOrNull { it.id == entry.second }
                        if (workspace != null) {
                            QuietMenuItem(
                                text = {
                                    Text(
                                        if (isDispatch || selectedHost != null) workspace.name
                                        else "${profile?.name ?: entry.first} / ${workspace.name}",
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis
                                    )
                                },
                                onClick = { workspaceFilter = entry; wsFilterMenuOpen = false }
                            )
                        }
                    }
                }
            }
        }
        }
        } // AnimatedVisibility 结束（搜索范围/状态筛选/主机·工作区筛选）
        Spacer(Modifier.height(8.dp))

        state.sidebarError?.let {
            Row(
                modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                StatusDot(StatusDanger)
                Text(it, style = MaterialTheme.typography.bodySmall, color = TextSecondary)
            }
        }
        if ((state.sessionsLoading && state.sessions.isEmpty()) || searching) {
            Row(
                Modifier.fillMaxWidth().padding(12.dp),
                horizontalArrangement = Arrangement.Center,
                verticalAlignment = Alignment.CenterVertically
            ) {
                CircularProgressIndicator(modifier = Modifier.size(20.dp), strokeWidth = 2.dp)
                if (searching) {
                    Spacer(Modifier.width(8.dp))
                    Text("搜索中…", style = MetadataTextStyle)
                }
            }
        }

        // 全部主机统一列表；主机/工作区过滤只影响展示，新会话落点由顶部「新建到」指示器决定。
        val source = hideNativeDispatchDuplicates(
            if (searchQuery.trim().isNotEmpty()) searchResults else state.sessions,
            state.sessions
        )
        val wf = workspaceFilter
        val displayed = source.filter { session ->
            matchesStatus(session, statusFilter) &&
                (selectedHost == null || session.profileId == selectedHost.id) &&
                matchesWorkspaceFilter(session, wf)
        }.sortedWith(sessionOrder)
        Row(
            modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp).padding(horizontal = 16.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text("Runs", style = MaterialTheme.typography.labelLarge, color = TextSecondary, modifier = Modifier.weight(1f))
            Text("${displayed.size}", style = NumericTextStyle)
        }
        LazyColumn(modifier = Modifier.fillMaxSize()) {
            items(displayed, key = { it.consoleKey }) { s ->
                val selected = s.id == state.activeSessionId && s.profileId == state.activeProfileId
                // FIX-SIDEBAR-ISOLATION：该主机数据过期（拉取失败/退避中）→ 行变暗，busy 降级为静态灰点，
                // 不再显示"运行中"呼吸绿点（旧数据里的 busy 不可信），并标注「离线 · 数据截至 HH:mm」
                val hostSnapshot = state.hostSnapshots[s.profileId]
                val hostStale = hostSnapshot?.isStale == true
                val status = when {
                    hostStale -> "离线"
                    s.pendingInteraction != "none" -> "等待处理"
                    s.busy -> "运行中"
                    else -> "空闲"
                }
                val staleAt = if (hostStale && hostSnapshot != null && hostSnapshot.fetchedAtMs > 0) fmtHm(hostSnapshot.fetchedAtMs) else null
                // 右键菜单：复制标题/会话 ID（唯一性标志，跨主机定位用）；归档（所有主机）；删除（仅 bridge 主机，软删除可在「已归档」对话框恢复）
                val isBridgeHost = (state.serverTypes[s.profileId] ?: s.serverType ?: "kimi") != "kimi"
                val clipboard = LocalClipboardManager.current
                Column(modifier = Modifier.animateItem(fadeInSpec = null, fadeOutSpec = null)) {
                ContextMenuArea(items = {
                    buildList {
                        add(ContextMenuItem("复制标题") { clipboard.setText(AnnotatedString(s.title)) })
                        add(ContextMenuItem("复制会话 ID") { clipboard.setText(AnnotatedString(s.id)) })
                        add(ContextMenuItem("复制「标题 | id前8位」") { clipboard.setText(AnnotatedString(titleIdCopy(s.title, s.id))) })
                        add(ContextMenuItem("归档") {
                            runSessionAction(state, scope, s.profileId, s.id, "归档失败",
                                onSuccess = { exitIfCurrent(state, s) }) {
                                Api.archiveSession(state.server(it), state.token(it), s.id)
                            }
                        })
                        if (isBridgeHost) {
                            add(ContextMenuItem("删除…") { confirmDelete = s })
                        }
                    }
                }) {
                    val rowHover = remember { MutableInteractionSource() }
                    val rowHovered by rowHover.collectIsHoveredAsState()
                    val rowFocused by rowHover.collectIsFocusedAsState()
                    Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .alpha(if (hostStale) 0.65f else 1f)
                        .glassRow(selected, hovered = rowHovered, focused = rowFocused)
                        .hoverable(rowHover)
                        .clickable(interactionSource = rowHover, indication = null) {
                            state.screen = Screen.Main
                            openSession(state, s)
                        }
                        .padding(horizontal = 16.dp, vertical = 8.dp),
                    verticalArrangement = Arrangement.spacedBy(4.dp)
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(
                            s.title,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            style = MaterialTheme.typography.labelLarge,
                            color = TextSecondary,
                            modifier = Modifier.weight(1f)
                        )
                        Spacer(Modifier.width(8.dp))
                        RunStatus(
                            status,
                            color = when {
                                hostStale -> TextTertiary
                                s.pendingInteraction != "none" -> StatusWarning
                                s.busy -> StatusSuccess
                                else -> TextTertiary
                            },
                            breathing = !hostStale && s.busy && s.pendingInteraction == "none",
                            // 等待处理用空心点，与运行中（实心呼吸）/空闲（实心灰）在符号上区分，不只靠颜色
                            hollow = s.pendingInteraction != "none"
                        )
                    }
                    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                        Text(
                        buildList {
                            add(s.profileName.ifEmpty { "未命名主机" })
                            if (s.workspaceName.isNotEmpty()) add(s.workspaceName)
                            if (hostStale) add(if (staleAt != null) "离线 · 数据截至 $staleAt" else "离线")
                        }.joinToString(" · "),
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        style = MetadataTextStyle
                        )
                        if (s.updatedAt.isNotEmpty()) {
                            Text(s.updatedAt.take(16).replace('T', ' '), style = NumericTextStyle)
                        }
                    }
                    if (s.lastPrompt.isNotEmpty()) {
                        Text(
                            s.lastPrompt,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            style = MetadataTextStyle
                        )
                    }
                }
                }
                HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                }
            }
            // 已归档折叠区：默认收起，仅在有归档会话时显示；展开后列出各主机归档会话，可恢复
            if (state.archivedSessions.isNotEmpty()) {
                item(key = "archived-header") {
                    Row(
                        modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp)
                            .clickable(interactionSource = remember { MutableInteractionSource() }, indication = null) {
                                archivedExpanded = !archivedExpanded
                                Prefs.setArchivedExpanded(archivedExpanded)
                            }
                            .padding(horizontal = 16.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(8.dp)
                    ) {
                        CollapseChevron(expanded = archivedExpanded)
                        Text("已归档", style = MaterialTheme.typography.labelLarge, color = TextSecondary, modifier = Modifier.weight(1f))
                        Text("${state.archivedSessions.size}", style = NumericTextStyle)
                    }
                    HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                }
                if (archivedExpanded) {
                    items(state.archivedSessions, key = { "archived-${it.consoleKey}" }) { s ->
                        ArchivedSessionRow(state, scope, s) { loadSidebar(state) }
                        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                    }
                }
            }
        }
        if (newWsDialogOpen) {
            val host = state.profiles.firstOrNull { it.id == targetPickerHostId } ?: state.newTargetProfile()
            AlertDialog(
                modifier = Modifier.dialogShadow(),
                shape = ShapeXl,
                containerColor = SurfaceOverlay,
                tonalElevation = 0.dp,
                onDismissRequest = { if (!newWsBusy) newWsDialogOpen = false },
                title = { Text("新建工作区 · ${host?.name ?: ""}") },
                text = {
                    Column {
                        Text(
                            "输入主机上的目录绝对路径（如 /Users/cherrot/cotyk）。目录须已存在；登记后即可在「新建到」里选它，之后在该目录新建的会话自动归入。",
                            fontSize = 12.sp, color = TextSecondary,
                            modifier = Modifier.padding(bottom = 8.dp)
                        )
                        BasicTextField(
                            value = newWsPath,
                            onValueChange = { newWsPath = it; newWsError = null },
                            singleLine = true,
                            textStyle = MaterialTheme.typography.labelLarge.copy(color = TextPrimary),
                            cursorBrush = SolidColor(InteractionAccent),
                            modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp)
                                .background(SurfaceRaised, ShapeMd)
                                .border(1.dp, BorderDefault, ShapeMd),
                            decorationBox = { inner ->
                                Box(Modifier.padding(horizontal = 12.dp, vertical = 8.dp)) {
                                    if (newWsPath.isEmpty()) Text("/abs/path/to/project", style = MetadataTextStyle)
                                    inner()
                                }
                            }
                        )
                        newWsError?.let {
                            Text(it, color = StatusDanger, fontSize = 12.sp, modifier = Modifier.padding(top = 6.dp))
                        }
                    }
                },
                confirmButton = {
                    QuietButton(accent = true, onClick = {
                        val h = host ?: return@QuietButton
                        val path = newWsPath.trim()
                        if (path.isEmpty() || !path.startsWith("/")) {
                            newWsError = "请输入绝对路径（以 / 开头）"
                            return@QuietButton
                        }
                        newWsBusy = true
                        scope.launch {
                            try {
                                val hServer = state.server(h)
                                val hToken = state.token(h)
                                val ws = withContext(Dispatchers.IO) { Api.createWorkspace(hServer, hToken, path) }
                                val old = state.workspacesByProfile[h.id].orEmpty()
                                if (old.none { it.id == ws.id }) state.workspacesByProfile[h.id] = old + ws
                                state.setNewTarget(h.id, ws.id)
                                newWsDialogOpen = false
                            } catch (e: ApiException) {
                                newWsError = e.message ?: "登记失败"
                            } catch (e: Exception) {
                                newWsError = e.message ?: "登记失败"
                            } finally {
                                newWsBusy = false
                            }
                        }
                    }) { Text(if (newWsBusy) "登记中…" else "确定") }
                },
                dismissButton = {
                    QuietButton(onClick = { if (!newWsBusy) newWsDialogOpen = false }) { Text("取消") }
                }
            )
        }
        if (archiveManagerOpen) {
            ArchiveManagerDialog(state, scope, onDismiss = { archiveManagerOpen = false })
        }
        confirmDelete?.let { target ->
            AlertDialog(
                modifier = Modifier.dialogShadow(),
                shape = ShapeXl,
                containerColor = SurfaceOverlay,
                tonalElevation = 0.dp,
                onDismissRequest = { confirmDelete = null },
                title = { Text("删除会话") },
                text = {
                    Text("确定要删除「${target.title}」吗？\n\n会话将从会话列表移除，但聊天记录不会丢失，之后可在「已归档」对话框的「已删除」区块中恢复。")
                },
                confirmButton = {
                    QuietButton(onClick = {
                        confirmDelete = null
                        runSessionAction(state, scope, target.profileId, target.id, "删除失败",
                            onSuccess = { exitIfCurrent(state, target) }) {
                            Api.deleteSession(state.server(it), state.token(it), target.id)
                        }
                    }) {
                        Text("删除", color = TextSecondary)
                    }
                },
                dismissButton = {
                    QuietButton(onClick = { confirmDelete = null }, accent = true) { Text("取消") }
                }
            )
        }
    }
}

/** cotyk:// 深链配对确认（App 级）：显示短码与目标 realm/主机数，确认后走 enroll 流程；
 *  消费即清（pendingPairingDeepLink=null）防重复触发；设置面板打开时确认后自动填入短码。 */
@Composable
private fun PairingDeepLinkDialog(state: AppState) {
    val link = state.pendingPairingDeepLink ?: return
    val parsed = remember(link) { PairingEnrollment.parseDeepLink(link) }
    if (parsed == null) {
        // 非配对深链（或格式无法解析）：直接丢弃，不打扰当前界面
        LaunchedEffect(link) {
            AppLog.log("DEEPLINK", "深链无法解析为配对码，丢弃：$link")
            if (state.pendingPairingDeepLink == link) state.pendingPairingDeepLink = null
        }
        return
    }
    var enrolling by remember(link) { mutableStateOf(false) }
    var enrollError by remember(link) { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    AlertDialog(
        modifier = Modifier.dialogShadow().testTag("pairing-deeplink-dialog"),
        shape = ShapeXl,
        containerColor = SurfaceOverlay,
        tonalElevation = 0.dp,
        onDismissRequest = { if (!enrolling) state.pendingPairingDeepLink = null },
        title = { Text("设备配对请求") },
        text = {
            Column {
                Text("收到配对深链，确认后完成设备入网：自动写入主机档案、账本与 realm 配置。", fontSize = 13.sp, color = TextSecondary)
                Spacer(Modifier.height(8.dp))
                Text("配对码：${parsed.code}", fontSize = 15.sp, fontWeight = FontWeight.SemiBold, color = TextPrimary, modifier = Modifier.testTag("pairing-deeplink-code"))
                if (parsed.realmId.isNotEmpty()) {
                    Text("目标 realm：${parsed.realmId}", fontSize = 12.sp, color = TextSecondary)
                }
                if (parsed.hostCount > 0) {
                    Text("可见主机：${parsed.hostCount} 台", fontSize = 12.sp, color = TextSecondary)
                }
                if (parsed.serverBaseUrl.isNotEmpty()) {
                    Text("服务端：${parsed.serverBaseUrl}", fontSize = 12.sp, color = TextSecondary, maxLines = 1, overflow = TextOverflow.Ellipsis)
                }
                enrollError?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, fontSize = 12.sp, color = StatusDanger, modifier = Modifier.testTag("pairing-deeplink-error"))
                }
            }
        },
        confirmButton = {
            Button(
                enabled = !enrolling,
                onClick = {
                    enrolling = true
                    enrollError = null
                    scope.launch {
                        try {
                            val ledgerBase = PairingEnrollment.deriveLedgerBase(parsed.serverBaseUrl, Prefs.inboxUrl())
                            val summary = kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
                                PairingEnrollment.enroll(ledgerBase, parsed.code)
                            }
                            AppLog.log("ENROLL", "深链入网完成 realm=${summary.realmId} hosts=${summary.hostsWritten}")
                            state.reloadPrefs()
                            state.consumeProfileConvergeReport()
                            state.refreshVisibleHosts()
                            state.pendingPairingDeepLink = null
                        } catch (e: Exception) {
                            AppLog.error("ENROLL", "深链设备入网失败", e)
                            enrollError = e.message ?: e.javaClass.simpleName
                        } finally {
                            enrolling = false
                        }
                    }
                },
                modifier = Modifier.testTag("pairing-deeplink-confirm")
            ) { Text(if (enrolling) "入网中…" else "确认配对") }
        },
        dismissButton = {
            QuietButton(enabled = !enrolling, onClick = { state.pendingPairingDeepLink = null }) { Text("取消") }
        }
    )
}

/** 拉取单台主机的已归档（archived=true）或已删除（false）列表；失败返回错误信息，列表置空 */
private suspend fun fetchArchiveManagerList(
    profile: HostProfile,
    serverType: String,
    archived: Boolean
): Pair<List<SessionItem>, String?> {
    return try {
        // 凭据在调用方（UI 线程）取好再下单：本函数整段在 IO 上跑，不碰 Compose 状态
        val server = Prefs.serverUrl(profile)
        val token = Prefs.token(profile)
        val list = withContext(Dispatchers.IO) {
            if (archived) Api.listArchivedSessions(server, token)
            else Api.listDeletedSessions(server, token)
        }
        list.map {
            it.copy(
                profileId = profile.id,
                profileName = profile.name,
                serverType = serverType
            )
        } to null
    } catch (e: CancellationException) {
        throw e
    } catch (e: Exception) {
        AppLog.error("ARCHIVE-MGR", "主机 ${profile.name} 拉取${if (archived) "已归档" else "已删除"}列表失败", e)
        emptyList<SessionItem>() to (e.message ?: "拉取失败")
    }
}

/**
 * 已归档/已删除管理对话框：两个区块列出各主机的已归档会话（所有主机）与已删除会话（仅 bridge 主机），
 * bridge 主机的条目带「恢复」按钮（restoreSession → 回主列表）；官方 kimi 主机无恢复端点，仅展示。
 */
@Composable
private fun ArchiveManagerDialog(state: AppState, scope: kotlinx.coroutines.CoroutineScope, onDismiss: () -> Unit) {
    var archived by remember { mutableStateOf<List<SessionItem>?>(null) }
    var deleted by remember { mutableStateOf<List<SessionItem>?>(null) }
    var hasBridgeHost by remember { mutableStateOf(false) }
    var loadError by remember { mutableStateOf<String?>(null) }
    var loading by remember { mutableStateOf(true) }
    var busyKey by remember { mutableStateOf<String?>(null) }

    suspend fun reload() {
        loading = true
        loadError = null
        try {
            val profiles = state.profiles.toList()
            val knownTypes = state.serverTypes.toMap()
            val errors = mutableListOf<String>()
            val (archResults, delResults) = coroutineScope {
                val archJobs = profiles.map { p ->
                    async(Dispatchers.IO.limitedParallelism(3)) { fetchArchiveManagerList(p, knownTypes[p.id] ?: "kimi", archived = true) }
                }
                val delJobs = profiles.filter { (knownTypes[it.id] ?: "kimi") != "kimi" }.map { p ->
                    async(Dispatchers.IO.limitedParallelism(3)) { fetchArchiveManagerList(p, knownTypes[p.id] ?: "kimi", archived = false) }
                }
                archJobs.awaitAll() to delJobs.awaitAll()
            }
            archived = archResults.flatMap { it.first }.sortedWith(sessionOrder)
            deleted = delResults.flatMap { it.first }.sortedWith(sessionOrder)
            hasBridgeHost = profiles.any { (knownTypes[it.id] ?: "kimi") != "kimi" }
            (archResults + delResults).forEach { (_, err) -> err?.let(errors::add) }
            if (errors.isNotEmpty()) loadError = errors.distinct().joinToString("；")
        } catch (e: CancellationException) {
            throw e
        } catch (e: Throwable) {
            AppLog.error("ARCHIVE-MGR", "拉取已归档/已删除列表失败", e)
            loadError = e.message ?: "拉取失败"
        } finally {
            loading = false
        }
    }

    LaunchedEffect(state.profiles) { reload() }

    AlertDialog(
        modifier = Modifier.dialogShadow(),
        shape = ShapeXl,
        containerColor = SurfaceOverlay,
        tonalElevation = 0.dp,
        onDismissRequest = onDismiss,
        title = { Text("已归档 / 已删除会话") },
        text = {
            Column(
                modifier = Modifier.heightIn(max = dialogTextMaxHeight()).verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(4.dp)
            ) {
                if (loading) {
                    Row(
                        Modifier.fillMaxWidth().padding(vertical = 8.dp),
                        horizontalArrangement = Arrangement.Center,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        CircularProgressIndicator(modifier = Modifier.size(18.dp), strokeWidth = 2.dp)
                        Spacer(Modifier.width(8.dp))
                        Text("加载中…", style = MetadataTextStyle)
                    }
                }
                loadError?.let {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        StatusDot(StatusDanger)
                        Text(it, style = MaterialTheme.typography.bodySmall, color = TextSecondary)
                    }
                }
                Text("已归档", style = MaterialTheme.typography.titleSmall)
                val archList = archived.orEmpty()
                if (!loading && archList.isEmpty()) {
                    Text("（无）", style = MetadataTextStyle)
                }
                for (a in archList) {
                    ArchiveManagerRow(
                        s = a,
                        canRestore = a.serverType != null && a.serverType != "kimi",
                        busy = busyKey == a.consoleKey,
                        onRestore = {
                            busyKey = a.consoleKey
                            runSessionAction(state, scope, a.profileId, a.id, "恢复失败",
                                onSuccess = { scope.launch { reload() } }) {
                                Api.restoreSession(state.server(it), state.token(it), a.id)
                            }
                        }
                    )
                }
                if (hasBridgeHost) {
                    Spacer(Modifier.height(6.dp))
                    Text("已删除", style = MaterialTheme.typography.titleSmall)
                    val delList = deleted.orEmpty()
                    if (!loading && delList.isEmpty()) {
                        Text("（无）", style = MetadataTextStyle)
                    }
                    for (d in delList) {
                        ArchiveManagerRow(
                            s = d,
                            canRestore = true,
                            busy = busyKey == d.consoleKey,
                            onRestore = {
                                busyKey = d.consoleKey
                                runSessionAction(state, scope, d.profileId, d.id, "恢复失败",
                                    onSuccess = { scope.launch { reload() } }) {
                                    Api.restoreSession(state.server(it), state.token(it), d.id)
                                }
                            }
                        )
                    }
                }
            }
        },
        confirmButton = {
            QuietButton(onClick = onDismiss, accent = true) { Text("关闭") }
        },
        dismissButton = {
            QuietButton(onClick = { scope.launch { reload() } }, accent = true) { Text("刷新") }
        }
    )
}

/** 侧边栏「已归档」折叠区的单条会话：标题 + 主机名；bridge 主机点击/右键恢复，官方主机仅展示（服务端不支持恢复） */
@Composable
private fun ArchivedSessionRow(state: AppState, scope: kotlinx.coroutines.CoroutineScope, s: SessionItem, reload: suspend () -> Unit) {
    val isBridgeHost = (state.serverTypes[s.profileId] ?: s.serverType ?: "kimi") != "kimi"
    val clipboard = LocalClipboardManager.current
    Column {
        ContextMenuArea(items = {
            buildList {
                add(ContextMenuItem("复制标题") { clipboard.setText(AnnotatedString(s.title)) })
                add(ContextMenuItem("复制会话 ID") { clipboard.setText(AnnotatedString(s.id)) })
                add(ContextMenuItem("复制「标题 | id前8位」") { clipboard.setText(AnnotatedString(titleIdCopy(s.title, s.id))) })
                if (isBridgeHost) {
                    add(ContextMenuItem("恢复") {
                        runSessionAction(state, scope, s.profileId, s.id, "恢复失败",
                            onSuccess = { scope.launch { reload(); openSession(state, s) } }) {
                            Api.restoreSession(state.server(it), state.token(it), s.id)
                        }
                    })
                }
            }
        }) {
            val rowHover = remember { MutableInteractionSource() }
            val rowHovered by rowHover.collectIsHoveredAsState()
            val rowFocused by rowHover.collectIsFocusedAsState()
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .glassRow(selected = false, hovered = rowHovered, focused = rowFocused)
                    .hoverable(rowHover)
                    .clickable(interactionSource = rowHover, indication = null, enabled = isBridgeHost) {
                        runSessionAction(state, scope, s.profileId, s.id, "恢复失败",
                            onSuccess = { scope.launch { reload(); openSession(state, s) } }) {
                            Api.restoreSession(state.server(it), state.token(it), s.id)
                        }
                    }
                    .padding(horizontal = 16.dp, vertical = 8.dp),
                verticalArrangement = Arrangement.spacedBy(4.dp)
            ) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        s.title,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        style = MaterialTheme.typography.labelLarge,
                        color = TextTertiary,
                        modifier = Modifier.weight(1f)
                    )
                    Spacer(Modifier.width(8.dp))
                    RunStatus("已归档", color = TextTertiary)
                }
                Text(
                    buildList {
                        add(s.profileName.ifEmpty { "未命名主机" })
                        if (s.workspaceName.isNotEmpty()) add(s.workspaceName)
                        if (!isBridgeHost) add("官方服务端暂不支持恢复")
                    }.joinToString(" · "),
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    style = MetadataTextStyle
                )
            }
        }
    }
}

/** 已归档/已删除对话框的单条会话：标题 + 主机名；bridge 主机带「恢复」按钮，官方主机给不可恢复说明 */
@Composable
private fun ArchiveManagerRow(s: SessionItem, canRestore: Boolean, busy: Boolean, onRestore: () -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                s.title,
                style = MaterialTheme.typography.labelLarge,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                color = TextPrimary
            )
            Text(
                s.profileName.ifEmpty { "未命名主机" },
                style = MetadataTextStyle
            )
        }
        if (canRestore) {
            QuietButton(onClick = onRestore, enabled = !busy, accent = true) {
                Text(if (busy) "恢复中…" else "恢复")
            }
        } else {
            Text(
                "官方服务端暂不支持恢复",
                style = MetadataTextStyle
            )
        }
    }
    HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
}

@Composable
private fun ChatPane(state: AppState, scope: kotlinx.coroutines.CoroutineScope, modifier: Modifier) {
    val sessionId = state.activeSessionId
    val profileId = state.activeProfileId
    val sessionKey = "$profileId:$sessionId"
    val providerEventLimiters = remember { mutableMapOf<String, ProviderEventRateLimiter>() }
    // 会话级子代理状态：切换会话先激活目标 sessionKey，旧 WS 的迟到回调因 key 不匹配被丢弃（防串台）；
    // 面板选中态按 sessionKey 记忆，切会话自动关闭面板
    state.subagents.activate(sessionKey)
    var selectedSubagent by remember(sessionKey) { mutableStateOf<SubagentRun?>(null) }
    LaunchedEffect(state.activeSessionId) { state.resetSessionCapabilities() }
    val selectedAgentId = selectedSubagent?.agentId
    val selectedRun = selectedSubagent?.let { sel -> state.subagents.runs.firstOrNull { it.agentId == sel.agentId } ?: sel }
    // 输入框草稿按主机 + 会话隔离（state.drafts 持久于重组，切走再切回时恢复）
    // 顶部常驻子代理摘要条：点击展开卡片列表并滚动定位到消息流底部子代理 section
    var subagentSectionExpanded by remember(sessionKey) { mutableStateOf(false) }
    var subagentLocateNonce by remember(sessionKey) { mutableStateOf(0) }
    var input by remember(sessionKey) { mutableStateOf(state.drafts[sessionKey] ?: "") }
    // 待发图片与上传中标记（切会话不保留；输入框文本则按会话保留在 state.drafts）
    var pendingImage by remember { mutableStateOf<PendingImage?>(null) }
    var imageUploading by remember { mutableStateOf(false) }
    // 运行方式漂移确认（bridge-mode-truth）：非 null 时弹确认框，内容含本次待发送文本/图片
    var runDriftConfirm by remember(sessionKey) { mutableStateOf<RunDriftConfirm?>(null) }
    // 恢复 LazyColumn 虚拟化（2762a3f 曾弃用）：稳定 key + contentType 下组合项只在视口附近创建，
    // 轮询/流式更新只重组可见项，不再全量 250 条重组（卡顿根因）；丢项根因见下方列表注释
    val listState = rememberLazyListState()
    // 对话内搜索定位（同一对话内快速找回之前的命令/回复；FIX-INCHAT-SEARCH）
    var showSearch by remember(sessionKey) { mutableStateOf(false) }
    var searchQuery by remember(sessionKey) { mutableStateOf("") }
    var searchMatchIdx by remember(sessionKey) { mutableStateOf(-1) }
    val searchMatches = remember(state.messages, searchQuery) {
        val q = searchQuery.trim()
        if (q.isEmpty()) emptyList()
        else state.messages.mapIndexedNotNull { i, m -> if (m.text.contains(q, true)) i else null }
    }

    // 切换会话：加载历史 + 服务端排队列表 + 建立 WS 订阅
    // 注意：不清 pendingEchoes（按 sessionId 隔离，切走再切回时本端未确认回显仍在）
    LaunchedEffect(sessionKey) {
        if (sessionId.isEmpty()) return@LaunchedEffect
        val profile = state.activeProfile() ?: return@LaunchedEffect
        val server = state.server(profile)
        val token = state.token(profile)
        state.stopWs()
        state.turnFailure = null
        state.messages.clear()
        state.frames.clear()
        state.pendingApprovals.clear()
        state.pendingQuestions.clear()
        state.recomputePendingAttention()
        state.chatError = null
        state.contextTokens = -1
        state.maxContextTokens = -1
        state.resetSessionCapabilities()
        state.compacting = false
        state.compactOperationId = null
        state.busy = state.activeSession()?.busy ?: false
        state.resetOlderHistory()
        state.steerUnsupportedByBackend = false
        state.historyLoading = true

        // WS 先行建立订阅：只依赖 server/token/sessionId，与历史数据无关——
        // 提前后 busy/流式帧/上下文快照立即生效，不必等历史拉完
        var wsOpenedOnce = false
        val ws = WsClient(server, token, sessionId, object : WsClient.Listener {
            override fun onOpen() {
                state.wsConnected = true
                // 重连后对齐一次历史 + 侧边栏（首次连接前刚加载过，跳过）；回显由 reconcileHistory 保留
                if (wsOpenedOnce) {
                    state.requestSidebarRefresh()
                    scope.launch {
                        refreshHistory(state, sessionId)
                    }
                }
                wsOpenedOnce = true
            }
            override fun onClosed() { state.wsConnected = false }
            override fun onAuthError() { state.onAuthFailure("WebSocket 认证失败：Token 无效或已过期") }
            override fun onError(message: String) { state.chatError = message }
            override fun onWorkChanged(busy: Boolean) {
                val wasBusy = state.busy
                state.busy = busy
                // FIX-ACTIVE-SYSTEM：WS 实时 busy 也同步回侧栏该项，不等被慢主机拖住的整表刷新
                state.setSessionBusy(sessionId, busy)
                // busy=true 无条件戳侧栏：发送路径先行置忙时转换判据失效，
                // 徽章最长滞后一个空闲周期（owner 986d4df4 实证"一直空闲"）；
                // channel CONFLATED+2s 去抖，突发零成本
                if (busy || wasBusy != busy) state.requestSidebarRefresh()
                // busy 刚消失：立即做最后一次历史对齐（迟订阅收不到该 turn 的 turn.upsert，实测 v0.37.2）
                if (wasBusy && !busy) {
                    scope.launch {
                        refreshHistory(state, sessionId)
                    }
                }
            }
            override fun onPhase(kind: String, stream: String) {
                state.phase = kind
                // reset 快照/meta.merge 带来的实时阶段：据此立即亮"工作中"状态，打开忙会话不再死寂
                when (kind) {
                    "ended", "idle" -> { state.busy = false; state.setSessionBusy(sessionId, false) }
                    "" -> {}
                    else -> { state.busy = true; state.setSessionBusy(sessionId, true) }
                }
            }
            override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) {
                AppLog.log("WS", "frame.upsert kind=$kind role=$role len=${text.length}: ${text.take(80)}")
                // 幻影消息：系统注入的 user 帧不显示
                if (Api.isPhantomUserText(role, text)) return
                // FIX-USERFRAME-REFRESH：用户消息帧到达即触发历史调和——桌面端长回合期间
                // 无周期刷新，用户发的消息要等回合结束才渲染（"只能看到回复"的根因）；我的回复走
                // WS 帧实时上屏，两边渲染路径不一致造成观感丢消息。用户帧=发送已确认，调和安全
                if (role == "user") scope.launch { refreshHistory(state, sessionId) }
                val idx = state.frames.indexOfFirst { it.frameId == frameId }
                val f = StreamFrame(frameId, kind, role, text)
                if (idx >= 0) state.frames[idx] = f else state.frames.add(f)
            }
            override fun onToolFrame(turnId: String, frameId: String, name: String, toolState: String, summary: String) {
                AppLog.log("WS", "tool frame name=$name state=$toolState: ${summary.take(60)}")
                val idx = state.frames.indexOfFirst { it.frameId == frameId }
                val f = StreamFrame(frameId, "tool", "assistant", summary, name = name, state = toolState)
                if (idx >= 0) state.frames[idx] = f else state.frames.add(f)
            }
            override fun onFrameAppend(frameId: String, offset: Long, text: String) {
                val idx = state.frames.indexOfFirst { it.frameId == frameId } ?: return
                if (idx >= 0) {
                    val f = state.frames[idx]
                    if (f.kind == "tool") return // 工具帧摘要由 frame.upsert 整体更新
                    state.frames[idx] = f.copy(text = f.text + text)
                }
            }
            override fun onTurnState(turnState: String, error: String?) {
                if (state.activeSessionId != sessionId || state.activeProfileId != profileId) return
                when (turnState) {
                    "running" -> { state.busy = true; state.setSessionBusy(sessionId, true) }
                    "completed", "failed", "cancelled" -> {
                        state.busy = false
                        state.setSessionBusy(sessionId, false)
                        state.requestSidebarRefresh()
                        if (turnState == "failed") {
                            val summary = error?.takeIf { it.isNotBlank() } ?: "模型调用或轮次执行失败（服务端未返回详细原因）"
                            state.turnFailure = summary
                            state.chatError = summary
                        } else if (turnState == "completed") {
                            state.turnFailure = null
                        }
                        // turn 结束：重拉历史对齐（未确认回显保留），清空流式缓冲；同步回补当轮子代理终态
                        scope.launch {
                            val queue = refreshHistory(state, sessionId)
                            state.frames.clear()
                            if (queue != null && !state.lastReconcileChanged) {
                                runCatching { backfillSessionSubagents(state, sessionKey, profileId, sessionId, server, token) }
                            }
                        }
                    }
                }
            }
            override fun onTranscriptReset() { state.frames.clear() }
            override fun onSubagentEvent(event: SubagentStreamEvent) {
                // 双重校验：WS 所属会话仍是当前激活会话 + Store 内 sessionKey 匹配，慢回调不串台
                if (state.activeSessionId != sessionId || state.activeProfileId != profileId) return
                state.subagents.onEvent(sessionKey, event)
            }
            override fun onContextUsage(contextTokens: Long, maxContextTokens: Long) {
                if (contextTokens > 0) state.contextTokens = contextTokens
                if (maxContextTokens > 0) state.maxContextTokens = maxContextTokens
            }
            override fun onContextUsageEvent(usedTokens: Long?, maxTokens: Long?, isEstimate: Boolean) {
                if (state.activeSessionId != sessionId) return
                if (usedTokens != null && usedTokens > 0) state.contextTokens = usedTokens
                if (maxTokens != null && maxTokens > 0) state.maxContextTokens = maxTokens
            }
            override fun onOperationUpdated(op: JSONObject) {
                if (state.activeSessionId != sessionId) return
                scope.launch { handleCompactOperationUpdate(state, sessionId, op, scope) }
            }
            override fun onProviderEvent(event: JSONObject) {
                val eventSessionId = SessionCapabilities.sessionIdOf(event)
                if (eventSessionId.isNotEmpty() && eventSessionId != state.activeSessionId) return
                val limiterKey = eventSessionId.ifEmpty { sessionId }
                val limiter = providerEventLimiters.getOrPut(limiterKey) { ProviderEventRateLimiter() }
                if (!limiter.allow(System.currentTimeMillis())) return
                val eventName = event.optString("event", "unknown")
                val dataText = event.opt("data")?.toString()?.take(1500) ?: ""
                val text = if (dataText.isBlank()) "原生扩展事件 · $eventName"
                else "原生扩展事件 · $eventName\n$dataText"
                state.messages.add(ChatMessage("sys-native-" + System.nanoTime(), "assistant", text))
            }
            override fun onSessionStatus(sessionStatus: JSONObject) {
                if (state.activeSessionId != sessionId) return
                val p = sessionStatus.optJSONObject("payload") ?: sessionStatus
                val sid = p.optString("sessionId", "").ifEmpty {
                    p.optString("session_id", "").ifEmpty { sessionStatus.optString("sessionId", "") }
                }
                if (sid.isNotEmpty() && sid != sessionId) return
                val busyVal: Boolean? = when {
                    p.has("busy") && !p.isNull("busy") -> p.optBoolean("busy")
                    sessionStatus.has("busy") && !sessionStatus.isNull("busy") -> sessionStatus.optBoolean("busy")
                    else -> when ((if (p.has("status")) p else sessionStatus).optString("status", "")) {
                        "running", "externally_active" -> true
                        "idle" -> false
                        else -> null
                    }
                }
                if (busyVal != null) {
                    state.busy = busyVal
                    state.setSessionBusy(sessionId, busyVal)
                }
                val statusSessionId = SessionCapabilities.sessionIdOf(sessionStatus)
                if (statusSessionId.isEmpty() || statusSessionId == state.activeSessionId) {
                    SessionCapabilities.parse(sessionStatus)?.let { state.updateSessionCapabilities(it) }
                }
            }
            // WS 双协议推送的审批/问答事件（v2.7.0）：pending 立即出卡（去重后追加，5s 轮询
            // 随后全量覆盖，同一数据源模型天然一致）；ended 按 interaction_id 移除对应卡片
            override fun onInteraction(json: JSONObject) {
                val kind = json.optString("kind")
                if (kind != "approval" && kind != "question") return
                val id = json.optString("interaction_id")
                if (id.isEmpty()) return
                when (json.optString("status")) {
                    "pending" -> {
                        val (approval, question) = Api.parseInteraction(json)
                        if (approval != null && state.pendingApprovals.none { it.id == id }) {
                            state.pendingApprovals.add(approval)
                        }
                        if (question != null && state.pendingQuestions.none { it.id == id }) {
                            state.pendingQuestions.add(question)
                        }
                        if (approval != null || question != null) state.recomputePendingAttention()
                    }
                    "ended" -> {
                        val removed = state.pendingApprovals.removeAll { it.id == id } ||
                            state.pendingQuestions.removeAll { it.id == id }
                        if (removed) state.recomputePendingAttention()
                    }
                }
            }
        })
        state.wsClient = ws
        ws.start()

        // 互不依赖的会话数据并发拉取：此前 6 个请求串行排队（Tailscale 下累加 1-3s，期间界面只有 spinner）
        coroutineScope {
            val messagesDef = async(Dispatchers.IO) { runCatching { loadHistoryPage(state, sessionId, server, token) ?: Api.MessagesPage(emptyList(), false) } }
            val promptsDef = async(Dispatchers.IO) { runCatching { Api.listQueuedPrompts(server, token, sessionId) } }
            val profileDef = async(Dispatchers.IO) { runCatching { Api.getProfile(server, token, sessionId) } }
            // 子代理历史回补：与 WS 订阅、主历史并发拉取；切会话后内部校验丢弃慢回调
            launch {
                runCatching { backfillSessionSubagents(state, sessionKey, profileId, sessionId, server, token) }
                    .onFailure { AppLog.log("SUBAGENT", "历史回补跳过: ${it.message}") }
            }

            // 历史 + 队列：最先让用户看到消息列表
            try {
                val page = messagesDef.await().getOrElse { throw it }
                val prompts = promptsDef.await().getOrElse { Api.PromptQueue(emptyList(), null) }
                if (state.activeSessionId != sessionId || state.activeProfileId != profileId) return@coroutineScope // 拉取期间已切走
                state.historyHasMore = page.hasMore
                state.reconcileHistory(
                    page.messages.map { it.toChatMessage() },
                    sessionId,
                    prompts.queued,
                    prompts.active
                )
            } catch (e: ApiException) {
                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                else state.chatError = e.message
            } catch (e: Exception) {
                state.chatError = e.message
            } finally {
                state.historyLoading = false
            }

            // 会话模式档：本地持久化状态为准（v0.35.0 服务端 GET /profile 不回显，仅硬编码占位），
            // 本地无记录时用服务端回显（未来服务端版本可能返回真实值），仍无则给默认。
            // bridge-mode-truth：列表/详情携带的服务端上次运行档（空=未知）合并进选择器基线与漂移确认
            state.sessionProfile = null
            state.profileLoading = true
            try {
                val remote = profileDef.await().getOrElse { throw it }
                AppLog.log("PROFILE", "GET 回显 plan=${remote.planMode} swarm=${remote.swarmMode} perm=${remote.permissionMode} model='${remote.model}' goal='${remote.goalObjective.take(20)}'")
                val local = Prefs.sessionMode(sessionId)
                val listed = state.activeSession()
                val defaultModel = if (state.serverType == "kimi") "" else state.activeProfile()?.defaultModel.orEmpty()
                state.sessionProfile = applyServerLastRun(
                    local ?: remote,
                    listed?.serverPermissionMode.orEmpty(),
                    listed?.serverModel.orEmpty(),
                    defaultModel
                )
                AppLog.log(
                    "PROFILE",
                    "服务端上次运行档 perm='${state.sessionProfile?.serverPermissionMode}' model='${state.sessionProfile?.serverModel}'"
                )
            } catch (e: ApiException) {
                AppLog.error("PROFILE", "加载失败", e)
                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                else state.chatError = e.message
                state.sessionProfile = Prefs.sessionMode(sessionId)
            } catch (e: Throwable) {
                AppLog.error("PROFILE", "加载异常", e)
                state.sessionProfile = Prefs.sessionMode(sessionId)
            } finally {
                state.profileLoading = false
                if (state.sessionProfile == null) {
                    state.sessionProfile = Api.SessionProfile("", "", "", false, false, "", "")
                }
            }

            // 后端类型 + 上下文用量兜底：与消息显示无关，后台补齐不阻塞
            launch {
                try {
                    state.serverType = state.serverTypes[profileId] ?: "kimi"
                    if (state.serverTypes[profileId] == null) {
                        val meta = withContext(Dispatchers.IO) { Api.getMeta(server, token) }
                        if (meta != null && state.activeSessionId == sessionId && state.activeProfileId == profileId) {
                            state.serverType = meta.optString("server", "").ifEmpty { "kimi" }
                            state.serverTypes[profileId] = state.serverType
                            AppLog.log("META", "后端类型: ${state.serverType}")
                        }
                    }
                } catch (e: Throwable) {
                    AppLog.error("META", "拉取后端类型失败", e)
                }
            }
            launch {
                try {
                    // 上下文用量兜底：WS reset 快照/meta.merge 未上报时，GET /sessions/{id} usage（实测可能全 0）；
                    // 同请求携带服务端上次运行档（bridge-mode-truth），合并进当前模式档供选择器与漂移确认使用
                    val info = withContext(Dispatchers.IO) { Api.getSessionInfo(server, token, sessionId) }
                    if (state.activeSessionId == sessionId && state.activeProfileId == profileId) {
                        if (state.contextTokens < 0 && (info.contextTokens > 0 || info.maxContextTokens > 0)) {
                            state.contextTokens = info.contextTokens
                            state.maxContextTokens = info.maxContextTokens
                        }
                        val cur = state.sessionProfile
                        if (cur != null && (info.serverPermissionMode.isNotEmpty() || info.serverModel.isNotEmpty())) {
                            state.sessionProfile = cur.withServerLast(info.serverPermissionMode, info.serverModel)
                        }
                    }
                } catch (e: Throwable) {
                    AppLog.error("MAIN", "拉取会话详情失败", e)
                }
            }
        }

        // 上下文上限改为按当前模型 max_context_size（进会话时拉取模型列表，含 max_context_size；带 TTL 缓存）
        loadModelList(state)
    }

    DisposableEffect(sessionKey) {
        onDispose { state.stopWs() }
    }

    // 周期轮询历史（含队列调和）：busy 时 15s 一轮（迟订阅的 WS 收不到进行中 turn 的任何
    // transcript.ops，含 turn.upsert 完成事件，实测 v0.37.2），空闲时按设置「空闲自动刷新」间隔
    // （默认 60s；0=关闭）兜底对齐。
    // 轮询发现服务端已无 active/queued（busy 消失但 work_changed 事件缺失）时落 busy 并做最后一次对齐。
    // LaunchedEffect(sessionKey) 保证同一主机会话只有一个轮询，切会话即取消
    LaunchedEffect(sessionKey) {
        if (sessionId.isEmpty()) return@LaunchedEffect
        val profile = state.activeProfile() ?: return@LaunchedEffect
        // busy 轮询退避：15s 起步（迟订阅收不到 turn 事件，靠轮询在 turn 完成 15s 内看到回复），
        // 连续调和无变化（kimi 桥 /messages 每次全量解析持续增长的 wire.jsonl，代价高）逐级加倍到
        // 30s 封顶；一旦有变化立即回到 15s。空闲时按设置间隔兜底对齐——WS 稳定后不再有重连刷新，
        // 空闲会话的气泡状态（排队/执行中/未送达）只能靠周期调和保持新鲜。
        // 每轮重读 Prefs，设置改动即时生效；关闭（0）时空闲不刷新，低频回读设置以便重新打开后生效
        var busyDelayMs = 15_000L
        while (true) {
            val idleMs = Prefs.refreshIntervalSec() * 1_000L
            when {
                state.busy -> delay(busyDelayMs)
                idleMs <= 0 -> { delay(10_000); continue }
                else -> delay(idleMs)
            }
            val prompts = refreshHistory(state, sessionId, profile) ?: continue
            // FIX-ACTIVE-SYSTEM（2026-12-16）：把本轮服务端 active/queued 同步进侧栏 SessionItem，
            // 不让对话页 state.busy 与侧栏徽标分叉（此前只改 state.busy + 请求整表刷新，
            // 而整表刷新受 beelink 离线 4x30s 超时拖到 2 分钟后才落地 → 侧栏显示与对话页相反）。
            // active 存在即忙（含 system 幻影文本，Api.parsePromptQueue 已保证）；
            val serverBusy = prompts.active != null || prompts.queued.isNotEmpty()
            state.setSessionBusy(sessionId, serverBusy)
            // 闲→忙对称检测（2026-11-28 owner 实证）：外部启动的 turn（CLI/cron/
            // 他端发起）无本地发送、native 会话又无 WS work_changed，busy 永假 →
            // 按空闲间隔慢刷，回复"看不到，切对话回来才有"。轮询发现服务端有
            // 执行中/排队 prompt 即转忙，回到 15s 节奏（与下方忙→闲判定对称）。
            if (!state.busy && serverBusy) {
                AppLog.log("MAIN", "轮询发现服务端 active/queued，转入 busy 节奏")
                state.busy = true
                busyDelayMs = 15_000L
            }
            if (state.busy) {
                busyDelayMs = if (state.lastReconcileChanged) 15_000L
                else (busyDelayMs * 2).coerceAtMost(30_000L)
            }
            // 本地还有未确认回显（POST 在途/待确认）时不能据此判 busy 消失
            val hasPending = state.pendingEchoes.any { it.sessionId == sessionId && !it.undelivered }
            if (state.busy && !hasPending && !serverBusy) {
                AppLog.log("MAIN", "轮询发现 busy 消失（无 active/queued），做最后一次对齐")
                state.busy = false
                refreshHistory(state, sessionId, profile)
                state.requestSidebarRefresh()
            }
        }
    }

    // 轮询待审批/待回答（5s 一轮）：agent 卡审批或等待问答时无 WS 帧也无 history 变化，只能靠轮询发现。
    // 拉取期间切会话则丢弃结果；失败静默（不清空已有卡片，避免 UI 闪烁——真已被处理时下轮返回空列表自然消失）
    LaunchedEffect(sessionKey) {
        if (sessionId.isEmpty()) return@LaunchedEffect
        val profile = state.activeProfile() ?: return@LaunchedEffect
        val server = state.server(profile)
        val token = state.token(profile)
        while (true) {
            delay(5_000)
            try {
                val (approvals, questions) = withContext(Dispatchers.IO) {
                    Api.listPendingInteractions(server, token, sessionId)
                }
                if (state.activeSessionId != sessionId || state.activeProfileId != profileId) return@LaunchedEffect // 轮询期间已切走
                state.pendingApprovals.clear()
                state.pendingApprovals.addAll(approvals)
                state.pendingQuestions.clear()
                state.pendingQuestions.addAll(questions)
                // 新出现的审批/问题发系统级通知（托盘弹窗 + macOS Dock 弹跳；按 id 去重）
                PendingNotifier.onChatPending(
                    sessionKey,
                    state.activeSession()?.title ?: "",
                    approvals,
                    questions
                )
                state.recomputePendingAttention()
            } catch (e: ApiException) {
                AppLog.error("MAIN", "审批/问答轮询失败", e)
                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
            } catch (e: Throwable) {
                AppLog.error("MAIN", "审批/问答轮询异常", e)
            }
        }
    }

    // 新内容自动滚到底（LazyColumn 虚拟化恢复版）：scrollToItem 只保证条目可见（比视口高的条目只露
    // 顶部），须再补一帧把末项底边对齐到列表底——等价旧 Column 的 scrollTo(MAX_VALUE) 钳制语义
    var initialScrollUntil by remember(sessionKey) { mutableStateOf(0L) }
    var lastScrollNonce by remember(sessionKey) { mutableStateOf(0) }
    val subagentRuns = state.subagents.runs
    val itemCount = state.messages.size + state.frames.size + subagentRuns.size
    // 自动跟随手势锁（FIX-FOLLOW-LOCK）：与会话 key 绑定，切换会话重置为 true。
    // 用户上滑离开底部 → false（读最近几条/尾部内容不被自动刷新拽回底）；
    // 滑回底部 / 发消息 / 点回底钮 → true 重新跟随。程序化滚动期间由 programmaticScroll 屏蔽，不误判手势。
    var autoFollowBottom by remember(sessionKey) { mutableStateOf(true) }
    var programmaticScroll by remember(sessionKey) { mutableStateOf(false) }
    // 回底钮显隐：偏离底部 >300px 且内容超出视口（等价旧 scrollState.maxValue>400 的语义）
    val showScrollToBottom by remember(sessionKey) {
        derivedStateOf {
            val info = listState.layoutInfo
            val lastVisible = info.visibleItemsInfo.lastOrNull()
            when {
                info.totalItemsCount == 0 -> false
                lastVisible == null -> false
                else -> {
                    val last = info.visibleItemsInfo.last()
                    last.index < info.totalItemsCount - 1 ||
                        last.offset + last.size - info.viewportEndOffset > 300
                }
            }
        }
    }
    val listNearBottom by remember(sessionKey) {
        derivedStateOf {
            val info = listState.layoutInfo
            val lastVisible = info.visibleItemsInfo.lastOrNull()?.index
            when {
                lastVisible == null || info.visibleItemsInfo.isEmpty() -> true
                lastVisible >= info.totalItemsCount - 2 -> {
                    val last = info.visibleItemsInfo.last()
                    last.offset + last.size <= info.viewportEndOffset + 60
                }
                else -> false
            }
        }
    }
    // 手势识别：仅在滚动进行中且非程序化滚动时，按首可见项位移方向更新跟随锁。
    // programmaticScroll 与滚动位置在同一 snapshot 读取，避免异步置位的置位竞态。
    LaunchedEffect(sessionKey) {
        var prevIndex = listState.firstVisibleItemIndex
        var prevOffset = listState.firstVisibleItemScrollOffset
        var lastProg = programmaticScroll
        snapshotFlow {
            val info = listState.layoutInfo
            val first = info.visibleItemsInfo.firstOrNull()
            Triple(
                programmaticScroll,
                listState.isScrollInProgress,
                first?.let { it.index to it.offset } ?: (0 to 0)
            )
        }.collect { (prog, scrolling, pos) ->
            val (index, offset) = pos
            if (prog != lastProg) {
                // 程序化滚动起止：复位前位置基准，避免把自动滚底误判为用户手势
                prevIndex = index; prevOffset = offset; lastProg = prog
                return@collect
            }
            if (prog || !scrolling) {
                prevIndex = index; prevOffset = offset
                return@collect
            }
            when (scrollDirection(prevIndex, prevOffset, index, offset)) {
                -1 -> autoFollowBottom = false              // 用户上滑离开底部
                1 -> if (listNearBottom) autoFollowBottom = true  // 用户滚回底部
            }
            prevIndex = index; prevOffset = offset
        }
    }
    // 自动滚底（程序化滚动包一层 programmaticScroll 锁，供手势识别排除）
    suspend fun programmaticScrollToEnd(block: suspend () -> Unit) {
        programmaticScroll = true
        try { block() } finally { programmaticScroll = false }
    }
    LaunchedEffect(itemCount, state.frames.lastOrNull()?.text, state.historyLoading, state.scrollToBottomNonce) {
        if (itemCount <= 0) return@LaunchedEffect
        val now = System.currentTimeMillis()
        if (state.scrollToBottomNonce != lastScrollNonce) {
            lastScrollNonce = state.scrollToBottomNonce
            initialScrollUntil = now + 3000
            autoFollowBottom = true   // 发送后重新跟随并滚底
            programmaticScrollToEnd { scrollListToEnd(listState, itemCount - 1) }
            return@LaunchedEffect
        }
        if (initialScrollUntil == 0L) {
            if (state.historyLoading) return@LaunchedEffect
            initialScrollUntil = now + 3000
            // 首进会话的初次滚动保持无条件，确保落在底部（进入瞬间 autoFollowBottom=true）
            programmaticScrollToEnd { scrollListToEnd(listState, itemCount - 1) }
            return@LaunchedEffect
        }
        if (now < initialScrollUntil) {
            // 3 秒窗口内也受跟随锁门控：用户若已上滑，不再无条件滚底（缺陷 B 修复）
            if (shouldFollowBottom(autoFollowBottom, listNearBottom)) {
                programmaticScrollToEnd { scrollListToEnd(listState, itemCount - 1) }
            }
            return@LaunchedEffect
        }
        // 仅当跟随锁开启且用户本就在底部附近才跟随（60px 容差），否则保留阅读位置（缺陷 A 修复）
        if (shouldFollowBottom(autoFollowBottom, listNearBottom)) {
            programmaticScrollToEnd { listState.animateScrollToItem(itemCount - 1) }
        }
    }

    /** 对话内搜索：跳到第 idx 个匹配。虚拟化下不可见项无布局偏移，先按索引近似滚动
     *  （LazyListState 对索引跳转自带前跳保护），入布局后由 layoutInfo 精修到项顶上方 120px */
    fun jumpToMatch(idx: Int) {
        if (idx !in searchMatches.indices) return
        searchMatchIdx = idx
        val targetIndex = searchMatches[idx]
        scope.launch {
            listState.scrollToItem(targetIndex)
            // 精修：项入布局后把它的内容 y 滚到视口顶上方 120px；最多试 3 帧
            var tries = 0
            while (tries < 3) {
                val info = listState.layoutInfo.visibleItemsInfo.firstOrNull { it.index == targetIndex }
                if (info != null) {
                    val target = (listState.firstVisibleItemScrollOffset + info.offset - 120).coerceAtLeast(0)
                    if (target != listState.firstVisibleItemScrollOffset || listState.firstVisibleItemIndex != 0) {
                        listState.scrollToItem(0, target)
                    }
                    break
                }
                kotlinx.coroutines.yield()
                tries++
            }
        }
    }

    ChatScreen(modifier = modifier) {
        // / 命令与头部按钮共用的失败处理（引用它的 UI 在下方定义，须提前声明）
        val slashFail: (Throwable, String) -> Unit = { e, action ->
            AppLog.error("SLASH", "$action 失败", e)
            if (e is ApiException && (e.httpCode == 401 || e.httpCode == 403)) state.onAuthFailure(e.message ?: "认证失败")
            else {
                state.chatError = e.message
                state.messages.add(ChatMessage("err-" + System.currentTimeMillis(), "error", "$action 失败：${e.message}"))
            }
        }
        // 分叉当前会话：头部「分叉」按钮与 /fork 命令同一路径
        val doFork: () -> Unit = {
            scope.launch {
                try {
                    val forkServer = state.server()
                    val forkToken = state.token()
                    val newId = withContext(Dispatchers.IO) { Api.forkSession(forkServer, forkToken, sessionId) }
                    AppLog.log("FORK", "已分叉会话 newId=${newId.take(24)}")
                    loadSidebar(state)
                    if (newId.isNotEmpty()) state.activeSessionId = newId
                    else state.chatError = "分叉成功，但服务端未返回新会话 id"
                } catch (e: Throwable) { slashFail(e, "分叉会话") }
            }
        }
        // 从第 idx 条消息分叉：fork 全量克隆当前会话，再在新会话 undo 掉该消息之后的 user 消息（及后内容），最后切到新会话
        val doForkFrom: (Int) -> Unit = { idx ->
            scope.launch {
                try {
                    // 该消息之后的 user 消息数（未送达的本端回显服务端已丢弃，不计入）
                    val n = state.messages.drop(idx + 1).count { it.role == "user" && !it.undelivered }
                    val forkServer = state.server()
                    val forkToken = state.token()
                    val newId = withContext(Dispatchers.IO) { Api.forkSession(forkServer, forkToken, sessionId) }
                    if (newId.isEmpty()) {
                        state.chatError = "分叉成功，但服务端未返回新会话 id"
                        return@launch
                    }
                    if (n > 0) {
                        try {
                            val undoServer = state.server()
                            val undoToken = state.token()
                            withContext(Dispatchers.IO) { Api.undoSession(undoServer, undoToken, newId, n) }
                        } catch (e: Throwable) {
                            // undo 失败（如 40911 无可 undo）不阻断切换，如实反馈
                            AppLog.error("FORK", "新会话 undo 失败 count=$n", e)
                            state.chatError = "分叉成功，但裁剪新会话失败：${e.message}"
                        }
                    }
                    AppLog.log("FORK", "已从消息 #$idx 分叉 newId=${newId.take(24)} undoCount=$n")
                    loadSidebar(state)
                    state.activeSessionId = newId
                } catch (e: Throwable) { slashFail(e, "从这里分叉") }
            }
        }
        RunHeader(
            title = state.activeSession()?.title ?: "未选择会话",
            host = state.activeSession()?.profileName.orEmpty(),
            workspace = state.activeSession()?.workspaceName.orEmpty(),
            sessionId = sessionId,
            contextUsage = if (state.contextTokens >= 0) formatContextUsage(state.contextTokens, contextLimit(state)) else null,
            runningStatus = if (state.compacting) {
                "正在压缩会话历史…"
            } else if (state.busy || state.pendingEchoes.any { it.sessionId == sessionId && !it.undelivered }) {
                when {
                    state.pendingEchoes.any { it.sessionId == sessionId && it.queued } -> "排队中…"
                    state.phase == "streaming" -> "正在输出…"
                    state.phase == "tool_call" -> "执行工具…"
                    else -> "正在思考…"
                }
            } else null
        ) {
                if (state.busy || state.pendingEchoes.any { it.sessionId == sessionId && !it.undelivered }) {
                    // 中断按钮：busy 时显示，点击中断当前 turn（Api.abortSession：优先 POST :cancel，404 回退 :abort）
                    QuietButton(onClick = {
                        scope.launch {
                            try {
                                val server = state.server()
                                val token = state.token()
                                withContext(Dispatchers.IO) {
                                    Api.abortSession(server, token, sessionId)
                                }
                                AppLog.log("MAIN", "已发送中断请求 session=${sessionId.take(24)}")
                            } catch (e: ApiException) {
                                AppLog.error("MAIN", "中断失败", e)
                                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                                else state.chatError = e.message
                            } catch (e: Throwable) {
                                AppLog.error("MAIN", "中断异常", e)
                                state.chatError = e.message
                            }
                        }
                    }) {
                        Text("停止")
                    }
                }
                // 分叉按钮：与 /fork 命令同一路径（Api.forkSession + 成功后切到新会话）
                if (sessionId.isNotEmpty()) {
                    QuietButton(onClick = { doFork() }, accent = true) {
                        Text("分叉")
                    }
                }
        }

        // 会话模式栏
        if (sessionId.isNotEmpty()) {
            ModeBar(state, scope, sessionId)
            HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        }

        // 常驻子代理入口：当前会话有子代理时显示紧凑摘要条，无子代理不渲染、不占空间
        if (subagentRuns.isNotEmpty()) {
            SubagentSummaryBar(
                runs = subagentRuns,
                expanded = subagentSectionExpanded,
                onClick = {
                    subagentSectionExpanded = !subagentSectionExpanded
                    subagentLocateNonce++
                }
            )
            if (subagentSectionExpanded) {
                SubagentCardList(
                    runs = subagentRuns,
                    onSelect = { run -> selectedSubagent = run },
                    horizontalPadding = 32.dp
                )
            }
            HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        }

        // 计划/Swarm 模式视觉提示
        val modeHints = buildList {
            if (state.sessionProfile?.planMode == true) add("计划模式：助手只规划不执行")
            if (state.sessionProfile?.swarmMode == true) add("Swarm 模式：多智能体并行")
            if (state.sessionProfile?.goalObjective?.isNotEmpty() == true) add("目标模式")
        }
        if (modeHints.isNotEmpty()) {
            Row(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                StatusDot(StatusInfo)
                Text(
                    modeHints.joinToString(" ｜ "),
                    color = TextSecondary,
                    style = MaterialTheme.typography.bodySmall
                )
            }
        }

        state.chatError?.let { err ->
            ErrorBanner(
                title = if (state.turnFailure != null) "执行失败" else "错误",
                detail = err,
                onDismiss = { state.chatError = null; state.turnFailure = null }
            )
        }

        // 消息区
        Box(modifier = Modifier.weight(1f).fillMaxWidth()) {
            if (sessionId.isEmpty()) {
                Column(
                    modifier = Modifier.fillMaxSize(),
                    horizontalAlignment = Alignment.CenterHorizontally,
                    verticalArrangement = Arrangement.Center
                ) {
                    Text("选择左侧会话，或点击「新会话」开始", color = TextSecondary, style = MaterialTheme.typography.bodyMedium)
                }
            } else {
                // LazyColumn 虚拟化（2762a3f 回摆）：当年"组合窗口丢中段项"的根因是旧实现以
                // 「截断上限 250 的索引」当 key——分页前插/轮询调和替换会让同 key 指向另一条消息，
                // LazyColumn 把按 key 缓存的旧状态套到新内容上，中段项被错渲染/丢失；且对列表用
                // 匿名 mutableStateListOf 的 filter 快照做 items，key 派生不稳定。稳定 key（消息 id/
                // frameId）+ contentType 区分气泡类型后，复用按内容类型对齐，丢项病灶消除。
                LaunchedEffect(subagentLocateNonce) {
                    if (subagentLocateNonce > 0) {
                        autoFollowBottom = false
                        val idx = listState.layoutInfo.totalItemsCount - 1
                        if (idx >= 0) listState.animateScrollToItem(idx)
                    }
                }
                LazyColumn(state = listState, modifier = Modifier.fillMaxSize().padding(vertical = 16.dp)) {
                    // 顶部：加载更早历史（前插；keyed items 保持滚动位置不跳动）
                    if (state.historyHasMore || state.olderLoading) {
                        item(key = "load-older", contentType = "status") {
                            Row(Modifier.fillMaxWidth().padding(vertical = 4.dp), horizontalArrangement = Arrangement.Center) {
                                if (state.olderLoading) {
                                    CircularProgressIndicator(modifier = Modifier.size(16.dp), strokeWidth = 2.dp)
                                    Text(" 加载中…", style = MetadataTextStyle)
                                } else {
                                    QuietButton(onClick = { loadOlderMessages(state, scope, sessionId) }, accent = true) {
                                        Text("加载更早消息")
                                    }
                                }
                            }
                        }
                    } else if (state.olderLoadedOnce) {
                        item(key = "no-more-history", contentType = "status") {
                            Row(Modifier.fillMaxWidth().padding(vertical = 4.dp), horizontalArrangement = Arrangement.Center) {
                                Text("没有更多了", style = MetadataTextStyle)
                            }
                        }
                    }
                    if (!state.historyLoading && state.messages.isEmpty() && state.frames.isEmpty() && subagentRuns.isEmpty()) {
                        item(key = "chat-empty", contentType = "status") {
                            Row(Modifier.fillMaxWidth().padding(24.dp), horizontalArrangement = Arrangement.Center) {
                                Text(state.chatEmptyHint.ifEmpty { "暂无消息" }, color = TextSecondary, style = MaterialTheme.typography.bodyMedium)
                            }
                        }
                    }
                    val filteredMsgs = state.messages.filter { m -> m.text.isNotBlank() || m.role == "user" || m.toolName.isNotEmpty() || m.imageFileIds.isNotEmpty() || m.queued || m.executing }
                    itemsIndexed(
                        filteredMsgs,
                        // 稳定 key：消息 id（服务端 id / local-echo / queued- / active- / wire w* 均唯一）；
                        // 同一 id 重复出现说明上游 id 冲突（病灶），加序号防崩但保日志可查
                        key = { idx, m ->
                            val k = "h-" + m.id
                            val dup = filteredMsgs.subList(0, idx).count { it.id == m.id }
                            if (dup > 0) {
                                AppLog.log("LIST", "消息 id 重复 id=${m.id.take(24)} idx=$idx dup=$dup")
                                "$k#$dup"
                            } else k
                        },
                        contentType = { _, m ->
                            when {
                                m.toolName.isNotEmpty() -> "tool-card"
                                m.role == "user" -> "user"
                                m.role == "thinking" -> "thinking"
                                else -> "assistant"
                            }
                        }
                    ) { idx, m ->
                        val searchHl = searchMatches.isNotEmpty() && searchMatches.getOrNull(searchMatchIdx) == idx
                        Box(
                            Modifier.fillMaxWidth()
                                .background(if (searchHl) InteractionAccent.copy(alpha = 0.22f) else Color.Transparent)
                        ) {
                        MessageBubble(
                            m.role, m.text,
                            queued = m.queued, executing = m.executing, undelivered = m.undelivered, awaitingTurn = m.awaitingTurn,
                            toolName = m.toolName, toolDone = m.toolDone, muted = m.muted,
                            onForkFromHere = if (m.role == "user") ({ doForkFrom(idx) }) else null,
                            onSteerQueued = if (m.queued && !state.steerUnsupportedByBackend) ({
                                scope.launch {
                                    if (m.promptId.isNotEmpty()) steerPromptWithFeedback(state, sessionId, m.promptId)
                                    else steerLatestQueuedPrompt(state, sessionId, m.text)
                                }
                            }) else null,
                            imageFileIds = m.imageFileIds, localImageBytes = m.localImageBytes,
                            parseImmediate = idx >= state.messages.size - 20,
                            highlightQuery = searchQuery
                        )
                        }
                    }
                    items(
                        state.frames,
                        key = { "f-" + it.frameId },
                        contentType = { if (it.kind == "tool") "tool-row" else "frame" }
                    ) { f ->
                        if (f.kind == "tool") {
                            ToolActivityRow(f.name, f.text, done = f.state == "done")
                        } else if (f.text.isNotBlank()) {
                            // FIX-FRAME-ROLE：尊重帧自带 role（服务端重连回放会推 role=user 的历史帧），
                            // 不再一刀切 assistant——否则用户消息被渲染成左侧 agent 格式（随机性=回放/发送竞态）
                            val role = when {
                                f.kind == "thinking" -> "thinking"
                                f.role.isNotEmpty() -> f.role
                                else -> "assistant"
                            }
                            // 用户帧与历史/回显去重：重连回放的历史 user 帧已在 messages 里（右侧），
                            // 跳过防止一条消息右侧（历史）+右侧（帧）双份
                            // 去重：历史/回显已含同文本，或过渡帧（local-echo-*）正在显示同文本（重连回放帧不双份）
                            val dupUserFrame = role == "user" && (state.messages.any { it.role == "user" && it.text.trim() == f.text.trim() }
                                || state.frames.any { it.frameId.startsWith("local-echo-") && it.text.trim() == f.text.trim() && it.frameId != f.frameId })
                            if (!dupUserFrame) {
                                MessageBubble(role, f.text, streaming = true)
                            }
                        }
                    }
                    // turn / llm 失败：在对话流末尾内联展示明确失败原因，不再无声停止
                    if (state.turnFailure != null) {
                        item(key = "turn-failure-banner", contentType = "error-banner") {
                            ErrorBanner(
                                title = "本轮执行失败",
                                detail = state.turnFailure.orEmpty()
                            )
                        }
                    }
                    // 子代理卡片 section：WS + 历史回补共同维护，refreshHistory / frames.clear() 不清空；
                    // 顶部摘要条展开时已展示同一列表，此处不重复渲染，仅保留锚点供定位
                    if (subagentRuns.isNotEmpty() && !subagentSectionExpanded) {
                        item(key = "subagent-section", contentType = "subagent-section") {
                            Column(modifier = Modifier.fillMaxWidth().testTag("subagent-section-anchor")) {
                                SubagentCardList(
                                    runs = subagentRuns,
                                    onSelect = { run -> selectedSubagent = run },
                                    showHeader = true
                                )
                            }
                        }
                    } else if (subagentRuns.isNotEmpty()) {
                        item(key = "subagent-section", contentType = "subagent-section") {
                            Spacer(Modifier.fillMaxWidth().height(1.dp).testTag("subagent-section-anchor"))
                        }
                    }
                    if (state.historyLoading) {
                        item(key = "history-loading", contentType = "status") {
                            Row(Modifier.fillMaxWidth().padding(16.dp), horizontalArrangement = Arrangement.Center) {
                                CircularProgressIndicator(modifier = Modifier.size(20.dp), strokeWidth = 2.dp)
                            }
                        }
                    }
                }
                // 回到底部悬浮钮：必须置于消息列表之后——Box 后绘制的子项在上层，否则点击被消息区吃掉
                // （FIX-FAB-ZORDER 实证）；高对比强调色底，远离背景色
                if (showScrollToBottom) {
                    FloatingActionButton(
                        onClick = {
                            autoFollowBottom = true   // 点回底钮重新跟随
                            scope.launch {
                                programmaticScrollToEnd { scrollListToEnd(listState, listState.layoutInfo.totalItemsCount - 1) }
                            }
                        },
                        modifier = Modifier.align(Alignment.BottomEnd).padding(20.dp).size(44.dp),
                        backgroundColor = InteractionAccent.copy(alpha = 0.92f),
                        contentColor = Color.White
                    ) {
                        Text("↓", style = MaterialTheme.typography.titleMedium)
                    }
                }
            }
            if (state.pendingApprovals.isNotEmpty() || state.pendingQuestions.isNotEmpty()) {
                // FIX-APPROVAL-OVERFLOW：容器限高（消息区可用高）+ 滚动 + 多卡折叠策略——
                // 此前裸 Column 无总高限制无滚动，单卡高约 540dp，720p 窗口消息区仅约 450dp，
                // plan_review 长计划审批的批准/拒绝按钮被裁剪出可视区（最大化才可见，owner 实证）。
                val windowHeightDp = with(LocalDensity.current) {
                    LocalWindowInfo.current.containerSize.height.toDp()
                }
                Column(
                    modifier = Modifier
                        .align(Alignment.BottomCenter)
                        .fillMaxWidth()
                        .heightIn(max = approvalStackMaxHeight(windowHeightDp))
                        .verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(4.dp)
                ) {
                    ApprovalStack(
                        state = state,
                        scope = scope,
                        sessionId = sessionId,
                        approvals = state.pendingApprovals,
                        questions = state.pendingQuestions
                    )
                }
            }
        }

        // 输入区
        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        // / 命令帮助弹窗（/help 触发）
        var slashHelpOpen by remember { mutableStateOf(false) }
        // / 命令：发送前拦截，精确匹配（忽略大小写）；返回 true 表示已消费，未识别的 / 开头文本当普通 prompt 发送
        val handleSlash: (String) -> Boolean = { raw ->
            // 按首 token 匹配命令（/fork xxx 也算 /fork），与 CLI 行为一致
            when (raw.trim().lowercase().substringBefore(' ').substringBefore('\n')) {
                "/compact" -> {
                    val caps = state.sessionCapabilities.takeIf { state.sessionCapabilitiesLoaded }
                    val supported = SessionCapabilities.isCompactSupported(caps)
                    if (!supported) {
                        state.messages.add(ChatMessage("sys-compact-" + System.nanoTime(), "assistant", "当前会话类型不支持压缩上下文"))
                    } else scope.launch {
                        state.compacting = true
                        state.compactOperationId = null
                        try {
                            val compactServer = state.server()
                            val compactToken = state.token()
                            val data = withContext(Dispatchers.IO) { Api.compactSession(compactServer, compactToken, sessionId) }
                            // 等待 HTTP 期间若 WS 终态已先到并复位 compacting=false，直接以 WS 终态为准，避免重复提示/覆盖 operationId
                            if (state.activeSessionId != sessionId || !state.compacting) return@launch
                            val operationId = data.optString("operationId", "")
                            val initialState = data.optString("state", "")
                            state.compactOperationId = operationId.ifEmpty { null }
                            when (initialState) {
                                "succeeded", "failed", "cancelled", "unknown" -> {
                                    handleCompactOperationUpdate(state, sessionId, data, scope)
                                }
                                "" -> if (operationId.isEmpty()) {
                                    // 兼容旧桥：未返回 operationId/state 时直接按旧成功路径处理
                                    state.compacting = false
                                    AppLog.log("SLASH", "旧桥 compact 直接返回成功 session=${sessionId.take(24)}")
                                    refreshHistory(state, sessionId)
                                    if (state.activeSessionId == sessionId) {
                                        state.messages.add(ChatMessage("sys-compact-" + System.nanoTime(), "assistant", "✅ 会话历史已压缩"))
                                    }
                                } else {
                                    launchCompactReconcileFallback(state, sessionId, operationId, scope)
                                }
                                else -> {
                                    // accepted/queued/running：保持 compacting=true 等 WS operation.updated，不提前弹成功
                                    launchCompactReconcileFallback(state, sessionId, operationId, scope)
                                }
                            }
                        } catch (e: CancellationException) {
                            throw e
                        } catch (e: ApiBusinessException) {
                            if (e.businessCode == 40990) {
                                // 转后台继续执行，不是失败；保持压缩中等待 operation.updated
                                state.compacting = true
                                state.messages.add(ChatMessage("sys-compact-" + System.nanoTime(), "assistant", e.message ?: "压缩已受理，正在后台执行"))
                            } else {
                                state.compacting = false
                                state.compactOperationId = null
                                slashFail(e, "压缩会话")
                            }
                        } catch (e: Throwable) {
                            state.compacting = false
                            state.compactOperationId = null
                            slashFail(e, "压缩会话")
                        }
                    }
                    true
                }
                "/archive" -> {
                    scope.launch {
                        try {
                            val archiveServer = state.server()
                            val archiveToken = state.token()
                            withContext(Dispatchers.IO) { Api.archiveSession(archiveServer, archiveToken, sessionId) }
                            AppLog.log("SLASH", "已归档会话 session=${sessionId.take(24)}")
                            // 归档后回到会话列表：清掉当前会话并刷新侧边栏
                            state.activeSessionId = ""
                            loadSidebar(state)
                        } catch (e: Throwable) { slashFail(e, "归档会话") }
                    }
                    true
                }
                "/fork" -> {
                    doFork()
                    true
                }
                "/rename", "/title" -> {
                    // 取首个空格后全部剩余文本作为新标题
                    val newTitle = raw.trim().substringAfter(' ', "").trim()
                    if (newTitle.isEmpty()) {
                        state.messages.add(
                            ChatMessage("sys-" + System.currentTimeMillis(), "assistant", "用法：/rename 新会话名（/title 同义）")
                        )
                    } else {
                        scope.launch {
                            try {
                                val renameServer = state.server()
                                val renameToken = state.token()
                                withContext(Dispatchers.IO) {
                                    Api.renameSession(renameServer, renameToken, sessionId, newTitle)
                                }
                                AppLog.log("SLASH", "已改名会话 title=$newTitle session=${sessionId.take(24)}")
                                state.messages.add(
                                    ChatMessage("sys-" + System.currentTimeMillis(), "assistant", "✅ 会话已改名为「$newTitle」")
                                )
                                loadSidebar(state)
                            } catch (e: Throwable) { slashFail(e, "会话改名") }
                        }
                    }
                    true
                }
                "/abort", "/stop" -> {
                    scope.launch {
                        try {
                            val abortServer = state.server()
                            val abortToken = state.token()
                            withContext(Dispatchers.IO) { Api.abortSession(abortServer, abortToken, sessionId) }
                            AppLog.log("SLASH", "已发送中断请求 session=${sessionId.take(24)}")
                        } catch (e: Throwable) { slashFail(e, "中断会话") }
                    }
                    true
                }
                "/new" -> {
                    // 与侧边栏「新会话」按钮同一流程：落到顶部「新建到」指示器显示的主机/工作区
                    createSessionAtTarget(state, scope) { msg ->
                        state.messages.add(
                            ChatMessage("sys-" + System.currentTimeMillis(), "assistant", "❌ 新建会话失败：$msg")
                        )
                    }
                    true
                }
                "/help" -> { slashHelpOpen = true; true }
                else -> false
            }
        }
        if (slashHelpOpen) {
            AlertDialog(
                modifier = Modifier.dialogShadow(),
                shape = ShapeXl,
                containerColor = SurfaceOverlay,
                tonalElevation = 0.dp,
                onDismissRequest = { slashHelpOpen = false },
                confirmButton = { QuietButton(onClick = { slashHelpOpen = false }, accent = true) { Text("知道了") } },
                title = { Text("斜杠命令") },
                text = {
                    Text(
                        """
                        /compact — 压缩当前会话历史
                        /archive — 归档当前会话并返回会话列表
                        /fork — 以当前会话为起点分叉出新会话并切换过去
                        /rename（或 /title）新名字 — 修改当前会话标题
                        /abort（或 /stop）— 中断当前正在运行的 turn
                        /new — 新建会话
                        /help — 显示本说明

                        右键自己的消息气泡 →「从这里分叉」，可从该条消息分叉出新会话。

                        其他以 / 开头的文本会作为普通消息发送。
                        """.trimIndent()
                    )
                }
            )
        }
        // 实际发送（漂移确认后或无需确认时走这里）：图文一起走（图片先上传为 file_id）
        val performSend: (steer: Boolean, text: String, img: PendingImage?) -> Unit = { steer, text, img ->
            input = ""
            state.drafts.remove(sessionKey)
            pendingImage = null
            val imgIds = if (img != null) listOf(img.fileId) else emptyList()
            val echoId = "local-" + System.currentTimeMillis()
            // FIX-ECHO-FRAME：发送回显改走过渡帧（frameId=local-echo-*）——帧渲染通道已被用户侧验证
            // 可靠，messages 里的执行中回显气泡存在渲染不可见病灶（多次实证）；确认进历史后由历史版本接管
            state.frames.add(StreamFrame("local-echo-" + echoId, "text", "user", text))
            state.busy = true
            state.requestSidebarRefresh()  // 发送即刷徽章：本地置忙不触发 WS 转换（owner 实证）
            state.scrollToBottomNonce++
            AppLog.log("SEND", "发送消息 len=${text.length} image=${img?.fileId ?: "-"} session=$sessionId")
            scope.launch {
                try {
                    val sendServer = state.server()
                    val sendToken = state.token()
                    val sendModel = state.sessionModel()
                    val sendProfile = state.sessionProfile
                    val status = withContext(Dispatchers.IO) {
                        Api.sendPrompt(sendServer, sendToken, sessionId, text, sendModel, sendProfile, imageFileId = img?.fileId)
                    }
                    // 回显登记为待确认（按会话隔离）：历史刷新时按文本+图片确认移除；queued 期间头部提示"排队中"
                    state.pendingEchoes.add(PendingEcho(echoId, sessionId, text, queued = status == "queued", imageFileIds = imgIds, localImageBytes = img?.bytes))
                    AppLog.log("SEND", "发送成功 status=$status，等待 WS 流式回复")
                    if (steer && status == "queued") {
                        steerLatestQueuedPrompt(state, sessionId, text, waitMs = 300)
                    }
                } catch (e: ApiException) {
                    state.busy = false
                    state.removeEcho(echoId)
                    AppLog.error("SEND", "发送失败", e)
                    if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                    else if (e.message?.contains("MODEL_NOT_ALLOWED") == true) {
                        // 账本模型池安全口拒绝：明确提示 + 刷新池 + 回默认（不静默换模型）。
                        // 提示带 policy_mode（allowlist=白名单收紧 / open=显式 Deny），
                        // 随后刷池并回退池默认模型，用户需重新发送。
                        val policyLabel = when (state.modelPoolPolicyMode) {
                            "allowlist" -> "白名单策略（allowlist）"
                            "open" -> "开放策略（open，显式 Deny 生效）"
                            else -> "策略未知（旧账本未下发 policy_mode）"
                        }
                        state.chatError = e.message
                        state.messages.add(
                            ChatMessage(
                                "err-" + System.currentTimeMillis(), "error",
                                "发送失败：当前模型不在可用模型池（MODEL_NOT_ALLOWED，$policyLabel），本次发送被账本拒绝。" +
                                    "正在刷新模型池并回退默认模型，请确认选择器后重新发送。"
                            )
                        )
                        scope.launch {
                            loadModelList(state, force = true)
                            val def = state.modelPoolDefaultModel
                            if (def.isNotEmpty() && def != state.sessionModel()) {
                                val prof = state.sessionProfile
                                if (prof != null) {
                                    patchProfile(state, scope, sessionId, JSONObject().put("model", def), prof.copy(model = def))
                                    AppLog.log("SEND", "MODEL_NOT_ALLOWED 已回退默认模型 $def")
                                }
                            }
                        }
                    }
                    else {
                        state.chatError = e.message
                        // 业务错误以错误气泡形式明确告知用户
                        state.messages.add(
                            ChatMessage("err-" + System.currentTimeMillis(), "error", "发送失败：${e.message}")
                        )
                    }
                } catch (e: Throwable) {
                    state.busy = false
                    state.removeEcho(echoId)
                    AppLog.error("SEND", "发送异常", e)
                    state.chatError = e.message
                    state.messages.add(
                        ChatMessage("err-" + System.currentTimeMillis(), "error", "发送失败：${e.message}")
                    )
                }
            }
        }
        // 回车发送（Shift+Enter 换行），与发送按钮共用同一逻辑。
        // 漂移确认（bridge-mode-truth）：本次将以选择器值发送、而服务端记录的上次运行档（非空）
        // 与之不同时，先弹确认（权限/模型漂移合并同一弹窗）；旧桥无字段（空=未知）时整体回落现状、不弹
        val doSend: (steer: Boolean) -> Unit = { steer ->
            val text = input.trim()
            val img = pendingImage
            if ((text.isNotEmpty() || img != null) && sessionId.isNotEmpty() && !imageUploading) {
                // / 命令仅纯文本时拦截（不触发漂移确认）；带图时不解析（图片保留待发）
                if (img == null && text.startsWith("/") && handleSlash(text)) {
                    input = ""
                    state.drafts.remove(sessionKey)
                    AppLog.log("SEND", "执行命令: $text")
                } else {
                    val profile = state.sessionProfile
                    val drifts = profile?.let {
                        runModeDrifts(it, it.permissionMode, state.sessionModel(), state.serverType) { m -> modelDisplayNameLabel(state, m) }
                    }.orEmpty()
                    if (drifts.isNotEmpty()) {
                        runDriftConfirm = RunDriftConfirm(drifts, steer, text, img)
                    } else {
                        performSend(steer, text, img)
                    }
                }
            }
        }

        // 运行方式漂移确认弹窗：权限/模型漂移合并展示，[仍要发送] 按当前选择器值发送，[取消] 保留输入与待发图片
        runDriftConfirm?.let { confirm ->
            AlertDialog(
                modifier = Modifier.dialogShadow(),
                shape = ShapeXl,
                containerColor = SurfaceOverlay,
                tonalElevation = 0.dp,
                onDismissRequest = { runDriftConfirm = null },
                title = { Text("运行方式有变化") },
                text = { Text(confirm.drifts.joinToString("\n")) },
                confirmButton = {
                    PrimaryButton(
                        onClick = {
                            runDriftConfirm = null
                            performSend(confirm.steer, confirm.text, confirm.image)
                        }
                    ) { Text("仍要发送") }
                },
                dismissButton = { QuietButton(onClick = { runDriftConfirm = null }) { Text("取消") } }
            )
        }
        // 待发图片预览：缩略图 + 文件名 + 移除按钮
        pendingImage?.let { img ->
            Row(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                val thumb = remember(img.bytes) {
                    runCatching { loadImageBitmap(ByteArrayInputStream(img.bytes)) }.getOrNull()
                }
                if (thumb != null) {
                    Image(
                        bitmap = thumb,
                        contentDescription = img.name,
                        contentScale = ContentScale.Crop,
                        modifier = Modifier.size(56.dp).clip(ShapeMd)
                    )
                    Spacer(Modifier.width(8.dp))
                }
                Text(
                    img.name,
                    style = MetadataTextStyle,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f)
                )
                QuietButton(onClick = { pendingImage = null }) {
                    Text("移除")
                }
            }
        }
        // / 命令补全：输入以 / 开头且尚未出现空格时，在输入框上方按前缀（忽略大小写）给出候选；
        // 选中填入 "/cmd "（带尾随空格，光标随之到末尾），发送时仍走 handleSlash 原拦截
        val slashSuggestions = if (input.startsWith("/") && ' ' !in input && '\n' !in input) {
            val names = slashCommands
                .map { it.name }
                .filter { it.startsWith(input, ignoreCase = true) }
            val allowed = SessionCapabilities.filterSlashCommands(
                names,
                state.sessionCapabilities.takeIf { state.sessionCapabilitiesLoaded }
            ).toSet()
            slashCommands.filter { it.name.startsWith(input, ignoreCase = true) && it.name in allowed }
        } else emptyList()
        if (slashSuggestions.isNotEmpty()) {
            Surface(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 8.dp).popoverShadow(),
                color = SurfaceOverlay,
                shape = ShapeLg,
                tonalElevation = 0.dp,
                shadowElevation = 0.dp
            ) {
                Column {
                    for (cmd in slashSuggestions) {
                        val interactionSource = remember { MutableInteractionSource() }
                        val hovered by interactionSource.collectIsHoveredAsState()
                        val focused by interactionSource.collectIsFocusedAsState()
                        Row(
                            modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp)
                                .background(if (hovered) SurfaceHover else Color.Transparent, ShapeSm)
                                .focusRing(focused, ShapeSm)
                                .hoverable(interactionSource)
                                .clickable(interactionSource = interactionSource, indication = null) { input = cmd.name + " "; state.drafts[sessionKey] = input }
                                .padding(horizontal = 12.dp, vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(cmd.name, style = MaterialTheme.typography.labelLarge, color = InteractionAccent)
                            Spacer(Modifier.width(12.dp))
                            Text(cmd.desc, style = MetadataTextStyle)
                        }
                    }
                }
            }
        }
        val steerSupported = !state.steerUnsupportedByBackend
        // 对话内搜索条（FIX-INCHAT-SEARCH）：同一对话内快速找回之前的命令/回复，
        // ↑↓ 在匹配间跳转（滚动+高亮），定位查证后配合右下角"↓ 最新"回底
        if (sessionId.isNotEmpty()) {
            Row(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 2.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                QuietButton(onClick = { showSearch = !showSearch; if (!showSearch) { searchQuery = ""; searchMatchIdx = -1 } }) {
                    Text(if (showSearch) "收起" else "🔍 对话内搜索")
                }
                if (showSearch) {
                    BasicTextField(
                        value = searchQuery,
                        onValueChange = { searchQuery = it; searchMatchIdx = if (searchMatches.isNotEmpty()) 0 else -1; if (searchMatches.isNotEmpty()) jumpToMatch(0) },
                        singleLine = true,
                        textStyle = MaterialTheme.typography.labelLarge.copy(color = TextPrimary),
                        cursorBrush = SolidColor(InteractionAccent),
                        modifier = Modifier.weight(1f).heightIn(min = 32.dp).background(SurfaceRaised, ShapeMd)
                            .border(1.dp, BorderDefault, ShapeMd).padding(horizontal = 10.dp, vertical = 6.dp),
                        decorationBox = { inner -> Row(verticalAlignment = Alignment.CenterVertically) { inner() } }
                    )
                    Text(
                        if (searchMatches.isEmpty() && searchQuery.isNotBlank()) "0/0" else "${(searchMatchIdx + 1).coerceAtLeast(if (searchMatches.isEmpty()) 0 else 1)}/${searchMatches.size}",
                        style = MaterialTheme.typography.labelMedium, color = TextSecondary
                    )
                    QuietButton(onClick = { if (searchMatchIdx > 0) jumpToMatch(searchMatchIdx - 1) }, enabled = searchMatches.isNotEmpty()) { Text("↑") }
                    QuietButton(onClick = { if (searchMatchIdx < searchMatches.size - 1) jumpToMatch(searchMatchIdx + 1) }, enabled = searchMatches.isNotEmpty()) { Text("↓") }
                }
            }
        }
        RunComposer(
            input = input,
            onInputChange = { input = it; state.drafts[sessionKey] = it },
            enabled = sessionId.isNotEmpty(),
            sendEnabled = sessionId.isNotEmpty() && !imageUploading && (input.isNotBlank() || pendingImage != null),
            onSend = { doSend(false) },
            hint = if (state.busy && !steerSupported) STEER_FAILURE else null,
            attachmentAction = {
            // 图片按钮：AWT FileDialog 选图（Swing 线程内同步弹窗），选中后立即上传暂存
            QuietButton(
                onClick = {
                    val fd = java.awt.FileDialog(null as java.awt.Frame?, "选择图片", java.awt.FileDialog.LOAD)
                    fd.setFilenameFilter { _, name ->
                        name.lowercase().let { n ->
                            n.endsWith(".png") || n.endsWith(".jpg") || n.endsWith(".jpeg") ||
                                n.endsWith(".gif") || n.endsWith(".webp") || n.endsWith(".bmp")
                        }
                    }
                    fd.isVisible = true
                    val dir = fd.directory
                    val file = fd.file
                    if (dir != null && file != null) {
                        val f = java.io.File(dir, file)
                        imageUploading = true
                        scope.launch {
                            try {
                                val bytes = withContext(Dispatchers.IO) { f.readBytes() }
                                val uploadServer = state.server()
                                val uploadToken = state.token()
                                val fid = withContext(Dispatchers.IO) {
                                    Api.uploadFile(uploadServer, uploadToken, f.name, bytes, imageMime(f.name))
                                }
                                if (fid.isNotEmpty()) {
                                    pendingImage = PendingImage(fid, bytes, f.name)
                                    AppLog.log("IMG", "图片已上传 fileId=$fid name=${f.name} size=${bytes.size}")
                                } else {
                                    state.chatError = "图片上传失败：服务端未返回 file_id"
                                }
                            } catch (e: ApiException) {
                                AppLog.error("IMG", "图片上传失败", e)
                                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                                else state.chatError = "图片上传失败：${e.message}"
                            } catch (e: Throwable) {
                                AppLog.error("IMG", "图片上传异常", e)
                                state.chatError = "图片上传失败：${e.message}"
                            } finally {
                                imageUploading = false
                            }
                        }
                    }
                },
                enabled = sessionId.isNotEmpty() && !imageUploading
            ) {
                Text(if (imageUploading) "上传中…" else "图片")
            }
            },
            steeringAction = {
            if (state.busy) {
                    QuietButton(
                        onClick = { doSend(true) },
                        enabled = steerSupported && sessionId.isNotEmpty() && !imageUploading && input.isNotBlank()
                    ) { Text("实时注入") }
            }
            }
        )
    }

    // 只读子代理过程面板：选中后拉取 turns（40404 空态 / 重试 / 加载更早 / Running 2.5s 静默刷新）
    if (selectedRun != null && selectedAgentId != null && sessionId.isNotEmpty()) {
        val profile = state.activeProfile()
        if (profile != null) {
            val loader = remember(sessionKey, selectedAgentId) {
                apiSubagentTranscriptLoader(state.server(profile), state.token(profile), sessionId)
            }
            SubagentReadonlyPanel(
                run = selectedRun,
                loader = loader,
                onDismiss = { selectedSubagent = null },
                isActive = {
                    state.activeSessionId == sessionId && state.activeProfileId == profileId && selectedSubagent != null
                }
            )
        }
    }
}
