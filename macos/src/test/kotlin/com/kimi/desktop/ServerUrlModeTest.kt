package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

/**
 * serverUrl() 模式感知回归（任务1）：
 * - proxy 档案（route 非空，M4 契约 url 为空是设计常态）→ 经唯一规范构造函数
 *   LedgerProxy.bridgeProxyUrl 生成代理基址，绝不回落 127.0.0.1；
 * - direct 档案空 url → fail-fast 抛带档案名的诊断异常，绝不静默回落 DEFAULT_SERVER。
 *
 * 注：proxy 用例的账本基址来自 Prefs.inboxUrl()（用户目录 config.properties，读路径无副作用）；
 * 断言用前缀+路由段，不锁定端口，避免依赖测试机本地配置。
 */
class ServerUrlModeTest {

    private fun profile(url: String, route: String = "", name: String = "测试档案") =
        HostProfile(id = "p1", name = name, url = url, token = "", route = route)

    // ---- proxy 模式：空 url → 构造代理基址 ----

    @Test
    fun `proxy profile with empty url resolves to bridge proxy base`() {
        val saved = Prefs.inboxUrlOverride
        Prefs.inboxUrlOverride = { "http://deck:9300" }
        try {
            val p = profile(url = "", route = "mac:kimi")
            val url = Prefs.serverUrl(p)
            assertTrue(url.contains(LedgerProxy.PROXY_PREFIX), "proxy 档案应得 bridge-proxy 基址，实际 $url")
            assertTrue(url.endsWith("/mac%3Akimi"), "路由段应经 encode，实际 $url")
            assertTrue(!url.contains("127.0.0.1:58627"), "proxy 档案绝不应回落 127.0.0.1:58627，实际 $url")
        } finally {
            Prefs.inboxUrlOverride = saved
        }
    }

    @Test
    fun `proxy profile with blank url also constructs proxy base`() {
        val saved = Prefs.inboxUrlOverride
        Prefs.inboxUrlOverride = { "http://deck:9300" }
        try {
            val p = profile(url = "   ", route = "x1:claude")
            val url = Prefs.serverUrl(p)
            assertTrue(url.contains(LedgerProxy.PROXY_PREFIX))
            assertTrue(url.endsWith("/x1%3Aclaude"))
        } finally {
            Prefs.inboxUrlOverride = saved
        }
    }

    @Test
    fun `bridgeProxyUrl is the canonical constructor used by proxyUrl`() {
        // 统一拼接逻辑：proxyUrl = bridgeProxyUrl + path（既有 bridge-proxy 路径拼接唯一来源）
        assertEquals(
            "http://deck:9300/api/v1/bridge-proxy/mac%3Akimi",
            LedgerProxy.bridgeProxyUrl("http://deck:9300/", "mac:kimi")
        )
        assertEquals(
            LedgerProxy.bridgeProxyUrl("http://deck:9300", "r") + "/api/v1/healthz",
            LedgerProxy.proxyUrl("http://deck:9300", "r", "/api/v1/healthz")
        )
    }

    // ---- direct 模式：空 url → fail-fast 诊断 ----

    @Test
    fun `direct profile with empty url fails fast with profile name`() {
        val p = profile(url = "", name = "我的服务器")
        val e = assertFailsWith<IllegalStateException> { Prefs.serverUrl(p) }
        assertEquals("档案 '我的服务器' 缺少 url（direct 模式）", e.message)
    }

    @Test
    fun `direct profile with blank url fails fast and never falls back to loopback`() {
        val p = profile(url = "  ", name = "X1")
        val e = assertFailsWith<IllegalStateException> { Prefs.serverUrl(p) }
        assertTrue(e.message!!.contains("X1"))
        assertTrue(!e.message!!.contains(Prefs.DEFAULT_SERVER))
    }

    // ---- direct 模式：有 url 照旧（含显式本地默认——显式配置不与配置缺失混淆） ----

    @Test
    fun `direct profile with explicit url returns trimmed url`() {
        assertEquals("http://mac:9102", Prefs.serverUrl(profile(url = " http://mac:9102/ ")))
    }

    @Test
    fun `explicit loopback url is honored as explicit local default`() {
        // 显式写 127.0.0.1 的 direct 档案照常使用（配置缺失 vs 显式本地默认必须可分）
        assertEquals(Prefs.DEFAULT_SERVER, Prefs.serverUrl(profile(url = Prefs.DEFAULT_SERVER)))
    }

    @Test
    fun `proxy profile with explicit url keeps explicit url`() {
        // 旧服务端混合形态（url+route 同存）：显式 url 优先，不强制改写为代理
        val p = profile(url = "http://mac:9102", route = "mac:kimi")
        assertEquals("http://mac:9102", Prefs.serverUrl(p))
    }

    // ---- 缺陷 1 回归：代理档案基址不可推导时 fail-fast，绝不回落 127.0.0.1 ----

    @Test
    fun `proxy profile with undeducible ledger base fails fast instead of loopback fallback`() {
        // 缺陷 1 实证链：proxy 档案 url 空 + 账本地址未配置 → 曾回落 DEFAULT_SERVER
        // 127.0.0.1:58627 直连本机原生服务 → 门控卡死。修复后必须 fail-fast 可读诊断。
        val saved = Prefs.inboxUrlOverride
        Prefs.inboxUrlOverride = { "" }
        try {
            val p = profile(url = "", route = "mac:kimi", name = "代理档案X")
            val e = assertFailsWith<IllegalStateException> { Prefs.serverUrl(p) }
            assertTrue(e.message!!.contains("代理档案X"), "异常应带档案名：${e.message}")
            assertTrue(e.message!!.contains("bridge-proxy"), "异常应说明 bridge-proxy 基址：${e.message}")
            assertTrue(!e.message!!.contains("127.0.0.1"), "诊断不得含回落地址：${e.message}")
        } finally {
            Prefs.inboxUrlOverride = saved
        }
    }

    @Test
    fun `proxy profile resolves bridge proxy over configured ledger base`() {
        // 配置了账本地址：proxy 档案经 bridge-proxy 构造，绝不碰 127.0.0.1:58627
        val saved = Prefs.inboxUrlOverride
        Prefs.inboxUrlOverride = { "http://deck:9300" }
        try {
            val url = Prefs.serverUrl(profile(url = "", route = "mac:kimi"))
            assertEquals("http://deck:9300/api/v1/bridge-proxy/mac%3Akimi", url)
        } finally {
            Prefs.inboxUrlOverride = saved
        }
    }
}
