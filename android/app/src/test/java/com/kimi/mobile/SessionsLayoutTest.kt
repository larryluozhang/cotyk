package com.kimi.mobile

import android.os.Looper
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.ToggleButton
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.LooperMode

/** Real View/XML layout regression tests; no resume, so no backend/network is started. */
@RunWith(org.robolectric.RobolectricTestRunner::class)
@Config(sdk = [34])
@LooperMode(LooperMode.Mode.PAUSED)
class SessionsLayoutTest {
    @Test
    fun expandedDispatchAndOrdinaryListsCanBothReachTheLastRow() {
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).create()
        try {
            val activity = controller.get()
            val root = activity.findViewById<ViewGroup>(android.R.id.content).getChildAt(0)
            activity.findViewById<View>(R.id.btnDispatchToggle).performClick()
            val ordinary = activity.findViewById<RecyclerView>(R.id.recyclerSessions)
            val dispatch = activity.findViewById<RecyclerView>(R.id.recyclerDispatchSessions)
            val rows = (0 until 200).map { index ->
                SessionItem("session-$index", "会话 $index", "2026-11-18T12:00:00", false, "workspace")
            }
            (ordinary.adapter as SessionAdapter).submit(rows)
            (dispatch.adapter as SessionAdapter).submit(rows)

            // Narrow, short screen with expanded filters: headers must not eat all height.
            layout(root, activity.dp(360), activity.dp(480))
            assertTrue("ordinary viewport must stay visible", ordinary.height > 0)
            assertTrue("dispatch viewport must stay visible", dispatch.height > 0)
            assertEquals(ordinary.height, dispatch.height)
            for (recycler in listOf(ordinary, dispatch)) {
                assertTrue("long list must be scrollable", recycler.canScrollVertically(1))
                recycler.scrollBy(0, activity.dp(100_000))
                layout(root, activity.dp(360), activity.dp(480))
                val manager = recycler.layoutManager as LinearLayoutManager
                assertEquals(rows.lastIndex, manager.findLastVisibleItemPosition())
                assertFalse("must reach bottom", recycler.canScrollVertically(1))
                assertTrue("must be able to scroll back", recycler.canScrollVertically(-1))
            }
            assertFalse("header must not contain list RecyclerViews",
                hasAncestor(dispatch, SessionsHeaderScrollView::class.java))
            assertFalse(hasAncestor(ordinary, SessionsHeaderScrollView::class.java))
            assertFalse(hasAncestor(dispatch, SwipeRefreshLayout::class.java))
        } finally {
            controller.destroy()
        }
    }

    @Test
    fun collapsedDispatchRestoresTheOrdinaryViewport() {
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).create()
        try {
            val activity = controller.get()
            val root = activity.findViewById<ViewGroup>(android.R.id.content).getChildAt(0)
            val ordinary = activity.findViewById<RecyclerView>(R.id.recyclerSessions)
            val toggle = activity.findViewById<View>(R.id.btnDispatchToggle)
            layout(root, activity.dp(360), activity.dp(640))
            val collapsedHeight = ordinary.height
            toggle.performClick()
            layout(root, activity.dp(360), activity.dp(640))
            assertTrue(ordinary.height < collapsedHeight)
            toggle.performClick()
            layout(root, activity.dp(360), activity.dp(640))
            assertEquals(View.GONE, activity.findViewById<View>(R.id.blockDispatchList).visibility)
            assertEquals(collapsedHeight, ordinary.height)
        } finally {
            controller.destroy()
        }
    }

    @Test
    fun searchBarIsOneThirdShorterAndContentToggleStaysOnTheRight() {
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).create()
        try {
            val activity = controller.get()
            val root = activity.findViewById<ViewGroup>(android.R.id.content).getChildAt(0)
            layout(root, activity.dp(360), activity.dp(640))
            val search = activity.findViewById<EditText>(R.id.etSearchSessions)
            val toggle = activity.findViewById<ToggleButton>(R.id.toggleSearchContent)
            val bar = activity.findViewById<ViewGroup>(R.id.blockSearch)
            assertSame(bar, toggle.parent)
            assertTrue("toggle must follow text input", toggle.left >= search.right)
            assertEquals("no old independent checkbox row", 0, root.findViewsWithTextCount("同时搜索消息内容"))

            val oldSearch = EditText(activity).apply {
                setBackgroundColor(android.graphics.Color.TRANSPARENT)
                textSize = 16f
                maxLines = 1
                includeFontPadding = false
                setPadding(0, activity.dp(14), 0, activity.dp(14))
            }
            oldSearch.measure(
                View.MeasureSpec.makeMeasureSpec(search.width, View.MeasureSpec.EXACTLY),
                View.MeasureSpec.makeMeasureSpec(activity.dp(100), View.MeasureSpec.AT_MOST)
            )
            assertTrue("search=${bar.height}, old=${oldSearch.measuredHeight}, " +
                "limit=${oldSearch.measuredHeight * 2 / 3 + activity.dp(1)}",
                bar.height <= oldSearch.measuredHeight * 2 / 3 + activity.dp(1))
        } finally {
            controller.destroy()
        }
    }

    @Test
    fun contentTogglePersistsAndDescribesBothStates() {
        Prefs.setSearchContent(RuntimeEnvironment.getApplication(), false)
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).create()
        try {
            val activity = controller.get()
            val toggle = activity.findViewById<ToggleButton>(R.id.toggleSearchContent)
            val search = activity.findViewById<EditText>(R.id.etSearchSessions)
            assertFalse(toggle.isChecked)
            assertTrue(toggle.contentDescription.contains("关闭"))
            toggle.performClick()
            assertTrue(toggle.isChecked)
            assertTrue(Prefs.searchContent(activity))
            assertTrue(toggle.contentDescription.contains("开启"))
            assertTrue(search.hint.contains("消息"))
            toggle.performClick()
            assertFalse(Prefs.searchContent(activity))
            assertTrue(search.hint.contains("标题"))
            assertTrue(toggle.contentDescription.contains("关闭"))
        } finally {
            controller.destroy()
        }
    }

    @Test
    fun swipeRefreshChecksTheScrolledListRatherThanItsFrameWrapper() {
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).create()
        try {
            val activity = controller.get()
            val root = activity.findViewById<ViewGroup>(android.R.id.content).getChildAt(0)
            val recycler = activity.findViewById<RecyclerView>(R.id.recyclerSessions)
            (recycler.adapter as SessionAdapter).submit((0 until 200).map { index ->
                SessionItem("$index", "会话 $index", "2026-11-18T12:00:00", false, "workspace")
            })
            layout(root, activity.dp(360), activity.dp(640))
            val swipe = activity.findViewById<SwipeRefreshLayout>(R.id.swipeRefresh)
            assertFalse(swipe.canChildScrollUp())
            recycler.scrollBy(0, activity.dp(100_000))
            layout(root, activity.dp(360), activity.dp(640))
            assertTrue("pull-to-refresh must not steal downward list scrolling",
                swipe.canChildScrollUp())
            assertFalse(swipe.isRefreshing)
        } finally {
            controller.destroy()
        }
    }

    @Test
    fun largeTextAndShortScreenKeepListsVisibleWithoutClippingSearch() {
        RuntimeEnvironment.setFontScale(1.3f)
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).create()
        try {
            val activity = controller.get()
            val root = activity.findViewById<ViewGroup>(android.R.id.content).getChildAt(0)
            activity.findViewById<View>(R.id.btnDispatchToggle).performClick()
            layout(root, activity.dp(320), activity.dp(480))
            val search = activity.findViewById<EditText>(R.id.etSearchSessions)
            val layout = search.layout
            val metrics = search.paint.fontMetricsInt
            val baseline = layout.getLineBaseline(0)
            assertTrue("large text must fit without clipping: baseline=$baseline, descent=${metrics.descent}, view=${search.height}",
                baseline + metrics.descent <= search.height)
            assertTrue(activity.findViewById<RecyclerView>(R.id.recyclerSessions).height > 0)
            assertTrue(activity.findViewById<RecyclerView>(R.id.recyclerDispatchSessions).height > 0)
        } finally {
            controller.destroy()
            RuntimeEnvironment.setFontScale(1f)
        }
    }

    private fun layout(root: View, width: Int, height: Int) {
        shadowOf(Looper.getMainLooper()).idle()
        root.measure(
            View.MeasureSpec.makeMeasureSpec(width, View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(height, View.MeasureSpec.EXACTLY)
        )
        root.layout(0, 0, width, height)
    }

    private fun android.content.Context.dp(value: Int) =
        (value * resources.displayMetrics.density).toInt()

    private fun hasAncestor(view: View, type: Class<*>): Boolean {
        var parent = view.parent
        while (parent != null) {
            if (type.isInstance(parent)) return true
            parent = parent.parent
        }
        return false
    }

    private fun View.findViewsWithTextCount(text: String): Int {
        val matches = arrayListOf<View>()
        findViewsWithText(matches, text, View.FIND_VIEWS_WITH_TEXT)
        return matches.size
    }
}
