package com.kimi.desktop

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.toAwtImage
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performKeyInput
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.pressKey
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.Density
import androidx.compose.ui.platform.LocalDensity
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Rule
import org.junit.Test
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean
import javax.imageio.ImageIO
import kotlin.test.assertEquals
import kotlin.test.assertTrue

@OptIn(ExperimentalTestApi::class)
class LedgerUiTest {
    @get:Rule
    val compose = createComposeRule()

    @Test
    fun enterCaptureThenBatchPlanCompletesDesktopFlow() {
        val stored = CopyOnWriteArrayList<JSONObject>()
        LedgerTestServer { request ->
            when {
                request.method == "POST" && request.path == "/api/v1/ideas" -> {
                    val idea = request.json().put("id", "idea-${stored.size + 1}").put("status", "inbox").put("created_at", "2026-11-18T01:30:00Z")
                    stored.add(idea)
                    LedgerTestResponse(idea.toString(), 201)
                }
                request.path.endsWith("/triage") -> {
                    stored.forEach { it.put("status", "planned").put("linked_task_id", "draft-1") }
                    LedgerTestResponse("""{"ok":true,"task_id":"draft-1"}""")
                }
                else -> LedgerTestResponse(JSONObject().put("items", JSONArray(stored)).toString())
            }
        }.use { server ->
            val ideas = IdeasState { server.url }
            compose.setContent {
                KimiTheme {
                    Column(Modifier.size(780.dp, 760.dp)) {
                        IdeaCaptureField(ideas, rememberCoroutineScope())
                        IdeasScreen(ideas, onBack = {})
                    }
                }
            }
            compose.waitUntil(10_000) { !ideas.loading }
            val original = "  三秒留档，原文不改写  "
            compose.onNodeWithTag("idea-capture").performTextInput(original)
            compose.onNodeWithTag("idea-capture").performKeyInput { pressKey(Key.Enter) }
            compose.waitUntil(10_000) { ideas.items.size == 1 && !ideas.saving }
            assertEquals(original, server.requests.first { it.method == "POST" }.json().getString("content"))
            compose.onNodeWithTag("idea-row-idea-1").assertIsDisplayed()
            compose.onNodeWithTag("idea-capture").performTextInput("第二条也保留原文")
            compose.onNodeWithTag("idea-capture").performKeyInput { pressKey(Key.Enter) }
            compose.waitUntil(10_000) { ideas.items.size == 2 && !ideas.saving }
            save("ideas-inbox")
            compose.onNodeWithTag("idea-triage-mode").performClick()
            compose.onNodeWithTag("idea-row-idea-1").performClick()
            compose.onNodeWithTag("idea-row-idea-2").performClick()
            compose.onNodeWithTag("idea-action-Plan").performClick()
            compose.onNodeWithTag("idea-plan-title").performTextInput("落地创意箱闭环")
            save("ideas-plan-dialog", "idea-plan-dialog")
            compose.onNodeWithTag("idea-plan-confirm").performClick()
            compose.waitUntil(10_000) { ideas.items.size == 2 && ideas.items.all { it.status == "planned" } && !ideas.triaging }
            compose.onNodeWithText("已落入计划 · 2 条创意已转为草稿任务，待批准执行").assertIsDisplayed()
            val plan = server.requests.first { it.path.endsWith("/triage") }.json()
            assertEquals("plan", plan.getString("action"))
            assertEquals(listOf("idea-1", "idea-2"), plan.getJSONArray("ids").toList())
            assertEquals("落地创意箱闭环", plan.getString("task_title"))
            save("ideas-planned")
        }
    }

