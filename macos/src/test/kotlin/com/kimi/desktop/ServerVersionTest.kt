package com.kimi.desktop

import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** server-version 客户端联动回归：版本比较 / 解析 / 横幅判定 / 旧服务端静默降级（对齐 Android ServerVersionTest）。 */
class ServerVersionTest {

    // ---- 版本号比较 ----

    @Test
    fun compareVersionsSemver() {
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
    fun parseInfoRootAndNested() {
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
    fun evaluateNoBannerWhenCompatible() {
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
    fun evaluateClientTooOldBanner() {
        val b = ServerVersion.evaluate(
            ServerVersion.Info("0.2.0", "2.0.0", "manifest", 0), "1.1.16", "0.1.0")
        assertTrue(b is ServerVersion.Banner.ClientTooOld)
        val tooOld = b as ServerVersion.Banner.ClientTooOld
        assertEquals("2.0.0", tooOld.required)
        assertTrue(tooOld.text.contains("≥ 2.0.0"))
        assertTrue(tooOld.text.contains("GitHub"))
    }

    @Test
    fun evaluateServerTooOldBanner() {
        val b = ServerVersion.evaluate(
            ServerVersion.Info("0.0.9", "1.0.0", "meta", 0), "1.1.16", "0.1.0")
        assertTrue(b is ServerVersion.Banner.ServerTooOld)
        assertTrue(b.text.contains("服务端版本过旧（0.0.9）"))
    }

    @Test
    fun evaluateClientTooOldTakesPrecedence() {
        // 两个条件同时命中时只出「客户端过旧」（升级客户端后自然解除另一条）
        val b = ServerVersion.evaluate(
            ServerVersion.Info("0.0.1", "9.9.9", "manifest", 0), "1.1.16", "0.1.0")
        assertTrue(b is ServerVersion.Banner.ClientTooOld)
    }

    // ---- 端到端探测：LedgerTestServer 模拟新/旧服务端 ----

    private fun host(url: String) = HostProfile(id = "p1", name = "测试机", url = url, token = "tok")

    /** 新版服务端：server-info 带 server_version/min_client_version → 探测命中 manifest */
    @Test
    fun probeNewServerInfoManifestWins() {
        LedgerTestServer { request ->
            when (request.path) {
                "/api/v1/server-info" -> LedgerTestResponse(
                    """{"code":0,"msg":"ok","data":{"server_version":"0.2.0","min_client_version":"1.0.0"}}""")
                else -> LedgerTestResponse("""{"code":40404,"msg":"not found"}""", 404)
            }
        }.use { server ->
            val info = ServerVersion.probe(listOf(host(server.url)), server.url)
            assertNotNull(info)
            assertEquals("0.2.0", info.serverVersion)
            assertEquals("1.0.0", info.minClientVersion)
            assertEquals("manifest", info.source)
            // 主机命中后不再请求 meta
            assertEquals(listOf("/api/v1/server-info"), server.requests.map { it.path }.distinct())
            assertEquals("Bearer tok", server.requests.first().authorization)
        }
    }

    /** 回落：server-info 404（老桥无该端点）→ 走 {账本}/api/v1/meta */
    @Test
    fun probeFallsBackToLedgerMeta() {
        LedgerTestServer { request ->
            when (request.path) {
                "/api/v1/server-info" -> LedgerTestResponse("""{"code":40404,"msg":"not found"}""", 404)
                "/api/v1/meta" -> LedgerTestResponse(
                    """{"code":0,"msg":"ok","data":{"server_version":"0.3.0","min_client_version":"1.1.0"}}""")
                else -> LedgerTestResponse("""{"code":40404,"msg":"not found"}""", 404)
            }
        }.use { server ->
            val info = ServerVersion.probe(listOf(host(server.url)), server.url)
            assertNotNull(info)
            assertEquals("0.3.0", info.serverVersion)
            assertEquals("1.1.0", info.minClientVersion)
            assertEquals("meta", info.source)
            assertEquals(listOf("/api/v1/server-info", "/api/v1/meta"), server.requests.map { it.path })
        }
    }

    /** 旧服务端：server-info 404 / meta 404 → 无任何版本信息 → 无横幅，行为与现状一致 */
    @Test
    fun probeLegacyServerNoBanner() {
        LedgerTestServer { LedgerTestResponse("""{"code":40404,"msg":"not found"}""", 404) }.use { server ->
            val info = ServerVersion.probe(listOf(host(server.url)), server.url)
            assertNull(info)
            assertNull(ServerVersion.evaluate(info))
        }
    }
}
