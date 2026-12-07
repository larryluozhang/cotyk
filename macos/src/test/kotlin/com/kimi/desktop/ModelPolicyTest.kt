package com.kimi.desktop

import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.util.concurrent.atomic.AtomicInteger

/**
 * 模型池策略三态（与安卓同语义）：fetchModelPool 解析 policy_mode/policy_version/grants；
 * OPEN/未配置→池清单+「跟随 CLI 默认」首项、池空回落桥 /models、两路皆空 CLI 默认可用态；
 * ALLOWLIST→白名单+CLI Default（解析在池内时）；显式锁定（零 enabled）→禁用提示；
 * Deny 模型不显示；policy_version 参与 revision 缓存比对。
 *
 * 隔离：user.home 已被 gradle 重定向 build/test-home；Prefs.inboxUrlOverride 指向
 * LedgerTestServer，不触碰真实配置；桥回落地址用 AppState.profiles 内存注入（不落盘）。
 */
class ModelPolicyTest {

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
        LedgerAuth.explicitTokenProvider = { "" } // 隔离真实用户配置（inbox_token 优先会盖过注入 token）
        // 清掉 test-home 共享 config.properties 里的档案残留（其他测试类可能落盘），
        // 防 activeProfile 解析到外部地址造成真实网络访问
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    @After
    fun tearDown() {
        Prefs.inboxUrlOverride = oldInboxOverride
        LedgerAuth.ledgerBaseProvider = oldLedgerBase
        LedgerAuth.tokenProvider = oldToken
        LedgerAuth.explicitTokenProvider = oldExplicit
        // 清理本类落盘的桥档案：test-home config.properties 为全测试类共享，
        // 残留 active 档案会污染 CredentialGuardTest 等按空列表重置的用例
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    /** 注入桥主机档案：state.server()/token() 每次从 Prefs.activeProfile() 重解析（非内存 profiles），
     *  故档案须落盘 test-home 的 config.properties 并置为活动；token 留空（listModels 不鉴权校验） */
    private fun AppState.useBridgeProfile(bridgeUrl: String) {
        val profile = HostProfile(id = "p-test", name = "TestBridge", url = bridgeUrl, token = "", type = "claude")
        Prefs.upsertProfile(profile)
        Prefs.setActiveProfile(profile.id)
        profiles = listOf(profile)
    }

    private fun poolPayload(
        revision: Long,
        policyMode: String? = null,
        policyVersion: Long? = null,
        defaultModel: String = "",
        models: List<String> = emptyList(),
        grants: List<Triple<String, String, Boolean>> = emptyList()
    ): String {
        val policyFields = buildString {
            if (policyMode != null) append(""","policy_mode":"$policyMode"""")
            if (policyVersion != null) append(""","policy_version":$policyVersion""")
        }
        val modelItems = models.joinToString(",") { """{"model_id":"$it","display_name":"$it","cost_tier":"standard"}""" }
        val grantItems = grants.joinToString(",") { (key, decision, enabled) ->
            """{"realm_id":"default","model_key":"$key","decision":"$decision","enabled":$enabled,"granted_by":"t","updated_at":"2026-11-30T00:00:00Z"}"""
        }
        return """{"code":0,"msg":"","data":{"revision":$revision,"realm_id":"default","default_model":"$defaultModel","models":[$modelItems],"grants":[$grantItems]$policyFields}}"""
    }

    private fun bridgeModelsPayload(vararg ids: String): String {
        val items = ids.joinToString(",") { """{"provider":"p","model":"$it","display_name":"$it","max_context_size":1000}""" }
        return """{"code":0,"msg":"ok","data":{"items":[$items]}}"""
    }

    // ---- fetchModelPool 解析扩展 ----

    @Test
    fun fetchModelPoolParsesPolicyFields() {
        LedgerTestServer { req ->
            assertEquals("/api/v1/model-pool", req.path)
            LedgerTestResponse(
                poolPayload(
                    revision = 11, policyMode = "allowlist", policyVersion = 3, defaultModel = "m1",
                    models = listOf("m1", "m2"),
                    grants = listOf(Triple("codex:m1", "allow", true), Triple("codex:m2", "deny", false))
                )
            )
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals(11L, pool.revision)
            assertEquals("allowlist", pool.policyMode)
            assertEquals(3L, pool.policyVersion)
            assertEquals("m1", pool.defaultModel)
            assertEquals(listOf("m1", "m2"), pool.models.map { it.model })
            assertEquals(2, pool.grants.size)
            assertEquals(Api.ModelGrant("codex:m1", "allow", true), pool.grants[0])
            assertEquals(Api.ModelGrant("codex:m2", "deny", false), pool.grants[1])
        }
    }

    @Test
    fun fetchModelPoolToleratesLegacyPayloadWithoutPolicy() {
        LedgerTestServer {
            LedgerTestResponse("""{"code":0,"msg":"","data":{"revision":7,"default_model":"","models":[{"model_id":"m1","display_name":"M1"}]}}""")
        }.use { server ->
            val pool = Api.fetchModelPool(server.url)
            assertEquals("", pool.policyMode)
            assertEquals(0L, pool.policyVersion)
            assertTrue(pool.grants.isEmpty())
            assertEquals(ModelSelectorState.OPEN, modelSelectorState(pool)) // 未配置按 OPEN 处理
        }
    }

    // ---- 三态判定（纯函数） ----

    private fun pool(mode: String, grants: List<Api.ModelGrant> = emptyList()) =
        Api.ModelPool(revision = 1, defaultModel = "", models = emptyList(), policyMode = mode, policyVersion = 1, grants = grants)

    @Test
    fun selectorStateMatrix() {
        assertEquals(ModelSelectorState.OPEN, modelSelectorState(pool("")))
        assertEquals(ModelSelectorState.OPEN, modelSelectorState(pool("open")))
        assertEquals(ModelSelectorState.ALLOWLIST, modelSelectorState(pool("allowlist", listOf(Api.ModelGrant("codex:m1", "allow", true)))))
        // enabled 的 deny 行不等于白名单授权：仍零 enabled allow → 锁定
        assertEquals(ModelSelectorState.LOCKED, modelSelectorState(pool("allowlist", listOf(Api.ModelGrant("codex:m1", "deny", true)))))
        assertEquals(ModelSelectorState.LOCKED, modelSelectorState(pool("allowlist", listOf(Api.ModelGrant("codex:m1", "allow", false)))))
        assertEquals(ModelSelectorState.LOCKED, modelSelectorState(pool("allowlist")))
    }

    @Test
    fun deniedModelIdsStripsBackendPrefix() {
        val denied = deniedModelIds(
            listOf(
                Api.ModelGrant("codex:m1", "deny", true),
                Api.ModelGrant("kimi:m2", "allow", true),
                Api.ModelGrant("m3", "deny", false) // 无后端前缀也兼容
            )
        )
        assertEquals(setOf("m1", "m3"), denied)
    }

    // ---- loadModelList 三态与回落 ----

    @Test
    fun openPoolLoadsListAndHidesDenied() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    poolPayload(
                        revision = 5, policyMode = "open", policyVersion = 1,
                        models = listOf("m1", "m2", "m3"),
                        grants = listOf(Triple("codex:m2", "deny", true))
                    )
                )
                else -> throw AssertionError("OPEN 非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            assertEquals(listOf("m1", "m3"), state.modelItems.map { it.model }) // Deny 模型不显示
            assertFalse(state.modelPoolLocked)
            assertFalse(state.modelPoolEmpty)
            assertEquals("open", state.modelPoolPolicyMode)
            assertEquals(setOf("m2"), state.modelPoolDenied)
        }
    }

