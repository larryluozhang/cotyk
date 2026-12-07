package com.kimi.desktop

import java.net.Proxy
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * AppUpdater.proxyFor 分类器全谱回归（任务3）：
 * 私域（loopback/RFC1918/link-local/CGNAT/.local/MagicDNS/内网短名）→ NO_PROXY 直连；
 * 公网（github 等）→ 默认 ProxySelector（测试 JVM 带 gradle.properties 注入的 127.0.0.1:7890
 * 代理属性，正好断言「保留系统代理可用性」；若环境无代理则回落 NO_PROXY，两种都合法）。
 */
class AppUpdaterProxyTest {

    private fun assertNoProxy(url: String) =
        assertEquals(Proxy.NO_PROXY, AppUpdater.proxyFor(url), "私域目标必须直连：$url")

    // ---- loopback ----

    @Test
    fun `loopback v4 is direct`() {
        assertNoProxy("http://127.0.0.1:58627/api/v1/healthz")
        assertNoProxy("http://127.1.2.3/x")
    }

    @Test
    fun `loopback v6 and localhost are direct`() {
        assertNoProxy("http://[::1]:9300/x")
        assertNoProxy("http://localhost:9400/x")
    }

    // ---- RFC1918 ----

    @Test
    fun `rfc1918 ranges are direct`() {
        assertNoProxy("http://10.0.0.8/x")
        assertNoProxy("http://10.255.255.255/x")
        assertNoProxy("http://172.16.0.1/x")
        assertNoProxy("http://172.31.255.1/x")
        assertNoProxy("http://192.168.1.1/x")
    }

    @Test
    fun `rfc1918 boundary outside is public`() {
        // 172.15/172.32 不在 172.16.0.0/12 内 → 公网（不直连）
        assertPublicOrDefault("http://172.15.0.1/x")
        assertPublicOrDefault("http://172.32.0.1/x")
        assertPublicOrDefault("http://11.0.0.1/x")
        assertPublicOrDefault("http://192.169.0.1/x")
    }

    // ---- link-local / CGNAT ----

    @Test
    fun `link local is direct`() {
        assertNoProxy("http://169.254.1.1/x")
        assertNoProxy("http://[fe80::1]/x")
    }

    @Test
    fun `cgnat tailnet range is direct`() {
        assertNoProxy("http://100.64.0.1/x")
        assertNoProxy("http://100.111.255.71:9102/x")
        assertNoProxy("http://100.127.255.254/x")
    }

    @Test
    fun `cgnat boundary outside is public`() {
        assertPublicOrDefault("http://100.63.0.1/x")
        assertPublicOrDefault("http://100.128.0.1/x")
    }

    // ---- .local / MagicDNS / 内网短名 ----

    @Test
    fun `dot local and magicdns are direct`() {
        assertNoProxy("http://macbook.local/x")
        assertNoProxy("http://deck.tail1234.ts.net/x")
    }

    @Test
    fun `single label intranet host is direct`() {
        assertNoProxy("http://deck:9300/x")
        assertNoProxy("http://x1/x")
    }

    // ---- 公网：github 等走默认 ProxySelector（保留系统代理可用性） ----

    @Test
    fun `github release urls use default proxy selector`() {
        val url = "https://github.com/larryluozhang/cotyk/releases/download/app-latest/latest.json"
        val p = AppUpdater.proxyFor(url)
        val expected = java.net.ProxySelector.getDefault()?.select(java.net.URI(url))?.firstOrNull() ?: Proxy.NO_PROXY
        assertEquals(expected, p, "公网必须走默认 ProxySelector（与系统代理一致）")
    }

    @Test
    fun `mirror prefixes are public too`() {
        // ghfast.top / gh-proxy.com 镜像属公网，与 github 同口径
        assertEquals(
            AppUpdater.proxyFor("https://github.com/x"),
            AppUpdater.proxyFor("https://ghfast.top/https://github.com/x")
        )
    }

    @Test
    fun `unparseable host falls back to default selector`() {
        // 非法 URL（URI 解析抛异常）不扩大直连面：按公网口径处理——选择器可解析时与其一致，
        // 不可解析时安全回落直连（URL.openConnection 本身也走默认选择器，语义等价）
        val p = AppUpdater.proxyFor("ht!tp://%%%")
        assertTrue(p === Proxy.NO_PROXY || p.type() == Proxy.Type.HTTP, "非法 URL 只允许直连或默认 HTTP 代理，实际 $p")
    }

    private fun assertPublicOrDefault(url: String) {
        val expected = java.net.ProxySelector.getDefault()?.select(java.net.URI(url))?.firstOrNull() ?: Proxy.NO_PROXY
        assertEquals(expected, AppUpdater.proxyFor(url), "公网目标必须走默认 ProxySelector：$url")
    }
}
