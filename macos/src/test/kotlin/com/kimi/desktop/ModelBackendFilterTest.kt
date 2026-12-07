package com.kimi.desktop

import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File

/**
 * 桌面模型选择器按后端过滤（owner 2026-12-02 立项；mac:kimi 下拉显示 claude:auto:cc-main
 * 选中 HTTP502 根治——fetchModelPool 原 ModelItem.provider 硬编码空串丢弃 backend，
 * 选择器把全 realm 模型无差别显示）：
 * - fetchModelPool 解析 backend：优先 models[].backend（model-pool-backend-field-01），
 *   无字段回落 model_key `:` 前段（形状校验：末段须等于 model_id），仍无则空串（旧账本兼容）；
 * - 选择器过滤：只显示 backend == 当前对话 profile 后端的模型 + 无 backend 条目（不误伤旧服务端）；
 *   profile 后端解析与 cli-config-ux 同口径（route/name 取 `:` 后段，无 `:` 按 type 兜底）；
 * - 兜底：当前会话已选模型不在过滤后清单内 → 「自定义（当前值）」+ 警示，不静默切换。
 *
 * 隔离：与 ModelPolicyTest 同模式——user.home 已被 gradle 重定向 build/test-home，
 * Prefs.inboxUrlOverride/LedgerAuth 注入 LedgerTestServer，tearDown 全量还原并清共享配置。
 */
class ModelBackendFilterTest {

    private var oldInboxOverride: (() -> String)? = null
    private lateinit var oldLedgerBase: () -> String
    private lateinit var oldToken: () -> String
    private lateinit var oldExplicit: () -> String

