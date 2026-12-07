package com.kimi.desktop

import androidx.compose.ui.graphics.toAwtImage
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onRoot
import org.junit.Rule
import org.junit.Test
import java.io.File
import javax.imageio.ImageIO

/** 离屏渲染验证：气泡 markdown 富文本（粗体/标题/列表/代码块/表格/引用/链接） */
class MdRenderTest {
    @get:Rule
    val compose = createComposeRule()

    @Test
    fun bubbleRendersMarkdown() {
        val md = """
## 标题二
这是**粗体**与*斜体*，还有`行内代码`。
- 列表项一
- 列表项二

```
fun main() = println("hi")
```

| 名称 | 数量 |
|------|------|
| 苹果 | 3 |
| 香蕉 | 5 |

> 引用块
[链接文字](https://example.com)
""".trimIndent()
        compose.setContent {
            KimiTheme {
                MessageBubble(role = "assistant", text = md)
            }
        }
        compose.waitForIdle()
        Thread.sleep(2500)  // mikepenz 0.45 的 Markdown() 默认异步解析（Dispatchers.Default），等解析完成
        compose.waitForIdle()
        ImageIO.write(compose.onRoot().captureToImage().toAwtImage(), "png", File("/tmp/kimi-md-bubble.png"))
        println("saved /tmp/kimi-md-bubble.png")
    }

    @Test
    fun bubbleRendersLongTable() {
        // 回归用例：单元格长文本必须换行完整显示（库默认 maxLines=1+Ellipsis 截断，v0.7.8 修复）
        val long1 = "这是一段非常长的单元格文本，用来验证表格单元格在内容超出单列宽度时会自动换行而不是被省略号截断，换行后所有内容都应该完整可见"
        val long2 = "另一格同样很长的内容：The quick brown fox jumps over the lazy dog, and this sentence keeps going to force multiple lines inside the cell"
        val md = """
| 字段 | 说明 | 备注 |
|------|------|------|
| alpha | $long1 | $long2 |
| beta | 短文本 | 正常格 |
""".trimIndent()
        compose.setContent {
            KimiTheme {
                MessageBubble(role = "assistant", text = md)
            }
        }
        compose.waitForIdle()
        Thread.sleep(2500)  // 等异步解析完成
        compose.waitForIdle()
        ImageIO.write(compose.onRoot().captureToImage().toAwtImage(), "png", File("/tmp/kimi-md-longtable.png"))
        println("saved /tmp/kimi-md-longtable.png")
    }
}
