package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.focusable
import androidx.compose.foundation.gestures.scrollBy
import androidx.compose.foundation.hoverable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.interaction.collectIsHoveredAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Popup
import androidx.compose.ui.window.PopupProperties
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.filter
import androidx.compose.runtime.snapshotFlow
import kotlinx.coroutines.launch

/**
 * 主对话流内的子代理状态卡片（对齐 ToolActivityRow 几何：560.dp 上限、32.dp 水平 padding）。
 * 状态双通道：StatusDot（呼吸/静态）+ 明确文字「工作中 / 已完成 ✓」，状态切换固定尺寸零位移。
 */
@Composable
internal fun SubagentWorkingCard(
    run: SubagentRun,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    val running = run.status == SubagentStatus.Running
    val failed = run.status == SubagentStatus.Failed
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    val shape: RoundedCornerShape = ShapeSm
    val usage = subagentUsageLabel(run)
    Row(
        modifier = modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 4.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Row(
            modifier = Modifier
                .widthIn(max = 560.dp)
                .background(if (hovered) SurfaceHover else SurfaceRaised, shape)
                .clip(shape)
                .focusRing(focused, shape)
                .hoverable(interaction)
                .clickable(
                    interactionSource = interaction,
                    indication = null,
                    role = Role.Button,
                    onClick = onClick
                )
                .onPreviewKeyEvent { event ->
                    if (event.type == KeyEventType.KeyDown && (event.key == Key.Enter || event.key == Key.NumPadEnter || event.key == Key.Spacebar)) {
                        onClick()
                        true
                    } else false
                }
                .focusable(interactionSource = interaction)
                .testTag("subagent-card-${run.agentId}")
                .semantics(mergeDescendants = true) {
                    contentDescription = subagentAccessibilityLabel(run)
                }
                .heightIn(min = 36.dp)
                .padding(horizontal = 12.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            StatusDot(
                when {
                    running -> StatusInfo
                    failed -> StatusDanger
                    else -> StatusSuccess
                },
                breathing = running
            )
            Spacer(Modifier.width(8.dp))
            Text(
                subagentStatusLabel(run),
                style = CotykTypography.label,
                color = if (failed) StatusDanger else TextPrimary,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f, fill = false).testTag("subagent-card-label")
            )
            if (failed && run.errorMessage.isNotEmpty()) {
                Spacer(Modifier.width(8.dp))
                Text(
                    run.errorMessage,
                    style = CotykTypography.metadata,
                    color = StatusDanger,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f, fill = false).testTag("subagent-card-error")
                )
            }
            if (usage != null) {
                Spacer(Modifier.width(12.dp))
                Text(
                    usage,
                    style = CotykTypography.numeric,
                    color = TextTertiary,
                    maxLines = 1,
                    modifier = Modifier.testTag("subagent-card-usage")
                )
            }
            Spacer(Modifier.width(8.dp))
            // 固定右侧操作槽宽度：运行中箭头 / 终态「查看过程 ›」切换时左侧文字与用量零位移
            Box(modifier = Modifier.width(72.dp), contentAlignment = Alignment.CenterEnd) {
                if (running) {
                    CollapseChevron(expanded = false)
                } else {
                    Text(
                        "查看过程 ›",
                        style = CotykTypography.metadata,
                        color = InteractionAccent,
                        maxLines = 1
                    )
                }
            }
        }
    }
}

