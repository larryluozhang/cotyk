package com.kimi.desktop

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.material3.Text
import androidx.compose.ui.ExperimentalComposeUiApi
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsNotDisplayed
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithTag
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performMouseInput
import androidx.compose.ui.test.performKeyInput
import androidx.compose.ui.test.pressKey
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.runBlocking
import org.junit.Rule
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * Stage 2 子代理卡片 + 只读过程面板回归：
 * 运行中→完成态切换、点击/Enter/Space 打开只读面板、40404 空态、加载更早 beforeOrdinal 分页前插、
 * Esc / 遮罩 / 关闭按钮关闭、会话级 store 防串台与 refreshLatest 归并。
 */
@OptIn(ExperimentalComposeUiApi::class, ExperimentalTestApi::class)
class SubagentStage2UiTest {
    @get:Rule
    val compose = createComposeRule()

    private fun runningRun(agentId: String = "ab6a79f00") = SubagentRun(
        agentId = agentId,
        subagentType = "explore",
        status = SubagentStatus.Running,
        tokenInput = 1200L,
        tokenOutput = 340L
    )

    @Test
    fun cardSwitchesRunningToFinishedWithoutLosingRow() {
        var run by mutableStateOf(runningRun())
        compose.setContent {
            KimiTheme {
                Box(Modifier.size(800.dp, 300.dp)) {
                    SubagentWorkingCard(run = run, onClick = {})
                }
            }
        }
        compose.waitForIdle()
        compose.onNodeWithText("子代理 · explore 工作中").assertIsDisplayed()
        compose.onNodeWithText("↑1.2k ↓340 tokens").assertIsDisplayed()
        compose.onNodeWithContentDescription("查看子代理 explore 工作过程").assertIsDisplayed()

        run = run.copy(status = SubagentStatus.Finished)
        compose.waitForIdle()
        compose.onNodeWithText("子代理 · explore 已完成 ✓").assertIsDisplayed()
        compose.onNodeWithText("查看过程 ›").assertIsDisplayed()
        assertTrue(compose.onAllNodesWithText("子代理 · explore 工作中").fetchSemanticsNodes().isEmpty())
    }

    @Test
    fun cardClickAndKeyboardEnterSpaceInvokeOpen() {
        var clicks = 0
        compose.setContent {
            KimiTheme {
                Box(Modifier.size(800.dp, 300.dp)) {
                    SubagentWorkingCard(run = runningRun(), onClick = { clicks++ })
                }
            }
        }
        compose.waitForIdle()
        val card = compose.onNodeWithTag("subagent-card-ab6a79f00")
        card.performClick()
        compose.waitForIdle()
        assertEquals(1, clicks, "点击卡片应触发打开回调")

        card.performKeyInput { pressKey(Key.Enter) }
        compose.waitForIdle()
        assertEquals(2, clicks, "Enter 应激活卡片")

        card.performKeyInput { pressKey(Key.Spacebar) }
        compose.waitForIdle()
        assertEquals(3, clicks, "Space 应激活卡片")
    }

