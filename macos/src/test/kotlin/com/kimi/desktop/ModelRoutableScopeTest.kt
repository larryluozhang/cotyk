package com.kimi.desktop

import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File

/**
 * 模型池适用范围 routable_scope 过滤（model-pool-routable-scope-01；owner 2026-12-07
 * 实测事故衍生：原生 CLI 会话选中 gateway-only 池别名 auto:* 不生效）：
 * - fetchModelPool 解析 models[].routable_scope（gateway/native/both），经 Api.routableScopeOf
 *   归一——缺字段（旧账本）、空值、非法值一律回落 both（=不过滤，不误伤旧服务端）；
 * - 桥回落路径 /api/v1/models 无该字段 → 走同一缺省 both；
 * - 会话来源 SessionItem.origin（GET /sessions 列表 origin 字段）驱动选择器过滤：
 *   native 会话不显示 gateway-only 条目；bridge 会话不显示 native-only 条目；
 *   both 与无归属条目两态都保留；origin 未知（旧桥/官方 kimi 服务端）不过滤。
 *
 * 隔离：与 ModelBackendFilterTest 同模式——user.home 已被 gradle 重定向 build/test-home，
 * Prefs.inboxUrlOverride/LedgerAuth 注入 LedgerTestServer，tearDown 全量还原并清共享配置。
 */
class ModelRoutableScopeTest {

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

    private fun item(scope: String, model: String) =
        Api.ModelItem(provider = "kimi", model = model, displayName = model, maxContextSize = -1, routableScope = scope)

    // ---- routable_scope 归一 ----

    @Test
    fun routableScopeNormalizationAcceptsOnlyThreeValues() {
        assertEquals("gateway", Api.routableScopeOf("gateway"))
        assertEquals("native", Api.routableScopeOf("native"))
        assertEquals("both", Api.routableScopeOf("both"))
        assertEquals("both", Api.routableScopeOf("")) // 缺字段/空值
        assertEquals("gateway", Api.routableScopeOf("  Gateway  ")) // 大小写/空白容忍
        assertEquals("both", Api.routableScopeOf("universe")) // 非法值不采
        assertEquals(setOf("gateway", "native", "both"), ROUTABLE_SCOPES)
    }

    // ---- fetchModelPool 解析 ----

