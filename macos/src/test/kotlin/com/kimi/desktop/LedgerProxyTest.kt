package com.kimi.desktop

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** P1c：manifest 新契约（visible_hosts 项 {route,name,proxy:true}）解析与 proxy 档案映射。 */
class LedgerProxyTest {

    private fun host(json: String): JSONObject = JSONObject(json)

    // ---- isProxyHostEntry ----

    @Test
    fun `proxy entry detected by proxy flag and route`() {
        assertTrue(LedgerProxy.isProxyHostEntry(host("""{"route":"mac:kimi","name":"Mac","proxy":true}""")))
    }

    @Test
    fun `legacy url token entry is not proxy`() {
        assertFalse(LedgerProxy.isProxyHostEntry(host("""{"url":"http://mac:9102","token":"t"}""")))
        // proxy 缺 route 也不算（防半残项）
        assertFalse(LedgerProxy.isProxyHostEntry(host("""{"proxy":true,"name":"x"}""")))
        // proxy:false + route 仍按旧契约（直连）
        assertFalse(LedgerProxy.isProxyHostEntry(host("""{"route":"mac:kimi","proxy":false,"url":"http://m"}""")))
    }

    // ---- parseHostEntry：新契约 ----

    @Test
    fun `parse new contract proxy entry`() {
        val h = LedgerProxy.parseHostEntry(host("""{"route":"mac:kimi","name":"Mac Kimi","proxy":true}"""), 0)!!
        assertTrue(h.proxy)
        assertEquals("mac:kimi", h.route)
        assertEquals("Mac Kimi", h.name)
        assertEquals("", h.url)
        assertEquals("", h.token)
    }

    @Test
    fun `parse new contract entry falls back name to route`() {
        val h = LedgerProxy.parseHostEntry(host("""{"route":"x1:claude","proxy":true}"""), 0)!!
        assertEquals("x1:claude", h.name)
    }

    @Test
    fun `parse proxy entry without route rejected`() {
        assertNull(LedgerProxy.parseHostEntry(host("""{"proxy":true,"name":"x"}"""), 0))
    }

    // ---- parseHostEntry：旧契约兼容 ----

    @Test
    fun `parse legacy direct entry keeps url and token`() {
        val h = LedgerProxy.parseHostEntry(host("""{"url":"http://mac:9102/","token":"brg_tok","name":"Mac"}"""), 0)!!
        assertFalse(h.proxy)
        assertEquals("", h.route)
        assertEquals("http://mac:9102", h.url)
        assertEquals("brg_tok", h.token)
        assertEquals("Mac", h.name)
    }

    @Test
    fun `parse legacy entry falls back name to url`() {
        val h = LedgerProxy.parseHostEntry(host("""{"url":"http://mac:9102","token":"t"}"""), 0)!!
        assertEquals("http://mac:9102", h.name)
    }

    @Test
    fun `parse entry without url and without proxy rejected`() {
        assertNull(LedgerProxy.parseHostEntry(host("""{"name":"x","token":"t"}"""), 0))
        assertNull(LedgerProxy.parseHostEntry(host("""{}"""), 0))
    }

    // ---- proxyUrl ----

    @Test
    fun `proxy url joins ledger base route and path`() {
        assertEquals(
            "http://deck:9300/api/v1/bridge-proxy/mac%3Akimi/api/v1/sessions",
            LedgerProxy.proxyUrl("http://deck:9300/", "mac:kimi", "/api/v1/sessions")
        )
    }

    @Test
    fun `proxy url tolerates missing leading slash`() {
        assertEquals(
            "http://deck:9300/api/v1/bridge-proxy/r/api/v1/healthz",
            LedgerProxy.proxyUrl("http://deck:9300", "r", "api/v1/healthz")
        )
    }

    // ---- toHostProfile ----

    @Test
    fun `toHostProfile proxy entry has empty url token and route set`() {
        val mh = LedgerProxy.ManifestHost("Mac", "", "", route = "mac:kimi", proxy = true)
        val p = LedgerProxy.toHostProfile(mh, "id-1", null)
        assertEquals("id-1", p.id)
        assertEquals("mac:kimi", p.route)
        assertEquals("", p.url)
        assertEquals("", p.token)
        assertEquals("Mac", p.name)
    }

    @Test
    fun `toHostProfile proxy preserves existing type and defaults`() {
        val existing = HostProfile("id-1", "Old", "", "", type = "claude", defaultModel = "m", defaultPermission = "auto")
        val mh = LedgerProxy.ManifestHost("", "", "", route = "r", proxy = true)
        val p = LedgerProxy.toHostProfile(mh, "id-1", existing)
        assertEquals("claude", p.type)
        assertEquals("m", p.defaultModel)
        assertEquals("auto", p.defaultPermission)
        assertEquals("r", p.name) // name 空回退 route
    }

    @Test
    fun `toHostProfile legacy direct keeps url token`() {
        val mh = LedgerProxy.ManifestHost("Mac", "http://mac:9102", "tok")
        val p = LedgerProxy.toHostProfile(mh, "id-1", null)
        assertEquals("", p.route)
        assertEquals("http://mac:9102", p.url)
        assertEquals("tok", p.token)
    }
}