    @Test
    fun groupedInboxKeepsMrAndUnknownCardsReadable() {
        LedgerTestServer { LedgerTestResponse("""{"items":[
            {"kind":"merge_approval","severity":"high","merge_request_id":"mr-1","task_title":"现有 MR 卡","host_id":"mac:codex","approval_token":"test-token","head_sha":"abcdef123456789","target_branch":"main"},
            {"kind":"plan_approval","severity":"high","plan_id":"plan-1","objective":"待批准计划","revision":1,"stage_count":3},
            {"kind":"agent_question","question_id":"q-1","question":"Agent 的问题"},
            {"kind":"blocked_task","task_id":"task-1","title":"阻塞任务","blocked_reason":"attempt_timeout"},
            {"kind":"quota_hold","hold_id":"hold-1","title":"本轮配额暂停"},
            {"kind":"future_kind","id":"unknown-1","title":"未知类型通用卡","summary":"未知 kind 也保留摘要"},
            {"kind":"future_kind","id":"unknown-2","title":"另一张通用卡"}
        ]}""") }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.response != null && !inbox.loading }
            compose.onNodeWithText("现有 MR 卡").assertIsDisplayed()
            compose.onNodeWithText("待批准计划").assertIsDisplayed()
            save("owner-inbox-approvals")
            compose.onNodeWithTag("inbox-tab-Questions").performClick()
            compose.onNodeWithText("Agent 的问题").assertIsDisplayed()
            compose.onNodeWithText("回答").assertIsDisplayed()
            compose.onNodeWithTag("inbox-tab-Decisions").performClick()
            compose.onNodeWithText("阻塞任务").assertIsDisplayed()
            compose.onNodeWithText("本轮配额暂停").assertIsDisplayed()
            compose.onNodeWithTag("inbox-tab-Exceptions").performClick()
            compose.onNodeWithText("未知类型通用卡").assertIsDisplayed()
            compose.onNodeWithText("另一张通用卡").assertIsDisplayed()
            save("owner-inbox-unknown")
        }
    }

    @Test
    fun budgetExhaustedRedispatchRequiresAmendReason() {
        val posted = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                posted.set(true)
                LedgerTestResponse("""{"ok":true,"status":"pending"}""")
            } else LedgerTestResponse("""{"items":[
                {"kind":"blocked_task","severity":"medium","task_id":"task-budget","task_title":"模型池过滤","blocked_reason":"attempts_exhausted"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            inbox.selectedGroup = OwnerInboxGroup.Decisions
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("重派").performClick()
            compose.onNodeWithText("预算追加理由（必填，至少 10 字）").assertIsDisplayed()
            compose.onNodeWithTag("inbox-action-confirm").assertIsNotEnabled()
            compose.onNodeWithTag("inbox-action-amend-reason").performTextInput("追加预算以完成 runner_id 模型池过滤")
            compose.onNodeWithTag("inbox-action-confirm").performClick()
            compose.waitUntil(10_000) { posted.get() && inbox.busyKey == null }
            val body = server.requests.first { it.method == "POST" }.json()
            assertEquals(true, body.getBoolean("budget_amendment"))
            assertEquals("追加预算以完成 runner_id 模型池过滤", body.getString("amend_reason"))
        }
    }

    private fun save(name: String, tag: String? = null) {
        val output = File("build/reports/ledger-ui/$name.png")
        output.parentFile.mkdirs()
        val node = if (tag == null) compose.onRoot() else compose.onNodeWithTag(tag)
        ImageIO.write(node.captureToImage().toAwtImage(), "png", output)
    }

    @Test
    fun enlargedTextKeepsPlanDialogAccessible() {
        LedgerTestServer { request ->
            if (request.path.endsWith("/ideas")) LedgerTestResponse("""{"items":[{"id":"idea-1","content":"130% 字体也可以进入计划","status":"inbox"}]}""")
            else LedgerTestResponse("""{"items":[{"kind":"merge_approval","merge_request_id":"mr-1","task_title":"130% 字体的 MR 卡"}]}""")
        }.use { server ->
            val ideas = IdeasState { server.url }
            compose.setContent {
                KimiTheme {
                    val density = LocalDensity.current
                    CompositionLocalProvider(LocalDensity provides Density(density.density, 1.3f)) {
                        Column(Modifier.size(780.dp, 760.dp)) { IdeasScreen(ideas, onBack = {}) }
                    }
                }
            }
            compose.waitUntil(10_000) { ideas.items.isNotEmpty() && !ideas.loading }
            compose.onNodeWithTag("idea-triage-mode").performClick()
            compose.onNodeWithTag("idea-row-idea-1").performClick()
            compose.onNodeWithTag("idea-action-Plan").performClick()
            compose.onNodeWithTag("idea-plan-title").assertIsDisplayed()
            compose.onNodeWithTag("idea-plan-confirm").assertIsDisplayed()
            save("ideas-plan-font-130", "idea-plan-dialog")
        }
    }

    @Test
    fun enlargedTextKeepsInboxTabsAndMrActionsAccessible() {
        LedgerTestServer { LedgerTestResponse("""{"items":[
            {"kind":"merge_approval","merge_request_id":"mr-1","task_title":"130% 字体的 MR 卡"},
            {"kind":"agent_question","question_id":"q-1","question":"130% 字体的问题"}
        ]}""") }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent {
                KimiTheme {
                    val density = LocalDensity.current
                    CompositionLocalProvider(LocalDensity provides Density(density.density, 1.3f)) {
                        Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) }
                    }
                }
            }
            compose.waitUntil(10_000) { inbox.response != null && !inbox.loading }
            compose.onNodeWithText("130% 字体的 MR 卡").assertIsDisplayed()
            compose.onNodeWithText("批准").assertIsDisplayed()
            compose.onNodeWithText("驳回").assertIsDisplayed()
            save("owner-inbox-font-130")
            compose.onNodeWithTag("inbox-tab-Questions").performClick()
            compose.onNodeWithText("130% 字体的问题").assertIsDisplayed()
            compose.onNodeWithText("回答").assertIsDisplayed()
        }
    }

    @Test
    fun approveMrSubmitsTokenAndDoesNotClaimMerged() {
        val approved = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                approved.set(true)
                LedgerTestResponse("""{"ok":true}""")
            } else LedgerTestResponse(if (approved.get()) """{"items":[]}""" else """{"items":[
                {"kind":"merge_approval","merge_request_id":"mr-approve","task_title":"就地批准 MR","approval_token":"test-approval-token"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("批准").performClick()
            compose.waitUntil(10_000) { approved.get() && inbox.items.isEmpty() && inbox.busyKey == null }
            val request = server.requests.first { it.method == "POST" }
            assertEquals("/api/v1/approve", request.path)
            assertEquals("mr-approve", request.json().getString("mr_prefix"))
            assertEquals("test-approval-token", request.json().getString("token"))
            compose.onNodeWithText("已批准，等待合并门禁执行；尚未合并完成").assertIsDisplayed()
        }
    }

    @Test
    fun g15ApprovalCardShowsRiskDetailAndApprovesWithKind() {
        val approved = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                approved.set(true)
                LedgerTestResponse("""{"ok":true}""")
            } else LedgerTestResponse(if (approved.get()) """{"items":[]}""" else """{"items":[
                {"kind":"g15_approval","severity":"high","mr_prefix":"mr-g15","task_title":"风险二次确认任务","risk_tier":"high",
                 "risk":{"summary":"命中 1 条高危规则","hits":[{"rule":"危险删除","severity":"high","detail":"rm -rf 目标目录"}]},
                 "g15_token":"g15-token","g15_expires_at":"2026-11-19T20:00:00+08:00"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("风险二次确认").assertIsDisplayed()
            compose.onNodeWithText("风险二次确认任务").assertIsDisplayed()
            compose.onNodeWithText("风险 高风险").assertIsDisplayed()
            compose.onNodeWithText("危险删除：rm -rf 目标目录").assertIsDisplayed()
            compose.onNodeWithText("凭据过期 2026-11-19 20:00 北京时间").assertIsDisplayed()
            compose.onNodeWithText("批准").performClick()
            compose.waitUntil(10_000) { approved.get() && inbox.items.isEmpty() && inbox.busyKey == null }
            val request = server.requests.first { it.method == "POST" }
            assertEquals("/api/v1/approve", request.path)
            assertEquals("mr-g15", request.json().getString("mr_prefix"))
            assertEquals("g15-token", request.json().getString("token"))
            assertEquals("g15_approval", request.json().getString("kind"))
            compose.onNodeWithText("已放行，进入合并管道").assertIsDisplayed()
        }
    }

    @Test
    fun g15ApprovalCardShowsLlmReviewAndKeepsPlainCardUnchanged() {
        LedgerTestServer { request ->
            LedgerTestResponse("""{"items":[
                {"kind":"g15_approval","severity":"high","mr_prefix":"mr-llm","task_title":"带预审的 G15 卡","risk_tier":"medium",
                 "risk":{"summary":"命中 1 条中危规则","hits":[{"rule":"写敏感目录","severity":"medium","detail":"写入 ~/.ssh"}]},
                 "llm_review":{"verdict":"APPROVE","reason":"变更范围限于工作区配置目录，未触达凭据与网络出口，建议放行。","model_id":"kimi-for-coding","elapsed_s":"7.7","is_precheck":true},
                 "g15_token":"llm-token"},
                {"kind":"g15_approval","severity":"high","mr_prefix":"mr-plain","task_title":"无预审的 G15 卡","risk_tier":"high",
                 "risk":{"summary":"命中 1 条高危规则","hits":[{"rule":"危险删除","severity":"high","detail":"rm -rf 目标目录"}]},
                 "g15_token":"plain-token"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 900.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.size == 2 && !inbox.loading }
            compose.onNodeWithText("LLM 预审 APPROVE").assertIsDisplayed()
            compose.onNodeWithText("变更范围限于工作区配置目录，未触达凭据与网络出口，建议放行。").assertIsDisplayed()
            compose.onNodeWithText("预检").assertIsDisplayed()
            compose.onNodeWithText("kimi-for-coding · 7.7s").assertIsDisplayed()
            compose.onNodeWithText("无预审的 G15 卡").assertIsDisplayed()
            assertEquals(1, compose.onAllNodesWithText("LLM 预审 APPROVE").fetchSemanticsNodes().size)
            save("owner-inbox-llm-review")
        }
    }

    @Test
    fun g15RejectDialogSubmitsReasonAndRemovesCard() {
        val rejected = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                rejected.set(true)
                LedgerTestResponse("""{"ok":true,"mr_status":"revoked","task_status":"changes_requested"}""")
            } else LedgerTestResponse(if (rejected.get()) """{"items":[]}""" else """{"items":[
                {"kind":"g15_approval","severity":"high","mr_prefix":"mr-g15","task_title":"风险二次确认任务","risk_tier":"high",
                 "risk":{"summary":"命中 1 条高危规则","hits":[{"rule":"危险删除","severity":"high","detail":"rm -rf 目标目录"}]},
                 "g15_token":"g15-token","g15_expires_at":"2026-11-19T20:00:00+08:00"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("批准").assertIsDisplayed()
            compose.onNodeWithText("拒绝").performClick()
            compose.onNodeWithText("拒绝该合并申请？").assertIsDisplayed()
            // 理由必填：不足 10 字确认钮不可用
            compose.onNodeWithTag("g15-reject-reason").performTextInput("太短")
            compose.onNodeWithTag("g15-reject-confirm").assertIsNotEnabled()
            // 替换而非追加：performTextInput 在既有文本后追加，会把「太短」混进拒因正文；
            // 该版本测试库无 performTextClearance/Replacement，用 EditProcessor 全选替换
            // 该版本测试库无 performTextClearance/Replacement，且 BasicTextField 桌面端
            // Ctrl+A 全选依赖 IME 通道不生效——逐字退格清空后再输入，避免「太短」混入拒因
            repeat(2) {
                compose.onNodeWithTag("g15-reject-reason").performKeyInput { pressKey(Key.Backspace) }
            }
            compose.onNodeWithTag("g15-reject-reason").performTextInput("高危命中未解释，要求补充证据链")
            compose.onNodeWithTag("g15-reject-outcome-rework").assertIsDisplayed()
            compose.onNodeWithTag("g15-reject-confirm").performClick()
            compose.waitUntil(10_000) { rejected.get() && inbox.items.isEmpty() && inbox.busyKey == null }
            val request = server.requests.first { it.method == "POST" }
            assertEquals("/api/v1/mr/mr-g15/reject", request.path)
            val body = request.json()
            assertEquals("g15-token", body.getString("token"))
            assertEquals("changes_requested", body.getString("outcome"))
            assertEquals("高危命中未解释，要求补充证据链", body.getString("reason"))
            assertEquals(true, body.getBoolean("force"))
            compose.onNodeWithText("已打回，拒因将注入工人下一轮派单").assertIsDisplayed()
            assertTrue(compose.onAllNodesWithText("风险二次确认任务").fetchSemanticsNodes().isEmpty())
        }
    }

    @Test
    fun g15RejectCancelPathRequiresSecondConfirm() {
        val rejected = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                rejected.set(true)
                LedgerTestResponse("""{"ok":true,"mr_status":"revoked","task_status":"cancelled"}""")
            } else LedgerTestResponse(if (rejected.get()) """{"items":[]}""" else """{"items":[
                {"kind":"g15_approval","severity":"high","mr_prefix":"mr-g15","task_title":"风险二次确认任务","risk_tier":"high",
                 "risk":{"summary":"命中 1 条高危规则","hits":[]},
                 "g15_token":"g15-token"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("拒绝").performClick()
            compose.onNodeWithTag("g15-reject-reason").performTextInput("方向整体废弃不再继续")
            compose.onNodeWithTag("g15-reject-outcome-cancel").performClick()
            compose.onNodeWithText("任务将直接取消，不再返工。").assertIsDisplayed()
            // 第一次点击：二次确认文案，不提交（文案切换经重组+语义树刷新，waitUntil 对齐真实 UI 时序）
            compose.onNodeWithTag("g15-reject-confirm").performClick()
            compose.waitForIdle()
            compose.onNodeWithText("确认取消任务").assertIsDisplayed()
            assertTrue(server.requests.none { it.method == "POST" })
            // 第二次点击：真正提交
            compose.onNodeWithTag("g15-reject-confirm").performClick()
            compose.waitUntil(10_000) { rejected.get() && inbox.items.isEmpty() && inbox.busyKey == null }
            val request = server.requests.first { it.method == "POST" }
            assertEquals("/api/v1/mr/mr-g15/reject", request.path)
            assertEquals("cancelled", request.json().getString("outcome"))
            compose.onNodeWithText("已取消任务").assertIsDisplayed()
        }
    }

    @Test
    fun g15RejectShowsServerDetailVerbatimAndKeepsDialog() {
        LedgerTestServer { request ->
            if (request.method == "POST") {
                LedgerTestResponse("""{"detail":"任务状态为 done，不可回 changes_requested（仅 blocked/awaiting_merge）"}""", 409)
            } else LedgerTestResponse("""{"items":[
                {"kind":"g15_approval","severity":"high","mr_prefix":"mr-g15","task_title":"风险二次确认任务","risk_tier":"high",
                 "risk":{"summary":"命中 1 条高危规则","hits":[]},
                 "g15_token":"g15-token"}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("拒绝").performClick()
            compose.onNodeWithTag("g15-reject-reason").performTextInput("高危命中未解释，要求补充证据链")
            compose.onNodeWithTag("g15-reject-confirm").performClick()
            compose.waitUntil(10_000) { inbox.error != null && inbox.busyKey == null }
            // 服务端 422/409 detail 原样展示在对话框内（即用户指引），对话框不关闭、卡片保留
            compose.onNodeWithText("拒绝失败：任务状态为 done，不可回 changes_requested（仅 blocked/awaiting_merge）").assertIsDisplayed()
            compose.onNodeWithText("拒绝该合并申请？").assertIsDisplayed()
            // 对话框打开期间卡片仍在背景列表：合并语义树下「风险二次确认任务」出现两次
            //（卡片 + 对话框标题各一）是弹窗保留契约的预期形态，非双对话框；
            // 用未合并树断言两处均可读（对齐 dc57c28 前 ShadowAlertDialog 追踪的层级口径）
            val titleNodes = compose.onAllNodes(
                androidx.compose.ui.test.hasText("风险二次确认任务"), useUnmergedTree = true
            ).fetchSemanticsNodes()
            assertEquals(2, titleNodes.size)
            assertTrue(titleNodes.all { it.boundsInRoot.width > 0f && it.boundsInRoot.height > 0f })
        }
    }

    @Test
    fun answerQuestionSubmitsInputThroughAdvertisedAction() {
        val answered = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                answered.set(true)
                LedgerTestResponse("""{"ok":true}""")
            } else LedgerTestResponse(if (answered.get()) """{"items":[]}""" else """{"items":[
                {"kind":"agent_question","question_id":"question-1","question":"选择哪个模型？","actions":[{"action":"answer","path":"/api/v1/owner/questions/question-1/action"}]}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            inbox.selectedGroup = OwnerInboxGroup.Questions
            compose.setContent { KimiTheme { Column(Modifier.size(780.dp, 760.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("回答").performClick()
            compose.onNodeWithTag("inbox-action-input").performTextInput("使用 Codex")
            compose.onNodeWithTag("inbox-action-confirm").performClick()
            compose.waitUntil(10_000) { answered.get() && inbox.items.isEmpty() && inbox.busyKey == null }
            val request = server.requests.first { it.method == "POST" }
            assertEquals("/api/v1/owner/questions/question-1/action", request.path)
            assertEquals("answer", request.json().getString("action"))
            assertEquals("使用 Codex", request.json().getString("answer"))
            compose.onNodeWithText("回答成功").assertIsDisplayed()
        }
    }

    @Test
    fun smallWindowApprovalDialogKeepsConfirmButtonsVisible() {
        val answered = AtomicBoolean(false)
        LedgerTestServer { request ->
            if (request.method == "POST") {
                answered.set(true)
                LedgerTestResponse("""{"ok":true}""")
            } else LedgerTestResponse(if (answered.get()) """{"items":[]}""" else """{"items":[
                {"kind":"agent_question","question_id":"question-1","question":"选择哪个模型？",
                 "actions":[{"action":"answer","label":"回答","path":"/api/v1/owner/questions/question-1/action"}]}
            ]}""")
        }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = {})
            inbox.selectedGroup = OwnerInboxGroup.Questions
            // 模拟窗口模式（非全屏）：仅给面板很小的可视高度，弹窗内容必须限高滚动、确认/取消按钮保持可达
            compose.setContent { KimiTheme { Column(Modifier.size(560.dp, 380.dp)) { OwnerInboxPanel(inbox, onBack = {}) } } }
            compose.waitUntil(10_000) { inbox.items.isNotEmpty() && !inbox.loading }
            compose.onNodeWithText("回答").performClick()
            compose.onNodeWithTag("inbox-action-input").performTextInput("使用 Codex")
            compose.onNodeWithTag("inbox-action-confirm").assertIsDisplayed()
            compose.onNodeWithText("取消").assertIsDisplayed()
            compose.onNodeWithTag("inbox-action-confirm").performClick()
            compose.waitUntil(10_000) { answered.get() && inbox.items.isEmpty() && inbox.busyKey == null }
            val request = server.requests.first { it.method == "POST" }
            assertEquals("/api/v1/owner/questions/question-1/action", request.path)
            assertEquals("使用 Codex", request.json().getString("answer"))
        }
    }
}