    @Test
    fun panelLoadsTranscriptAndCloseButtonAndScrimAndEscDismiss() {
        var open by mutableStateOf(true)
        val loader = SubagentTranscriptLoader { _, _ ->
            SubagentTurnsPage(
                turns = listOf(
                    SubagentTurn(
                        ordinal = 2,
                        agentId = "ab6a79f00",
                        items = listOf(
                            SubagentTurnItem("u2", "user_message", "只读排查任务"),
                            SubagentTurnItem("a2", "assistant", "排查结论如下"),
                            SubagentTurnItem("t2", "tool_call", toolName = "Shell", toolDone = true)
                        )
                    )
                ),
                hasMore = false,
                oldestOrdinal = 2,
                metaDescription = "Finalize facts summary",
                metaSubagentType = "explore"
            )
        }
        compose.setContent {
            KimiTheme {
                Box(Modifier.fillMaxSize()) {
                    if (open) {
                        SubagentReadonlyPanel(run = runningRun(), loader = loader, onDismiss = { open = false })
                    } else {
                        Box(Modifier.size(40.dp).testTag("closed-marker")) { Text("已关闭") }
                    }
                }
            }
        }
        compose.waitUntil(5_000) { compose.onAllNodesWithText("排查结论如下").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("子代理过程 · explore").assertIsDisplayed()
        compose.onNodeWithText("只读").assertIsDisplayed()
        compose.onNodeWithText("Finalize facts summary").assertIsDisplayed()
        compose.onNodeWithText("工具 · Shell  ✓").assertIsDisplayed()

        // 关闭按钮
        compose.onNodeWithContentDescription("关闭").performClick()
        compose.waitForIdle()
        compose.onNodeWithTag("closed-marker").assertIsDisplayed()

        // 点击遮罩关闭
        open = true
        compose.waitUntil(5_000) { compose.onAllNodesWithTag("subagent-panel").fetchSemanticsNodes().isNotEmpty() }
        // 点击面板外的左上角空白区域（中心点会被面板自身消费，验证防穿透）
        compose.onNodeWithTag("subagent-panel-scrim").performMouseInput { moveTo(Offset(12f, 12f)); press(); release() }
        compose.waitForIdle()
        compose.onNodeWithTag("closed-marker").assertIsDisplayed()

        // Esc 关闭
        open = true
        compose.waitUntil(5_000) { compose.onAllNodesWithTag("subagent-panel").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithContentDescription("关闭").performKeyInput { pressKey(Key.Escape) }
        compose.waitForIdle()
        compose.onNodeWithTag("closed-marker").assertIsDisplayed()
    }

    @Test
    fun panel40404ShowsEmptyTranscriptStateInsteadOfError() {
        val loader = SubagentTranscriptLoader { _, _ ->
            throw ApiBusinessException(httpCode = 40404, businessCode = 40404, message = "子代理转录不存在")
        }
        compose.setContent {
            KimiTheme {
                Box(Modifier.fillMaxSize()) {
                    SubagentReadonlyPanel(run = runningRun(), loader = loader, onDismiss = {})
                }
            }
        }
        compose.waitUntil(5_000) { compose.onAllNodesWithText("子代理尚未产出可读取的转录").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("子代理尚未产出可读取的转录").assertIsDisplayed()
        assertTrue(compose.onAllNodesWithTag("subagent-panel-retry").fetchSemanticsNodes().isEmpty())
    }

    @Test
    fun panelErrorRetryRecoversAndLoadOlderPassesBeforeOrdinal() {
        val cursors = mutableListOf<Int>()
        var failFirst = true
        val loader = SubagentTranscriptLoader { _, before ->
            cursors.add(before)
            if (failFirst) {
                failFirst = false
                throw java.io.IOException("连接超时")
            }
            if (before == 0) {
                SubagentTurnsPage(
                    turns = listOf(SubagentTurn(ordinal = 3, items = listOf(SubagentTurnItem("a3", "assistant", "最新回答")))),
                    hasMore = true,
                    oldestOrdinal = 3,
                    metaDescription = "分页任务"
                )
            } else {
                assertEquals(3, before)
                SubagentTurnsPage(
                    turns = listOf(SubagentTurn(ordinal = 2, items = listOf(SubagentTurnItem("a2", "assistant", "更早回答")))),
                    hasMore = false,
                    oldestOrdinal = 2
                )
            }
        }
        compose.setContent {
            KimiTheme {
                Box(Modifier.fillMaxSize()) {
                    SubagentReadonlyPanel(run = runningRun(), loader = loader, onDismiss = {})
                }
            }
        }
        compose.waitUntil(5_000) { compose.onAllNodesWithText("连接超时").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("连接超时").assertIsDisplayed()
        compose.onNodeWithTag("subagent-panel-retry").performClick()
        compose.waitUntil(5_000) { compose.onAllNodesWithText("最新回答").fetchSemanticsNodes().isNotEmpty() }

        compose.onNodeWithTag("subagent-load-older").performClick()
        compose.waitUntil(5_000) { compose.onAllNodesWithText("更早回答").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("最新回答").assertIsDisplayed()
        assertEquals(listOf(0, 0, 3), cursors)
    }

    @Test
    fun sessionStoreDropsStaleSessionCallbacksAndKeepsOrder() {
        val store = SubagentSessionStore { 1000L }
        store.activate("p1:s1")
        store.onEvent("p1:s1", SubagentStreamEvent.Started("a1", "explore"))
        store.onEvent("p1:s1", SubagentStreamEvent.Started("a2", "coder"))
        // 切到 p1:s2 后，p1:s1 的迟到 finished 不得串入当前列表
        store.activate("p1:s2")
        store.onEvent("p1:s1", SubagentStreamEvent.Finished("a1", "explore"))
        assertTrue(store.runs.isEmpty(), "切到 p1:s2 后不得混入 p1:s1 的回调")
        store.onEvent("p1:s2", SubagentStreamEvent.Started("b1", "explore"))
        store.onEvent("p1:s1", SubagentStreamEvent.Updated("a2", "coder", eventType = "StatusUpdate"))
        assertEquals(listOf("b1"), store.runs.map { it.agentId })

        // 切回 p1:s1（当前会话驻留期间）已接收记录仍可查；切走期间的迟到回调被丢弃不写入
        store.activate("p1:s1")
        assertEquals(listOf("a1", "a2"), store.runs.map { it.agentId })
        assertEquals(SubagentStatus.Running, store.runs[0].status)
        store.onEvent("p1:s1", SubagentStreamEvent.Finished("a1", "explore"))
        assertEquals(SubagentStatus.Finished, store.runs[0].status)
    }

    @Test
    fun summaryBarHiddenWhenEmptyAndShowsRunningCountAndOpensOnClick() {
        var runs by mutableStateOf(emptyList<SubagentRun>())
        var clicks = 0
        compose.setContent {
            KimiTheme {
                Box(Modifier.size(800.dp, 300.dp)) {
                    SubagentSummaryBar(runs = runs, onClick = { clicks++ })
                }
            }
        }
        compose.waitForIdle()
        assertTrue(compose.onAllNodesWithTag("subagent-summary-bar").fetchSemanticsNodes().isEmpty(), "无子代理时不渲染常驻摘要条")

        runs = listOf(
            runningRun("a1"),
            SubagentRun("a2", "coder", status = SubagentStatus.Finished),
            SubagentRun("a3", "Explore", status = SubagentStatus.Finished)
        )
        compose.waitForIdle()
        compose.onNodeWithTag("subagent-summary-bar").assertIsDisplayed()
        compose.onNodeWithText("子代理 · 1 运行中 / 共 3 个 ›").assertIsDisplayed()
        compose.onNodeWithTag("subagent-summary-bar").performClick()
        compose.waitForIdle()
        assertEquals(1, clicks)

        compose.onNodeWithTag("subagent-summary-bar").performKeyInput { pressKey(Key.Enter) }
        compose.waitForIdle()
        assertEquals(2, clicks, "Enter 应激活常驻摘要条")

        runs = listOf(SubagentRun("a2", "coder", status = SubagentStatus.Finished))
        compose.waitForIdle()
        compose.onNodeWithText("子代理 · 全部完成 / 共 1 个 ›").assertIsDisplayed()
    }

    @Test
    fun failedSubagentCardAndErrorBannerRenderFailureReason() {
        val failed = SubagentRun(
            agentId = "fail-1",
            subagentType = "coder",
            status = SubagentStatus.Failed,
            errorMessage = "429 配额已耗尽"
        )
        compose.setContent {
            KimiTheme {
                Column(Modifier.size(800.dp, 400.dp)) {
                    SubagentWorkingCard(run = failed, onClick = {})
                    ErrorBanner(title = "本轮执行失败", detail = "RateLimitError: 429 配额已耗尽")
                }
            }
        }
        compose.waitForIdle()
        compose.onNodeWithText("子代理 · coder 失败 ✕").assertIsDisplayed()
        compose.onNodeWithText("429 配额已耗尽").assertIsDisplayed()
        compose.onNodeWithContentDescription("查看子代理 coder 失败原因与过程").assertIsDisplayed()
        compose.onNodeWithTag("chat-error-banner").assertIsDisplayed()
        compose.onNodeWithText("本轮执行失败").assertIsDisplayed()
        compose.onNodeWithText("RateLimitError: 429 配额已耗尽").assertIsDisplayed()
    }

    @Test
    fun panelStateMergesRefreshLatestAndPrependsOlderTurns() = runBlocking {
        var latestOrdinal = 2
        val loader = SubagentTranscriptLoader { _, before ->
            if (before == 0) {
                SubagentTurnsPage(
                    turns = (latestOrdinal downTo 1).map { SubagentTurn(it, items = listOf(SubagentTurnItem("a$it", "assistant", "turn-$it"))) },
                    hasMore = true,
                    oldestOrdinal = 1
                )
            } else {
                SubagentTurnsPage(
                    turns = listOf(SubagentTurn(0, items = listOf(SubagentTurnItem("a0", "assistant", "turn-0")))),
                    hasMore = false,
                    oldestOrdinal = 0
                )
            }
        }
        val panel = SubagentPanelState("ab6a79f00", loader)
        panel.loadInitial()
        assertEquals(listOf(1, 2), panel.turns.map { it.ordinal })
        latestOrdinal = 3
        assertEquals(1, panel.refreshLatest())
        assertEquals(listOf(1, 2, 3), panel.turns.map { it.ordinal })
        val added = panel.loadOlder()
        assertEquals(1, added)
        assertEquals(listOf(0, 1, 2, 3), panel.turns.map { it.ordinal })
    }
}
