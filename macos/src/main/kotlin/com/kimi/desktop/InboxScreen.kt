package com.kimi.desktop

import androidx.compose.foundation.ContextMenuItem
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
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
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.selection.selectable
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.RadioButton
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
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

private fun severityColor(severity: String): Color = when (severity) {
    "high" -> StatusDanger
    "medium" -> StatusWarning
    else -> TextTertiary
}

private fun severityLabel(severity: String): String = when (severity) {
    "high" -> "高优先级"
    "medium" -> "中优先级"
    "low" -> "低优先级"
    else -> severity.ifEmpty { "待处理" }
}

/** g15_approval 风险分级着色：红/黄两级，未识别分级走中性色 */
private fun riskTierColor(tier: String): Color = when (tier.lowercase()) {
    "high", "red", "critical" -> StatusDanger
    "medium", "yellow", "warning" -> StatusWarning
    else -> TextTertiary
}

private fun riskTierLabel(tier: String): String = when (tier.lowercase()) {
    "high", "red", "critical" -> "高风险"
    "medium", "yellow", "warning" -> "中风险"
    "low", "green" -> "低风险"
    else -> tier.ifEmpty { "风险待定" }
}

/** llm_review verdict 徽标配色：APPROVE 绿 / REJECT 红 / 其他黄 */
private fun llmVerdictColor(verdict: String): Color = when (verdict.uppercase()) {
    "APPROVE" -> StatusSuccess
    "REJECT" -> StatusDanger
    else -> StatusWarning
}

private fun profileForHostId(state: AppState, hostId: String): HostProfile? {
    if (hostId.isEmpty()) return null
    val tokens = hostId.split(":").filter { it.isNotEmpty() }
    return state.profiles.firstOrNull { profile -> profile.id == hostId || tokens.any { it == profile.id } }
        ?: state.profiles.firstOrNull { profile -> tokens.any { token -> profile.name.equals(token, true) || profile.name.contains(token, true) } }
        ?: state.profiles.firstOrNull { profile -> tokens.any { it in profile.url } }
}

private data class InboxActionDialog(val item: InboxItem, val action: OwnerInboxAction)

/** G15-REJECT：g15_approval 拒绝动作对话框状态（outcome 默认打回返工，对话框内可改选取消；
 *  cancelConfirmed 并入对话框状态——AlertDialog 按钮 lambda 对独立 remember 快照存在陈旧读，
 *  二次确认标记随对话框状态一体重建才能保证首次点击后文案/分支即时切换） */
private data class G15RejectDialog(val item: InboxItem, val cancel: Boolean = false, val cancelConfirmed: Boolean = false)

@Composable
fun InboxScreen(state: AppState) {
    OwnerInboxPanel(state.ownerInbox, onBack = { state.screen = Screen.Main }) { item -> InboxMergeEvidence(item, state) }
}

/** 服务端兼容性横幅：min_client_version 高于本客户端 / 服务端低于 min_server_version 时显示；
 *  旧服务端（无 meta/manifest 版本字段）为 null 不渲染，行为与现状一致 */
