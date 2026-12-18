package com.kimi.mobile

import android.content.Intent
import android.os.Looper
import androidx.recyclerview.widget.RecyclerView
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * FIX-SCROLL-FOLLOW 集成回归：真实 ChatActivity + RecyclerView 滚动事件驱动 autoFollowBottom。
 *
 * 覆盖验收点：上滑（onScrolled dy<0）→ autoFollowBottom=false（刷新走锚点保持，不 scrollToBottom）；
 * 滑回最底部（dy>0 且 isNearBottom）→ 重新锁定 true（后续刷新恢复跟随滚底）。
 * 用 Robolectric 真实布局 + scrollBy 派发 onScrolled（见 probe 实证：scrollBy(0,-400) 能产生 dy<0）。
 * 私有字段经反射读取（与 Activity 的滚动监听写入同一字段，验证接线而非纯逻辑）。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class AutoFollowActivityTest {

    private lateinit var activity: ChatActivity
    private lateinit var recycler: RecyclerView
    private lateinit var adapter: MessageAdapter
    private lateinit var followField: java.lang.reflect.Field

    private fun build() {
        val intent = Intent(RuntimeEnvironment.getApplication(), ChatActivity::class.java)
            .putExtra(ChatActivity.EXTRA_SESSION_ID, "s1")
            .putExtra(ChatActivity.EXTRA_SESSION_TITLE, "测试会话")
        activity = Robolectric.buildActivity(ChatActivity::class.java, intent).setup().get()
        // 内容塞满多屏（60 条，窗口 30 条），保证有真实可滚动区间
        recycler = activity.findViewById(R.id.recyclerMessages)
        adapter = recycler.adapter as MessageAdapter
        adapter.setAll((0 until 60).map { ChatMsg("m-$it", "user", "msg $it") })
        followField = ChatActivity::class.java.getDeclaredField("autoFollowBottom")
        followField.isAccessible = true
        drain()
        recycler.scrollToPosition(adapter.itemCount - 1)
        drain()
    }

    @After
    fun tearDown() {
        runCatching { activity.finish() }
        runCatching { shadowOf(Looper.getMainLooper()).idle() }
    }

    private fun drain() {
        shadowOf(Looper.getMainLooper()).idle()
        Robolectric.flushForegroundThreadScheduler()
    }

    private fun follow(): Boolean = followField.getBoolean(activity)

    @Test
    fun upwardScroll_unlocksFollow_thenScrollBackRelocks() {
        build()
        assertTrue("初始应在底部且跟随", follow())

        // 用户上滑阅读（dy<0）→ 解锁
        recycler.scrollBy(0, -400)
        drain()
        assertFalse("上滑后应解锁 autoFollow（刷新不拽底）", follow())

        // 继续等一个轮询周期（无滚动，dy=0）→ 仍保持解锁
        drain()
        assertFalse("闲时刷新（无滚动）不得重新锁上", follow())

        // 用户滑回最底部（dy>0 且 isNearBottom）→ 重新锁定
        recycler.scrollBy(0, 400)
        drain()
        assertTrue("滑回底部后应重新锁定 autoFollow（恢复跟随滚底）", follow())
    }

    @Test
    fun upwardScrollSmallDistance_unlocksEvenWithinNearBottomTolerance() {
        build()
        // 小步上滑：仍在 isNearBottom 倒数第 3 条容差内，也必须解锁（根因场景）
        recycler.scrollBy(0, -60)
        drain()
        assertFalse("容差内的上滑同样解锁（阅读最近内容不被拽底）", follow())
    }

    /** 当前纵向滚动偏移（像素） */
    private fun scrollOffset(): Int = recycler.computeVerticalScrollOffset()

    /** 完全滚到底时的最大纵向偏移——scrollToBottom 命中后偏移会钉到该最大值 */
    private fun maxScrollOffset(): Int =
        recycler.computeVerticalScrollRange() - recycler.computeVerticalScrollExtent()

    /** 断言：某内容刷新回调（工具/流式/失败）在"上滑解锁后"不得滚底，阅读锚点保持。
     *  判据：上滑解锁后内容新增（即便堆叠在容差内引起小幅重锚偏移）绝不能被 scrollToBottom
     *  钉到绝对底部——刷新回调后偏移必须仍严格小于最大偏移（即未滚底）。 */
    private fun assertNoScrollAfterUnlock(action: () -> Unit) {
        build()
        assertTrue("初始应在底部且跟随", follow())
        // 用户上滑阅读最近几屏内容（仍在 isNearBottom 容差内）→ 解锁
        recycler.scrollBy(0, -60)
        drain()
        assertFalse("上滑后应解锁", follow())
        val before = scrollOffset()
        val max = maxScrollOffset()
        assertTrue("上滑后尚未到绝对底部", before < max)
        action()
        drain()
        assertTrue("上滑解锁后收到内容刷新不得滚底（不得被钉到绝对底部）", scrollOffset() < max)
        assertFalse("内容刷新不得重新锁上 autoFollow", follow())
    }

    @Test
    fun toolFrame_afterUpScroll_unlock_doesNotScrollToBottom() {
        // 工具帧（agent 跑工具新增条目）：上滑解锁后不再按 isNearBottom 纯位置拽底
        assertNoScrollAfterUnlock {
            activity.onToolFrame("t1", "cmd", "running", "跑工具")
        }
    }

    @Test
    fun streamingFrame_afterUpScroll_unlock_doesNotScrollToBottom() {
        // 流式文本帧（renderStreamingBubbleNow 经 onFrameAppend 触发）：上滑解锁后不再拽底
        assertNoScrollAfterUnlock {
            activity.onFrameAppend("f1", 0, "正在生成回复…")
        }
    }

    @Test
    fun turnFailed_afterUpScroll_unlock_doesNotScrollToBottom() {
        // turn failed/cancelled 错误回显：上滑解锁后不再无条件滚底
        assertNoScrollAfterUnlock {
            activity.onTurnState("failed", "boom")
        }
    }

    @Test
    fun streamingFrame_whileFollowAtBottom_stillScrollsToBottom() {
        // 反向护栏：仍跟随（未上滑）时流式帧照常滚到底——修复不得破坏跟随行为
        build()
        activity.onFrameAppend("f1", 0, "跟随帧")
        drain()
        val lm = recycler.layoutManager as androidx.recyclerview.widget.LinearLayoutManager
        assertEquals("跟随态下新帧应滚到底（末条流式气泡可见）", adapter.itemCount - 1,
            lm.findLastVisibleItemPosition())
        assertTrue("跟随态下收到帧后 autoFollow 仍为 true", follow())
    }
}
