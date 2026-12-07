package com.kimi.mobile

import android.graphics.Canvas
import android.view.ViewGroup
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import io.noties.markwon.Markwon
import io.noties.markwon.core.spans.TextViewSpan
import io.noties.markwon.ext.tables.TablePlugin
import io.noties.markwon.utils.SpanUtils
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * 表格溢出裁剪修复（2026-11-30）回归：
 * 根因 = TableRowSpan 列宽取 SpanUtils.width(canvas,text)，直设 text 缺 TextViewSpan 时
 * 退化为整幅 canvas 宽（RecyclerView 宽）→ 表格溢出气泡右缘被裁。
 * 修复 = 回填前 TextViewSpan.applyTo + 含表格气泡 MATCH_PARENT。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class MessageAdapterTableWidthTest {

    private val md5col = """
        |列一|列二|列三|列四|列五|
        |---|---|---|---|---|
        |长文本单元格内容需要换行显示|二|三|四|五|
    """.trimIndent()

    @Test
    fun containsTableRow_detectsGfmTable() {
        assertTrue(MessageAdapter.containsTableRow(md5col))
        assertTrue(MessageAdapter.containsTableRow("前文\n\n|a|b|\n|---|---|\n|1|2|\n\n后文"))
        assertFalse(MessageAdapter.containsTableRow("普通|竖线|文本\n第二行无分隔"))
        assertFalse(MessageAdapter.containsTableRow(""))
    }

    @Test
    fun spanUtilsWidth_usesTextViewWidthWhenTextViewSpanAttached() {
        val appContext: android.content.Context = ApplicationProvider.getApplicationContext()
        val tv = TextView(appContext)
        tv.setPadding(8, 0, 8, 0)
        tv.left = 0
        tv.right = 500

        val markwon = Markwon.builder(appContext)
            .usePlugin(TablePlugin.create(appContext))
            .build()
        val spanned = markwon.toMarkdown(md5col)

        // 未挂 TextViewSpan：退化为 canvas 宽（模拟 RecyclerView 整幅宽 = 溢出气泡的旧路径）
        val bigCanvas = Canvas(android.graphics.Bitmap.createBitmap(1080, 100, android.graphics.Bitmap.Config.ARGB_8888))
        assertEquals(1080, SpanUtils.width(bigCanvas, spanned))

        // 挂 TextViewSpan 后：取 textView.getWidth() - padding = 500 - 16
        val spannable = android.text.SpannableString(spanned)
        TextViewSpan.applyTo(spannable, tv)
        assertEquals(484, SpanUtils.width(bigCanvas, spannable))
        assertEquals(tv, TextViewSpan.textViewOf(spannable))
    }

    @Test
    fun textViewSpan_applyToReplacesPreviousReference() {
        val tv1 = TextView(ApplicationProvider.getApplicationContext())
        val tv2 = TextView(ApplicationProvider.getApplicationContext())
        val spannable = android.text.SpannableString("x")
        TextViewSpan.applyTo(spannable, tv1)
        TextViewSpan.applyTo(spannable, tv2)
        assertEquals(tv2, TextViewSpan.textViewOf(spannable))
    }
}
