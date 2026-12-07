package com.kimi.desktop

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.toAwtImage
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.dp
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean
import javax.imageio.ImageIO
import kotlin.test.Test
import kotlin.test.assertEquals
import org.json.JSONObject
import org.junit.Rule

@OptIn(ExperimentalTestApi::class)
class PlansUiTest {
    @get:Rule
    val compose = createComposeRule()

    @Test
    fun dagReassignScheduleAndStartCompleteManualPath() {
        val started = AtomicBoolean(false)
        LedgerTestServer { request ->
            when {
                request.path.endsWith("/reassign") -> LedgerTestResponse(planJson("deck", "kimi"))
                request.path.endsWith("/schedule") -> {
                    val plan = JSONObject(planJson("deck", "kimi"))
                    plan.put("scheduled_at", request.json().getString("scheduled_at"))
                    LedgerTestResponse(plan.toString())
                }
                request.path.endsWith("/start") -> {
                    started.set(true)
                    LedgerTestResponse(JSONObject(planJson("deck", "kimi")).put("status", "running").toString())
                }
                else -> LedgerTestResponse("""{"items":[${planJson()}]}""")
            }
        }.use { server ->
            val state = PlanState { server.url }
            compose.setContent { KimiTheme { Column(Modifier.size(1100.dp, 760.dp)) { PlansScreen(state) } } }
            compose.waitUntil(10_000) { state.items.isNotEmpty() && !state.loading }
            compose.onNodeWithText("夜间多机发布").assertIsDisplayed()
            compose.onNodeWithTag("plan-row-plan-1").performClick()
            compose.waitUntil(10_000) { state.selectedPlanId == "plan-1" }
            compose.onNodeWithTag("plan-node-a").assertIsDisplayed()
            compose.onNodeWithTag("plan-node-b").assertIsDisplayed()
            compose.onNodeWithTag("plan-node-b").performClick()
            compose.onNodeWithTag("plan-node-c").assertIsDisplayed()
            compose.onNodeWithText("🔒").assertIsDisplayed()
            compose.onNodeWithTag("plan-host").performClick()
            compose.onNodeWithText("deck").performClick()
            compose.waitUntil(10_000) { state.selectedPlan?.nodes?.find { it.id == "b" }?.host == "deck" && state.busyKey == null }
            compose.onNodeWithTag("plan-agent").performClick()
            compose.onNodeWithText("kimi").performClick()
            compose.waitUntil(10_000) { state.selectedPlan?.nodes?.find { it.id == "b" }?.agent == "kimi" && state.busyKey == null }
            compose.onNodeWithTag("plan-schedule-open").performClick()
            compose.onNodeWithTag("plan-free-window").performClick()
            compose.onNodeWithTag("plan-time").performTextInput("")
            compose.onNodeWithTag("plan-schedule-confirm").performClick()
            compose.waitUntil(10_000) { state.selectedPlan?.scheduledAt?.isNotEmpty() == true && state.busyKey == null }
            assertEquals("+08:00", state.selectedPlan?.scheduledAt?.takeLast(6))
            save("plan-dag-reassigned")
            compose.onNodeWithTag("plan-detail-start").performClick()
            compose.waitUntil(10_000) { started.get() && state.runningView && state.busyKey == null }
            compose.onNodeWithText("运行中").assertIsDisplayed()
            compose.onNodeWithTag("plan-host").assertIsNotEnabled()
            save("plan-running")
        }
    }

