package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.verticalScroll
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.RadioButtonDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

/** FIX-APPROVAL-OVERFLOW（纯函数，可测）：审批叠层总高上限——按窗口高扣除顶栏/输入区/边距后的
 *  消息区可用高（约 55%），保证普通窗口（如 900x760）下最新一张卡的批准/拒绝按钮不被裁出可视区。 */
internal fun approvalStackMaxHeight(windowHeight: androidx.compose.ui.unit.Dp): androidx.compose.ui.unit.Dp {
    val scaled = windowHeight * 0.55f
    return if (scaled > 240.dp) scaled else 240.dp
}

/** FIX-APPROVAL-OVERFLOW（纯函数，可测）：多卡折叠策略——只完整展开最新一张（列表末位），
 *  其余审批折叠为计数行；问答卡不受影响（本身限高 320 + 内部滚动，体量小）。
 *  返回 (完整展开的审批下标或 -1, 折叠审批数)。单卡时全部展开。 */
internal fun approvalCollapsePolicy(approvalCount: Int): Pair<Int, Int> {
    if (approvalCount <= 1) return (if (approvalCount == 1) 0 else -1) to 0
    return (approvalCount - 1) to (approvalCount - 1)
}

/** 折叠计数行：还有 N 个待审批，点击展开最新一张（其余保持折叠） */
@Composable
private fun ApprovalCollapsedRow(count: Int, onExpand: () -> Unit) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 32.dp, vertical = 4.dp)
            .clip(ShapeSm)
            .background(SurfaceRaised)
            .clickable(onClick = onExpand)
            .padding(horizontal = 16.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        StatusDot(StatusWarning, hollow = true)
        Text("还有 $count 个待审批，点击查看最新审批", style = MaterialTheme.typography.bodyMedium, color = TextSecondary)
    }
}

/** 待审批 + 待回答叠层（MainScreen 消息区底部）：多审批时只完整展开最新一张，
 *  其余折叠为计数行（点击切换展开）——避免多卡叠加把按钮顶出可视区。 */
@Composable
internal fun ApprovalStack(
    state: AppState,
    scope: CoroutineScope,
    sessionId: String,
    approvals: List<Api.ApprovalItem>,
    questions: List<Api.PendingQuestion>
) {
    var expandedAll by remember(approvals.size) { mutableStateOf(false) }
    val (expandedIndex, collapsedCount) = if (expandedAll) -1 to 0 else approvalCollapsePolicy(approvals.size)
    if (collapsedCount > 0) {
        ApprovalCollapsedRow(collapsedCount) { expandedAll = true }
    }
    approvals.forEachIndexed { i, a ->
        if (expandedAll || i == expandedIndex) {
            ApprovalCard(state, scope, sessionId, a)
        }
    }
    for (q in questions) {
        QuestionCard(state, scope, sessionId, q)
    }
}

/** 待审批卡片：显示工具名/动作/摘要，批准或拒绝（POST 成功后 agent 恢复运行）。
 * 计划审批（ExitPlanMode / kind=plan_review）额外展示计划全文、可选项单选与驳回附言。
 * 选择状态按下标跟踪：服务端/桥可能不给选项 id（全为空串），按下标免疫空 id/重复 id。
 * FIX-APPROVAL-OVERFLOW：正文限高按消息区可用高计算（窗口高 0.45，cap 320）——
 * 单卡总高不再固定 540dp，普通窗口下批准/拒绝按钮始终可见可点。 */
