package com.kimi.mobile

import android.content.Context
import android.os.Looper
import androidx.recyclerview.widget.RecyclerView
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * 会话目录加载不得被单台主机拖死（2026-12-13 mi-9 实证）。
 *
 * 现场：X1 离线/桥挂死，`x1:claude` 的 /sessions 等到 readTimeout(30s) 才失败；
 * loadAll 用 `future.get()` 串行等所有主机 → 整个目录 30s 后才渲染，60s 后自动
 * 刷新重来，用户看到"一直在转"。
 *
 * 断言：一台慢主机 + 一台正常主机时，正常主机的会话必须在远早于慢主机超时前出现。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class SessionsLoadIsolationTest {

    private lateinit var fast: MockWebServer
    private lateinit var slow: MockWebServer
    private lateinit var app: Context
    private var activity: SessionsActivity? = null
    private val slowRelease = CountDownLatch(1)

    @Before
    fun setUp() {
        app = RuntimeEnvironment.getApplication()
        fast = MockWebServer()
        fast.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                return when {
                    path.startsWith("/api/v1/meta") -> MockResponse().setResponseCode(200)
                        .setBody("""{"code":0,"data":{"server":"kimi"}}""")
                    path.startsWith("/api/v1/sessions") -> MockResponse().setResponseCode(200)
                        .setBody(
                            """{"code":0,"data":{"items":[
                               {"id":"fast-1","title":"快速主机的会话",
                                "updated_at":"2026-12-13T10:00:00","busy":false,
                                "workspace_id":"ws-1","pending_interaction":"none"}
                             ]}}"""
                        )
                    path.startsWith("/api/v1/workspaces") -> MockResponse().setResponseCode(200)
                        .setBody("""{"code":0,"data":{"items":[]}}""")
                    else -> MockResponse().setResponseCode(200).setBody("""{"code":0,"data":{}}""")
                }
            }
        }
        fast.start()

        // 慢主机：/sessions 一直不回，直到测试结束（模拟挂死的桥 + 30s readTimeout）
        slow = MockWebServer()
        slow.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                if (path.startsWith("/api/v1/sessions") || path.startsWith("/api/v1/meta")) {
                    // socket policy NO_RESPONSE：连接建立但永不应答
                    return MockResponse().setSocketPolicy(okhttp3.mockwebserver.SocketPolicy.NO_RESPONSE)
                }
                return MockResponse().setResponseCode(200)
                    .setBody("""{"code":0,"data":{"items":[]}}""")
            }
        }
        slow.start()

        Prefs.replaceProfiles(app, emptyList())
        // 慢主机故意排在前面：按序 future.get() 的实现会被它卡满 30s 超时，
        // 后面已就绪的快主机也拿不到渲染机会。
        Prefs.upsertProfile(
            app, HostProfile("slow", "慢主机", slow.url("/").toString().removeSuffix("/"), "tok")
        )
        Prefs.upsertProfile(
            app, HostProfile("fast", "快主机", fast.url("/").toString().removeSuffix("/"), "tok")
        )
        Prefs.setActiveProfile(app, "fast")
        Prefs.setRefreshIntervalSec(app, 0)  // 只测首轮，不叠自动刷新
        Api.inboxBaseUrl = fast.url("/").toString().removeSuffix("/")
    }

    @After
    fun tearDown() {
        runCatching { activity?.finish() }
        runCatching { shadowOf(Looper.getMainLooper()).idle() }
        slowRelease.countDown()
        runCatching { fast.shutdown() }
        runCatching { slow.shutdown() }
        runCatching { Prefs.replaceProfiles(app, emptyList()) }
    }

    @Test
    fun fastHostSessionsAppearWithoutWaitingForSlowHost() {
        val started = System.currentTimeMillis()
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).setup()
        activity = controller.get()
        val recycler = activity!!.findViewById<RecyclerView>(R.id.recyclerSessions)

        // 轮询主线程直到快主机会话出现；慢主机仍在 NO_RESPONSE。
        // 阈值 12s 远小于原实现的 30s readTimeout，也小于两主机串行叠加。
        val deadline = started + 12_000
        var seen = false
        while (System.currentTimeMillis() < deadline) {
            shadowOf(Looper.getMainLooper()).idle()
            val adapter = recycler.adapter as? SessionAdapter
            if (adapter != null && adapter.itemCount > 0) { seen = true; break }
            Thread.sleep(50)
        }
        assertTrue(
            "快主机会话必须立即渲染，不能被慢主机的 30s 超时拖住（elapsed=" +
                (System.currentTimeMillis() - started) + "ms）",
            seen
        )
        assertTrue(
            "渲染必须远早于慢主机 readTimeout(30s)，实际 ${System.currentTimeMillis() - started}ms",
            System.currentTimeMillis() - started < 12_000
        )
        controller.destroy()
    }

    @Test
    fun failingHostEntersCooldownAndIsSkippedNextRound() {
        val controller = Robolectric.buildActivity(SessionsActivity::class.java).setup()
        activity = controller.get()
        // 第一轮：慢主机超预算 → 记失败并进冷却
        val firstDeadline = System.currentTimeMillis() + 15_000
        while (System.currentTimeMillis() < firstDeadline) {
            shadowOf(Looper.getMainLooper()).idle()
            val holder = activity!!.findViewById<android.widget.TextView>(R.id.tvLoadError)
            if (holder.text.toString().contains("慢主机")) break
            Thread.sleep(50)
        }
        // 第二轮：冷却生效，慢主机不再被请求，收件箱/快主机即时应答
        val secondStart = System.currentTimeMillis()
        activity!!.runOnUiThread { activity!!.findViewById<android.view.View>(R.id.swipeRefresh) }
        controller.pause().resume()
        val secondDeadline = secondStart + 8_000
        var renderedSecondRound = false
        while (System.currentTimeMillis() < secondDeadline) {
            shadowOf(Looper.getMainLooper()).idle()
            val recycler = activity!!.findViewById<RecyclerView>(R.id.recyclerSessions)
            val adapter = recycler.adapter as? SessionAdapter
            if (adapter != null && adapter.itemCount > 0) { renderedSecondRound = true; break }
            Thread.sleep(50)
        }
        assertTrue(
            "冷却期内第二轮刷新不得再为离线主机白等预算（elapsed=" +
                (System.currentTimeMillis() - secondStart) + "ms）",
            renderedSecondRound
        )
        assertTrue(
            "第二轮应远快于 8s，实际 ${System.currentTimeMillis() - secondStart}ms",
            System.currentTimeMillis() - secondStart < 8_000
        )
        controller.destroy()
    }
}
