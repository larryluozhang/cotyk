package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.hoverable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.interaction.collectIsHoveredAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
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
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.material3.VerticalDivider
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import kotlinx.coroutines.launch

@Composable
fun PlansScreen(state: PlanState, modifier: Modifier = Modifier) {
    val scope = rememberCoroutineScope()
    LaunchedEffect(state.ledgerAddress) { state.reload() }
    LaunchedEffect(state.selectedPlanId) { state.loadSelectedDetail() }
    ExpireLedgerMessage(state.message) { state.message = null }

    Column(modifier.fillMaxSize().background(CanvasBg)) {
        Row(
            Modifier.fillMaxWidth().background(SidebarBg).padding(horizontal = 16.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            val selected = state.selectedPlan
            if (selected != null) {
                QuietButton(onClick = state::backToList, modifier = Modifier.size(36.dp), contentPadding = PaddingValues(8.dp)) {
                    Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "返回计划列表", modifier = Modifier.size(18.dp))
                }
            }
            Text("计划区", style = CotykTypography.pageTitle, color = TextPrimary)
            selected?.let {
                Text(" / ${it.title}", style = CotykTypography.panelTitle, color = TextSecondary, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
            } ?: Spacer(Modifier.weight(1f))
            Text("${state.items.size} 项", style = CotykTypography.numeric, color = TextTertiary)
            QuietButton(
                onClick = { scope.launch { state.reload() } },
                enabled = !state.loading && state.busyKey == null,
                modifier = Modifier.size(36.dp), contentPadding = PaddingValues(8.dp)
            ) { Icon(Icons.Default.Refresh, contentDescription = "刷新计划", modifier = Modifier.size(18.dp)) }
        }
        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        if (state.demoMode) {
            Row(
                Modifier.fillMaxWidth().background(SurfaceDefault).padding(horizontal = 16.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                StatusDot(StatusWarning)
                Text("演示模式 · 当前为本地演示数据，操作不会写入账本", style = CotykTypography.metadata, color = TextSecondary)
            }
        }
        LedgerFeedback(state.error, state.message)
        if (state.loading && state.items.isEmpty()) LedgerLoading("正在同步计划…")
        Box(Modifier.fillMaxWidth().weight(1f)) {
            val plan = state.selectedPlan
            if (plan == null) PlanList(state, scope) else PlanDetail(state, plan, scope)
        }
    }
    state.startConflict?.let { conflict ->
        PlanConflictDialog(conflict, state.selectedPlan, onDismiss = state::dismissConflict)
    }
}

@Composable
private fun PlanStatusChip(plan: PlanItem) {
    val status = plan.planStatus
    val expired = plan.expired
    val color = when {
        expired -> StatusDanger
        plan.dispatchRunning -> StatusSuccess
        status == PlanStatus.PendingApproval || status == PlanStatus.Parked -> StatusWarning
        status == PlanStatus.Ready -> StatusInfo
        status == PlanStatus.Running || status == PlanStatus.Completed -> StatusSuccess
        status == PlanStatus.Blocked -> StatusDanger
        else -> TextTertiary
    }
    val label = when {
        expired -> "已过期"
        plan.dispatchRunning -> "运行中"
        status == PlanStatus.Completed -> "✓ ${plan.statusLabel}"
        else -> plan.statusLabel
    }
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
        if ((status == PlanStatus.Running || plan.dispatchRunning) && !expired) RunStatus(label, color, breathing = true)
        else LedgerStatusChip(label, color, modifier = Modifier.testTag("plan-status-${plan.id}"))
    }
}

@Composable
private fun PlanList(state: PlanState, scope: kotlinx.coroutines.CoroutineScope) {
    if (state.items.isEmpty() && !state.loading) {
        if (state.apiUnavailable && !state.demoMode) {
            // FIX-31：API 不可用给明确空态 + 重试，不再用演示数据冒充。
            Column(Modifier.fillMaxSize().padding(24.dp), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
                Text("账本服务不可达（${ledgerEndpointLabel(state.ledgerAddress)}）", style = CotykTypography.sectionTitle, color = TextPrimary)
                Text(
                    "计划拉取失败（超时、5xx 或网络错误），未加载任何数据。",
                    style = CotykTypography.body, color = TextSecondary, modifier = Modifier.padding(top = 8.dp)
                )
                PrimaryButton(
                    onClick = { scope.launch { state.reload() } },
                    modifier = Modifier.padding(top = 16.dp).testTag("plan-retry")
                ) { Text("重试", style = CotykTypography.label) }
            }
        } else {
            Column(Modifier.fillMaxSize(), verticalArrangement = Arrangement.Center, horizontalAlignment = Alignment.CenterHorizontally) {
                Text("还没有计划", style = CotykTypography.sectionTitle, color = TextPrimary)
                Text("从创意箱落入计划，或由账本创建后，会在这里出现。", style = CotykTypography.body, color = TextSecondary, modifier = Modifier.padding(top = 8.dp))
            }
        }
        return
    }
    LazyColumn(Modifier.fillMaxSize().testTag("plan-list")) {
        items(state.items, key = { it.id }) { plan ->
            PlanListRow(plan, state, scope)
            HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        }
    }
}

@Composable
private fun PlanListRow(plan: PlanItem, state: PlanState, scope: kotlinx.coroutines.CoroutineScope) {
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    Column(
        Modifier.fillMaxWidth().heightIn(min = 64.dp)
            .glassRow(false, hovered, focused).hoverable(interaction)
            .clickable(interactionSource = interaction, indication = null) { state.selectPlan(plan.id) }
            .padding(horizontal = 16.dp, vertical = 10.dp)
            .testTag("plan-row-${plan.id}")
            .semantics { contentDescription = "计划 ${plan.title}，${plan.nodes.size} 个节点，${plan.statusLabel}" },
        verticalArrangement = Arrangement.spacedBy(6.dp)
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            CopyableTitleId(
                title = plan.title, id = plan.id, idLabel = "计划ID",
                style = CotykTypography.panelTitle, color = TextPrimary,
                modifier = Modifier.weight(1f).testTag("plan-title-${plan.id}")
            )
            if (plan.dispatchPlan) LedgerStatusChip("调度", StatusInfo, modifier = Modifier.testTag("plan-dispatch-${plan.id}"))
            PlanStatusChip(plan)
        }
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            val metadata = buildList {
                add(if (plan.dispatchPlan) "调度单" else "${plan.nodes.size} 节点")
                if (plan.scheduledAt.isNotEmpty()) add("定时 ${ledgerTimeLabel(plan.scheduledAt)}")
                if (plan.expired) add("已过期")
                if (plan.blockedReason.isNotEmpty()) add(plan.blockedReason)
            }.joinToString(" · ")
            if (plan.blockedReason.isNotEmpty() || plan.expired) StatusDot(StatusDanger)
            Text(
                metadata, style = CotykTypography.metadata,
                color = if (plan.blockedReason.isNotEmpty() || plan.expired) StatusDanger else TextTertiary,
                maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f)
            )
        }
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Spacer(Modifier.weight(1f))
            // 已启动（started_at 非空）或已完成的计划不再给启动按钮；状态 chip 已在标题行。
            if (!plan.started) PrimaryButton(
                onClick = { scope.launch { state.start(plan) } },
                enabled = state.busyKey == null && plan.planStatus != PlanStatus.Running,
                modifier = Modifier.heightIn(min = 32.dp).testTag("plan-start-${plan.id}")
            ) { Text(if (state.busyKey == "${plan.id}:start") "启动中…" else "启动 ▶", style = CotykTypography.label) }
            if (plan.expired) PrimaryButton(
                onClick = { scope.launch { state.rescheduleExpired(plan) } },
                enabled = state.busyKey == null,
                modifier = Modifier.heightIn(min = 32.dp).testTag("plan-reschedule-${plan.id}")
            ) { Text(if (state.busyKey == "${plan.id}:schedule") "改期中…" else "一键改期 ⏰", style = CotykTypography.label) }
            else PrimaryButton(
                onClick = { state.selectPlan(plan.id); state.showSchedule() },
                modifier = Modifier.heightIn(min = 32.dp).testTag("plan-schedule-${plan.id}")
            ) { Text("定时 ⏰", style = CotykTypography.label) }
            QuietButton(
                onClick = { state.selectPlan(plan.id) },
                enabled = plan.canEditAssignments(),
                modifier = Modifier.heightIn(min = 32.dp).testTag("plan-reassign-${plan.id}"),
                contentPadding = PaddingValues(horizontal = 12.dp, vertical = 6.dp)
            ) { Text("改派", style = CotykTypography.label) }
        }
    }
}