@Composable
fun ApprovalCard(state: AppState, scope: CoroutineScope, sessionId: String, item: Api.ApprovalItem) {
    var submitting by remember(item.id) { mutableStateOf(false) }
    val isPlanReview = item.toolName == "ExitPlanMode" || item.displayKind == "plan_review"
    var selectedIndex by remember(item.id) { mutableStateOf(-1) }
    var feedback by remember(item.id) { mutableStateOf("") }
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 32.dp, vertical = 8.dp)
    ) {
        Column(
            modifier = Modifier
                .widthIn(max = 560.dp)
                .clip(ShapeLg)
                .background(SurfaceRaised)
                .padding(16.dp)
        ) {
            // 正文区（摘要/计划/选项/附言）限高可滚动：按扣除顶栏+输入区后的消息区可用高
            // 计算（窗口高 0.45，cap 320）——内容多时底部批准/拒绝按钮始终可达（FIX-APPROVAL-OVERFLOW）
            Column(
                modifier = Modifier
                    .heightIn(max = dialogTextMaxHeight(fraction = 0.45f, cap = 320.dp))
                    .verticalScroll(rememberScrollState())
            ) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                StatusDot(StatusWarning, hollow = true)
                Text(
                    "审批请求：${item.toolName.ifEmpty { "tool" }}" + if (item.action.isNotEmpty()) "（${item.action}）" else "",
                    style = MaterialTheme.typography.titleMedium,
                    color = TextPrimary
                )
            }
            if (item.summary.isNotEmpty()) {
                Spacer(Modifier.height(4.dp))
                Text(item.summary, style = MaterialTheme.typography.bodyMedium, color = TextPrimary)
            }
            if (isPlanReview) {
                if (item.plan.isNotEmpty()) {
                    Spacer(Modifier.height(8.dp))
                    Text(item.plan, style = MaterialTheme.typography.bodyMedium, color = TextPrimary)
                }
                if (item.options.isNotEmpty()) {
                    Spacer(Modifier.height(8.dp))
                    item.options.forEachIndexed { i, o ->
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(ShapeSm)
                                .glassRow(selectedIndex == i)
                                .selectable(
                                    selected = selectedIndex == i,
                                    onClick = { selectedIndex = i }
                                )
                                .padding(vertical = 4.dp)
                        ) {
                            RadioButton(
                                selected = selectedIndex == i,
                                onClick = { selectedIndex = i },
                                colors = RadioButtonDefaults.colors(selectedColor = InteractionAccent, unselectedColor = TextTertiary)
                            )
                            Spacer(Modifier.width(4.dp))
                            Column {
                                Text(o.label, style = MaterialTheme.typography.labelLarge, color = TextPrimary)
                                if (o.description.isNotEmpty()) {
                                    Text(o.description, style = MetadataTextStyle)
                                }
                            }
                        }
                    }
                }
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(
                    value = feedback,
                    onValueChange = { feedback = it },
                    placeholder = { Text("驳回附言（可选）", color = TextTertiary) },
                    textStyle = MaterialTheme.typography.bodyMedium,
                    shape = ShapeMd,
                    colors = glassTextFieldColors(),
                    maxLines = 3,
                    modifier = Modifier.fillMaxWidth()
                )
            }
            } // 可滚动正文区结束
            Spacer(Modifier.height(8.dp))
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                PrimaryButton(
                    enabled = !submitting,
                    onClick = {
                        submitting = true
                        scope.launch {
                            try {
                                val server = state.server()
                                val token = state.token()
                                val selected = item.options.getOrNull(selectedIndex)?.label ?: ""
                                withContext(Dispatchers.IO) {
                                    Api.respondApproval(server, token, sessionId, item.id, approved = true, selectedLabel = selected)
                                }
                                AppLog.log("APPROVAL", "已批准 ${item.toolName} (${item.id})")
                                state.pendingApprovals.removeAll { it.id == item.id }
                            } catch (e: ApiException) {
                                AppLog.error("APPROVAL", "批准失败", e)
                                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                                else state.chatError = e.message
                                submitting = false
                            } catch (e: Throwable) {
                                AppLog.error("APPROVAL", "批准异常", e)
                                state.chatError = e.message
                                submitting = false
                            }
                        }
                    }
                ) { Text("批准") }
                QuietButton(
                    enabled = !submitting,
                    onClick = {
                        submitting = true
                        scope.launch {
                            try {
                                val server = state.server()
                                val token = state.token()
                                val feedbackText = feedback.trim()
                                withContext(Dispatchers.IO) {
                                    Api.respondApproval(server, token, sessionId, item.id, approved = false, feedback = feedbackText)
                                }
                                AppLog.log("APPROVAL", "已拒绝 ${item.toolName} (${item.id})")
                                state.pendingApprovals.removeAll { it.id == item.id }
                            } catch (e: ApiException) {
                                AppLog.error("APPROVAL", "拒绝失败", e)
                                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                                else state.chatError = e.message
                                submitting = false
                            } catch (e: Throwable) {
                                AppLog.error("APPROVAL", "拒绝异常", e)
                                state.chatError = e.message
                                submitting = false
                            }
                        }
                    }
                ) { Text("拒绝") }
            }
        }
    }
}

private const val OTHER_OPTION = "__other__"

/**
 * 待回答卡片：单选 RadioButton 组；allow_other 时追加"其他"+文本输入；
 * "跳过"以 kind=skipped 提交。提交后 agent 恢复运行，turn 继续。
 */