/** 对话页顶部常驻子代理摘要条：无子代理时不渲染、不占空间；点击展开/定位到消息流底部子代理卡片列表。 */
@Composable
internal fun SubagentSummaryBar(
    runs: List<SubagentRun>,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    expanded: Boolean = false
) {
    if (runs.isEmpty()) return
    val running = runs.count { it.status == SubagentStatus.Running }
    val failed = runs.count { it.status == SubagentStatus.Failed }
    val dotColor = when {
        running > 0 -> StatusInfo
        failed > 0 -> StatusDanger
        else -> StatusSuccess
    }
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    Row(
        modifier = modifier
            .fillMaxWidth()
            .padding(horizontal = 32.dp, vertical = 4.dp)
            .background(if (hovered) SurfaceHover else SurfaceRaised, ShapeSm)
            .clip(ShapeSm)
            .focusRing(focused, ShapeSm)
            .hoverable(interaction)
            .clickable(
                interactionSource = interaction,
                indication = null,
                role = Role.Button,
                onClick = onClick
            )
            .onPreviewKeyEvent { event ->
                if (event.type == KeyEventType.KeyDown && (event.key == Key.Enter || event.key == Key.NumPadEnter || event.key == Key.Spacebar)) {
                    onClick()
                    true
                } else false
            }
            .focusable(interactionSource = interaction)
            .testTag("subagent-summary-bar")
            .semantics(mergeDescendants = true) {
                contentDescription = subagentSummaryLabel(runs)
            }
            .heightIn(min = 32.dp)
            .padding(horizontal = 12.dp, vertical = 6.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        StatusDot(dotColor, breathing = running > 0)
        Text(
            subagentSummaryLabel(runs),
            style = CotykTypography.metadata,
            color = TextSecondary,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier.weight(1f).testTag("subagent-summary-label")
        )
        CollapseChevron(expanded = expanded)
    }
}

/** 子代理卡片列表：可内嵌在常驻摘要条下方，或作为消息流末尾独立 section */
@Composable
internal fun SubagentCardList(
    runs: List<SubagentRun>,
    onSelect: (SubagentRun) -> Unit,
    modifier: Modifier = Modifier,
    showHeader: Boolean = false,
    horizontalPadding: androidx.compose.ui.unit.Dp = 0.dp
) {
    if (runs.isEmpty()) return
    Column(
        modifier = modifier.fillMaxWidth().padding(horizontal = horizontalPadding).testTag("subagent-section"),
        verticalArrangement = Arrangement.spacedBy(2.dp)
    ) {
        if (showHeader) {
            Row(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 2.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text("子代理过程（${runs.size}）", style = MetadataTextStyle)
            }
        }
        runs.forEach { run ->
            key(run.agentId) {
                SubagentWorkingCard(run = run, onClick = { onSelect(run) })
            }
        }
    }
}

/** 对话流内联错误提示条：turn / llm 失败时明确展示原因（StatusDanger 状态点 + 标题 + 错误摘要） */
@Composable
internal fun ErrorBanner(
    title: String,
    detail: String,
    modifier: Modifier = Modifier,
    onDismiss: (() -> Unit)? = null
) {
    Row(
        modifier = modifier
            .fillMaxWidth()
            .padding(horizontal = 32.dp, vertical = 4.dp)
            .testTag("chat-error-banner"),
        verticalAlignment = Alignment.Top
    ) {
        Row(
            modifier = Modifier
                .widthIn(max = 680.dp)
                .background(SurfaceRaised, ShapeSm)
                .padding(horizontal = 12.dp, vertical = 8.dp),
            verticalAlignment = Alignment.Top,
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            Box(modifier = Modifier.padding(top = 6.dp)) { StatusDot(StatusDanger) }
            Column(modifier = Modifier.weight(1f)) {
                Text(title, style = CotykTypography.label, color = StatusDanger, modifier = Modifier.testTag("chat-error-title"))
                if (detail.isNotBlank()) {
                    Spacer(Modifier.height(2.dp))
                    Text(
                        detail,
                        style = CotykTypography.body,
                        color = TextSecondary,
                        modifier = Modifier.testTag("chat-error-detail")
                    )
                }
            }
            if (onDismiss != null) {
                QuietButton(
                    onClick = onDismiss,
                    modifier = Modifier.semantics { contentDescription = "关闭错误提示" }.testTag("chat-error-dismiss"),
                    contentPadding = PaddingValues(horizontal = 8.dp, vertical = 2.dp)
                ) { Text("✕", style = CotykTypography.metadata) }
            }
        }
    }
}

/**
 * 同窗口居中只读子代理过程面板（复用 InboxScreen 验证过的 Popup + 半透明遮罩，不用 AlertDialog 缓存槽）。
 * 宽 min(720.dp, 窗口宽*0.85)，高 min(560.dp, 窗口高*0.8)；Esc / 点击遮罩 / 关闭按钮退出。
 */
@Composable
internal fun SubagentReadonlyPanel(
    run: SubagentRun,
    loader: SubagentTranscriptLoader,
    onDismiss: () -> Unit,
    modifier: Modifier = Modifier,
    isActive: () -> Boolean = { true },
    pageSize: Int = 50,
    panelState: SubagentPanelState? = null
) {
    val density = LocalDensity.current
    val containerSize = LocalWindowInfo.current.containerSize
    val windowWidth = with(density) { containerSize.width.toDp() }
    val windowHeight = with(density) { containerSize.height.toDp() }
    val panelWidth = if (windowWidth > 0.dp) minOf(720.dp, windowWidth * 0.85f) else 720.dp
    val panelHeight = if (windowHeight > 0.dp) minOf(560.dp, windowHeight * 0.8f) else 560.dp

    key(run.agentId) {
        val holder = panelState ?: remember(run.agentId, loader) { SubagentPanelState(run.agentId, loader, pageSize) }
        val scope = rememberCoroutineScope()
        val listState = rememberLazyListState()
        var panelNearBottom by remember(run.agentId) { mutableStateOf(true) }

        LaunchedEffect(run.agentId, loader) {
            holder.loadInitial()
            if (holder.turns.isNotEmpty()) {
                // 等首帧 LazyColumn 完成测量后再定位到最新 turn
                withFrameNanos { }
                scrollSubagentListToEnd(listState)
            }
        }

        val displayType = run.subagentType.ifEmpty { holder.metaSubagentType }.ifEmpty { "agent" }
        val panelFocus = remember { FocusRequester() }

        Popup(
            alignment = Alignment.Center,
            onDismissRequest = onDismiss,
            properties = PopupProperties(focusable = true, dismissOnBackPress = true, dismissOnClickOutside = true)
        ) {
            // 遮罩：点击空白关闭（复用 InboxScreen 验证过的结构）
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .background(Color(0x66000000))
                    .onPreviewKeyEvent { event ->
                        if (event.type == KeyEventType.KeyDown && event.key == Key.Escape) {
                            onDismiss()
                            true
                        } else false
                    }
                    .clickable(onClick = onDismiss)
                    .testTag("subagent-panel-scrim"),
                contentAlignment = Alignment.Center
            ) {
                LaunchedEffect(Unit) {
                    // 等 Popup 内容完成布局后再请求焦点，确保 Esc 由面板直接消费
                    withFrameNanos { }
                    runCatching { panelFocus.requestFocus() }
                }
                Column(
                    modifier = modifier
                        .width(panelWidth)
                        .height(panelHeight)
                        .dialogShadow()
                        .background(SurfaceOverlay, ShapeLg)
                        .clip(ShapeLg)
                        .focusRequester(panelFocus)
                        .focusable()
                        .onPreviewKeyEvent { event ->
                            if (event.type == KeyEventType.KeyDown && event.key == Key.Escape) {
                                onDismiss()
                                true
                            } else false
                        }
                        .clickable(onClick = {}) // 消费面板内点击，防穿透到遮罩
                        .padding(16.dp)
                        .testTag("subagent-panel")
                ) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(8.dp)
                    ) {
                        Text(
                            "子代理过程 · $displayType",
                            style = CotykTypography.panelTitle,
                            color = TextPrimary,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.weight(1f)
                        )
                        LedgerStatusChip("只读", StatusInfo, modifier = Modifier.testTag("subagent-readonly-badge"))
                        QuietButton(
                            onClick = onDismiss,
                            modifier = Modifier
                                .semantics { contentDescription = "关闭" }
                                .testTag("subagent-panel-close"),
                            contentPadding = PaddingValues(horizontal = 10.dp, vertical = 4.dp)
                        ) {
                            Text("✕", style = CotykTypography.label)
                        }
                    }
                    Text(
                        run.agentId,
                        style = CotykTypography.metadata,
                        color = TextTertiary,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.fillMaxWidth().padding(top = 2.dp)
                    )
                    if (run.status == SubagentStatus.Failed && run.errorMessage.isNotEmpty()) {
                        Spacer(Modifier.height(8.dp))
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            modifier = Modifier.fillMaxWidth().testTag("subagent-panel-error-banner")
                        ) {
                            StatusDot(StatusDanger)
                            Text(
                                "失败原因：${run.errorMessage}",
                                style = CotykTypography.body,
                                color = StatusDanger,
                                maxLines = 3,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    }
                    val effectiveDescription = holder.description.ifEmpty { run.description }
                    if (effectiveDescription.isNotEmpty()) {
                        Spacer(Modifier.height(8.dp))
                        Text(
                            effectiveDescription,
                            style = CotykTypography.body,
                            color = TextSecondary,
                            maxLines = 3,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.fillMaxWidth().testTag("subagent-panel-description")
                        )
                    }
                    Spacer(Modifier.height(8.dp))
                    HorizontalDivider(color = BorderSubtle)
                    Box(modifier = Modifier.fillMaxWidth().weight(1f)) {
                        when (holder.status) {
                            SubagentPanelState.Status.Loading -> {
                                Row(
                                    modifier = Modifier.fillMaxSize().padding(24.dp).testTag("subagent-panel-loading"),
                                    horizontalArrangement = Arrangement.Center,
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    CircularProgressIndicator(Modifier.size(18.dp), color = InteractionAccent, strokeWidth = 2.dp)
                                    Spacer(Modifier.width(8.dp))
                                    Text("加载子代理过程…", style = CotykTypography.body, color = TextTertiary)
                                }
                            }
                            SubagentPanelState.Status.Empty -> {
                                Box(modifier = Modifier.fillMaxSize().padding(24.dp), contentAlignment = Alignment.Center) {
                                    Text(
                                        "子代理尚未产出可读取的转录",
                                        style = CotykTypography.body,
                                        color = TextTertiary,
                                        modifier = Modifier.testTag("subagent-panel-empty")
                                    )
                                }
                            }
                            SubagentPanelState.Status.Error -> {
                                Column(
                                    modifier = Modifier.fillMaxSize().padding(24.dp),
                                    horizontalAlignment = Alignment.CenterHorizontally,
                                    verticalArrangement = Arrangement.Center
                                ) {
                                    Text(
                                        holder.errorMessage,
                                        style = CotykTypography.body,
                                        color = TextTertiary,
                                        modifier = Modifier.testTag("subagent-panel-error")
                                    )
                                    Spacer(Modifier.height(12.dp))
                                    QuietButton(
                                        onClick = { scope.launch { holder.loadInitial() } },
                                        accent = true,
                                        modifier = Modifier.testTag("subagent-panel-retry")
                                    ) { Text("重试") }
                                }
                            }
                            SubagentPanelState.Status.Ready -> {
                                SubagentTranscriptList(
                                    holder = holder,
                                    listState = listState,
                                    onNearBottomChanged = { panelNearBottom = it },
                                    onLoadOlder = { onScrollGuard ->
                                        val firstIndex = listState.firstVisibleItemIndex
                                        val firstOffset = listState.firstVisibleItemScrollOffset
                                        val added = holder.loadOlder()
                                        if (added > 0) {
                                            listState.scrollToItem(firstIndex + added, firstOffset)
                                        }
                                        onScrollGuard()
                                    }
                                )
                            }
                        }
                    }
                }
            }
        }

        // Running 期间每 2.5s 静默刷新最新页；Finished 或面板关闭（组合退出）即停止
        LaunchedEffect(run.agentId, run.status, holder) {
            if (run.status != SubagentStatus.Running) return@LaunchedEffect
            while (true) {
                delay(2_500)
                if (!isActive()) break
                val beforeCount = holder.turns.size
                val wasNearBottom = panelNearBottom
                holder.refreshLatest()
                if (wasNearBottom && holder.turns.size > beforeCount) {
                    withFrameNanos { }
                    scrollSubagentListToEnd(listState)
                }
            }
        }
    }
}

