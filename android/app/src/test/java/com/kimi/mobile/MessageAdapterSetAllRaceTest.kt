package com.kimi.mobile

import android.content.Context
import android.view.View
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf

/**
 * FIX-DIFF-RACE 回归测试：busy 大会话连续 setAll 的 DiffUtil 派发与 RecyclerView 布局竞争。
 * ① 布局期间（isComputingLayout）触发的 setAll 与随后一次 setAll 合并，下一帧只派发一次、
 *    items 与最新数据一致；
 * ② 正常满窗口渲染不触发自愈；
 * ③ childCount 与 itemCount 严重脱节（<=3 vs >=10）时 notifyDataSetChanged 自愈一次。
 */
@RunWith(RobolectricTestRunner::class)
class MessageAdapterSetAllRaceTest {

    private class CountingObserver : RecyclerView.AdapterDataObserver() {
        var fullResets = 0
        override fun onChanged() {
            fullResets++
        }
    }

    private fun msg(id: String) = ChatMsg(id, "user", "text $id")

    private fun data(prefix: String, n: Int) = (0 until n).map { msg("$prefix-$it") }

    private fun drainMainLooper() {
        shadowOf(android.os.Looper.getMainLooper()).idle()
    }

    private fun attach(adapter: MessageAdapter, heightPx: Int = 1200): RecyclerView {
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        val rv = RecyclerView(ctx)
        rv.layoutManager = LinearLayoutManager(ctx)
        rv.adapter = adapter
        rv.measure(
            View.MeasureSpec.makeMeasureSpec(1080, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(heightPx, View.MeasureSpec.EXACTLY)
        )
        rv.layout(0, 0, 1080, heightPx)
        return rv
    }

    @Test
    fun fullWindowLayoutDoesNotTriggerSelfHeal() {
        val adapter = MessageAdapter()
        val observer = CountingObserver()
        adapter.registerAdapterDataObserver(observer)
        adapter.setAll(data("m", 40))
        assertEquals(30, adapter.itemCount)
        val rv = attach(adapter)
        drainMainLooper()
        assertTrue("可见 child 数应远大于 3，实际=${rv.childCount}", rv.childCount > 3)
        assertEquals("正常渲染不应触发 notifyDataSetChanged 自愈", 0, observer.fullResets)
    }

    @Test
    fun consecutiveSetAllDuringLayoutMergesIntoSingleDispatch() {
        val adapter = MessageAdapter()
        adapter.setAll(data("a", 10))
        assertEquals(10, adapter.itemCount)
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        val rv = RecyclerView(ctx)
        var duringLayout: (() -> Unit)? = null
        rv.layoutManager = object : LinearLayoutManager(ctx) {
            override fun onLayoutChildren(recycler: RecyclerView.Recycler?, state: RecyclerView.State?) {
                super.onLayoutChildren(recycler, state)
                duringLayout?.invoke()
                duringLayout = null
            }
        }
        rv.adapter = adapter
        rv.measure(
            View.MeasureSpec.makeMeasureSpec(1080, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(1200, View.MeasureSpec.EXACTLY)
        )
        rv.layout(0, 0, 1080, 1200)
        // 第一轮：布局期间触发 setAll(b, 35)（模拟 WS 帧在布局中到达）→ 应被 post 到下一帧
        duringLayout = { adapter.setAll(data("b", 35)) }
        rv.requestLayout()
        rv.measure(
            View.MeasureSpec.makeMeasureSpec(1080, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(1200, View.MeasureSpec.EXACTLY)
        )
        rv.layout(0, 0, 1080, 1200)
        // 第二轮：post 消费前又来一次 setAll(c, 40) → 应与 b 合并，只派发最新数据
        adapter.setAll(data("c", 40))
        drainMainLooper()
        assertEquals("fullItems 应为最新数据", 40, adapter.hiddenCount() + adapter.itemCount)
        assertEquals("items 应收敛为最新数据的尾部窗口 30 条", 30, adapter.itemCount)
        assertEquals("c-10", adapter.items.first().id)
        assertEquals("c-39", adapter.items.last().id)
    }

    @Test
    fun severeChildCountMismatchTriggersSelfHeal() {
        val adapter = MessageAdapter()
        val observer = CountingObserver()
        adapter.registerAdapterDataObserver(observer)
        // 先 attach（真实时序：setAll 总在 RecyclerView attach 之后被调用，自愈校验才有宿主可查）
        attach(adapter, heightPx = 8)
        adapter.setAll(data("m", 30))
        // 极小视口：布局只挂上极少 child（模拟 mutation during layout 后的脱节中间态）
        drainMainLooper()
        assertEquals("childCount 与 itemCount 严重脱节应触发一次自愈", 1, observer.fullResets)
        assertEquals(30, adapter.itemCount)
    }
}
