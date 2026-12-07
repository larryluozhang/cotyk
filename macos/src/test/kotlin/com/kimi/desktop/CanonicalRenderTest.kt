package com.kimi.desktop

import androidx.compose.ui.graphics.toAwtImage
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.onRoot
import org.junit.Rule
import org.junit.Test
import java.io.File
import javax.imageio.ImageIO

/** canonical 记录渲染回归：think 默认折叠（不裸显英文推理）；tool 原始 JSON 不裸显；markdown 保持 */
class CanonicalRenderTest {
    @get:Rule
    val compose = createComposeRule()

    @Test
    fun thinkingCollapsedAndToolJsonNotRenderedAsBody() {
        val think = "Let me analyze the app state. The window list shows multiple windows so I need to figure out which one is focused."
        val toolJson = "{\"output\":\n{\"window_id\":14897,\"app\":\"Finder\"}\n}"
        compose.setContent {
            KimiTheme {
                ColumnOfCanonicalRecords(think, toolJson)
            }
        }
        compose.waitForIdle()
        Thread.sleep(2000)
        compose.waitForIdle()
        // 断言 1：think 原文不出现在正文字符串节点中（折叠块未展开）
        println("thinkNodes=" + compose.onAllNodesWithText(think.take(60), substring = true).fetchSemanticsNodes().size)
        assert(compose.onAllNodesWithText(think.take(60), substring = true).fetchSemanticsNodes().isEmpty()) {
            "think 推理原文被渲染进正文（应默认折叠）"
        }
        // 断言 2：tool 原始 JSON 不出现在正文字符串节点中
        // tool 卡片摘要行只呈现首行（不出现 {"output" 开头的原始 JSON 段落）
        val hit = compose.onAllNodesWithText("{\"output\"", substring = true).fetchSemanticsNodes()
        hit.forEachIndexed { i, n -> println("HIT[$i]=" + n.config.map { it.value.toString().take(140) }) }
        assert(hit.isEmpty()) {
            "tool 原始 JSON 被渲染进正文（应卡片/摘要行呈现）"
        }
        // 思考过程标题行应存在（折叠块）
        assert(compose.onAllNodesWithText("思考过程", substring = true).fetchSemanticsNodes().isNotEmpty()) {
            "思考过程折叠块未渲染"
        }
        ImageIO.write(
            compose.onRoot().captureToImage().toAwtImage(), "png",
            File("/tmp/kimi-canonical-render.png")
        )
        println("saved /tmp/kimi-canonical-render.png")
    }
}

@androidx.compose.runtime.Composable
private fun ColumnOfCanonicalRecords(think: String, toolJson: String) {
    androidx.compose.foundation.layout.Column {
        MessageBubble(role = "user", text = "帮我看下窗口状态")
        // canonical thinking 记录 → 折叠块
        MessageBubble(role = "thinking", text = think)
        // canonical tool 记录（桥未透出 tool_name 时）→ 弱化摘要行
        MessageBubble(role = "tool", text = toolJson)
        MessageBubble(role = "assistant", text = "当前前台是 Finder（window_id=14897）。")
    }
}
