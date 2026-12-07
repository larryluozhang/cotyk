package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.hoverable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.interaction.collectIsHoveredAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.AccountCircle
import androidx.compose.material.icons.filled.Star
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CheckboxDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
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
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

@Composable
internal fun IdeaCaptureField(ideas: IdeasState, scope: CoroutineScope, focusRequester: FocusRequester? = null) {
    ExpireLedgerMessage(ideas.message) { ideas.message = null }
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp)) {
        LedgerInput(
            value = ideas.draft,
            onValueChange = { ideas.draft = it },
            placeholder = "记个创意，回车留档",
            modifier = Modifier.testTag("idea-capture").then(if (focusRequester != null) Modifier.focusRequester(focusRequester) else Modifier),
            onSubmit = { scope.launch { ideas.capture() } },
            trailing = {
                if (ideas.saving) {
                    CircularProgressIndicator(Modifier.size(16.dp), color = InteractionAccent, strokeWidth = 2.dp)
                } else {
                    QuietButton(
                        onClick = { scope.launch { ideas.capture() } },
                        enabled = ideas.draft.isNotBlank(),
                        modifier = Modifier.size(24.dp).testTag("idea-save"),
                        contentPadding = PaddingValues(2.dp)
                    ) {
                        Icon(Icons.Default.Add, contentDescription = "保存创意原文", modifier = Modifier.size(16.dp))
                    }
                }
            }
        )
        val hint = when {
            ideas.saving -> "正在留档…"
            ideas.error?.startsWith("留档失败") == true -> ideas.error
            ideas.message?.startsWith("已留档") == true -> "✓ 已留档 · 原文保留"
            else -> "不改写，不打断当前会话"
        }
        Text(hint.orEmpty(), style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.padding(top = 4.dp))
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun IdeasScreen(ideas: IdeasState, onBack: () -> Unit) {
    val scope = rememberCoroutineScope()
    var planDialog by remember { mutableStateOf(false) }
    var taskTitle by remember { mutableStateOf("") }
    var rejectDialog by remember { mutableStateOf(false) }
    LaunchedEffect(ideas.ledgerAddress) {
        planDialog = false
        rejectDialog = false
        ideas.reload()
    }
    ExpireLedgerMessage(ideas.message) { ideas.message = null }

    Column(Modifier.fillMaxSize().background(Canvas)) {
        Row(
            Modifier.fillMaxWidth().background(SidebarBg).padding(horizontal = 16.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            QuietButton(onClick = onBack, modifier = Modifier.size(36.dp), contentPadding = PaddingValues(8.dp)) {
                Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "返回会话", modifier = Modifier.size(18.dp))
            }
            Text("创意箱", style = CotykTypography.pageTitle, color = TextPrimary, modifier = Modifier.weight(1f))
            QuietButton(
                onClick = { ideas.changeTriageMode(!ideas.triageMode) },
                enabled = !ideas.triaging,
                modifier = Modifier.testTag("idea-triage-mode")
            ) { Text(if (ideas.triageMode) "退出分诊" else "批量分诊") }
            QuietButton(
                onClick = { scope.launch { ideas.reload() } },
                enabled = !ideas.loading && !ideas.triaging,
                modifier = Modifier.size(36.dp), contentPadding = PaddingValues(8.dp)
            ) { Icon(Icons.Default.Refresh, contentDescription = "刷新创意箱", modifier = Modifier.size(18.dp)) }
        }
        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        Text("先留住原文，再决定下一步。", style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.padding(16.dp))
        FlowRow(Modifier.fillMaxWidth().padding(horizontal = 16.dp), horizontalArrangement = Arrangement.spacedBy(4.dp)) {
            for (filter in IdeaFilter.entries) {
                val count = ideas.items.count { filter.status == null || it.status == filter.status }
                QuietButton(
                    onClick = { ideas.selectFilter(filter) },
                    enabled = !ideas.triaging,
                    modifier = Modifier.background(if (ideas.filter == filter) SurfaceSelected else Color.Transparent, ShapeSm)
                        .drawBehind { if (ideas.filter == filter) drawRect(InteractionAccent, topLeft = Offset(0f, size.height - 2.dp.toPx()), size = Size(size.width, 2.dp.toPx())) }
                        .testTag("idea-filter-${filter.name}")
                ) {
                    Text(if (ideas.filter == filter) "✓" else "", style = CotykTypography.label, modifier = Modifier.width(16.dp))
                    Text("${filter.label} $count", style = CotykTypography.label)
                }
            }
        }
        LedgerFeedback(ideas.error, ideas.message)
        if (ideas.loading) LedgerLoading("正在同步创意…")
        if (ideas.triageMode) {
            Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("已选 ${ideas.selectedIds.size} 条", style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.weight(1f))
                QuietButton(onClick = ideas::toggleSelectAll, enabled = !ideas.triaging) { Text("全选 / 清空") }
            }
        }
        val visible = ideas.visibleItems
        Box(Modifier.fillMaxWidth().weight(1f)) {
            if (visible.isEmpty() && !ideas.loading) {
                Text(
                    if (ideas.filter == IdeaFilter.Inbox) "创意收件箱为空。左侧回车即可留档。" else "这个分组还没有创意。",
                    style = CotykTypography.body, color = TextSecondary,
                    modifier = Modifier.align(Alignment.Center).padding(16.dp)
                )
            } else {
                LazyColumn(Modifier.fillMaxSize()) {
                    items(visible, key = { it.id }) { idea ->
                        IdeaRow(idea, ideas.triageMode, idea.id in ideas.selectedIds, !ideas.triaging) { ideas.toggleSelection(idea) }
                        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                    }
                }
            }
        }
        if (ideas.triageMode) {
            HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
            FlowRow(
                Modifier.fillMaxWidth().background(SurfaceDefault).padding(16.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)
            ) {
                for (action in IdeaTriageAction.entries) {
                    val enabled = !ideas.triaging && ideas.selectedIds.isNotEmpty() &&
                        (action != IdeaTriageAction.Merge || ideas.selectedIds.size >= 2)
                    val click: () -> Unit = {
                        when (action) {
                            IdeaTriageAction.Plan -> { taskTitle = ""; planDialog = true }
                            IdeaTriageAction.Reject -> rejectDialog = true
                            else -> scope.launch { ideas.triage(action) }
                        }
                    }
                    if (action == IdeaTriageAction.Plan) {
                        PrimaryButton(click, enabled = enabled, modifier = Modifier.heightIn(min = 36.dp).testTag("idea-action-${action.name}")) {
                            Text(action.label, style = CotykTypography.label)
                        }
                    } else {
                        QuietButton(click, enabled = enabled, modifier = Modifier.heightIn(min = 36.dp).testTag("idea-action-${action.name}")) {
                            Text(action.label, style = CotykTypography.label)
                        }
                    }
                }
                if (ideas.triaging) LedgerLoading("正在分诊…")
            }
        }
    }
    if (planDialog) {
        AlertDialog(
            onDismissRequest = { if (!ideas.triaging) planDialog = false },
            modifier = Modifier.widthIn(min = 420.dp, max = 560.dp).dialogShadow().testTag("idea-plan-dialog"), shape = ShapeLg, containerColor = SurfaceOverlay, tonalElevation = 0.dp,
            title = { Text("落入计划", style = CotykTypography.sectionTitle, color = TextPrimary) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text("将 ${ideas.selectedIds.size} 条创意转为草稿任务；不会直接派发执行。", style = CotykTypography.body, color = TextSecondary)
                    LedgerInput(taskTitle, { taskTitle = it }, "一句话任务名（可选）", Modifier.testTag("idea-plan-title"), enabled = !ideas.triaging)
                    LedgerFeedback(ideas.error, null)
                }
            },
            confirmButton = {
                PrimaryButton(
                    onClick = { scope.launch { if (ideas.triage(IdeaTriageAction.Plan, taskTitle)) planDialog = false } },
                    enabled = !ideas.triaging && ideas.selectedIds.isNotEmpty(), modifier = Modifier.testTag("idea-plan-confirm")
                ) { Text(if (ideas.triaging) "正在落计划…" else "确认落计划", style = CotykTypography.label) }
            },
            dismissButton = { QuietButton(onClick = { planDialog = false }, enabled = !ideas.triaging) { Text("取消") } }
        )
    }
    if (rejectDialog) {
        AlertDialog(
            onDismissRequest = { if (!ideas.triaging) rejectDialog = false },
            modifier = Modifier.dialogShadow(), shape = ShapeLg, containerColor = SurfaceOverlay, tonalElevation = 0.dp,
            title = { Text("拒绝创意", style = CotykTypography.sectionTitle, color = TextPrimary) },
            text = {
                Column {
                    Text("拒绝选中的 ${ideas.selectedIds.size} 条创意？原文仍会保留在「已拒绝」。", style = CotykTypography.body, color = TextSecondary)
                    LedgerFeedback(ideas.error, null)
                }
            },
            confirmButton = {
                QuietButton(onClick = { scope.launch { if (ideas.triage(IdeaTriageAction.Reject)) rejectDialog = false } }, enabled = !ideas.triaging) { Text("确认拒绝") }
            },
            dismissButton = { QuietButton(onClick = { rejectDialog = false }, enabled = !ideas.triaging) { Text("取消") } }
        )
    }
}

