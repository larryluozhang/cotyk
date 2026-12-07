package com.kimi.mobile

import android.content.Context
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

/** 配对管理器回归：redeem/manifest/sessions 端点解析、错误码映射、凭证持久化、Manifest 自动写入。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class PairingManagerTest {
    private lateinit var ctx: Context
    private lateinit var server: MockWebServer

    @Before
    fun setUp() {
        ctx = RuntimeEnvironment.getApplication()
        ctx.getSharedPreferences("pairing_store", Context.MODE_PRIVATE).edit().clear().commit()
        ctx.getSharedPreferences("kimi_mobile_prefs", Context.MODE_PRIVATE).edit().clear().commit()
        ctx.getSharedPreferences("realm_store", Context.MODE_PRIVATE).edit().clear().commit()
        server = MockWebServer()
        server.start()
    }

    @After
    fun tearDown() {
        server.shutdown()
    }

    private fun baseUrl(): String = server.url("/").toString().trimEnd('/')

    /** 真契约：裸 JSON（无 code/data 信封），错误=HTTP 状态码+{"detail":...} */
    private fun enqueueRaw(data: JSONObject, httpCode: Int = 200) {
        server.enqueue(MockResponse().setResponseCode(httpCode).setBody(data.toString()))
    }

    private fun enqueueError(httpCode: Int, detail: String = "") {
        val body = if (detail.isNotEmpty()) JSONObject().put("detail", detail) else JSONObject()
        server.enqueue(MockResponse().setResponseCode(httpCode).setBody(body.toString()))
    }

    // ---- 凭证持久化 ----

    @Test
    fun saveAndLoadCredentials() {
        val cred = PairingManager.DeviceCredentials("dev-1", "token-abc", "realm-1", 1000L)
        PairingManager.saveCredentials(ctx, cred)
        val loaded = PairingManager.loadCredentials(ctx)
        assertNotNull(loaded)
        assertEquals("dev-1", loaded!!.deviceId)
        assertEquals("token-abc", loaded.deviceToken)
        assertEquals("realm-1", loaded.realmId)
        assertEquals(1000L, loaded.pairedAt)
        assertTrue(PairingManager.isPaired(ctx))
    }

    @Test
    fun clearCredentials() {
        PairingManager.saveCredentials(ctx, PairingManager.DeviceCredentials("d", "t", "r", 1L))
        assertTrue(PairingManager.isPaired(ctx))
        PairingManager.clearCredentials(ctx)
        assertFalse(PairingManager.isPaired(ctx))
        assertNull(PairingManager.loadCredentials(ctx))
    }

    // ---- redeem ----

    @Test
    fun redeemSuccess() {
        val data = JSONObject()
            .put("device_principal", "dev-123")
            .put("device_token", "dt_abc")
            .put("realm_id", "realm-1")
            .put("target_role", "client")
        enqueueRaw(data)
        val result = PairingManager.redeem(baseUrl(), qrPayload = null, shortCode = "COTYK-PAIR-X")
        assertTrue(result.isSuccess)
        val cred = result.getOrThrow()
        assertEquals("dev-123", cred.deviceId)
        assertEquals("dt_abc", cred.deviceToken)
        assertEquals("realm-1", cred.realmId)
        assertEquals("client", cred.role)
        // 请求体必须是真契约字段 pairing_code + /api/v1 路径
        val sent = server.takeRequest()
        assertEquals("/api/v1/pairing/redeem", sent.path)
        assertEquals("COTYK-PAIR-X", JSONObject(sent.body.readUtf8()).getString("pairing_code"))
    }

    @Test
    fun redeemExpiredCode() {
        enqueueError(410, "配对码已过期")
        val result = PairingManager.redeem(baseUrl(), qrPayload = null, shortCode = "ABC-123")
        assertTrue(result.isFailure)
        val ex = result.exceptionOrNull() as PairingManager.PairingException
        assertEquals(PairingManager.PairingError.ExpiredCode, ex.error)
    }

    @Test
    fun redeemAlreadyUsed() {
        enqueueError(409, "配对码已用完")
        val result = PairingManager.redeem(baseUrl(), qrPayload = null, shortCode = "ABC-123")
        assertTrue(result.isFailure)
        val ex = result.exceptionOrNull() as PairingManager.PairingException
        assertEquals(PairingManager.PairingError.AlreadyUsed, ex.error)
    }

    @Test
    fun redeemInvalidCode() {
        enqueueError(404)
        val result = PairingManager.redeem(baseUrl(), qrPayload = null, shortCode = "INVALID")
        assertTrue(result.isFailure)
        val ex = result.exceptionOrNull() as PairingManager.PairingException
        assertEquals(PairingManager.PairingError.InvalidCode, ex.error)
    }

    @Test
    fun redeemNetworkUnreachable() {
        server.shutdown()
        val result = PairingManager.redeem("http://127.0.0.1:1", qrPayload = null, shortCode = "X")
        assertTrue(result.isFailure)
        val ex = result.exceptionOrNull() as PairingManager.PairingException
        assertEquals(PairingManager.PairingError.NetworkUnreachable, ex.error)
    }

    // ---- manifest ----

    /** M4 新契约：visible_hosts 只收 {route, name, proxy:true}——无 url/token */
    @Test
    fun fetchManifestSuccess() {
        val hosts = org.json.JSONArray().apply {
            put(JSONObject().put("route", "mac:kimi").put("name", "主机A").put("proxy", true))
            put(JSONObject().put("route", "x1:kimi").put("name", "主机B").put("proxy", true))
        }
        val data = JSONObject()
            .put("ledger_url", "http://ledger:9300")
            .put("ledger_token", "dtk_abc")
            .put("realm_id", "realm-1")
            .put("visible_hosts", hosts)
        enqueueRaw(data)
        val result = PairingManager.fetchManifest(baseUrl(), "dt_token", "COTYK-PAIR-X")
        assertTrue(result.isSuccess)
        val manifest = result.getOrThrow()
        assertEquals("http://ledger:9300", manifest.ledgerUrl)
        assertEquals("dtk_abc", manifest.ledgerToken)
        assertEquals("realm-1", manifest.realmId)
        assertEquals(2, manifest.visibleHosts.size)
        assertEquals("主机A", manifest.visibleHosts[0].name)
        assertEquals("mac:kimi", manifest.visibleHosts[0].route)
        assertTrue(manifest.visibleHosts[0].proxy)
        assertEquals("", manifest.visibleHosts[0].token)
    }

    /** 旧服务端兼容：manifest 仍带 url/token 时维持直连形态（不炸） */
    @Test
    fun fetchManifestLegacyDirect() {
        val hosts = org.json.JSONArray().apply {
            put(JSONObject().put("id", "h1").put("name", "主机A").put("url", "http://h1:58627").put("token", "tk1"))
        }
        val data = JSONObject()
            .put("ledger_url", "http://ledger:9300")
            .put("realm_id", "realm-1")
            .put("visible_hosts", hosts)
        enqueueRaw(data)
        val result = PairingManager.fetchManifest(baseUrl(), "dt_token", "COTYK-PAIR-X")
        assertTrue(result.isSuccess)
        val h = result.getOrThrow().visibleHosts[0]
        assertFalse(h.proxy)
        assertEquals("http://h1:58627", h.url)
        assertEquals("tk1", h.token)
    }

    @Test
    fun fetchManifestEmptyHosts() {
        val data = JSONObject()
            .put("ledger_url", "http://ledger:9300")
            .put("ledger_token", "")
            .put("realm_id", "realm-1")
            .put("visible_hosts", org.json.JSONArray())
        enqueueRaw(data)
        val result = PairingManager.fetchManifest(baseUrl(), "dt_token", "COTYK-PAIR-X")
        assertTrue(result.isSuccess)
        assertEquals(0, result.getOrThrow().visibleHosts.size)
    }

    // ---- sessions ----

    @Test
    fun createSessionSuccess() {
        // 服务端真契约字段：pairing_code / ttl_seconds / cotyk:// 深链
        val data = JSONObject()
            .put("qr_payload", "{\"v\":1,\"type\":\"cotyk_pair\"}")
            .put("pairing_code", "COTYK-PAIR-ABC-123")
            .put("ttl_seconds", 900)
        enqueueRaw(data)
        val result = PairingManager.createSession(baseUrl(), "dt_token", "realm-1")
        assertTrue(result.isSuccess)
        val session = result.getOrThrow()
        assertEquals("{\"v\":1,\"type\":\"cotyk_pair\"}", session.qrPayload)
        assertEquals("COTYK-PAIR-ABC-123", session.shortCode)
        assertEquals(900, session.expiresIn)
    }

    // ---- applyManifest ----

    @Test
    fun applyManifestWritesAll() {
        // M4 新契约：代理档案（无 url/token）
        val hosts = listOf(
            HostProfile("mac:kimi", "主机A", "", "", route = "mac:kimi", proxy = true),
            HostProfile("x1:kimi", "主机B", "", "", route = "x1:kimi", proxy = true)
        )
        val manifest = PairingManager.ManifestResult(
            ledgerUrl = "http://ledger:9300",
            ledgerToken = "dtk_abc",
            realmId = "realm-1",
            visibleHosts = hosts
        )
        PairingManager.applyManifest(ctx, manifest)

        // 账本地址
        assertEquals("http://ledger:9300", Prefs.inboxUrl(ctx))
        // 账本 token
        assertEquals("dtk_abc", Prefs.ledgerToken(ctx))
        // 主机档案
        val profiles = Prefs.profiles(ctx)
        assertEquals(2, profiles.size)
        assertEquals("主机A", profiles[0].name)
        assertEquals("mac:kimi", profiles[0].route)
        assertTrue(profiles[0].proxy)
        // 代理档案激活后 serverUrl 为代理目标标记，token 为 client token 链
        assertEquals("mac:kimi", LedgerProxy.routeOf(Prefs.serverUrl(ctx)))
        // 激活第一个
        assertEquals(profiles[0].id, Prefs.activeProfile(ctx)?.id)
    }

    /** M4 配套：切代理档案后旧桥 token 落盘被清除 */
    @Test
    fun applyManifestPurgesLegacyBridgeTokens() {
        // 预置旧直连档案（带桥 token）
        Prefs.upsertProfile(ctx, HostProfile("old", "旧机", "http://old:58627", "bridge-tk"))
        assertEquals("bridge-tk", Prefs.profiles(ctx).first { it.id == "old" }.token)
        val manifest = PairingManager.ManifestResult(
            ledgerUrl = "http://ledger:9300",
            ledgerToken = "",
            realmId = "realm-1",
            visibleHosts = listOf(HostProfile("mac:kimi", "主机A", "", "", route = "mac:kimi", proxy = true))
        )
        PairingManager.applyManifest(ctx, manifest)
        // 整体替换为代理档案后无任何桥 token 落盘
        assertTrue(Prefs.profiles(ctx).all { it.token.isEmpty() })
        assertTrue(Prefs.profiles(ctx).all { it.proxy })
    }

    // ---- 错误消息 ----

    @Test
    fun errorMessages() {
        assertEquals("网络不可达，请检查网络连接或稍后重试",
            PairingManager.errorMessage(PairingManager.PairingError.NetworkUnreachable))
        assertEquals("配对码已过期，请让对方重新生成",
            PairingManager.errorMessage(PairingManager.PairingError.ExpiredCode))
        assertEquals("配对码已被使用，请让对方重新生成",
            PairingManager.errorMessage(PairingManager.PairingError.AlreadyUsed))
        assertEquals("配对码无效，请检查后重试",
            PairingManager.errorMessage(PairingManager.PairingError.InvalidCode))
        assertTrue(PairingManager.errorMessage(PairingManager.PairingError.ServerError(500, "内部错误"))
            .contains("500"))
    }
}
