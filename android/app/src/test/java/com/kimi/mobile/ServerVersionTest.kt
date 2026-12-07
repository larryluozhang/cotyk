package com.kimi.mobile

import android.content.Context
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.Shadows
import java.lang.reflect.Field

/** server-version 客户端联动回归：版本比较 / 解析 / 横幅判定 / 旧服务端静默降级。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ServerVersionTest {

    @Before
    fun resetSessionCache() {
        // 会话缓存是单例静态：逐用例清空，避免上个用例的探测结果串扰
        val f: Field = ServerVersion::class.java.getDeclaredField("cachedInfo")
        f.isAccessible = true
        f.set(null, null)
        val b: Field = ServerVersion::class.java.getDeclaredField("cachedBanner")
        b.isAccessible = true
        b.set(null, null)
    }

    // ---- 版本号比较 ----

    @Test
    fun compareVersions_semver() {
        assertTrue(ServerVersion.compareVersions("0.1.0", "0.1.0") == 0)
        assertTrue(ServerVersion.compareVersions("1.2.0", "1.10.0") < 0)   // 数值比较，非字典序
        assertTrue(ServerVersion.compareVersions("2.0.0", "1.9.9") > 0)
        assertTrue(ServerVersion.compareVersions("1.1", "1.1.0") == 0)      // 缺段补 0
        assertTrue(ServerVersion.compareVersions("v1.2.3", "1.2.3") == 0)   // v 前缀容错
        // 非数字段按 0（"3-beta"→0）：宽松解析不崩，结果偏保守视为更旧
        assertTrue(ServerVersion.compareVersions("1.2.3-beta", "1.2.3") < 0)
        assertTrue(ServerVersion.compareVersions("1.2.3", "1.2.3-beta") > 0)
    }

    // ---- 解析 ----

    @Test
    fun parseInfo_rootAndNested() {
        val root = JSONObject()
            .put("server_version", "0.2.0")
            .put("min_client_version", "1.1.0")
        val info = ServerVersion.parseInfo(root, "meta")!!
        assertEquals("0.2.0", info.serverVersion)
        assertEquals("1.1.0", info.minClientVersion)
        assertEquals("meta", info.source)

        val nested = ServerVersion.parseInfo(
            JSONObject().put("manifest",
                JSONObject().put("server_version", "0.3.0").put("min_client_version", "1.2.0")),
            "manifest"
        )!!
        assertEquals("0.3.0", nested.serverVersion)

        // 两字段都缺 → null（旧服务端零打扰）
        assertNull(ServerVersion.parseInfo(JSONObject().put("foo", "bar"), "meta"))
        assertNull(ServerVersion.parseInfo(JSONObject(), "meta"))
    }

    // ---- 横幅判定 ----

    @Test
    fun evaluate_noBannerWhenCompatible() {
        assertNull(ServerVersion.evaluate(null))
        assertNull(ServerVersion.evaluate(
            ServerVersion.Info("0.1.0", "1.0.0", "manifest", 0), "1.1.16", "0.1.0"))
        // 等于不算越界
        assertNull(ServerVersion.evaluate(
            ServerVersion.Info("0.1.0", "1.1.16", "meta", 0), "1.1.16", "0.1.0"))
        // 服务端未上报任何版本字段 → 无横幅（旧服务端）
        assertNull(ServerVersion.evaluate(
            ServerVersion.Info("", "", "meta", 0), "1.1.16", "0.1.0"))
    }

    @Test
    fun evaluate_clientTooOldBanner() {
        val b = ServerVersion.evaluate(
            ServerVersion.Info("0.2.0", "2.0.0", "manifest", 0), "1.1.16", "0.1.0")
        assertTrue(b is ServerVersion.Banner.ClientTooOld)
        val tooOld = b as ServerVersion.Banner.ClientTooOld
        assertEquals("2.0.0", tooOld.required)
        assertTrue(tooOld.text.contains("≥ 2.0.0"))
        assertTrue(tooOld.text.contains("GitHub"))
    }

    @Test
    fun evaluate_serverTooOldBanner() {
        val b = ServerVersion.evaluate(
            ServerVersion.Info("0.0.9", "1.0.0", "meta", 0), "1.1.16", "0.1.0")
        assertTrue(b is ServerVersion.Banner.ServerTooOld)
        assertTrue((b as ServerVersion.Banner.ServerTooOld).text.contains("服务端版本过旧（0.0.9）"))
    }

    @Test
    fun evaluate_clientTooOldTakesPrecedence() {
        // 两个条件同时命中时只出「客户端过旧」（升级客户端后自然解除另一条）
        val b = ServerVersion.evaluate(
            ServerVersion.Info("0.0.1", "9.9.9", "manifest", 0), "1.1.16", "0.1.0")
        assertTrue(b is ServerVersion.Banner.ClientTooOld)
    }

    // ---- 端到端探测：MockWebServer 模拟新/旧服务端 ----

    private fun seedProfile(ctx: Context, url: String) {
        // 清空 profiles 存储再播种本用例档案：
        // 残留档案（含 ensureSeeded 默认档案）会让 probe 逐个 host 请求，串掉 mock 响应队列。
        val sp = ctx.getSharedPreferences("kimi_mobile_prefs", Context.MODE_PRIVATE)
        sp.edit().clear().commit()
        sp.edit().putBoolean("_seeded", true).commit()
        // 走真实读取链：Prefs.profiles 会 ensureSeeded 播种默认档案（KEY_PROFILES 不存在时），
        // 因此先按真实 API 读出现有档案，再整体替换。
        val existing = Prefs.profiles(ctx)
        for (p in existing) Prefs.deleteProfile(ctx, p.id)
        Prefs.upsertProfile(ctx, HostProfile(id = "p1", name = "测试机", url = url, token = "tok"))
        Prefs.setActiveProfile(ctx, "p1")
        // 停掉 RealmCapabilitiesFetcher 等用例残留在主 Looper 上的回调（避免其异步请求串 mock 队列）
        Shadows.shadowOf(android.os.Looper.getMainLooper()).idle()
    }

    /** 新版服务端：server-info 带 server_version/min_client_version → 探测命中 manifest */
    @Test
    fun probe_newServerInfo_manifestWins() {
        val server = MockWebServer()
        // 用 Dispatcher 按路径响应（不用队列）：其它异步组件（RealmCapabilitiesFetcher 等）
        // 残留的 /api/v1/me 请求不会消耗队列导致 probe 拿不到预定响应。
        server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path) {
                "/api/v1/server-info" -> MockResponse().setBody(
                    """{"code":0,"msg":"ok","data":{"server_version":"0.2.0","min_client_version":"1.0.0"}}""")
                else -> MockResponse().setResponseCode(404)
            }
        }
        server.start()
        try {
            val ctx = RuntimeEnvironment.getApplication()
            ctx.getSharedPreferences("realm_store", Context.MODE_PRIVATE).edit().clear().commit()
            seedProfile(ctx, server.url("/").toString().trimEnd('/'))
            val info = ServerVersion.probe(ctx)
            assertNotNull(info)
            assertEquals("0.2.0", info!!.serverVersion)
            assertEquals("manifest", info.source)
        } finally {
            server.shutdown()
        }
    }

    /** 回落：server-info 无版本字段（旧桥有 server-info 但无版本）→ 走 {账本}/api/v1/meta */
    @Test
    fun probe_fallsBackToLedgerMeta() {
        val server = MockWebServer()
        // 按路径分发：server-info 404（老桥无该端点）→ 回落 {账本}/api/v1/meta
        server.dispatcher = object : okhttp3.mockwebserver.Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path) {
                "/api/v1/server-info" -> MockResponse().setResponseCode(404)
                "/api/v1/meta" -> MockResponse().setBody(
                    """{"code":0,"msg":"ok","data":{"server_version":"0.3.0","min_client_version":"1.1.0"}}""")
                else -> MockResponse().setResponseCode(404)
            }
        }
        server.start()
        try {
            val ctx = RuntimeEnvironment.getApplication()
            ctx.getSharedPreferences("realm_store", Context.MODE_PRIVATE).edit().clear().commit()
            seedProfile(ctx, server.url("/").toString().trimEnd('/'))
            Api.inboxBaseUrl = server.url("/").toString().trimEnd('/')
            val info = ServerVersion.probe(ctx)
            assertNotNull(info)
            assertEquals("0.3.0", info!!.serverVersion)
            assertEquals("meta", info.source)
        } finally {
            server.shutdown()
        }
    }

    /** 旧服务端：server-info 404 / meta 404 → 无任何版本信息 → 无横幅，行为与现状一致 */
    @Test
    fun probe_legacyServer_noBanner() {
        val server = MockWebServer()
        server.enqueue(MockResponse().setResponseCode(404))
        server.enqueue(MockResponse().setResponseCode(404))
        server.start()
        try {
            val ctx = RuntimeEnvironment.getApplication()
            ctx.getSharedPreferences("realm_store", Context.MODE_PRIVATE).edit().clear().commit()
            seedProfile(ctx, server.url("/").toString().trimEnd('/'))
            Api.inboxBaseUrl = server.url("/").toString().trimEnd('/')
            val info = ServerVersion.probe(ctx)
            assertNull(info)
            assertNull(ServerVersion.evaluate(info))
        } finally {
            server.shutdown()
        }
    }
}