    @Test
    fun fetchModelPoolParsesRoutableScopePerItem() {
        LedgerTestServer { req ->
            assertEquals("/api/v1/model-pool", req.path)
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"revision":9,"default_model":"","models":[
                    {"model_id":"kimi-k2","display_name":"K2","backend":"kimi","routable_scope":"both"},
                    {"model_id":"auto:kimi","display_name":"Auto Kimi","backend":"kimi","routable_scope":"gateway"},
                    {"model_id":"cli-only","display_name":"CLI Only","backend":"kimi","routable_scope":"native"}
                ]}}"""
            )
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals(listOf("both", "gateway", "native"), pool.models.map { it.routableScope })
            assertEquals(listOf("kimi-k2", "auto:kimi", "cli-only"), pool.models.map { it.model })
        }
    }

    @Test
    fun fetchModelPoolLegacyPayloadDefaultsToBoth() {
        // 旧账本（routable_scope 字段前）：无字段条目回落 both，选择器不过滤（不误伤旧服务端）
        LedgerTestServer {
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"revision":3,"default_model":"","models":[
                    {"model_id":"m1","display_name":"M1","backend":"kimi"},
                    {"model_id":"m2","display_name":"M2","backend":"kimi","routable_scope":"weird"}
                ]}}"""
            )
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals(listOf("both", "both"), pool.models.map { it.routableScope })
        }
    }

    @Test
    fun parsePoolModelItemsToleratesMissingScope() {
        val out = Api.parsePoolModelItems(JSONArray().put(org.json.JSONObject("""{"model_id":"m1"}""")))
        assertEquals(1, out.size)
        assertEquals(ROUTABLE_SCOPE_BOTH, out[0].routableScope)
        // 构造 ModelItem 不传 scope 时同样为 both（默认值）
        assertEquals("both", Api.ModelItem("kimi", "m", "M", -1).routableScope)
    }

    @Test
    fun bridgeFallbackModelsHaveDefaultScope() {
        // 回落路径 GET /api/v1/models（data.items[]）无 routable_scope 字段：条目按缺省 both
        LedgerTestServer { req ->
            assertEquals("/api/v1/models", req.path)
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"items":[
                    {"provider":"kimi","model":"b1","display_name":"B1","max_context_size":200000}
                ]}}"""
            )
        }.use { server ->
            val list = Api.listModels(server.url, "t")
            assertEquals(1, list.size)
            assertEquals("both", list[0].routableScope)
        }
    }

    // ---- 会话列表 origin 解析 ----

    @Test
    fun listSessionsParsesOrigin() {
        LedgerTestServer { req ->
            assertTrue("列表路径应为 /api/v1/sessions，实际 ${req.path}", req.path.startsWith("/api/v1/sessions"))
            LedgerTestResponse(
                """{"code":0,"msg":"","data":{"items":[
                    {"id":"s1","title":"原生","updated_at":"2026-12-07T00:00:00Z","origin":"native"},
                    {"id":"s2","title":"桥建","updated_at":"2026-12-07T00:00:00Z","origin":"bridge"},
                    {"id":"s3","title":"旧桥","updated_at":"2026-12-07T00:00:00Z"}
                ]}}"""
            )
        }.use { server ->
            val sessions = Api.listSessions(server.url, "t")
            assertEquals(listOf("native", "bridge", ""), sessions.map { it.origin })
        }
    }

    // ---- origin → 过滤口径 ----

    @Test
    fun originMapsToScopeFilterWithUnknownPassThrough() {
        assertEquals("native", routableScopeFilterForOrigin("native"))
        assertEquals("native", routableScopeFilterForOrigin(" NATIVE ")) // 大小写/空白归一
        assertEquals("bridge", routableScopeFilterForOrigin("bridge"))
        assertEquals("", routableScopeFilterForOrigin("")) // 旧桥/官方服务端无字段
        assertEquals("", routableScopeFilterForOrigin("unknown-kind"))
    }

    // ---- 过滤逻辑 ----

    @Test
    fun nativeSessionHidesGatewayOnlyAliases() {
        // 事故场景：池内 gateway-only 的 auto:* 别名在原生会话不显示；both/native 保留
        val pool = listOf(
            item("both", "kimi-k2"),
            item("gateway", "auto:kimi"),
            item("native", "cli-only"),
            item("both", "legacy-nosource")
        )
        val visible = filterModelsForRoutableScope(pool, routableScopeFilterForOrigin("native"))
        assertEquals(listOf("kimi-k2", "cli-only", "legacy-nosource"), visible.map { it.model })
        assertTrue(visible.none { it.model == "auto:kimi" })
    }

    @Test
    fun bridgeSessionHidesNativeOnlyItems() {
        val pool = listOf(item("both", "kimi-k2"), item("gateway", "auto:kimi"), item("native", "cli-only"))
        val visible = filterModelsForRoutableScope(pool, routableScopeFilterForOrigin("bridge"))
        assertEquals(listOf("kimi-k2", "auto:kimi"), visible.map { it.model })
    }

    @Test
    fun unknownOriginKeepsEverything() {
        // origin 未知（旧桥/官方 kimi 服务端不下发）：一律不过滤，避免误伤
        val pool = listOf(item("gateway", "auto:kimi"), item("native", "cli-only"), item("both", "kimi-k2"))
        assertEquals(3, filterModelsForRoutableScope(pool, routableScopeFilterForOrigin("")).size)
        assertEquals(pool, filterModelsForRoutableScope(pool, ""))
    }

    @Test
    fun scopeFilterDoesNotTouchBackendFiltering() {
        // 两层过滤叠加顺序无关性：先 scope 后 backend 与先 backend 后 scope 结果一致
        val pool = listOf(
            Api.ModelItem("kimi", "k-both", "k-both", -1, "both"),
            Api.ModelItem("kimi", "k-gateway", "k-gateway", -1, "gateway"),
            Api.ModelItem("claude", "c-both", "c-both", -1, "both")
        )
        val a = filterModelsForBackend(filterModelsForRoutableScope(pool, "native"), "kimi")
        val b = filterModelsForBackend(pool, "kimi").filter { it.routableScope != "gateway" }
        assertEquals(a.map { it.model }, b.map { it.model })
        assertEquals(listOf("k-both"), a.map { it.model })
    }

    // ---- 警示文案 ----

    @Test
    fun scopeNoteOnlyForKnownOrigins() {
        assertTrue(scopeNote("native").isNotEmpty())
        assertTrue(scopeNote("bridge").isNotEmpty())
        assertEquals("", scopeNote(""))
    }

    // ---- 集成：池解析 → 会话 origin 过滤 ----

    @Test
    fun loadModelListThenOriginFilterHidesGatewayAlias() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    """{"code":0,"msg":"","data":{"revision":4,"default_model":"","policy_mode":"open","policy_version":1,"models":[
                        {"model_id":"kimi-k2","display_name":"K2","backend":"kimi","routable_scope":"both"},
                        {"model_id":"auto:kimi","display_name":"Auto Kimi","backend":"kimi","routable_scope":"gateway"}
                    ],"grants":[]}}"""
                )
                else -> throw AssertionError("非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            // 池清单保留全部条目（缓存/新建会话/设置默认值列表都用它，不按会话过滤）
            assertEquals(listOf("kimi-k2", "auto:kimi"), state.modelItems.map { it.model })
            val nativeVisible = filterModelsForRoutableScope(state.modelItems, routableScopeFilterForOrigin("native"))
            assertEquals(listOf("kimi-k2"), nativeVisible.map { it.model })
            // 兜底：原生会话历史选了 gateway 别名 → 自定义（当前值）+ 警示，不静默切换
            val custom = customModelFallback("auto:kimi", nativeVisible, "kimi", scopeNote("native"))
            assertTrue(custom != null && custom.model == "auto:kimi")
            assertTrue(custom!!.warning.contains("原生"))
            val bridgeVisible = filterModelsForRoutableScope(state.modelItems, routableScopeFilterForOrigin("bridge"))
            assertEquals(listOf("kimi-k2", "auto:kimi"), bridgeVisible.map { it.model })
        }
    }
}
