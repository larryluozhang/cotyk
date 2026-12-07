package com.kimi.mobile

import android.content.Context
import android.content.Intent
import android.widget.EditText
import android.widget.TextView
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowDialog
import org.robolectric.Shadows.shadowOf
import android.os.Looper
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit

/**
 * bridge-mode-truth 会话页行为回归：
 * 进入对话显示服务端会话值（空=未知回落本机档案并标注「默认」）；
 * 发送时选择器值 ≠ 服务端上次值（且服务端非空）弹漂移确认，取消不发送；
 * 旧桥无字段整体回落现状行为，不弹确认。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ChatModeTruthTest {

    private lateinit var server: MockWebServer
    private val recorded = CopyOnWriteArrayList<RecordedRequest>()

    /** 本用例建过的会话页：tearDown 先停掉再关 mock（见 tearDown 注释） */
    private val activities = CopyOnWriteArrayList<ChatActivity>()

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        // 会话页所有 REST 走 Prefs 当前主机：指到 mock；应用级单例缓存不随用例销毁，
        // 逐用例清空防串扰
        Prefs.upsertProfile(
            RuntimeEnvironment.getApplication(),
            HostProfile("mode-truth", "mock", server.url("/").toString().removeSuffix("/"), "tok")
        )
        Prefs.setActiveProfile(RuntimeEnvironment.getApplication(), "mode-truth")
        recorded.clear()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                recorded.add(request)
                val p = request.path ?: ""
                return when {
                    p == "/api/v1/sessions/s1" -> json(
                        """{"code":0,"data":{"id":"s1","busy":false,"permission_mode":"yolo","model":"claude-sonnet-4-5"}}"""
                    )
                    p.startsWith("/api/v1/sessions/s1/turns") || p.contains("/agents/main/turns") ->
                        json("""{"code":0,"data":{"turns":[],"has_more":false}}""")
                    p.startsWith("/api/v1/sessions/s1/messages") ->
                        json("""{"code":0,"data":{"items":[]}}""")
                    p.startsWith("/api/v1/sessions/s1/prompts") ->
                        json("""{"code":0,"data":{"queued":[],"active":null,"status":"running"}}""")
                    p.startsWith("/api/v1/sessions/s1/profile") ->
                        json("""{"code":0,"data":{"agent_config":{"plan_mode":false,"permission_mode":"manual","model":""}}}""")
                    p.startsWith("/api/v1/meta") -> json("""{"code":0,"data":{"server":"kimi"}}""")
                    p.startsWith("/api/v1/models") -> json("""{"code":0,"data":{"items":[]}}""")
                    p.startsWith("/api/v1/approvals") || p.startsWith("/api/v1/questions") ->
                        json("""{"code":0,"data":{"items":[]}}""")
                    else -> json("""{"code":0,"data":{}}""")
                }
            }
        }
    }

    @After
    fun tearDown() {
        // 先停 Activity（解除 ConnectionManager/轮询订阅）并等后台任务退出，再关 mock：
        // 残留的在飞请求会让 MockWebServer.shutdown 抛 "Gave up waiting for queue to shut down"
        // （全量套件高负载下实测抖动，单跑不复现）
        runCatching { activities.forEach { it.finish() } }
        runCatching { shadowOf(Looper.getMainLooper()).idle() }
        runCatching { Thread.sleep(300) }
        activities.clear()
        runCatching { server.shutdown() }
    }

    private fun json(body: String): MockResponse = MockResponse()
        .setResponseCode(200)
        .setHeader("Content-Type", "application/json")
        .setBody(body)

    private fun buildChat(extra: Intent.() -> Unit = {}): ChatActivity {
        val intent = Intent(RuntimeEnvironment.getApplication(), ChatActivity::class.java)
            .putExtra(ChatActivity.EXTRA_SESSION_ID, "s1")
            .putExtra(ChatActivity.EXTRA_SESSION_TITLE, "测试会话")
        intent.extra()
        return Robolectric.buildActivity(ChatActivity::class.java, intent).setup().get()
            .also { activities.add(it) }
    }

    /** 轮询等条件成立后再断言：条件成立还要求「稳定 200ms」才返回——
     *  30ms 单次轮询会命中中间态（会话详情未回、模型/权限还没落到概要条），
     *  用例提前结束后 Activity 仍在打请求，tearDown 的 MockWebServer.shutdown 随即抛
     *  "Gave up waiting for queue to shut down"（全量套件高负载下实测抖动）。 */
    private fun waitUntil(what: String, timeoutMs: Long = 15000, settleMs: Long = 200,
                          cond: () -> Boolean) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            Robolectric.flushForegroundThreadScheduler()
            if (cond()) {
                Thread.sleep(settleMs)
                Robolectric.flushForegroundThreadScheduler()
                if (cond()) return
            } else {
                Thread.sleep(30)
            }
        }
        assertTrue("等待超时：$what", cond())
    }

    private fun drainRecorded() {
        Thread.sleep(150)
        recorded.clear()
    }

    // ---- 进会话显示服务端会话值（覆盖本机档案里的异值） ----

    @Test
    fun enterChat_showsServerValues_overridingLocalProfile() {
        // 本机档案：manual + k3；服务端（列表 intent + 详情一致）：yolo + sonnet
        Prefs.saveSessionMode(
            RuntimeEnvironment.getApplication(), "s1",
            SessionProfile(false, false, "manual", "kimi-code/k3", "", "")
        )
        val activity = buildChat {
            putExtra(ChatActivity.EXTRA_SERVER_PERMISSION_MODE, "yolo")
            putExtra(ChatActivity.EXTRA_SERVER_MODEL, "claude-sonnet-4-5")
        }
        waitUntil("概要条显示服务端值") {
            activity.findViewById<TextView>(R.id.tvModeSummary).text.toString()
                .let { it.contains("权限·常规自动") && it.contains("claude-sonnet-4-5") && !it.contains("默认") }
        }
    }

    // ---- 服务端值未知（旧桥无字段）：回落本机档案 + 「默认」弱化标注，发送不弹漂移 ----

    @Test
    fun legacyBridge_fallsBackToLocalDefault_markedAndNoDriftDialog() {
        Prefs.saveSessionMode(
            RuntimeEnvironment.getApplication(), "s1",
            SessionProfile(false, false, "yolo", "", "", "")
        )
        // 详情无 permission_mode/model 字段（旧桥）
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                recorded.add(request)
                val p = request.path ?: ""
                return if (p == "/api/v1/sessions/s1") json("""{"code":0,"data":{"id":"s1","busy":false}}""")
                else json("""{"code":0,"data":{"turns":[],"has_more":false,"items":[],"queued":[],"active":null}}""")
            }
        }
        val activity = buildChat()
        waitUntil("概要条回落本机默认并标注") {
            activity.findViewById<TextView>(R.id.tvModeSummary).text.toString()
                .contains("权限·常规自动（默认）")
        }

        activity.findViewById<EditText>(R.id.etInput).setText("你好")
        activity.findViewById<TextView>(R.id.btnSend).performClick()
        Robolectric.flushForegroundThreadScheduler()
        Thread.sleep(200)
        Robolectric.flushForegroundThreadScheduler()
        assertNull("旧桥服务端值未知：不弹漂移确认", ShadowDialog.getLatestDialog())
        waitUntil("prompt 直接发出") {
            recorded.any { it.path?.startsWith("/api/v1/sessions/s1/prompts") == true && it.method == "POST" }
        }
    }

    // ---- 漂移确认：取消不发送；仍要发送才发 ----

    @Test
    fun driftDialog_cancelDoesNotSend_confirmSends() {
        Prefs.saveSessionMode(
            RuntimeEnvironment.getApplication(), "s1",
            SessionProfile(false, false, "manual", "claude-sonnet-4-5", "", "")
        )
        val activity = buildChat {
            putExtra(ChatActivity.EXTRA_SERVER_PERMISSION_MODE, "yolo")
            putExtra(ChatActivity.EXTRA_SERVER_MODEL, "claude-sonnet-4-5")
        }
        waitUntil("概要条显示服务端 yolo") {
            activity.findViewById<TextView>(R.id.tvModeSummary).text.toString().contains("权限·常规自动")
        }

        // 用户把权限改为「每步确认」（≠ 服务端 yolo）→ 漂移
        activity.findViewById<android.widget.RadioGroup>(R.id.rgPermission)
            .check(R.id.rbManual)
        Robolectric.flushForegroundThreadScheduler()
        drainRecorded()

        activity.findViewById<EditText>(R.id.etInput).setText("改权限后的第一条")
        activity.findViewById<TextView>(R.id.btnSend).performClick()
        Robolectric.flushForegroundThreadScheduler()

        // ShadowAlertDialog.getLatestAlertDialog 追踪不到 appcompat 弹窗 → 用 ShadowDialog.getLatestDialog
        val dialog = ShadowDialog.getLatestDialog() as androidx.appcompat.app.AlertDialog
        assertNotNull("漂移应弹确认框", dialog)
        val msg = dialog
            .findViewById<TextView>(android.R.id.message)?.text?.toString().orEmpty()
        assertTrue(msg.contains("此对话上次以 常规自动 运行，本次将以 每步确认 发送"))

        // 取消：不发送
        dialog!!.getButton(android.app.AlertDialog.BUTTON_NEGATIVE).performClick()
        Robolectric.flushForegroundThreadScheduler()
        Thread.sleep(200)
        assertFalse(
            "取消不得发送 prompt",
            recorded.any { it.path?.startsWith("/api/v1/sessions/s1/prompts") == true && it.method == "POST" }
        )

        // 再次发送并确认：弹同一确认框，点「仍要发送」发出
        activity.findViewById<EditText>(R.id.etInput).setText("改权限后的第一条")
        activity.findViewById<TextView>(R.id.btnSend).performClick()
        Robolectric.flushForegroundThreadScheduler()
        val dialog2 = ShadowDialog.getLatestDialog() as androidx.appcompat.app.AlertDialog
        assertNotNull(dialog2)
        dialog2!!.getButton(android.app.AlertDialog.BUTTON_POSITIVE).performClick()
        waitUntil("确认后 prompt 发出") {
            Robolectric.flushForegroundThreadScheduler()
            recorded.any { it.path?.startsWith("/api/v1/sessions/s1/prompts") == true && it.method == "POST" }
        }
    }

    // ---- 无漂移：选择器与服务端一致，直接发送不弹窗 ----

    @Test
    fun noDrift_sendsWithoutDialog() {
        Prefs.saveSessionMode(
            RuntimeEnvironment.getApplication(), "s1",
            SessionProfile(false, false, "yolo", "claude-sonnet-4-5", "", "")
        )
        val activity = buildChat {
            putExtra(ChatActivity.EXTRA_SERVER_PERMISSION_MODE, "yolo")
            putExtra(ChatActivity.EXTRA_SERVER_MODEL, "claude-sonnet-4-5")
        }
        waitUntil("概要条显示服务端 yolo") {
            activity.findViewById<TextView>(R.id.tvModeSummary).text.toString().contains("权限·常规自动")
        }
        drainRecorded()

        activity.findViewById<EditText>(R.id.etInput).setText("一致直发")
        activity.findViewById<TextView>(R.id.btnSend).performClick()
        Robolectric.flushForegroundThreadScheduler()
        Thread.sleep(200)
        Robolectric.flushForegroundThreadScheduler()
        assertNull(ShadowDialog.getLatestDialog())
        waitUntil("prompt 直接发出") {
            recorded.any { it.path?.startsWith("/api/v1/sessions/s1/prompts") == true && it.method == "POST" }
        }
    }
}
