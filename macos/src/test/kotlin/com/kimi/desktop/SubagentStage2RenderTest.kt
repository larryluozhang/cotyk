package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.toAwtImage
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.dp
import org.junit.Rule
import kotlin.test.Test
import java.io.File
import javax.imageio.ImageIO

/**
 * Stage 2 离屏渲染核验（无真实服务端依赖，纳入默认 check）：
 * 输出「运行中 + 已完成卡片」与「只读子代理过程面板」截图供视觉复核。
 */
class SubagentStage2RenderTest {
    @get:Rule
    val compose = createComposeRule()

    private val outDir: File
        get() = File("build/reports/subagent-ui").apply { mkdirs() }

    @Test
    fun renderSubagentCardsAndReadonlyPanel() {
        val running = SubagentRun(
            agentId = "ab6a79f00",
            subagentType = "explore",
            status = SubagentStatus.Running,
            tokenInput = 12_400L,
            tokenOutput = 1_820L
        )
        val finished = SubagentRun(
            agentId = "cd91e02b4",
            subagentType = "coder",
            status = SubagentStatus.Finished,
            tokenInput = 8_200L,
            tokenOutput = 3_410L
        )
        val loader = SubagentTranscriptLoader { _, _ ->
            SubagentTurnsPage(
                turns = listOf(
                    SubagentTurn(
                        ordinal = 1,
                        agentId = "ab6a79f00",
                        items = listOf(
                            SubagentTurnItem("u1", "user_message", "排查子代理状态卡片与只读面板的视觉对齐"),
                            SubagentTurnItem("th1", "thinking", "先对照 Theme.kt 令牌与 ToolActivityRow 几何"),
                            SubagentTurnItem("tc1", "tool_call", text = "{\"path\":\"SubagentUi.kt\"}", toolName = "Read", toolDone = true),
                            SubagentTurnItem("a1", "assistant", "已复用 StatusDot、LedgerStatusChip 与 Popup 遮罩，运行中呼吸蓝点与 token 用量，完成后显示查看过程入口。")
                        )
                    )
                ),
                hasMore = true,
                oldestOrdinal = 1,
                metaDescription = "对齐 kimi-web 子代理交互：卡片状态 + 只读过程面板",
                metaSubagentType = "explore"
            )
        }

        compose.setContent {
            CompositionLocalProvider(LocalDensity provides Density(1f, 1f)) {
                KimiTheme {
                    Box(
                        modifier = Modifier.size(960.dp, 640.dp).background(CanvasBg),
                        contentAlignment = Alignment.Center
                    ) {
                        Column(modifier = Modifier.fillMaxSize().padding(top = 24.dp)) {
                            SubagentCardList(runs = listOf(running, finished), onSelect = {})
                        }
                        SubagentReadonlyPanel(
                            run = running.copy(status = SubagentStatus.Finished),
                            loader = loader,
                            onDismiss = {}
                        )
                    }
                }
            }
        }
        compose.waitUntil(5_000) {
            compose.onAllNodesWithText("已复用 StatusDot、LedgerStatusChip 与 Popup 遮罩，运行中呼吸蓝点与 token 用量，完成后显示查看过程入口。")
                .fetchSemanticsNodes().isNotEmpty()
        }
        compose.waitForIdle()
        val file = File(outDir, "subagent-card-and-panel.png")
        ImageIO.write(compose.onNodeWithTag("subagent-panel").captureToImage().toAwtImage(), "png", file)
        println("saved ${file.absolutePath}")

        // 再渲染无弹窗的纯卡片列表截图
        compose.setContent {
            CompositionLocalProvider(LocalDensity provides Density(1f, 1f)) {
                KimiTheme {
                    Box(modifier = Modifier.size(720.dp, 220.dp).background(CanvasBg), contentAlignment = Alignment.Center) {
                        SubagentCardList(runs = listOf(running, finished), onSelect = {}, modifier = Modifier.testTag("subagent-cards-only"))
                    }
                }
            }
        }
        compose.waitForIdle()
        val cardsFile = File(outDir, "subagent-cards.png")
        ImageIO.write(compose.onNodeWithTag("subagent-cards-only").captureToImage().toAwtImage(), "png", cardsFile)
        println("saved ${cardsFile.absolutePath}")
    }

    @Test
    fun renderSummaryBarAndFailureBanner() {
        val runs = listOf(
            SubagentRun("ab6a79f00", "explore", status = SubagentStatus.Running),
            SubagentRun("cd91e02b4", "coder", status = SubagentStatus.Finished),
            SubagentRun("ef83a12c0", "Explore", status = SubagentStatus.Failed, errorMessage = "provider timeout")
        )
        compose.setContent {
            CompositionLocalProvider(LocalDensity provides Density(1f, 1f)) {
                KimiTheme {
                    Column(modifier = Modifier.size(720.dp, 260.dp).background(CanvasBg).padding(vertical = 16.dp)) {
                        SubagentSummaryBar(runs = runs, onClick = {}, expanded = false)
                        SubagentWorkingCard(run = runs[2], onClick = {})
                        ErrorBanner(title = "本轮执行失败", detail = "RateLimitError: 429 too many requests")
                    }
                }
            }
        }
        compose.waitForIdle()
        val file = File(outDir, "subagent-summary-and-error.png")
        ImageIO.write(compose.onNodeWithTag("subagent-summary-bar").captureToImage().toAwtImage(), "png", file)
        println("saved ${file.absolutePath}")
    }
}