@Composable
private fun PlanDetail(state: PlanState, plan: PlanItem, scope: kotlinx.coroutines.CoroutineScope) {
    Column(Modifier.fillMaxSize()) {
        Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp), verticalAlignment = Alignment.CenterVertically) {
            PlanStatusChip(plan)
            Text("${plan.nodes.size} 个节点 · revision ${plan.revision}", style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.padding(start = 12.dp).weight(1f))
            PrimaryButton(
                onClick = { scope.launch { state.start(plan) } },
                enabled = state.busyKey == null && plan.planStatus != PlanStatus.Running && plan.planStatus != PlanStatus.Completed,
                modifier = Modifier.heightIn(min = 36.dp).testTag("plan-detail-start")
            ) { Text(if (state.runningView) "启动 ▶" else "启动计划 ▶", style = CotykTypography.label) }
        }
        if (plan.scheduledAt.isNotEmpty()) {
            Text("下次执行：${ledgerTimeLabel(plan.scheduledAt)}", style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.padding(horizontal = 16.dp))
        }
        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline, modifier = Modifier.padding(top = 8.dp))
        // 三栏最低宽度保证节点、表单、历史可读；小窗口横向滚动而不是把正文压成竖排。
        Row(Modifier.fillMaxSize().horizontalScroll(rememberScrollState())) {
            Column(Modifier.width(360.dp).fillMaxHeight()) {
                PlanPanelTitle("节点 DAG", "依赖未完成时灰显并锁定")
                PlanDag(plan, state.selectedNodeId, state::selectNode)
            }
            VerticalDivider(color = BorderSubtle, thickness = Dp.Hairline)
            Column(Modifier.width(300.dp).fillMaxHeight()) {
                PlanPanelTitle("节点属性", if (plan.canEditAssignments()) "未启动时可改派" else "运行后不可改派")
                PlanProperties(state, plan, scope)
            }
            VerticalDivider(color = BorderSubtle, thickness = Dp.Hairline)
            Column(Modifier.width(300.dp).fillMaxHeight()) {
                PlanPanelTitle("运行历史", "关联 attempts 事件流水")
                PlanHistory(plan)
            }
        }
    }
}

