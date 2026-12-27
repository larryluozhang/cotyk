package com.kimi.mobile

import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** bridge-mode-truth API 契约回归：列表/详情解析 permission_mode+model（空串=未知），
 *  新建会话把本机默认值随 metadata 下发。Robolectric 提供真 org.json 实现。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ApiModeTruthTest {

    private lateinit var server: MockWebServer

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
    }

    @After
    fun tearDown() {
        server.shutdown()
    }

    private fun base() = server.url("/").toString().removeSuffix("/")

    private fun envelope(data: Any): MockResponse = MockResponse()
        .setResponseCode(200)
        .setHeader("Content-Type", "application/json")
        .setBody(JSONObject().put("code", 0).put("data", data).toString())

    @Test
    fun listSessions_parsesServerModeTruth() {
        val items = org.json.JSONArray()
            .put(
                JSONObject()
                    .put("id", "s1").put("title", "带真值").put("updated_at", "2026-11-29T01:00:00Z")
                    .put("permission_mode", "yolo").put("model", "claude-sonnet-4-5")
            )
            .put(
                JSONObject()
                    .put("id", "s2").put("title", "旧桥无字段").put("updated_at", "2026-11-29T00:00:00Z")
            )
        server.enqueue(envelope(JSONObject().put("items", items)))

        val sessions = Api.listSessions(base(), "t")
        assertEquals(2, sessions.size)
        assertEquals("yolo", sessions[0].permissionMode)
        assertEquals("claude-sonnet-4-5", sessions[0].model)
        // 旧桥无字段：空串=未知，调用方回落本地档案行为
        assertEquals("", sessions[1].permissionMode)
        assertEquals("", sessions[1].model)
    }

    @Test
    fun getSession_parsesModeTruth_andToleratesMissing() {
        server.enqueue(
            envelope(
                JSONObject()
                    .put("id", "s1").put("busy", true)
                    .put("permission_mode", "auto").put("model", "claude-opus-4-1")
            )
        )
        val s = Api.getSession(base(), "t", "s1")
        assertEquals("auto", s.permissionMode)
        assertEquals("claude-opus-4-1", s.model)
        assertTrue(s.busy)
        assertEquals("/api/v1/sessions/s1", server.takeRequest().path)

        // 旧桥：字段缺席 → 空串=未知
        server.enqueue(envelope(JSONObject().put("id", "s1").put("busy", false)))
        val legacy = Api.getSession(base(), "t", "s1")
        assertEquals("", legacy.permissionMode)
        assertEquals("", legacy.model)
    }

    @Test
    fun createSession_sendsLocalDefaultsAsMetadata() {
        server.enqueue(envelope(JSONObject().put("id", "new-1").put("title", "（新会话）")))
        val ws = WorkspaceItem("w1", "工作区", "/tmp/ws")
        Api.createSession(base(), "t", ws, permissionMode = "yolo", model = "kimi-code/k3")

        val body = JSONObject(server.takeRequest().body.readUtf8())
        val md = body.getJSONObject("metadata")
        assertEquals("/tmp/ws", md.getString("cwd"))
        assertEquals("yolo", md.getString("permission_mode"))
        assertEquals("kimi-code/k3", md.getString("model"))
    }

    @Test
    fun createSession_omitsEmptyDefaults() {
        server.enqueue(envelope(JSONObject().put("id", "new-2")))
        val ws = WorkspaceItem("w1", "工作区", "/tmp/ws")
        Api.createSession(base(), "t", ws)

        val md = JSONObject(server.takeRequest().body.readUtf8()).getJSONObject("metadata")
        assertFalse("空默认值不下发，由服务端/CLI 默认决定", md.has("permission_mode"))
        assertFalse(md.has("model"))
    }

    // ---- 默认模型决策链：本地旧值 → 实际发出的值（FIX-502 回归） ----

    @Test
    fun resolveRequestedModel_exactMatchOnly_neverGuessesBareName() {
        val available = listOf("unwalled/kimi-for-coding", "auto:kimi", "kimi-for-coding")
        // 精确命中：原样发
        assertEquals(
            "unwalled/kimi-for-coding",
            Api.resolveRequestedModel("unwalled/kimi-for-coding", available)
        )
        // 本地存的是带 unallowlisted provider 前缀的旧值：不得退化成 `kimi-for-coding`
        // （那正是桥 ALLOWLIST 里没有的写法，400 MODEL_NOT_ALLOWED → 代理 502）
        assertEquals("", Api.resolveRequestedModel("kimi-code/kimi-for-coding", available))
        assertEquals("", Api.resolveRequestedModel("kimi-code/k3", available))
        // 空值本身就是「跟随 CLI 默认」
        assertEquals("", Api.resolveRequestedModel("", available))
    }

    @Test
    fun resolveRequestedModel_fetchFailureSendsEmptyNotSuspectValue() {
        // 清单拉取失败（null）≠ 拉到空清单：两种情况都只发空串，绝不硬发本地旧值
        assertEquals("", Api.resolveRequestedModel("kimi-code/k3", null))
        assertEquals("", Api.resolveRequestedModel("kimi-code/k3", emptyList()))
    }

    @Test
    fun createSessionChain_legacyPrefixModelFallsBackToEmpty() {
        // 复现 502 现场：主机 /models 只下发 unwalled/kimi-for-coding，本地记着 kimi-code/...
        val items = org.json.JSONArray()
            .put(JSONObject().put("model", "unwalled/kimi-for-coding"))
            .put(JSONObject().put("model", "auto:kimi"))
        server.enqueue(envelope(JSONObject().put("items", items)))
        val available = Api.listModels(base(), "t").map { it.model }
        server.takeRequest()  // 先消费 /models 的 GET，下一次才是建会话

        server.enqueue(envelope(JSONObject().put("id", "new-3")))
        val ws = WorkspaceItem("w1", "工作区", "/tmp/ws")
        val eff = Api.resolveRequestedModel("kimi-code/kimi-for-coding", available)
        Api.createSession(base(), "t", ws, permissionMode = "manual", model = eff)

        val md = JSONObject(server.takeRequest().body.readUtf8()).getJSONObject("metadata")
        assertFalse("不在清单内的旧值不得下发，否则桥池 400 → 代理 502", md.has("model"))
        assertEquals("", eff)
    }

    @Test
    fun createSessionChain_availableModelSentVerbatim() {
        // 对照组：清单里的值原样发出，不做任何前缀改写
        val items = org.json.JSONArray().put(JSONObject().put("model", "unwalled/kimi-for-coding"))
        server.enqueue(envelope(JSONObject().put("items", items)))
        val available = Api.listModels(base(), "t").map { it.model }
        server.takeRequest()  // 先消费 /models 的 GET，下一次才是建会话

        server.enqueue(envelope(JSONObject().put("id", "new-4")))
        val eff = Api.resolveRequestedModel("unwalled/kimi-for-coding", available)
        Api.createSession(base(), "t", WorkspaceItem("w1", "工作区", "/tmp/ws"), model = eff)

        val md = JSONObject(server.takeRequest().body.readUtf8()).getJSONObject("metadata")
        assertEquals("unwalled/kimi-for-coding", md.getString("model"))
    }
}
