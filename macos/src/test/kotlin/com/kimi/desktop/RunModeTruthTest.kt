package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

/** bridge-mode-truth 客户端：服务端上次运行档（GET /sessions 列表/详情）解析、合并、默认回落与漂移确认。 */
class RunModeTruthTest {

    private fun profile(
        model: String = "",
        perm: String = "",
        serverPerm: String = "",
        serverModel: String = ""
    ) = Api.SessionProfile(model, "", perm, false, false, "", "", serverPerm, serverModel)

    // ---- GET /sessions/{id} 详情解析 ----

    @Test
    fun sessionInfoParsesLastRunFields() = kotlinx.coroutines.runBlocking {
        LedgerTestServer { req ->
            assertEquals("/api/v1/sessions/s1", req.path)
            LedgerTestResponse(
                """{"code":0,"msg":"ok","data":{"id":"s1","backend":"claude","busy":false,
                   "usage":{"context_tokens":1200,"context_limit":200000},
                   "permission_mode":"yolo","model":"claude-sonnet-4-6"}}"""
            )
        }.use { server ->
            val info = Api.getSessionInfo(server.url, "t", "s1")
            assertEquals("yolo", info.serverPermissionMode)
            assertEquals("claude-sonnet-4-6", info.serverModel)
            assertEquals(1200, info.contextTokens)
            assertEquals(200000, info.maxContextTokens)
        }
    }

    @Test
    fun sessionInfoToleratesLegacyBridgeWithoutLastRunFields() = kotlinx.coroutines.runBlocking {
        LedgerTestServer {
            LedgerTestResponse(
                """{"code":0,"msg":"ok","data":{"id":"s1","busy":false,
                   "usage":{"context_tokens":0,"context_limit":0}}}"""
            )
        }.use { server ->
            val info = Api.getSessionInfo(server.url, "t", "s1")
            assertEquals("", info.serverPermissionMode)
            assertEquals("", info.serverModel)
            // 全 0 usage 视为无数据（既有行为保留）
            assertEquals(-1, info.contextTokens)
            assertEquals(-1, info.maxContextTokens)
        }
    }

    @Test
    fun sessionListParsesLastRunFields() = kotlinx.coroutines.runBlocking {
        LedgerTestServer { req ->
            assertEquals("/api/v1/sessions", req.path)
            LedgerTestResponse(
                """{"code":0,"msg":"ok","data":{"items":[
                   {"id":"s1","title":"a","updated_at":"2026-11-29T00:00:00Z","busy":false,
                    "workspace_id":"","permission_mode":"manual","model":"kimi-code/k3"},
                   {"id":"s2","title":"b","updated_at":"2026-11-29T00:00:01Z","busy":false,"workspace_id":""}
                ],"total":2}}"""
            )
        }.use { server ->
            val items = Api.listSessions(server.url, "t")
            assertEquals(2, items.size)
            assertEquals("manual", items[0].serverPermissionMode)
            assertEquals("kimi-code/k3", items[0].serverModel)
            // 旧桥无字段：空串=未知
            assertEquals("", items[1].serverPermissionMode)
            assertEquals("", items[1].serverModel)
        }
    }

    // ---- 进会话合并（applyServerLastRun） ----

    @Test
    fun serverLastRunOverridesStaleLocalValue() {
        val local = profile(model = "kimi-code/k3", perm = "manual")
        val merged = applyServerLastRun(local, "yolo", "claude-sonnet-4-6", "")
        assertEquals("yolo", merged.permissionMode)
        assertEquals("claude-sonnet-4-6", merged.model)
        assertEquals("yolo", merged.serverPermissionMode)
        assertEquals("claude-sonnet-4-6", merged.serverModel)
    }

    @Test
    fun emptyServerFieldsKeepLocalSessionChoice() {
        val local = profile(model = "kimi-code/k3-256k", perm = "auto")
        val merged = applyServerLastRun(local, "", "", "")
        assertEquals("auto", merged.permissionMode)
        assertEquals("kimi-code/k3-256k", merged.model)
        assertEquals("", merged.serverPermissionMode)
    }