@Composable
internal fun CompatBannerView(banner: ServerVersion.Banner?) {
    if (banner == null) return
    Row(
        Modifier.fillMaxWidth().background(StatusWarning.copy(alpha = 0.12f))
            .padding(horizontal = 16.dp, vertical = 10.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Text(
            banner.text,
            fontSize = 13.sp, color = StatusWarning,
            modifier = Modifier.testTag("compat-banner")
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun OwnerInboxPanel(
    inbox: OwnerInboxState,
    onBack: () -> Unit,
    evidence: @Composable (InboxItem) -> Unit = {}
) {
    val scope = rememberCoroutineScope()
    var expandedKey by remember { mutableStateOf<String?>(null) }
    var dialog by remember { mutableStateOf<InboxActionDialog?>(null) }
    var g15Reject by remember { mutableStateOf<G15RejectDialog?>(null) }
    var input by remember { mutableStateOf("") }
    // FIX-NOTE-REPLAY：重派附言，随 ActionBody.note 上报（注入工人下一轮 prompt）
    var note by remember { mutableStateOf("") }
    // BUDGET-AMENDMENT：预算耗尽类 blocked 重派须附追加理由（≥10 字）
    var amendReason by remember { mutableStateOf("") }
    // FIX-AUTOM-1C：auto_merge 放量卡数据源——进 Inbox 时拉 GET /auto-merge/status，卡面与按钮共用
    var autoMergeStatus by remember { mutableStateOf<Api.AutoMergeStatus?>(null) }
    var canaryConfirm by remember { mutableStateOf<InboxItem?>(null) }
    var canaryBusy by remember { mutableStateOf(false) }
    // 服务端版本联动：进 Inbox / 刷新时探测一次（缓存到本次会话），有横幅则展示
    var compatBanner by remember { mutableStateOf<ServerVersion.Banner?>(null) }
    LaunchedEffect(inbox.ledgerAddress) {
        dialog = null
        canaryConfirm = null
        expandedKey = null
        inbox.reload(visible = true)
        ServerVersion.refreshAsync(scope) { compatBanner = it }
        autoMergeStatus = withContext(Dispatchers.IO) {
            runCatching { Api.fetchAutoMergeStatus(inbox.ledgerAddress) }.getOrNull()
        }
    }
    LaunchedEffect(inbox.response, inbox.selectedGroup) { inbox.markVisibleRead() }
    ExpireLedgerMessage(inbox.message) { inbox.message = null }

    fun selectAction(item: InboxItem, action: OwnerInboxAction) {
        if (action.name == "enable_canary") {
            // FIX-FORCE-DESK：与安卓对齐——未达标也可打开确认框走 owner 强制通道（记审计），不再只提示
            canaryConfirm = item
            return
        }
        // G15-REJECT：g15 拒绝走专用对话框（理由必填 + 打回/取消动作选择 + 二次确认）
        if (item.kind == "g15_approval" && action.name == "reject") {
            input = ""
            g15Reject = G15RejectDialog(item, cancel = action.g15RejectOutcome == "cancelled")
            return
        }
        if (action.inputLabel.isNotEmpty() || action.destructive || action.noteLabel.isNotEmpty()) {
            input = ""
            note = ""
            amendReason = ""
            dialog = InboxActionDialog(item, action)
        } else scope.launch { inbox.act(item, action) }
    }

    Column(Modifier.fillMaxSize().background(Canvas)) {
        Row(
            Modifier.fillMaxWidth().background(SidebarBg).padding(horizontal = 16.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            QuietButton(onClick = onBack, modifier = Modifier.size(36.dp), contentPadding = PaddingValues(8.dp)) {
                Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "返回会话", modifier = Modifier.size(18.dp))
            }
            Text("Owner Inbox", style = CotykTypography.pageTitle, color = TextPrimary, modifier = Modifier.weight(1f))
            Text("${inbox.items.size} 项", style = CotykTypography.numeric, color = TextTertiary)
            QuietButton(
                onClick = { scope.launch { inbox.reload(visible = true) } }, enabled = !inbox.loading && inbox.busyKey == null,
                modifier = Modifier.size(36.dp).testTag("inbox-refresh"), contentPadding = PaddingValues(8.dp)
            ) { Icon(Icons.Default.Refresh, contentDescription = "刷新 Owner Inbox", modifier = Modifier.size(18.dp)) }
        }
        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
        CompatBannerView(compatBanner)
        Row(Modifier.fillMaxWidth().padding(16.dp), horizontalArrangement = Arrangement.spacedBy(4.dp)) {
            for (group in OwnerInboxGroup.entries) {
                InboxGroupTab(group, group == inbox.selectedGroup, inbox.items.count { it.group == group }, Modifier.weight(1f)) {
                    inbox.selectedGroup = group
                    inbox.markVisibleRead()
                }
            }
        }
        // 对话框打开时错误只在对话框内展示（g15 拒绝失败需留在对话框内不关闭），面板级隐藏防双节点
        LedgerFeedback(inbox.error.takeIf { dialog == null && g15Reject == null }, inbox.message)
        if (inbox.loading) LedgerLoading("正在同步待处理事项…")
        Box(Modifier.fillMaxWidth().weight(1f)) {
            val visible = inbox.visibleItems
            if (visible.isEmpty() && !inbox.loading && inbox.apiUnavailable) {
                // 空态诚实化：拉取异常（超时/5xx）≠ 暂无数据，明确告知服务不可达并给重试。
                Column(
                    Modifier.align(Alignment.Center).padding(24.dp).testTag("inbox-unreachable"),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text("账本服务不可达（${ledgerEndpointLabel(inbox.ledgerAddress)}）", style = CotykTypography.sectionTitle, color = TextPrimary)
                    Text("待处理事项拉取失败，未加载任何数据。", style = CotykTypography.body, color = TextSecondary)
                    PrimaryButton(
                        onClick = { scope.launch { inbox.reload(visible = true) } },
                        modifier = Modifier.padding(top = 8.dp).testTag("inbox-retry")
                    ) { Text("重试", style = CotykTypography.label) }
                }
            } else if (visible.isEmpty() && !inbox.loading) {
                Text("暂无${inbox.selectedGroup.label}事项", style = CotykTypography.body, color = TextSecondary, modifier = Modifier.align(Alignment.Center).padding(16.dp))
            } else {
                LazyColumn(Modifier.fillMaxSize()) {
                    items(visible, key = { it.stableKey }) { item ->
                        InboxRow(
                            item, expandedKey == item.stableKey, inbox.busyKey != null,
                            autoMergeStatus = autoMergeStatus,
                            onToggle = { expandedKey = if (expandedKey == item.stableKey) null else item.stableKey },
                            onAction = { action -> selectAction(item, action) }, evidence = evidence
                        )
                        HorizontalDivider(color = BorderSubtle, thickness = Dp.Hairline)
                    }
                }
            }
        }
    }
    dialog?.let { pending ->
        AlertDialog(
            onDismissRequest = { if (inbox.busyKey == null) dialog = null },
            modifier = Modifier.dialogShadow(), shape = ShapeLg, containerColor = SurfaceOverlay, tonalElevation = 0.dp,
            title = { Text(pending.action.label, style = CotykTypography.sectionTitle, color = TextPrimary) },
            text = {
                // FIX-DIALOG-1：正文限高可滚动——审批卡内容长时弹窗不超出窗口，确认/取消按钮始终可达
                Column(
                    modifier = Modifier.heightIn(max = dialogTextMaxHeight()).verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(12.dp)
                ) {
                    Text(pending.item.displayTitle, style = CotykTypography.body, color = TextSecondary)
                    if (pending.item.question.isNotEmpty() && pending.action.name == "answer") Text(pending.item.question, style = CotykTypography.body, color = TextPrimary)
                    if (pending.action.destructive) Text("请确认处理此来源对象；操作成功后会从待处理区移除。", style = CotykTypography.metadata, color = TextTertiary)
                    if (pending.action.inputLabel.isNotEmpty()) {
                        LedgerInput(input, { input = it }, pending.action.inputLabel, Modifier.testTag("inbox-action-input"), enabled = inbox.busyKey == null)
                    }
                    if (pending.action.noteLabel.isNotEmpty()) {
                        LedgerInput(note, { note = it }, pending.action.noteLabel, Modifier.testTag("inbox-action-note"), enabled = inbox.busyKey == null)
                    }
                    val needsBudgetAmend = pending.action.name != "cancel" && isBudgetExhaustedReason(pending.item.reason)
                    if (needsBudgetAmend) {
                        Text(
                            "该任务因预算/重试次数耗尽而阻塞（${pending.item.reason}），重派将追加一轮总预算并记录审计事件。",
                            style = CotykTypography.metadata, color = TextSecondary
                        )
                        LedgerInput(
                            amendReason, { amendReason = it },
                            "预算追加理由（必填，至少 $BUDGET_AMEND_REASON_MIN_LENGTH 字）",
                            Modifier.testTag("inbox-action-amend-reason"), enabled = inbox.busyKey == null
                        )
                    }
                    LedgerFeedback(inbox.error, null)
                }
            },
            confirmButton = {
                PrimaryButton(
                    onClick = { scope.launch { if (inbox.act(pending.item, pending.action, input, note, amendReason)) dialog = null } },
                    enabled = inbox.busyKey == null &&
                        (!pending.action.inputRequired || input.isNotBlank()) &&
                        (pending.action.name == "cancel" || !isBudgetExhaustedReason(pending.item.reason) ||
                            amendReason.trim().length >= BUDGET_AMEND_REASON_MIN_LENGTH),
                    modifier = Modifier.testTag("inbox-action-confirm")
                ) { Text(if (inbox.busyKey == null) "确认${pending.action.label}" else "处理中…", style = CotykTypography.label) }
            },
            dismissButton = { QuietButton(onClick = { dialog = null }, enabled = inbox.busyKey == null) { Text("取消") } }
        )
    }
    // G15 拒绝对话框：自绘 Popup 遮罩（非 AlertDialog/Dialog 窗口）。
    // AlertDialog/Dialog 对 slot lambda 做 remember 缓存，二次确认状态（cancelConfirmed）翻转后
    // 按钮文案与 onClick 持旧快照不更新（多轮回归实测）；Popup 与面板同 composition root，
    // 状态读取直接、随 snapshot 即时重组。遮罩点击空白关闭（busy 时除外），Esc 关闭。
    val pending = g15Reject
    if (pending != null) {
        val item = pending.item
        val baseAction = ownerInboxActions(item).first { it.name == "reject" }
        val busy = inbox.busyKey != null
        val isCancel = pending.cancel
        val action = if (isCancel) baseAction.copy(g15RejectOutcome = "cancelled") else baseAction
        val canConfirm = !isCancel || pending.cancelConfirmed
        // 拒因输入局部化：不与其他对话框共享 input——共享态会记住上一次未提交内容，
        // 重新输入叠加成「太短…」前缀污染拒因正文（回归实测）
        var rejectReason by remember(pending.item.stableKey) { mutableStateOf("") }
        androidx.compose.ui.window.Popup(
            alignment = Alignment.Center,
            onDismissRequest = { if (!busy) g15Reject = null },
            properties = androidx.compose.ui.window.PopupProperties(focusable = true, dismissOnBackPress = true, dismissOnClickOutside = true)
        ) {
            // 遮罩：点击空白关闭
            Box(
                modifier = Modifier.fillMaxSize().background(Color(0x66000000))
                    .clickable(enabled = !busy, onClick = { g15Reject = null }),
                contentAlignment = Alignment.Center
            ) {
                Column(
                    modifier = Modifier.width(420.dp).dialogShadow().background(SurfaceOverlay, ShapeLg)
                        .clickable(enabled = false, onClick = {}) // 拦截穿透到遮罩
                        .padding(20.dp),
                    verticalArrangement = Arrangement.spacedBy(12.dp)
                ) {
                    Text("拒绝该合并申请？", style = CotykTypography.sectionTitle, color = TextPrimary)
                    Column(
                        modifier = Modifier.heightIn(max = dialogTextMaxHeight()).verticalScroll(rememberScrollState()),
                        verticalArrangement = Arrangement.spacedBy(12.dp)
                    ) {
                        Text(item.displayTitle, style = CotykTypography.body, color = TextSecondary)
                        LedgerInput(
                            rejectReason, { rejectReason = it }, "拒因将回注工人返工（≥${G15_REJECT_REASON_MIN_LENGTH}字）",
                            Modifier.testTag("g15-reject-reason"), enabled = !busy, singleLine = false
                        )
                        if (rejectReason.isNotBlank() && rejectReason.trim().length < G15_REJECT_REASON_MIN_LENGTH) {
                            Text("拒因至少 ${G15_REJECT_REASON_MIN_LENGTH} 字，便于工人定位返工点", style = CotykTypography.metadata, color = StatusDanger)
                        }
                        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            G15OutcomeOption(
                                selected = !isCancel, label = "打回返工", description = "任务回 changes_requested，拒因随派单回注工人",
                                enabled = !busy, tag = "g15-reject-outcome-rework"
                            ) { g15Reject = pending.copy(cancel = false, cancelConfirmed = false) }
                            G15OutcomeOption(
                                selected = isCancel, label = "取消任务", description = "任务将直接取消，不再返工",
                                enabled = !busy, tag = "g15-reject-outcome-cancel"
                            ) { g15Reject = pending.copy(cancel = true, cancelConfirmed = false) }
                        }
                        if (isCancel) {
                            Text(
                                "任务将直接取消，不再返工。",
                                style = CotykTypography.metadata, color = StatusDanger,
                                modifier = Modifier.testTag("g15-reject-cancel-warning")
                            )
                        }
                        // 服务端 422/409 detail 原样展示（即用户指引），不吞错；
                        // 对话框打开期间面板级 LedgerFeedback 隐藏错误（见上），拒绝失败只在此出现一次
                        LedgerFeedback(inbox.error, null)
                    }
                    QuietButton(onClick = { g15Reject = null }, enabled = !busy) { Text("取消") }
                    // 二次确认文案：选「取消任务」后初始为「确认拒绝」；首次点击置确认标记，
                    // 按钮翻转为「确认取消任务」（再次点击才提交）。文案与点击逻辑同向——
                    // dc57c28 前 AlertDialog slot 缓存使文案不切换恰好掩盖了原逻辑反向的问题。
                    PrimaryButton(
                        onClick = {
                            // 首次点击（取消任务未确认）：仅置确认标记，同步赋值立即驱动重组
                            if (isCancel && !canConfirm) {
                                g15Reject = pending.copy(cancelConfirmed = true)
                                return@PrimaryButton
                            }
                            scope.launch {
                                if (inbox.act(item, action, rejectReason)) {
                                    g15Reject = null
                                }
                            }
                        },
                        enabled = !busy && rejectReason.trim().length >= G15_REJECT_REASON_MIN_LENGTH,
                        modifier = Modifier.testTag("g15-reject-confirm")
                    ) {
                        Text(
                            when {
                                busy -> "处理中…"
                                isCancel && canConfirm -> "确认取消任务"
                                else -> "确认拒绝"
                            },
                            style = CotykTypography.label, color = StatusDanger
                        )
                    }
                }
            }
        }
    }
    canaryConfirm?.let { item ->
        // FIX-FORCE-DESK：门禁未达标时确认即 owner 强制（与安卓长按强开对齐，服务端记 canary_force_enabled 审计）
        val gateNotMet = (autoMergeStatus?.eligible == false)
        AlertDialog(
            onDismissRequest = { if (!canaryBusy) canaryConfirm = null },
            modifier = Modifier.dialogShadow(), shape = ShapeLg, containerColor = SurfaceOverlay, tonalElevation = 0.dp,
            title = { Text(if (gateNotMet) "强制开启自动合并（owner）" else "开启自动合并（low canary）", style = CotykTypography.sectionTitle, color = TextPrimary) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text(
                        if (gateNotMet) "影子观察未达标，强制开启将记审计（canary_force_enabled）。开启后仅自动合并 low tier 请求，standard 及以上永远人工批准。"
                        else "确认开启 low canary？开启后仅自动合并 low tier 请求，standard 及以上永远人工批准。",
                        style = CotykTypography.body, color = TextSecondary)
                    LedgerFeedback(null, inbox.message)
                }
            },
            confirmButton = {
                PrimaryButton(
                    onClick = {
                        canaryBusy = true
                        scope.launch {
                            try {
                                withContext(Dispatchers.IO) { Api.setAutoMergeCanary(inbox.ledgerAddress, enabled = true, force = gateNotMet) }
                                autoMergeStatus = withContext(Dispatchers.IO) {
                                    runCatching { Api.fetchAutoMergeStatus(inbox.ledgerAddress) }.getOrNull()
                                }
                                inbox.message = "已开启 low canary：仅 low tier 自动合并，standard+ 仍需人工"
                                canaryConfirm = null
                            } catch (exception: CancellationException) {
                                throw exception
                            } catch (exception: Exception) {
                                inbox.message = "开启失败：${exception.message ?: "请重试"}"
                            } finally {
                                canaryBusy = false
                            }
                        }
                    },
                    enabled = !canaryBusy,
                    modifier = Modifier.testTag("inbox-enable-canary-confirm")
                ) { Text(if (canaryBusy) "开启中…" else "确认开启", style = CotykTypography.label) }
            },
            dismissButton = { QuietButton(onClick = { canaryConfirm = null }, enabled = !canaryBusy) { Text("取消") } }
        )
    }
}

@Composable
private fun G15OutcomeOption(
    selected: Boolean,
    label: String,
    description: String,
    enabled: Boolean,
    tag: String,
    onSelect: () -> Unit
) {
    Row(
        Modifier.fillMaxWidth()
            .background(if (selected) SurfaceSelected else Color.Transparent, ShapeSm)
            .selectable(selected, enabled = enabled, role = Role.RadioButton, onClick = onSelect)
            .padding(horizontal = 8.dp, vertical = 6.dp)
            .testTag(tag),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        RadioButton(selected = selected, onClick = null, enabled = enabled)
        Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text(label, style = CotykTypography.label, color = if (selected) TextPrimary else TextSecondary)
            Text(description, style = CotykTypography.metadata, color = TextTertiary)
        }
    }
}

@Composable
private fun InboxGroupTab(group: OwnerInboxGroup, selected: Boolean, count: Int, modifier: Modifier, onClick: () -> Unit) {
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    Row(
        modifier.background(if (selected) SurfaceSelected else if (hovered) SurfaceHover else Color.Transparent, ShapeSm)
            .drawBehind {
                if (selected) drawRect(InteractionAccent, topLeft = Offset(0f, size.height - 2.dp.toPx()), size = Size(size.width, 2.dp.toPx()))
            }
            .focusRing(focused, ShapeSm).hoverable(interaction)
            .selectable(selected, role = Role.Tab, interactionSource = interaction, indication = null, onClick = onClick)
            .padding(horizontal = 8.dp, vertical = 8.dp).testTag("inbox-tab-${group.name}"),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        Text(group.label, style = CotykTypography.label, color = if (selected) TextPrimary else TextSecondary, modifier = Modifier.weight(1f))
        Text(count.toString(), style = CotykTypography.numeric, color = TextTertiary)
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun InboxRow(
    item: InboxItem,
    expanded: Boolean,
    busy: Boolean,
    autoMergeStatus: Api.AutoMergeStatus?,
    onToggle: () -> Unit,
    onAction: (OwnerInboxAction) -> Unit,
    evidence: @Composable (InboxItem) -> Unit
) {
    val interaction = remember { MutableInteractionSource() }
    val hovered by interaction.collectIsHoveredAsState()
    val focused by interaction.collectIsFocusedAsState()
    Column(
        Modifier.fillMaxWidth().glassRow(expanded, hovered, focused).hoverable(interaction)
            .padding(16.dp).testTag("inbox-row-${item.stableKey}"),
        verticalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            StatusDot(severityColor(item.severity))
            Text(inboxKindLabel(item.kind), style = CotykTypography.label, color = TextSecondary, modifier = Modifier.weight(1f))
            LedgerStatusChip(severityLabel(item.severity), severityColor(item.severity))
        }
        // FIX-COPYABLE：标题可复制，附 MR号/plan号/审批token/批组token 便捷复制项（对派工很实用）
        val clipboard = LocalClipboardManager.current
        val copied = remember { mutableStateOf(false) }
        val identityId = item.planPrefix.ifEmpty { item.taskId }.ifEmpty { item.id }
        CopyableText(
            text = item.displayTitle, style = CotykTypography.body, color = TextPrimary,
            extraItems = buildList {
                if (item.mergeRequestId.isNotEmpty()) add(ContextMenuItem("复制 MR号") { clipboard.setText(AnnotatedString(item.mergeRequestId)); copied.value = true })
                if (item.planId.isNotEmpty()) add(ContextMenuItem("复制 plan号") { clipboard.setText(AnnotatedString(item.planId)); copied.value = true })
                if (item.approvalToken.isNotEmpty()) add(ContextMenuItem("复制审批 token") { clipboard.setText(AnnotatedString(item.approvalToken)); copied.value = true })
                if (item.batchToken.isNotEmpty()) add(ContextMenuItem("复制批组 token") { clipboard.setText(AnnotatedString(item.batchToken)); copied.value = true })
                if (identityId.isNotEmpty()) add(ContextMenuItem("复制「标题 | id前8位」") { clipboard.setText(AnnotatedString(titleIdCopy(item.displayTitle, identityId))); copied.value = true })
            },
            copiedState = copied
        )
        if (item.summary.isNotEmpty()) Text(item.summary, style = CotykTypography.body, color = TextSecondary)
        if (item.question.isNotEmpty() && item.question != item.displayTitle) Text(item.question, style = CotykTypography.body, color = TextSecondary)
        if (item.reason.isNotEmpty()) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                StatusDot(StatusWarning, hollow = true)
                Text("原因：${item.reason}", style = CotykTypography.metadata, color = TextSecondary)
            }
        }
        val source = buildList {
            if (item.sourceType.isNotEmpty()) add(item.sourceType)
            if (item.hostId.isNotEmpty()) add(item.hostId)
            val identity = item.planPrefix.ifEmpty { item.taskId }.ifEmpty { item.sourceId }.ifEmpty { item.questionId }.ifEmpty { item.id }
            if (identity.isNotEmpty()) add(identity)
            if (item.status.isNotEmpty()) add(item.status)
        }.joinToString(" · ")
        if (source.isNotEmpty()) Text(source, style = CotykTypography.metadata, color = TextTertiary)
        if (item.createdAt.isNotEmpty()) Text(ledgerTimeLabel(item.createdAt), style = CotykTypography.metadata, color = TextTertiary)
        if (item.kind == "plan_approval") {
            Text("修订 ${item.revision} · ${item.stageCount} 阶段 · 门禁 ${item.gateOverall.ifEmpty { "待确认" }}", style = CotykTypography.metadata, color = TextTertiary)
            if (item.reviewerVerdict.isNotEmpty()) Text("Reviewer ${item.reviewerVerdict}", style = CotykTypography.metadata, color = TextTertiary)
        }
        if (item.kind == "batch_merge") Text("整批 ${item.mrCount} 个合并请求", style = CotykTypography.metadata, color = TextTertiary)
        if (item.kind == "g15_approval") {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                LedgerStatusChip("风险 ${riskTierLabel(item.riskTier)}", riskTierColor(item.riskTier))
                if (item.riskSummary.isNotEmpty()) Text(item.riskSummary, style = CotykTypography.metadata, color = TextSecondary)
            }
            if (item.riskHits.isNotEmpty()) {
                Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text("命中明细", style = CotykTypography.label, color = TextSecondary)
                    for (hit in item.riskHits) {
                        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            StatusDot(severityColor(hit.severity.ifEmpty { item.riskTier }))
                            Text(hit.text, style = CotykTypography.metadata, color = TextSecondary)
                        }
                    }
                }
            }
            if (item.approvalExpiresAt.isNotEmpty()) Text("凭据过期 ${ledgerTimeLabel(item.approvalExpiresAt)}", style = CotykTypography.metadata, color = TextTertiary)
            // LLM 预审意见：批卡决策依据，置于批准按钮上方，理由默认全文展开
            item.llmReview?.let { review ->
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    LedgerStatusChip("LLM 预审 ${review.verdict.ifEmpty { "待定" }}", llmVerdictColor(review.verdict))
                    if (review.isPrecheck) Text("预检", style = CotykTypography.metadata, color = TextTertiary)
                }
                if (review.reason.isNotEmpty()) Text(review.reason, style = CotykTypography.metadata, color = TextSecondary)
                val meta = listOfNotNull(
                    review.modelId.ifEmpty { null },
                    review.elapsedS.takeIf { it.isNotEmpty() }?.let { "${it}s" }
                ).joinToString(" · ")
                if (meta.isNotEmpty()) Text(meta, style = CotykTypography.metadata, color = TextTertiary)
            }
        }
        // FIX-AUTOM-1C：shadow_progress 放量卡面——影子观察进度 + eligible 状态（数据来自 GET /auto-merge/status）
        if (item.kind == "shadow_progress" || item.kind == "auto_merge") {
            val status = autoMergeStatus
            Text(
                "自动合并放量：影子观察 ${status?.shadowTrueCount ?: 0}/${status?.shadowTarget ?: 20} · 证明错 ${status?.wrongCount ?: 0}",
                style = CotykTypography.body, color = TextSecondary
            )
            when {
                status?.canaryEnabled == true -> LedgerStatusChip("canary 已开启（仅 low tier 自动合并）", StatusSuccess)
                status?.eligible == true -> LedgerStatusChip("✅ 可开启 low canary", StatusSuccess)
            }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            for (action in ownerInboxActions(item)) {
                // enable_canary：门禁未达标时按钮置灰（弱化样式），点击走 selectAction 弹未达标提示
                val canaryLocked = action.name == "enable_canary" && autoMergeStatus?.eligible != true
                if (action.primary && !canaryLocked) {
                    PrimaryButton(onClick = { onAction(action) }, enabled = !busy, modifier = Modifier.testTag("inbox-${action.name}-${item.stableKey}")) {
                        Text(action.label, style = CotykTypography.label)
                    }
                } else {
                    QuietButton(onClick = { onAction(action) }, enabled = !busy, modifier = Modifier.testTag("inbox-${action.name}-${item.stableKey}")) {
                        Text(action.label, style = CotykTypography.label)
                    }
                }
            }
            QuietButton(onClick = onToggle) { Text(if (expanded) "收起详情" else "查看详情", style = CotykTypography.label) }
        }
        if (expanded) {
            if (item.mergeRequestId.isNotEmpty()) CopyableText("MR ${item.mergeRequestId}", style = CotykTypography.metadata, color = TextTertiary, copyLabel = "复制 MR号")
            if (item.headSha.isNotEmpty()) Text("变更 ${item.headSha.take(12)}", style = CotykTypography.metadata, color = TextTertiary)
            if (item.targetBranch.isNotEmpty()) Text("目标分支 ${item.targetBranch}", style = CotykTypography.metadata, color = TextTertiary)
            if (item.approvalExpiresAt.isNotEmpty()) Text("凭据过期 ${ledgerTimeLabel(item.approvalExpiresAt)}", style = CotykTypography.metadata, color = TextTertiary)
            if (item.approvalToken.isNotEmpty()) CopyableText("审批 token：${item.approvalToken}", style = CotykTypography.metadata, color = TextTertiary, copyLabel = "复制审批 token")
            if (item.batchToken.isNotEmpty()) CopyableText("批组 token：${item.batchToken}", style = CotykTypography.metadata, color = TextTertiary, copyLabel = "复制批组 token")
            if (ownerInboxActions(item).isEmpty()) Text("暂不识别此事项类型，保留来源摘要供主控处理。", style = CotykTypography.metadata, color = TextTertiary)
            evidence(item)
        }
    }
}