@Composable
private fun PlanPanelTitle(title: String, subtitle: String) {
    Column(Modifier.fillMaxWidth().padding(16.dp)) {
        Text(title, style = CotykTypography.panelTitle, color = TextPrimary)
        Text(subtitle, style = CotykTypography.metadata, color = TextTertiary)
    }
}

@Composable
private fun PlanDag(plan: PlanItem, selectedNodeId: String, onSelect: (String) -> Unit) {
    if (plan.nodes.isEmpty()) {
        Text("此计划没有节点", style = CotykTypography.body, color = TextSecondary, modifier = Modifier.padding(16.dp))
        return
    }
    val nodesById = plan.nodes.associateBy { it.id }
    val depths = planDagDepths(plan.nodes)
    // 连续画布纵向列表：按拓扑深度缩进，依赖用 1px BorderSubtle 缩进线表达，不再画连线图。
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 4.dp).testTag("plan-dag")) {
        plan.nodes.sortedBy { depths[it.id] ?: 0 }.forEach { node ->
            val depth = depths[node.id] ?: 0
            DagNodeRow(node, plan, plan.isNodeLocked(node), selectedNodeId == node.id, nodesById, depth, onSelect)
        }
    }
}

@Composable
private fun DagNodeRow(
    node: PlanNode,
    plan: PlanItem,
    locked: Boolean,
    selected: Boolean,
    nodesById: Map<String, PlanNode>,
    depth: Int,
    onSelect: (String) -> Unit
) {
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    Row(
        Modifier.fillMaxWidth().height(IntrinsicSize.Min).heightIn(min = 36.dp)
            .glassRow(selected, hovered, focused).hoverable(interaction)
            .selectable(selected = selected, interactionSource = interaction, indication = null, role = Role.Button, onClick = { onSelect(node.id) })
            .testTag("plan-node-${node.id}")
            .semantics { contentDescription = "${node.title}，${if (locked) "依赖未满足，已锁定" else "依赖已满足"}" },
        verticalAlignment = Alignment.CenterVertically
    ) {
        // 依赖缩进：每层 16dp，缩进区左缘画 1px BorderSubtle 竖线
        Box(Modifier.width((depth * 16).dp).fillMaxHeight().drawBehind {
            for (level in 1..depth) {
                val x = (level * 16 - 8).dp.toPx()
                drawRect(BorderSubtle, topLeft = Offset(x, 0f), size = Size(1.dp.toPx(), size.height))
            }
        })
        StatusDot(
            when (node.status) {
                "running" -> StatusSuccess
                "blocked", "failed" -> StatusDanger
                "completed" -> StatusSuccess
                "ready" -> StatusInfo
                else -> StatusWarning
            }
        )
        Column(Modifier.weight(1f).padding(horizontal = 8.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                if (locked) Text("🔒", style = CotykTypography.metadata)
                Text(node.title, style = CotykTypography.body, color = if (locked) TextTertiary else TextPrimary, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
            }
            val dependencyText = node.dependencies.joinToString("、") { id -> nodesById[id]?.title ?: id }
            if (dependencyText.isNotEmpty()) Text("依赖：$dependencyText", style = CotykTypography.metadata, color = TextTertiary, maxLines = 1, overflow = TextOverflow.Ellipsis)
            Text(nodeStatusLabel(node.status), style = CotykTypography.metadata, color = TextSecondary)
        }
        Text(node.target.label, style = CotykTypography.metadata, color = TextTertiary, maxLines = 1, modifier = Modifier.padding(end = 8.dp))
    }
}

private fun nodeStatusLabel(status: String): String = when (PlanStatus.from(status)?.wireValue ?: status) {
    "pending", "pending_approval" -> "待执行"
    "ready" -> "就绪"
    "running" -> "● 运行中"
    "blocked", "failed" -> "! 阻塞 / ${status}"
    "completed" -> "✓ 完成"
    else -> status.ifEmpty { "未知" }
}

/** 拓扑分层：环或缺失上游不递归溢出，异常节点放入末层并保留依赖文字供排查。 */
internal fun planDagDepths(nodes: List<PlanNode>): Map<String, Int> {
    val ids = nodes.mapTo(HashSet()) { it.id }
    val depths = LinkedHashMap<String, Int>()
    fun depth(node: PlanNode, visiting: Set<String>): Int {
        depths[node.id]?.let { return it }
        if (node.id in visiting) return 0
        val dependencies = node.dependencies.filter { it in ids }
        val value = if (dependencies.isEmpty()) 0 else dependencies.maxOf { id ->
            nodes.first { it.id == id }.let { depth(it, visiting + node.id) }
        } + 1
        depths[node.id] = value
        return value
    }
    nodes.forEach { depth(it, emptySet()) }
    return depths
}

@Composable
private fun PlanProperties(state: PlanState, plan: PlanItem, scope: kotlinx.coroutines.CoroutineScope) {
    val node = state.selectedNode
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        if (node == null) {
            Text("选择左侧节点查看属性", style = CotykTypography.body, color = TextSecondary)
            return@Column
        }
        CopyableTitleId(
            title = node.title, id = node.id, idLabel = "节点ID",
            style = CotykTypography.panelTitle, color = TextPrimary
        )
        CopyableText("节点 ID：${node.id}", style = CotykTypography.metadata, color = TextTertiary, copyLabel = "复制节点 ID")
        if (node.taskId.isNotEmpty()) Text("关联任务：${node.taskId}", style = CotykTypography.metadata, color = TextTertiary)
        if (node.description.isNotEmpty()) Text(node.description, style = CotykTypography.body, color = TextSecondary)
        Text("执行落点", style = CotykTypography.label, color = TextSecondary)
        TargetDropdown("主机", node.host, planTargets.map { it.host }.distinct(), plan.canEditAssignments() && state.busyKey == null, "plan-host") { host ->
            val target = PlanTarget(host, node.agent)
            scope.launch { state.reassign(plan, node, target) }
        }
        TargetDropdown("Agent", node.agent, planTargets.map { it.agent }.distinct(), plan.canEditAssignments() && state.busyKey == null, "plan-agent") { agent ->
            val target = PlanTarget(node.host, agent)
            scope.launch { state.reassign(plan, node, target) }
        }
        if (!plan.canEditAssignments()) Text("计划已启动或完成，不能改派。", style = CotykTypography.metadata, color = TextTertiary)
        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        Text("一次性定时", style = CotykTypography.label, color = TextSecondary)
        var time by remember(plan.id) { mutableStateOf(defaultPlanTime()) }
        if (state.scheduleVisible) {
            LedgerInput(
                value = time, onValueChange = { time = it }, placeholder = "yyyy-MM-dd HH:mm（北京时间）",
                modifier = Modifier.testTag("plan-time"), enabled = state.busyKey == null
            )
            QuietButton(onClick = {
                time = nextFreeWindow()
            }, enabled = state.busyKey == null, modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp).testTag("plan-free-window")) {
                Text("免费窗（23:00–次日 09:00）· 23:00", style = CotykTypography.label)
            }
            PrimaryButton(
                onClick = { scope.launch { state.schedule(plan, time) } },
                enabled = state.busyKey == null,
                modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp).testTag("plan-schedule-confirm")
            ) { Text("保存一次性定时", style = CotykTypography.label) }
        } else {
            QuietButton(onClick = state::showSchedule, modifier = Modifier.fillMaxWidth().heightIn(min = 36.dp).testTag("plan-schedule-open")) {
                Text("设置定时 ⏰", style = CotykTypography.label)
            }
        }
        Text("时间按北京时间保存为带 +08:00 偏移的 ISO；不会重复执行。", style = CotykTypography.metadata, color = TextTertiary)
    }
}

