package com.kimi.mobile

import android.content.Context
import okhttp3.Request
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

/** M4 桥代理：目标标记构造/解析、URL 改写、client token 链、proxy 档案跳过直连逻辑。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class LedgerProxyTest {
    private lateinit var ctx: Context

    @Before
    fun setUp() {
        ctx = RuntimeEnvironment.getApplication()
        ctx.getSharedPreferences("pairing_store", Context.MODE_PRIVATE).edit().clear().commit()
        ctx.getSharedPreferences("kimi_mobile_prefs", Context.MODE_PRIVATE).edit().clear().commit()
        Api.inboxBaseUrl = "http://ledger:9300"
    }

    @After
    fun tearDown() {
        Api.inboxBaseUrl = Api.DEFAULT_INBOX_URL
    }

    @Test
    fun proxyTargetRoundTrip() {
        val t = LedgerProxy.proxyTarget("mac:kimi")
        assertTrue(LedgerProxy.isProxyTarget(t))
        assertEquals("mac:kimi", LedgerProxy.routeOf(t))
        assertFalse(LedgerProxy.isProxyTarget("http://h:58627"))
        assertNull(LedgerProxy.routeOf("http://h:58627"))
    }

    @Test
    fun bridgeUrlCarriesRouteAndPath() {
        val u = LedgerProxy.bridgeUrl(LedgerProxy.proxyTarget("mac:kimi"), "/api/v1/sessions?page_size=50")
        assertTrue(u.contains("/api/v1/sessions"))
        assertTrue(u.contains("page_size=50"))
        assertTrue(u.contains("__proxy_route="))
    }

    @Test
    fun isProxyRequestDetectsMarker() {
        val proxyReq = Request.Builder()
            .url(LedgerProxy.bridgeUrl(LedgerProxy.proxyTarget("mac:kimi"), "/api/v1/sessions"))
            .build()
        assertTrue(LedgerProxy.isProxyRequest(proxyReq))
        val directReq = Request.Builder().url("http://bridge:58627/api/v1/sessions").build()
        assertFalse(LedgerProxy.isProxyRequest(directReq))
    }

    @Test
    fun proxyPathMapsToBridgeProxyEndpoint() {
        assertEquals("/api/v1/bridge-proxy/mac:kimi/api/v1/sessions",
            LedgerProxy.proxyPath("mac:kimi", "/api/v1/sessions"))
        assertEquals("/api/v1/bridge-proxy/mac:kimi/api/v1/sessions?page_size=50",
            LedgerProxy.proxyPath("mac:kimi", "/api/v1/sessions?page_size=50"))
    }

    @Test
    fun clientTokenFallsBackToLedgerTokenWhenNoPairing() {
        // 无配对凭证时回退账本 token 链（旧配对流程兼容）
        assertEquals("", LedgerProxy.clientToken(ctx))
        Prefs.setLedgerToken(ctx, "ledger-tk")
        assertEquals("ledger-tk", LedgerProxy.clientToken(ctx))
    }

    @Test
    fun clientTokenPrefersPairingCredential() {
        Prefs.setLedgerToken(ctx, "ledger-tk")
        PairingManager.saveCredentials(ctx, PairingManager.DeviceCredentials("d1", "dev-tk", "r1", 1L))
        assertEquals("dev-tk", LedgerProxy.clientToken(ctx))
    }

    @Test
    fun targetForProxyProfileUsesClientToken() {
        PairingManager.saveCredentials(ctx, PairingManager.DeviceCredentials("d1", "dev-tk", "r1", 1L))
        val (url, token) = LedgerProxy.targetFor(ctx, LedgerProxy.proxyTarget("mac:kimi"), "")
        assertEquals("mac:kimi", LedgerProxy.routeOf(url))
        assertEquals("dev-tk", token)
    }

    @Test
    fun targetForDirectProfilePassesThrough() {
        val (url, token) = LedgerProxy.targetFor(ctx, "http://h:58627", "tk")
        assertEquals("http://h:58627", url)
        assertEquals("tk", token)
    }

    @Test
    fun prefsTargetOfProxyProfile() {
        val p = HostProfile("mac:kimi", "主机", "", "", route = "mac:kimi", proxy = true)
        assertEquals("mac:kimi", LedgerProxy.routeOf(Prefs.targetOf(p)))
        val d = HostProfile("d", "直连", "http://h:58627", "tk")
        assertEquals("http://h:58627", Prefs.targetOf(d))
        assertEquals(Prefs.DEFAULT_SERVER, Prefs.targetOf(null))
    }

    @Test
    fun methodAllowedGetPostPatch() {
        assertTrue(LedgerProxy.methodAllowed("GET"))
        assertTrue(LedgerProxy.methodAllowed("POST"))
        assertTrue(LedgerProxy.methodAllowed("PATCH"))
        assertFalse(LedgerProxy.methodAllowed("DELETE"))
        assertFalse(LedgerProxy.methodAllowed("PUT"))
    }

    @Test
    fun devicePairingSkipsProxyProfilesInSelectorGate() {
        val profiles = listOf(
            HostProfile("mac:kimi", "A", "", "", route = "mac:kimi", proxy = true),
            HostProfile("x1:kimi", "B", "", "", route = "x1:kimi", proxy = true)
        )
        val visible = DevicePairing.VisibleHosts(listOf("mac:kimi"), "manifest")
        val gate = DevicePairing.selectorGate(profiles, visible)
        assertTrue(gate.constrained)
        assertEquals(1, gate.profiles.size)
        assertEquals("mac:kimi", gate.profiles[0].route)
    }

    @Test
    fun secureTokenStoreRoundTripFallsBackToPlainOnJvm() {
        // JVM 单测无 AndroidKeyStore：降级明文（行为与旧版一致），读写闭环
        SecureTokenStore.saveToken(ctx, "dev-tk")
        assertEquals("dev-tk", SecureTokenStore.loadToken(ctx))
        SecureTokenStore.clearToken(ctx)
        assertNull(SecureTokenStore.loadToken(ctx))
    }
}