    @Test
    fun legacyPoolWithoutPolicyBehavesAsOpen() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    """{"code":0,"msg":"","data":{"revision":3,"default_model":"","models":[{"model_id":"m1","display_name":"M1"}]}}"""
                )
                else -> throw AssertionError("未配置非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            assertEquals(listOf("m1"), state.modelItems.map { it.model })
            assertFalse(state.modelPoolLocked)
            assertEquals("", state.modelPoolPolicyMode) // 未配置：UI 按 OPEN 呈现（CLI 默认首项照常）
        }
    }

    @Test
    fun openEmptyPoolFallsBackToBridgeModels() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(poolPayload(revision = 5, policyMode = "open", policyVersion = 1))
                "/api/v1/models" -> LedgerTestResponse(bridgeModelsPayload("b1", "b2"))
                else -> throw AssertionError("未知路径: ${req.path}")
            }
        }.use { server ->
            val state = AppState()
            Prefs.inboxUrlOverride = { server.url }
            LedgerAuth.ledgerBaseProvider = { server.url }
            state.useBridgeProfile(server.url)
            loadModelList(state, force = true)
            assertEquals(listOf("b1", "b2"), state.modelItems.map { it.model })
            assertTrue(state.modelPoolEmpty) // 池空事实保留（UI 提示用），但清单已由桥回落填充
            assertFalse(state.modelPoolLocked)
        }
    }

    @Test
    fun openBothPathsEmptyKeepsCliDefaultUsable() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(poolPayload(revision = 5, policyMode = "open", policyVersion = 1))
                "/api/v1/models" -> LedgerTestResponse(bridgeModelsPayload())
                else -> throw AssertionError("未知路径: ${req.path}")
            }
        }.use { server ->
            val state = AppState()
            Prefs.inboxUrlOverride = { server.url }
            LedgerAuth.ledgerBaseProvider = { server.url }
            state.useBridgeProfile(server.url)
            loadModelList(state, force = true)
            assertTrue(state.modelItems.isEmpty())
            assertTrue(state.modelPoolEmpty)
            assertFalse(state.modelPoolLocked) // 两路皆空不锁定：CLI 默认可用态
        }
    }

    @Test
    fun allowlistLoadsWhitelistWithoutFallback() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    poolPayload(
                        revision = 9, policyMode = "allowlist", policyVersion = 2, defaultModel = "w1",
                        models = listOf("w1", "w2"),
                        grants = listOf(Triple("codex:w1", "allow", true), Triple("codex:w2", "allow", true))
                    )
                )
                else -> throw AssertionError("ALLOWLIST 非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            assertEquals(listOf("w1", "w2"), state.modelItems.map { it.model })
            assertFalse(state.modelPoolLocked)
            assertEquals("allowlist", state.modelPoolPolicyMode)
            assertEquals(2L, state.modelPoolPolicyVersion)
        }
    }

    @Test
    fun allowlistZeroEnabledLocksSelector() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    poolPayload(
                        revision = 9, policyMode = "allowlist", policyVersion = 4,
                        grants = listOf(Triple("codex:w1", "allow", false))
                    )
                )
                else -> throw AssertionError("显式锁定不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            assertTrue(state.modelPoolLocked)
            assertTrue(state.modelItems.isEmpty())
            assertTrue(state.modelPoolEmpty)
        }
    }

    @Test
    fun policyVersionBumpRefreshesDespiteSameRevision() = runBlocking {
        val poolCalls = AtomicInteger(0)
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> {
                    val call = poolCalls.incrementAndGet()
                    // 同 revision，仅 policy_version 递增（策略切换不动池 revision）
                    LedgerTestResponse(
                        poolPayload(
                            revision = 5, policyMode = "open", policyVersion = call.toLong(),
                            models = listOf("m$call")
                        )
                    )
                }
                else -> throw AssertionError("非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            // 预置过期 TTL 缓存：走主源路径，隔离 TTL 快路径干扰
            state.modelItemsCache[state.activeProfileId] =
                listOf(Api.ModelItem("", "stale", "stale", -1)) to (System.currentTimeMillis() - 11 * 60 * 1000L)
            loadModelList(state)
            assertEquals(listOf("m1"), state.modelItems.map { it.model })
            // 刷回过期：第一次成功加载已把缓存 TTL 续新，不刷回第二次会走 TTL 快路径（零网络）
            state.modelItemsCache[state.activeProfileId] =
                state.modelItems.toList() to (System.currentTimeMillis() - 11 * 60 * 1000L)
            loadModelList(state) // policy_version 变了 → 必须重新采用新清单
            assertEquals(2, poolCalls.get())
            assertEquals(listOf("m2"), state.modelItems.map { it.model })
            // revision+policy_version 都未变 → 复用缓存不重建
            state.modelItemsCache[state.activeProfileId] =
                state.modelItems.toList() to (System.currentTimeMillis() - 11 * 60 * 1000L)
            loadModelList(state)
            assertEquals(3, poolCalls.get())
            assertEquals(listOf("m3"), state.modelItems.map { it.model })
        }
    }

    @Test
    fun forceRefreshBypassesRevisionMatch() = runBlocking {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/model-pool" -> LedgerTestResponse(
                    poolPayload(revision = 5, policyMode = "open", policyVersion = 1, models = listOf("m1"))
                )
                else -> throw AssertionError("非空池不应回落桥: ${req.path}")
            }
        }.use { ledger ->
            val state = AppState()
            Prefs.inboxUrlOverride = { ledger.url }
            LedgerAuth.ledgerBaseProvider = { ledger.url }
            loadModelList(state, force = true)
            // 缓存新鲜 + revision 未变：force=false 走 TTL 快路径（零网络），force=true 仍刷新
            loadModelList(state, force = false)
            assertEquals(1, ledger.requests.count { it.path == "/api/v1/model-pool" })
            loadModelList(state, force = true)
            assertEquals(2, ledger.requests.count { it.path == "/api/v1/model-pool" })
            assertEquals(listOf("m1"), state.modelItems.map { it.model })
        }
    }
}