private suspend fun scrollSubagentListToEnd(listState: LazyListState) {
    val last = listState.layoutInfo.totalItemsCount - 1
    if (last < 0) return
    listState.scrollToItem(last)
    withFrameNanos { }
    val info = listState.layoutInfo
    val tail = info.visibleItemsInfo.lastOrNull() ?: return
    val overflow = tail.offset + tail.size - info.viewportEndOffset
    if (overflow > 0) listState.scrollBy(overflow.toFloat())
}

@Composable
private fun SubagentTranscriptList(
    holder: SubagentPanelState,
    listState: LazyListState,
    onNearBottomChanged: (Boolean) -> Unit,
    onLoadOlder: suspend (() -> Unit) -> Unit
) {
    val scope = rememberCoroutineScope()
    LaunchedEffect(listState) {
        snapshotFlow {
            val info = listState.layoutInfo
            val last = info.visibleItemsInfo.lastOrNull()
            last == null || last.index >= info.totalItemsCount - 1 &&
                last.offset + last.size <= info.viewportEndOffset + 60
        }.distinctUntilChanged().collect { onNearBottomChanged(it) }
    }
    LazyColumn(
        state = listState,
        modifier = Modifier.fillMaxSize().testTag("subagent-transcript-list"),
        contentPadding = PaddingValues(vertical = 8.dp)
    ) {
        if (holder.hasMore || holder.loadingOlder) {
            item(key = "subagent-load-older", contentType = "status") {
                Row(
                    modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                    horizontalArrangement = Arrangement.Center,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    if (holder.loadingOlder) {
                        CircularProgressIndicator(Modifier.size(16.dp), color = InteractionAccent, strokeWidth = 2.dp)
                        Spacer(Modifier.width(6.dp))
                        Text("加载中…", style = MetadataTextStyle)
                    } else {
                        QuietButton(
                            onClick = { scope.launch { onLoadOlder {} } },
                            accent = true,
                            modifier = Modifier.testTag("subagent-load-older")
                        ) { Text("加载更早") }
                    }
                }
            }
        } else if (holder.olderLoadedOnce) {
            item(key = "subagent-no-more", contentType = "status") {
                Row(modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp), horizontalArrangement = Arrangement.Center) {
                    Text("没有更早的记录了", style = MetadataTextStyle)
                }
            }
        }
        if (holder.olderError.isNotEmpty()) {
            item(key = "subagent-older-error", contentType = "status") {
                Row(
                    modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
                    horizontalArrangement = Arrangement.Center,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(holder.olderError, style = MetadataTextStyle)
                    Spacer(Modifier.width(8.dp))
                    QuietButton(onClick = { scope.launch { onLoadOlder {} } }, accent = true) { Text("重试") }
                }
            }
        }
        items(
            items = holder.turns,
            key = { "turn-${it.ordinal}" },
            contentType = { "turn" }
        ) { turn ->
            Column(modifier = Modifier.fillMaxWidth().testTag("subagent-turn-${turn.ordinal}")) {
                turn.items.forEachIndexed { index, item ->
                    key(item.itemId.ifEmpty { "${turn.ordinal}-$index" }) {
                        val display = mapSubagentTurnItem(turn.ordinal, index, item)
                        if (display != null) {
                            when (display.kind) {
                                SubagentDisplayKind.Tool -> ToolActivityRow(
                                    display.toolName,
                                    display.text,
                                    done = display.toolDone
                                )
                                else -> MessageBubble(
                                    role = display.role,
                                    text = display.text,
                                    imageFileIds = display.imageFileIds,
                                    parseImmediate = true
                                )
                            }
                        }
                    }
                }
            }
        }
    }
}
