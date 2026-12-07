package com.kimi.mobile

import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowDialog
import org.robolectric.shadows.ShadowToast
import java.util.concurrent.TimeUnit

/**
 * G15 批2 批准回归（owner 2026-11-26 实证必败修复）：
 * 1. 请求体断言：mr_prefix + kind="g15_approval" + token（+可选 confirm_*）；
 *    批2 若 kind 缺席或错值，服务端对 approved 态 MR 直接 409。
 * 2. 409/422 body.detail 原样进 ApiException.message（不再裸显 "HTTP 500"）。
 * 3. UI：一键路径 toast 与 CP-ANOMALY 弹窗 tvServerDetail 均含服务端 detail 原文。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class G15ApproveTest {
    private lateinit var server: MockWebServer

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        Api.ledgerTokenProvider = { "" }
        Api.ledgerReadTokenProvider = { "" }
        // UI 路径走 Api.inboxBaseUrl 默认值（onResume 的 loadInbox 等也会打这里）
        Api.inboxBaseUrl = server.url("").toString().trimEnd('/')
    }

    @After
    fun tearDown() {
        server.shutdown()
    }

    private fun takeJson(): JSONObject {
        // 诊断版：打印 2s 内到达的所有请求
        val deadline = System.currentTimeMillis() + 2500
        while (System.currentTimeMillis() < deadline) {
            val r = server.takeRequest(200, TimeUnit.MILLISECONDS) ?: continue
            val body = r.body.readUtf8()
            println("REQ>>> ${r.method} ${r.path} body=${body.take(120)}")
            if (r.path?.contains("/approve") == true) return JSONObject(body)
        }
        throw AssertionError("2.5s 内未见 /approve 请求")
    }

    /** InboxActivity setup 的后台初始化流量（auto-merge/status 等）会抢先消费 enqueue
     *  的响应并污染请求队列；且 loadExecutor 单线程——初始化请求拿不到响应会卡死
     *  后续 approve 任务（三重失败实证）。UI 测试改按路径分发 + 动作前清空请求队列。 */
    private fun installDispatcher(approveResp: MockResponse) {
        server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
            override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest): MockResponse {
                val p = request.path ?: ""
                return if (p.contains("/approve")) approveResp
                else MockResponse().setResponseCode(200)
                    .setBody("""{"code":0,"msg":"","data":{"items":[],"queued":[],"active":null,"turns":[]}}""")
            }
        }
    }

    private fun drainServer() {
        while (server.takeRequest(150, TimeUnit.MILLISECONDS) != null) { /* drain */ }
    }

    /** CotykApp.onCreate 会用 Prefs 默认账本地址覆盖 setUp 设置的 Api.inboxBaseUrl
     *  （还 post 了一次延迟覆盖）——activity setup 后先 flush 让覆盖跑完，再指回 mock。 */
    private fun repointInboxToMock() {
        Robolectric.flushForegroundThreadScheduler()
        Api.inboxBaseUrl = server.url("").toString().trimEnd('/')
    }

    /** 等后台 executor 的响应回到主线程（真线程池无法 flush，轮询断言条件） */
    private fun waitUntil(what: String, timeoutMs: Long = 3000, cond: () -> Boolean) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (!cond() && System.currentTimeMillis() < deadline) {
            Thread.sleep(30)
            Robolectric.flushForegroundThreadScheduler()
        }
        assertTrue("等待超时：$what", cond())
    }

    // ---- 请求体断言：批2 必须 kind=g15_approval ----

    @Test
    fun approveG15_requestBody_carriesG15Kind() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("""{"ok":true,"g15":true}"""))
        Api.approveG15("MR-42", "tok-1", baseUrl = server.url("").toString())

        val body = takeJson()
        assertEquals("MR-42", body.getString("mr_prefix"))
        assertEquals("g15_approval", body.getString("kind"))
        assertEquals("tok-1", body.getString("token"))
        assertFalse("无 anomaly 路径不应带 confirm_anomaly", body.has("confirm_anomaly"))
    }

    @Test
    fun approveG15_confirmAnomaly_carriesConfirmFields() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("""{"ok":true,"g15":true}"""))
        Api.approveG15(
            "MR-42", "tok-1", confirmAnomaly = true, confirmNote = "已知风险确认放行",
            baseUrl = server.url("").toString()
        )

        val body = takeJson()
        assertEquals("g15_approval", body.getString("kind"))
        assertTrue(body.getBoolean("confirm_anomaly"))
        assertEquals("已知风险确认放行", body.getString("confirm_note"))
    }

    // ---- 错误体解析：detail 原样透传 ----

    @Test
    fun approveG15_409_detailMessage() {
        server.enqueue(MockResponse().setResponseCode(409).setBody("""{"detail":"批2须显式确认:confirm_anomaly=true"}"""))
        val e = runCatching {
            Api.approveG15("MR-42", "tok-1", baseUrl = server.url("").toString())
        }.exceptionOrNull()
        assertTrue(e is ApiException && (e as ApiException).httpCode == 409)
        assertEquals("批2须显式确认:confirm_anomaly=true", e!!.message)
    }

    @Test
    fun approveG15_422_arrayDetail_serialized() {
        server.enqueue(
            MockResponse().setResponseCode(422).setBody(
                """{"detail":[{"loc":["body","token"],"msg":"field required","type":"value_error.missing"}]}"""
            )
        )
        val e = runCatching {
            Api.approveG15("MR-42", "tok-1", baseUrl = server.url("").toString())
        }.exceptionOrNull()
        assertTrue(e is ApiException)
        assertTrue("422 detail 不应被吞成裸 HTTP 状态码", e!!.message!!.contains("value_error.missing"))
    }

    @Test
    fun approveG15_errorBody_withoutDetail_fallsBackToHttpCode() {
        server.enqueue(MockResponse().setResponseCode(500).setBody("""{"unrelated":"x"}"""))
        val e = runCatching {
            Api.approveG15("MR-42", "tok-1", baseUrl = server.url("").toString())
        }.exceptionOrNull() as ApiException
        assertEquals("HTTP 500", e.message)
    }

    @Test
    fun serverMsg_msgPreferredOverDetail_emptyDetailFallsBack() {
        assertEquals("HTTP 409", Api.serverMsg(409, """{"detail":""}"""))
        assertEquals("服务端说", Api.serverMsg(409, """{"msg":"服务端说"}"""))
        assertEquals("MR 状态为 approved，非 open", Api.serverMsg(409, """{"detail":"MR 状态为 approved，非 open"}"""))
    }

    // ---- UI 断言 ----

    private fun buildG15Item(anomalyFlags: List<AnomalyFlag>): InboxItem =
        InboxItem(
            kind = "g15_approval",
            severity = "high",
            taskId = "T-42",
            taskTitle = "测试 MR",
            mrPrefix = "MR-42",
            g15Token = "tok-1",
            anomalyFlags = anomalyFlags
        )

    /** 一键路径：409 detail 原样 toast；请求体 kind=g15_approval */
    @Test
    fun submitG15Approve_oneClick_409detailShownInToast() {
        installDispatcher(MockResponse().setResponseCode(409).setBody("""{"detail":"token 不匹配"}"""))
        val activity = Robolectric.buildActivity(InboxActivity::class.java).setup().get()
        repointInboxToMock()
        drainServer()

        activity.submitG15Approve(buildG15Item(emptyList()), confirmAnomaly = false, confirmNote = "")
        // 等 executor 完成 POST（/approve 为唯一命中，请求体断言即锁死 kind=g15_approval）
        val sent = takeJson()
        Robolectric.flushForegroundThreadScheduler()

        assertEquals("批2 一键批准必须带 kind=g15_approval", "g15_approval", sent.getString("kind"))

        waitUntil("409 detail toast") {
            ShadowToast.getTextOfLatestToast()?.contains("token 不匹配") == true
        }
    }

    /** 弹窗路径：确认后 409 detail 渲染进 tvServerDetail，不关窗可重试 */
    @Test
    fun anomalyDialog_409detailRenderedOnDialog() {
        installDispatcher(MockResponse().setResponseCode(409).setBody("""{"detail":"批2须显式确认:confirm_anomaly=true"}"""))
        val activity = Robolectric.buildActivity(InboxActivity::class.java).setup().get()
        repointInboxToMock()
        drainServer()
        val item = buildG15Item(listOf(AnomalyFlag(flag = "stalled_attempt", detail = "attempt 无进展")))

        activity.showAnomalyConfirmDialog(item)
        // 生产用 androidx.appcompat.app.AlertDialog（继承 Dialog 而非 android.app.AlertDialog），
        // ShadowAlertDialog.getLatestAlertDialog 追踪不到 → 用 ShadowDialog.getLatestDialog
        val dialog = ShadowDialog.getLatestDialog() as androidx.appcompat.app.AlertDialog
        val tvDetail = dialog.findViewById<TextView>(R.id.tvServerDetail)!!
        val etNote = dialog.findViewById<EditText>(R.id.etConfirmNote)!!
        val btnConfirm = dialog.getButton(androidx.appcompat.app.AlertDialog.BUTTON_POSITIVE)!!

        // 本地校验：理由 <10 字不发请求
        etNote.setText("太短")
        btnConfirm.performClick()
        assertEquals(View.VISIBLE, dialog.findViewById<TextView>(R.id.tvNoteError)!!.visibility)
        assertNull("本地校验拦截时不应发请求", server.takeRequest(200, TimeUnit.MILLISECONDS))

        etNote.setText("已知风险存在，确认放行批2")
        btnConfirm.performClick()

        val sent = takeJson()
        assertEquals("弹窗确认路径也必须带 kind=g15_approval", "g15_approval", sent.getString("kind"))
        assertTrue(sent.getBoolean("confirm_anomaly"))
        assertEquals("已知风险存在，确认放行批2", sent.getString("confirm_note"))

        waitUntil("409 detail 渲染进弹窗") { tvDetail.visibility == View.VISIBLE }
        assertEquals("批2须显式确认:confirm_anomaly=true", tvDetail.text.toString())
        assertTrue("409 后弹窗保持可改理由重试", dialog.isShowing)
    }

    /** 弹窗路径：成功关窗、detail 区保持隐藏 */
    @Test
    fun anomalyDialog_success_dismissesWithoutError() {
        installDispatcher(MockResponse().setResponseCode(200).setBody("""{"ok":true,"g15":true}"""))
        val activity = Robolectric.buildActivity(InboxActivity::class.java).setup().get()
        repointInboxToMock()
        drainServer()
        val item = buildG15Item(listOf(AnomalyFlag(flag = "stalled_attempt")))

        activity.showAnomalyConfirmDialog(item)
        // 生产用 androidx.appcompat.app.AlertDialog（继承 Dialog 而非 android.app.AlertDialog），
        // ShadowAlertDialog.getLatestAlertDialog 追踪不到 → 用 ShadowDialog.getLatestDialog
        val dialog = ShadowDialog.getLatestDialog() as androidx.appcompat.app.AlertDialog
        val tvDetail = dialog.findViewById<TextView>(R.id.tvServerDetail)!!
        dialog.findViewById<EditText>(R.id.etConfirmNote)!!.setText("已知风险存在，确认放行批2")
        dialog.getButton(androidx.appcompat.app.AlertDialog.BUTTON_POSITIVE)!!.performClick()
        waitUntil("成功后关窗") { !dialog.isShowing }
        assertEquals("成功路径 detail 区保持隐藏", View.GONE, tvDetail.visibility)
    }
}
