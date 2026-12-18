package com.kimi.mobile

import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/**
 * FIX-NOTE-REPLAY 客户端侧回归：重派/接管的附言必须作为 body.note 上报。
 * 服务端 ledger/api.py ActionBody.note 会写进 task.redispatched/takeover payload，
 * 工人下一轮 prompt 首部带「【人工重派指令·优先执行】」段。
 * 空附言不得凭空产生 note 字段（保持旧请求体形状）。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class RedispatchNoteTest {
    private lateinit var server: MockWebServer

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        Api.ledgerTokenProvider = { "" }
        Api.ledgerReadTokenProvider = { "" }
    }

    @After
    fun tearDown() {
        server.shutdown()
    }

    private fun takeJson(): JSONObject {
        val req = server.takeRequest(3, TimeUnit.SECONDS) ?: throw AssertionError("3s 内未见请求")
        return JSONObject(req.body.readUtf8())
    }

    @Test
    fun redispatchWithoutNoteKeepsLegacyBody() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("""{"ok":true}"""))
        Api.taskAction("task-1", "redispatch", baseUrl = server.url("").toString())

        val req = server.takeRequest(3, TimeUnit.SECONDS)!!
        assertEquals("/api/v1/tasks/task-1/action", req.path?.replace("//", "/"))
        val body = JSONObject(req.body.readUtf8())
        assertEquals("redispatch", body.getString("action"))
        assertFalse(body.has("note"))
    }

    @Test
    fun redispatchCarriesTrimmedNote() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("""{"ok":true}"""))
        Api.taskAction(
            "task-1", "redispatch", note = "  请先 rebase 到当前 main  ",
            baseUrl = server.url("").toString()
        )

        val body = takeJson()
        assertEquals("redispatch", body.getString("action"))
        assertEquals("请先 rebase 到当前 main", body.getString("note"))
    }

    @Test
    fun takeoverCarriesNote() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("""{"ok":true}"""))
        Api.taskAction("task-2", "takeover", note = "确认无新进展，按原合同续跑", baseUrl = server.url("").toString())

        val body = takeJson()
        assertEquals("takeover", body.getString("action"))
        assertEquals("确认无新进展，按原合同续跑", body.getString("note"))
    }
}