    @Before
    fun setUp() {
        oldInboxOverride = Prefs.inboxUrlOverride
        oldLedgerBase = LedgerAuth.ledgerBaseProvider
        oldToken = LedgerAuth.tokenProvider
        oldExplicit = LedgerAuth.explicitTokenProvider
        LedgerAuth.explicitTokenProvider = { "" }
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    @After
    fun tearDown() {
        Prefs.inboxUrlOverride = oldInboxOverride
        LedgerAuth.ledgerBaseProvider = oldLedgerBase
        LedgerAuth.tokenProvider = oldToken
        LedgerAuth.explicitTokenProvider = oldExplicit
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    private fun profile(name: String, route: String = "", type: String = "kimi") =
        HostProfile(id = "p", name = name, url = "http://127.0.0.1:9", token = "", type = type, route = route)

    // ---- fetchModelPool backend 解析 ----

    @Test
    fun fetchModelPoolParsesBackendField() {
        LedgerTestServer { req ->
            assertEquals("/api/v1/model-pool", req.path)
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"revision":12,"default_model":"","models":[
                    {"model_id":"kimi-k2","display_name":"K2","backend":"kimi"},
                    {"model_id":"auto:cc-main","display_name":"CC Main","backend":"claude"},
                    {"model_id":"gpt-x","display_name":"GPT-X","backend":"codex"}
                ]}}"""
            )
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals(listOf("kimi", "claude", "codex"), pool.models.map { it.provider })
            assertEquals(listOf("kimi-k2", "auto:cc-main", "gpt-x"), pool.models.map { it.model })
            // 本负载无 routable_scope 字段：全部回落 both（按会话来源过滤时不误伤，见 ModelRoutableScopeTest）
            assertEquals(listOf("both", "both", "both"), pool.models.map { it.routableScope })
        }
    }

    @Test
    fun fetchModelPoolLegacyPayloadFallsBackToModelKeyPrefix() {
        // 旧账本（model-pool-backend-field-01 前）：models[] 无 backend 字段——
        // 回落 model_key `:` 前段；形状不符（末段 ≠ model_id）的自由键不采；全无 → 空串
        LedgerTestServer {
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"revision":7,"default_model":"","models":[
                    {"model_id":"sonnet","display_name":"Sonnet","model_key":"claude:sonnet"},
                    {"model_id":"m2","display_name":"M2","model_key":"freeform-key"},
                    {"model_id":"m3","display_name":"M3","model_key":"other:m9"},
                    {"model_id":"m4","display_name":"M4"}
                ]}}"""
            )
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals(listOf("claude", "", "", ""), pool.models.map { it.provider })
        }
    }

    @Test
    fun fetchModelPoolBackendFieldWinsOverModelKey() {
        // backend 字段与 model_key 前缀不一致时以 backend 字段为准（服务端权威字段）
        LedgerTestServer {
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"revision":1,"default_model":"","models":[
                    {"model_id":"m1","display_name":"M1","backend":"kimi","model_key":"claude:m1"}
                ]}}"""
            )
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals("kimi", pool.models[0].provider)
        }
    }

    @Test
    fun parsePoolModelItemsToleratesEmptyAndMissingFields() {
        val items = JSONArray()
            .put(org.json.JSONObject("""{"display_name":"no-id"}""")) // 缺 model_id 跳过
            .put(org.json.JSONObject("""{"model_id":"m1"}"""))
        val out = Api.parsePoolModelItems(items)
        assertEquals(1, out.size)
        assertEquals("", out[0].provider)
        assertEquals("m1", out[0].displayName) // display_name 缺省回落 model_id
        assertTrue(Api.parsePoolModelItems(JSONArray()).isEmpty())
    }

    // ---- profile 后端解析（与 cli-config-ux 同口径） ----

    @Test
    fun profileBackendResolutionMatchesCliConfigUx() {
        assertEquals("kimi", profileBackendOf(profile(name = "mac:kimi", type = "kimi")))
        assertEquals("claude", profileBackendOf(profile(name = "x1:claude", route = "x1:claude", type = "claude")))
        assertEquals("codex", profileBackendOf(profile(name = "no-colon", type = "codex"))) // 无 `:` 按 type 兜底
        assertEquals("", profileBackendOf(null)) // 无档案不过滤
    }

    // ---- 过滤逻辑 ----

    /** 只关心后端归属的用例：适用范围走缺省 both（routable_scope 过滤另见 ModelRoutableScopeTest） */
    private fun item(backend: String, model: String) = Api.ModelItem(backend, model, model, -1)

    @Test
    fun kimiProfileSeesKimiAndBackendlessOnly() {
        // 合同实证场景：全 realm 池（kimi/codex/claude 混合）+ kimi profile——
        // auto:cc-main（claude）被滤，kimi 与无 backend（旧账本）条目保留
        val pool = listOf(
            item("kimi", "kimi-k2"),
            item("claude", "auto:cc-main"),
            item("codex", "gpt-x"),
            item("", "legacy-m1")
        )
        val visible = filterModelsForBackend(pool, "kimi")
        assertEquals(listOf("kimi-k2", "legacy-m1"), visible.map { it.model })
        assertTrue(visible.none { it.model == "auto:cc-main" })
    }

    @Test
    fun claudeProfileSeesClaudeAndBackendlessOnly() {
        val pool = listOf(item("kimi", "kimi-k2"), item("claude", "auto:cc-main"), item("", "legacy-m1"))
        assertEquals(listOf("auto:cc-main", "legacy-m1"), filterModelsForBackend(pool, "claude").map { it.model })
    }

    @Test
    fun unknownBackendKeepsOnlyBackendless() {
        // 档案后端解析不出（旧档案 resolveBackend 兜底 codex，生产不可达 ""）：
        // 传 "" 时按「未知后端」处理——仅无归属（旧账本）条目可见，不误显示他后端模型
        val pool = listOf(item("kimi", "k1"), item("claude", "c1"), item("", "l1"))
        assertEquals(listOf("l1"), filterModelsForBackend(pool, "").map { it.model })
    }

    // ---- 兜底：当前模型被滤 → 自定义（当前值）+ 警示 ----

    @Test
    fun customFallbackWhenCurrentModelFilteredOut() {
        val visible = filterModelsForBackend(
            listOf(item("claude", "auto:cc-main"), item("kimi", "kimi-k2"), item("", "legacy-m1")),
            "kimi"
        )
        // 历史对话选了 claude 模型：被滤 → 「自定义（当前值）」+ 警示，不静默切换
        val custom = customModelFallback("auto:cc-main", visible, "kimi")
        assertNotNull(custom)
        assertEquals("auto:cc-main", custom!!.model)
        assertTrue(custom.warning.contains("kimi"))
        // 当前模型在清单内 / 无 backend 旧条目 / 空值 → 无兜底
        assertNull(customModelFallback("kimi-k2", visible, "kimi"))
        assertNull(customModelFallback("legacy-m1", visible, "kimi"))
        assertNull(customModelFallback("", visible, "kimi"))
    }

    // ---- loadModelList 集成：解析 backend 后过滤生效 ----

    @Test
    fun loadModelListPopulatesBackendThenFilterApplies() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    """{"code":0,"msg":"","data":{"revision":5,"default_model":"","policy_mode":"open","policy_version":1,"models":[
                        {"model_id":"kimi-k2","display_name":"K2","backend":"kimi"},
                        {"model_id":"auto:cc-main","display_name":"CC Main","backend":"claude"}
                    ],"grants":[]}}"""
                )
                else -> throw AssertionError("非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            assertEquals(mapOf("kimi-k2" to "kimi", "auto:cc-main" to "claude"),
                state.modelItems.associate { it.model to it.provider })
            // kimi profile 过滤后只见 kimi 条目；兜底对历史 claude 选择出警示
            val visible = filterModelsForBackend(state.modelItems, "kimi")
            assertEquals(listOf("kimi-k2"), visible.map { it.model })
            assertNotNull(customModelFallback("auto:cc-main", visible, "kimi"))
        }
    }
}