    @Test
    fun emptyServerFieldsFallBackToProfileDefaultModel() {
        val merged = applyServerLastRun(profile(), "", "", "claude-sonnet-4-6")
        assertEquals("claude-sonnet-4-6", merged.model)
    }

    @Test
    fun withServerLastKeepsExistingWhenNewIsEmpty() {
        val base = profile(serverPerm = "yolo", serverModel = "m1")
        val merged = base.withServerLast("", "m2")
        assertEquals("yolo", merged.serverPermissionMode)
        assertEquals("m2", merged.serverModel)
        assertEquals(base, base.withServerLast("", ""))
    }

    // ---- 选择器展示与「默认」标注（selectorValues） ----

    @Test
    fun selectorShowsServerValueWithoutDefaultMark() {
        val sel = selectorValues(profile(perm = "yolo", serverPerm = "yolo", serverModel = "m1", model = "m1"), "claude", "fallback")
        assertEquals("yolo", sel.permission)
        assertFalse(sel.permissionIsDefault)
        assertEquals("m1", sel.model)
        assertFalse(sel.modelIsDefault)
    }

    @Test
    fun unknownPermissionFallsBackToDefaultWithMark() {
        val sel = selectorValues(profile(), "kimi", "")
        assertEquals("manual", sel.permission)
        assertTrue(sel.permissionIsDefault)
    }

    @Test
    fun unknownModelFallsBackToProfileDefaultWithMark() {
        val sel = selectorValues(profile(), "claude", "claude-opus-4-5")
        assertEquals("claude-opus-4-5", sel.model)
        assertTrue(sel.modelIsDefault)
    }

    @Test
    fun kimiHostModelNeverMarkedAsProfileDefault() {
        val sel = selectorValues(profile(), "kimi", "claude-opus-4-5")
        assertEquals("", sel.model)
        assertFalse(sel.modelIsDefault)
    }

    @Test
    fun bridgeHostWithoutAnyDefaultKeepsCliDefaultDisplay() {
        // 回落成立但档案默认也为空：model 仍为空 → ModeBar 显示「跟随 CLI 默认」（默认标注分支不命中）
        val sel = selectorValues(profile(), "claude", "")
        assertEquals("", sel.model)
        assertTrue(sel.modelIsDefault)
    }

    // ---- 发送前漂移确认（runModeDrifts） ----

    @Test
    fun permissionDriftProducesConfirmLine() {
        val drifts = runModeDrifts(profile(serverPerm = "yolo", serverModel = "m1"), "manual", "m1", "claude") { it }
        assertEquals(1, drifts.size)
        assertEquals("此对话上次以 常规自动（只自动接受编辑） 运行，本次将以 每步确认 发送", drifts[0])
    }

    @Test
    fun modelDriftMergesIntoSameDialog() {
        val drifts = runModeDrifts(profile(serverPerm = "manual", serverModel = "m1"), "auto", "m2", "codex") { it }
        assertEquals(2, drifts.size)
        assertEquals("此对话上次以 每步确认 运行，本次将以 完全放权（危险） 发送", drifts[0])
        assertEquals("此对话上次以 m1 运行，本次将以 m2 发送", drifts[1])
    }

    @Test
    fun noDriftWhenSelectorMatchesServer() {
        assertTrue(runModeDrifts(profile(serverPerm = "yolo", serverModel = "m1"), "yolo", "m1", "kimi") { it }.isEmpty())
    }

    @Test
    fun legacyBridgeWithoutFieldsNeverPrompts() {
        // 服务端字段全空（旧桥无字段/未知）：无论选择器值如何都不弹确认
        assertTrue(runModeDrifts(profile(perm = "auto", model = "m2"), "auto", "m2", "claude") { it }.isEmpty())
        assertTrue(runModeDrifts(profile(perm = "auto", model = "m2"), "manual", "", "claude") { it }.isEmpty())
    }
}