@Composable
fun QuestionCard(state: AppState, scope: CoroutineScope, sessionId: String, item: Api.PendingQuestion) {
    // 每题的选择：选项下标，或 q.options.size（选择"其他"）——按下标跟踪，免疫服务端空 id/重复 id
    val selections = remember(item.id) { mutableStateMapOf<String, Int>() }
    val otherTexts = remember(item.id) { mutableStateMapOf<String, String>() }
    var submitting by remember(item.id) { mutableStateOf(false) }

    val allAnswered = item.questions.all { q ->
        val sel = selections[q.id]
        sel != null && (sel != q.options.size || otherTexts[q.id]?.isNotBlank() == true)
    }

    fun submit(answers: JSONObject) {
        submitting = true
        scope.launch {
            try {
                val server = state.server()
                val token = state.token()
                withContext(Dispatchers.IO) {
                    Api.answerQuestion(server, token, sessionId, item.id, answers)
                }
                AppLog.log("QUESTION", "已提交回答 ${item.id}")
                state.pendingQuestions.removeAll { it.id == item.id }
            } catch (e: ApiException) {
                AppLog.error("QUESTION", "提交失败", e)
                if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
                else state.chatError = e.message
                submitting = false
            } catch (e: Throwable) {
                AppLog.error("QUESTION", "提交异常", e)
                state.chatError = e.message
                submitting = false
            }
        }
    }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 32.dp, vertical = 8.dp)
    ) {
        Column(
            modifier = Modifier
                .widthIn(max = 560.dp)
                .clip(ShapeLg)
                .background(SurfaceRaised)
                .padding(16.dp)
        ) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                StatusDot(StatusInfo)
                Text("助手向你提问", style = MaterialTheme.typography.titleMedium, color = TextPrimary)
            }
            // 题目/选项区限高可滚动：内容多时底部提交按钮始终可达
            Column(
                modifier = Modifier
                    .heightIn(max = dialogTextMaxHeight(cap = 320.dp))
                    .verticalScroll(rememberScrollState())
            ) {
            for (q in item.questions) {
                Spacer(Modifier.height(8.dp))
                if (q.header.isNotEmpty()) {
                    Text(q.header, style = MetadataTextStyle)
                }
                Text(q.question, style = MaterialTheme.typography.bodyMedium, color = TextPrimary)
                Spacer(Modifier.height(4.dp))
                val options = if (q.allowOther) q.options + Api.QuestionOption(OTHER_OPTION, "其他", "") else q.options
                options.forEachIndexed { i, o ->
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(ShapeSm)
                            .glassRow(selections[q.id] == i)
                            .selectable(
                                selected = selections[q.id] == i,
                                onClick = { selections[q.id] = i }
                            )
                            .padding(vertical = 4.dp)
                    ) {
                        RadioButton(
                            selected = selections[q.id] == i,
                            onClick = { selections[q.id] = i },
                            colors = RadioButtonDefaults.colors(selectedColor = InteractionAccent, unselectedColor = TextTertiary)
                        )
                        Spacer(Modifier.width(4.dp))
                        Column {
                            Text(o.label, style = MaterialTheme.typography.labelLarge, color = TextPrimary)
                            if (o.description.isNotEmpty()) {
                                Text(o.description, style = MetadataTextStyle)
                            }
                        }
                    }
                }
                if (q.allowOther && selections[q.id] == q.options.size) {
                    OutlinedTextField(
                        value = otherTexts[q.id] ?: "",
                        onValueChange = { otherTexts[q.id] = it },
                        placeholder = { Text("请输入…", color = TextTertiary) },
                        textStyle = MaterialTheme.typography.bodyMedium,
                        shape = ShapeMd,
                        colors = glassTextFieldColors(),
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth().padding(start = 40.dp)
                    )
                }
            }
            } // 可滚动题目区结束
            Spacer(Modifier.height(8.dp))
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                PrimaryButton(
                    enabled = !submitting && allAnswered,
                    onClick = {
                        val answers = JSONObject()
                        for (q in item.questions) {
                            val sel = selections[q.id] ?: continue
                            if (sel == q.options.size) {
                                answers.put(
                                    q.id,
                                    JSONObject()
                                        .put("kind", "other")
                                        .put("text", (otherTexts[q.id] ?: "").trim())
                                )
                            } else {
                                answers.put(
                                    q.id,
                                    JSONObject()
                                        .put("kind", "single")
                                        .put("option_id", q.options.getOrNull(sel)?.id.orEmpty())
                                )
                            }
                        }
                        submit(answers)
                    }
                ) { Text("提交") }
                QuietButton(
                    enabled = !submitting,
                    onClick = {
                        val answers = JSONObject()
                        for (q in item.questions) {
                            answers.put(q.id, JSONObject().put("kind", "skipped"))
                        }
                        submit(answers)
                    }
                ) { Text("跳过") }
            }
        }
    }
}