    @Test
    fun conflictDialogListsReasonsInsteadOfHidingThem() {
        LedgerTestServer { request ->
            if (request.path.endsWith("/start")) LedgerTestResponse("""{
              "detail":"计划尚未就绪",
              "missing_dependencies":[{"node_id":"b","reason":"上游构建尚未完成"}],
              "approval_required":true
            }""", 409)
            else LedgerTestResponse("""{"items":[${planJson()}]}""")
        }.use { server ->
            val state = PlanState { server.url }
            compose.setContent { KimiTheme { Column(Modifier.size(1100.dp, 760.dp)) { PlansScreen(state) } } }
            compose.waitUntil(10_000) { state.items.isNotEmpty() && !state.loading }
            compose.onNodeWithTag("plan-start-plan-1").performClick()
            compose.waitUntil(10_000) { state.startConflict != null && state.busyKey == null }
            compose.onNodeWithTag("plan-conflict-dialog").assertIsDisplayed()
            compose.onNodeWithText("上游构建尚未完成（b）").assertIsDisplayed()
            compose.onNodeWithText("计划尚未获得批准").assertIsDisplayed()
            compose.onNodeWithText("计划批准请到 Owner Inbox 处理。").assertIsDisplayed()
            save("plan-conflict", "plan-conflict-dialog")
            compose.onNodeWithTag("plan-conflict-close").performClick()
            compose.waitUntil(10_000) { state.startConflict == null }
        }
    }

    @Test
    fun missingApiShowsUnavailableEmptyStateInsteadOfDemoData() {
        LedgerTestServer { LedgerTestResponse("""{"detail":"Not Found"}""", 404) }.use { server ->
            val state = PlanState { server.url }
            compose.setContent { KimiTheme { Column(Modifier.size(1100.dp, 760.dp)) { PlansScreen(state) } } }
            compose.waitUntil(10_000) { state.apiUnavailable && !state.loading }
            assertEquals(0, state.items.size)
            compose.onNodeWithText("账本服务不可达", substring = true).assertIsDisplayed()
            compose.onNodeWithTag("plan-retry").assertIsDisplayed()
            save("plan-api-unavailable")
        }
    }

    @Test
    fun explicitDemoModeAndEnlargedTextKeepDemoAccessible() {
        LedgerTestServer { LedgerTestResponse("""{"detail":"Not Found"}""", 404) }.use { server ->
            val state = PlanState { server.url }
            try {
                state.setDemoModeEnabled(true)
                compose.setContent {
                    KimiTheme {
                        val density = LocalDensity.current
                        CompositionLocalProvider(LocalDensity provides Density(density.density, 1.3f)) {
                            Column(Modifier.size(1100.dp, 760.dp)) { PlansScreen(state) }
                        }
                    }
                }
                compose.waitUntil(10_000) { state.demoMode && state.items.isNotEmpty() && !state.loading }
                compose.onNodeWithText("演示模式 · 当前为本地演示数据，操作不会写入账本").assertIsDisplayed()
                compose.onNodeWithTag("plan-schedule-demo-ready").performClick()
                compose.onNodeWithTag("plan-schedule-confirm").assertIsDisplayed()
                compose.onNodeWithTag("plan-schedule-confirm").assertIsEnabled()
                save("plan-demo-font-130")
            } finally {
                state.setDemoModeEnabled(false)
            }
        }
    }

    private fun planJson(host: String = "146", agent: String = "codex"): String = """{
      "id":"plan-1","title":"夜间多机发布","status":"parked","revision":2,
      "nodes":[
        {"id":"a","title":"上游","status":"completed","host":"mac","agent":"claude","attempts":[{"attempt_id":"att-1","status":"completed","started_at":"2026-11-19T01:00:00Z","events":[{"id":"ev-1","kind":"passed","message":"G0 通过","created_at":"2026-11-19T01:00:00Z"}]}]},
        {"id":"b","title":"下游","status":"pending","host":"$host","agent":"$agent","depends_on":["a"]},
        {"id":"c","title":"待解锁节点","status":"pending","host":"mac","agent":"claude","depends_on":["b"]}
      ]
    }"""

    private fun save(name: String, tag: String? = null) {
        val output = File("build/reports/plans-ui/$name.png")
        output.parentFile.mkdirs()
        val node = if (tag == null) compose.onRoot() else compose.onNodeWithTag(tag)
        ImageIO.write(node.captureToImage().toAwtImage(), "png", output)
    }
}