@Composable
private fun TargetDropdown(label: String, value: String, choices: List<String>, enabled: Boolean, tag: String, onSelect: (String) -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    Box {
        // 规范下拉控件：SurfaceRaised 底 + BorderDefault 边，标签/值分色
        Row(
            Modifier.fillMaxWidth().heightIn(min = 36.dp).clip(ShapeMd)
                .background(SurfaceRaised, ShapeMd)
                .border(1.dp, if (enabled) BorderDefault else BorderSubtle, ShapeMd)
                .clickable(enabled = enabled, interactionSource = remember { MutableInteractionSource() }, indication = null, role = Role.Button) { expanded = true }
                .padding(horizontal = 12.dp, vertical = 8.dp)
                .testTag(tag),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            Text("$label：$value", style = CotykTypography.label, color = if (enabled) TextPrimary else TextTertiary, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
            Text(if (enabled) "▾" else "🔒", style = CotykTypography.metadata, color = TextTertiary)
        }
        QuietMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            for (choice in choices) QuietMenuItem(text = { Text(choice) }, onClick = {
                expanded = false
                if (choice != value) onSelect(choice)
            })
        }
    }
}

@Composable
private fun PlanHistory(plan: PlanItem) {
    val events = plan.history
    if (events.isEmpty()) {
        Text("尚无 attempts 运行事件", style = CotykTypography.body, color = TextSecondary, modifier = Modifier.padding(16.dp))
        return
    }
    // 垂直时间线：贯通竖线 + 节点圆点 + 12sp 事件文本，事件间不再加分隔线。
    LazyColumn(Modifier.fillMaxSize().testTag("plan-history")) {
        itemsIndexed(events) { index, event ->
            val color = if (event.status == "failed" || event.status == "blocked") StatusDanger else if (event.status == "running") StatusSuccess else StatusInfo
            Row(Modifier.fillMaxWidth().height(IntrinsicSize.Min), verticalAlignment = Alignment.Top) {
                Box(
                    Modifier.width(20.dp).fillMaxHeight().padding(top = 6.dp).drawBehind {
                        val centerX = size.width / 2f
                        if (index > 0) drawLine(BorderSubtle, Offset(centerX, 0f), Offset(centerX, 6.dp.toPx()), strokeWidth = 1.dp.toPx())
                        if (index < events.size - 1) drawLine(BorderSubtle, Offset(centerX, 6.dp.toPx()), Offset(centerX, size.height), strokeWidth = 1.dp.toPx())
                    },
                    contentAlignment = Alignment.TopCenter
                ) { StatusDot(color) }
                Column(Modifier.weight(1f).padding(horizontal = 8.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                    Text(event.kind.ifEmpty { event.status }.ifEmpty { "事件" }, style = CotykTypography.metadata, color = TextSecondary)
                    if (event.nodeId.isNotEmpty()) Text(plan.nodeLabel(event.nodeId), style = CotykTypography.metadata, color = TextTertiary)
                    if (event.message.isNotEmpty()) Text(event.message, style = CotykTypography.metadata, color = TextSecondary)
                    if (event.attemptId.isNotEmpty()) Text("attempt ${event.attemptId}", style = CotykTypography.metadata, color = TextTertiary)
                    if (event.createdAt.isNotEmpty()) Text(ledgerTimeLabel(event.createdAt), style = CotykTypography.numeric, color = TextTertiary)
                }
            }
        }
    }
}

@Composable
private fun PlanConflictDialog(conflict: PlanStartConflict, plan: PlanItem?, onDismiss: () -> Unit) {
    AlertDialog(
        onDismissRequest = onDismiss,
        modifier = Modifier.widthIn(min = 400.dp, max = 560.dp).dialogShadow().testTag("plan-conflict-dialog"),
        shape = ShapeLg, containerColor = SurfaceOverlay, tonalElevation = 0.dp,
        title = { Text("无法启动 · 尚缺 ${conflict.missing.size} 项", style = CotykTypography.sectionTitle, color = TextPrimary) },
        text = {
            // FIX-DIALOG-1：限高+滚动，窗口小时弹窗不超出可视区、按钮保持可达
            Column(Modifier.heightIn(max = dialogTextMaxHeight()).verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(conflict.message, style = CotykTypography.body, color = TextSecondary)
                Text("请完成以下缺项后再启动：", style = CotykTypography.label, color = TextSecondary)
                conflict.missing.forEachIndexed { index, reason ->
                    Row(Modifier.fillMaxWidth().testTag("plan-conflict-$index"), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        StatusDot(StatusDanger)
                        Text(reason, style = CotykTypography.body, color = TextPrimary, modifier = Modifier.weight(1f))
                    }
                }
                if (conflict.approvalRequired) Text("计划批准请到 Owner Inbox 处理。", style = CotykTypography.metadata, color = StatusWarning)
                plan?.let { Text("计划：${it.title}", style = CotykTypography.metadata, color = TextTertiary) }
            }
        },
        confirmButton = { PrimaryButton(onClick = onDismiss, modifier = Modifier.testTag("plan-conflict-close")) { Text("知道了", style = CotykTypography.label) } }
    )
}

private val planTimeFormat: DateTimeFormatter = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")

internal fun defaultPlanTime(now: LocalDateTime = LocalDateTime.now(ZoneId.of("Asia/Shanghai"))): String =
    now.plusHours(1).withMinute(0).withSecond(0).withNano(0).format(planTimeFormat)

internal fun nextFreeWindow(now: LocalDateTime = LocalDateTime.now(ZoneId.of("Asia/Shanghai"))): String {
    val today = now.toLocalDate().atTime(23, 0)
    return (if (now.isBefore(today)) today else today.plusDays(1)).format(planTimeFormat)
}