@Composable
private fun IdeaRow(idea: IdeaItem, triageMode: Boolean, selected: Boolean, enabled: Boolean, onSelect: () -> Unit) {
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    val selectable = triageMode && idea.canTriage
    val sourceIcon = when {
        idea.source.contains("desktop", true) -> Icons.Default.Star
        idea.source.contains("feishu", true) -> Icons.AutoMirrored.Filled.Send
        else -> Icons.Default.AccountCircle
    }
    Column(
        Modifier.fillMaxWidth().glassRow(selected, hovered, focused).hoverable(interaction)
            .then(if (selectable) Modifier.toggleable(selected, enabled = enabled, role = Role.Checkbox, interactionSource = interaction, indication = null, onValueChange = { onSelect() }) else Modifier)
            .padding(16.dp).testTag("idea-row-${idea.id}"),
        verticalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (triageMode) {
                Checkbox(
                    checked = selected, onCheckedChange = null, enabled = enabled && idea.canTriage,
                    colors = CheckboxDefaults.colors(checkedColor = InteractionAccent, uncheckedColor = TextTertiary, checkmarkColor = Canvas),
                    modifier = Modifier.size(20.dp).semantics { contentDescription = "选择创意" }
                )
            }
            Icon(sourceIcon, contentDescription = "来源：${idea.source.ifEmpty { "未知" }}", tint = TextTertiary, modifier = Modifier.size(16.dp))
            Text(idea.source.ifEmpty { "未知来源" }, style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.weight(1f))
            val status = when (idea.status) {
                "inbox" -> "待分诊" to StatusWarning
                "triaged" -> "已保留" to StatusInfo
                "planned" -> "已计划" to StatusSuccess
                "rejected" -> "已拒绝" to StatusDanger
                else -> idea.status to TextTertiary
            }
            LedgerStatusChip(status.first, status.second)
        }
        CopyableText(idea.content, style = CotykTypography.body, color = TextPrimary, copyLabel = "复制创意原文")
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (idea.createdAt.isNotEmpty()) Text(ledgerTimeLabel(idea.createdAt), style = CotykTypography.metadata, color = TextTertiary, modifier = Modifier.weight(1f))
            if (idea.linkedTaskId.isNotEmpty()) LedgerStatusChip("草稿任务 ${idea.linkedTaskId}", StatusInfo)
        }
    }
}