@Composable
private fun InboxMergeEvidence(item: InboxItem, state: AppState) {
    if (item.kind != "merge_approval" || item.sessionKey.isEmpty()) return
    val scope = rememberCoroutineScope()
    var files by remember(item.stableKey) { mutableStateOf<List<Api.ChangedFile>?>(null) }
    var error by remember(item.stableKey) { mutableStateOf<String?>(null) }
    var loading by remember(item.stableKey) { mutableStateOf(false) }
    QuietButton(onClick = {
        loading = true
        error = null
        scope.launch {
            try {
                val profile = profileForHostId(state, item.hostId)
                val server = profile?.let { state.server(it) } ?: state.server()
                val token = profile?.let { state.token(it) } ?: state.token()
                val filesResult = withContext(Dispatchers.IO) {
                    Api.fetchWorktreeFiles(server, token, item.sessionKey)
                }
                files = filesResult
            } catch (exception: CancellationException) {
                throw exception
            } catch (exception: Exception) {
                error = exception.message ?: "变更加载失败"
            } finally {
                loading = false
            }
        }
    }, enabled = !loading && state.ownerInbox.busyKey == null) { Text(if (loading) "加载中…" else "查看变更", style = CotykTypography.label) }
    LedgerFeedback(error, null)
    files?.let { changed ->
        if (changed.isEmpty()) Text("无变更文件", style = CotykTypography.metadata, color = TextTertiary)
        changed.forEach { file ->
            Text("${file.path}  +${file.added} -${file.deleted}", style = CotykTypography.code, color = TextSecondary, maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
    }
}
