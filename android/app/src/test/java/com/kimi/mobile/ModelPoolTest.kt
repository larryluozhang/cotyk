package com.kimi.mobile

import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** 模型池契约回归：GET /api/v1/model-pool 解析、revision 缓存、
 *  发送 MODEL_NOT_ALLOWED/MODEL_DISABLED 错误码识别（错误路径） */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ModelPoolTest {

    private lateinit var server: MockWebServer

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        Api.ModelPoolCache.reset()
    }

    @After
    fun tearDown() {
        server.shutdown()
        Api.ModelPoolCache.reset()
    }

    private fun base() = server.url("/").toString().removeSuffix("/")

    private fun poolData(revision: String = "r1", defaultModel: String = "m-a"): JSONObject {
        val models = JSONArray()
            .put(JSONObject().put("model_id", "m-a").put("display_name", "模型A").put("cost_tier", "low"))
            .put(JSONObject().put("model_id", "m-b").put("display_name", ""))
        return JSONObject()
            .put("revision", revision)
            .put("realm_id", "family")
            .put("default_model", defaultModel)
            .put("models", models)
    }

    private fun grant(modelId: String, decision: String): JSONObject =
        JSONObject().put("model_id", modelId).put("decision", decision)

    private fun envelope(data: Any): MockResponse = MockResponse()
        .setResponseCode(200)
        .setHeader("Content-Type", "application/json")
        .setBody(JSONObject().put("code", 0).put("data", data).toString())

    @Test
    fun fetchModelPool_parsesRevisionDefaultAndModels() {
        server.enqueue(envelope(poolData()))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals("r1", pool.revision)
        assertEquals("m-a", pool.defaultModel)
        assertEquals(2, pool.models.size)
        assertEquals("m-a", pool.models[0].modelId)
        assertEquals("模型A", pool.models[0].displayName)
        assertEquals("low", pool.models[0].costTier)
        // backend 字段缺席（旧账本，model-pool-backend-field-01 前）→ 空串兼容
        assertEquals("", pool.models[0].backend)
        assertEquals("", pool.models[1].backend)
        // display_name 缺失回退 model_id
        assertEquals("m-b", pool.models[1].displayName)
    }

    @Test
    fun fetchModelPool_parsesBackendWhenPresent() {
        // 服务端已补 backend 字段（model-pool-backend-field-01）：解析就位（大小写归一为小写）
        val data = poolData().put(
            "models", JSONArray()
                .put(JSONObject().put("model_id", "m-a").put("display_name", "模型A")
                    .put("cost_tier", "low").put("backend", "Claude"))
                .put(JSONObject().put("model_id", "m-b").put("display_name", "模型B")
                    .put("backend", "kimi"))
                .put(JSONObject().put("model_id", "m-c").put("display_name", "模型C"))
        )
        server.enqueue(envelope(data))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals("claude", pool.models[0].backend)
        assertEquals("kimi", pool.models[1].backend)
        // 混合池：个别条目缺 backend 仍按空串保留
        assertEquals("", pool.models[2].backend)
    }

    @Test
    fun fetchModelPool_parsesRoutableScopeWhenPresent() {
        // 服务端已下发 routable_scope（model-pool-routable-scope-01）：解析就位（大小写归一为小写）
        val data = poolData().put(
            "models", JSONArray()
                .put(JSONObject().put("model_id", "m-gw").put("display_name", "网关别名")
                    .put("routable_scope", "Gateway"))
                .put(JSONObject().put("model_id", "m-na").put("display_name", "原生真名")
                    .put("routable_scope", "native"))
                .put(JSONObject().put("model_id", "m-both").put("display_name", "皆可")
                    .put("routable_scope", "BOTH"))
                .put(JSONObject().put("model_id", "m-legacy").put("display_name", "旧账本模型"))
        )
        server.enqueue(envelope(data))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals("gateway", pool.models[0].routableScope)
        assertEquals("native", pool.models[1].routableScope)
        assertEquals("both", pool.models[2].routableScope)
        // 字段缺席（旧服务端）→ 空串，选择器不做范围过滤
        assertEquals("", pool.models[3].routableScope)
    }

    @Test
    fun fetchModelPool_toModelItems_mapsToBridgeShape() {
        server.enqueue(envelope(poolData()))
        val items = Api.fetchModelPool(base(), "tok")!!.toModelItems()
        assertEquals(2, items.size)
        assertEquals("m-a", items[0].model)
        assertEquals("模型A", items[0].displayName)
        assertEquals("", items[0].provider)
    }

    @Test
    fun fetchModelPool_emptyPoolStillReturnsSnapshot() {
        val data = poolData().put("models", JSONArray())
        server.enqueue(envelope(data))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals(0, pool.models.size)
        assertEquals("r1", pool.revision)
    }

    @Test
    fun fetchModelPool_endpointMissing_returnsNullForFallback() {
        server.enqueue(MockResponse().setResponseCode(404).setBody("not found"))
        assertNull(Api.fetchModelPool(base(), "tok"))
    }

    @Test
    fun fetchModelPool_errorEnvelope_returnsNull() {
        server.enqueue(
            MockResponse().setResponseCode(200)
                .setBody(JSONObject().put("code", 40100).put("msg", "unauthorized").toString())
        )
        assertNull(Api.fetchModelPool(base(), "tok"))
    }

    @Test
    fun fetchModelPool_malformedBody_returnsNull() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("not-json"))
        assertNull(Api.fetchModelPool(base(), "tok"))
    }

    @Test
    fun poolCache_sameRevisionReportsUnchanged_differentRevisionRebuilds() {
        server.enqueue(envelope(poolData(revision = "r1")))
        val first = Api.fetchModelPool(base(), "tok")!!
        assertFalse(Api.ModelPoolCache.store(first))
        assertEquals("r1", Api.ModelPoolCache.lastRevision)

        // 同 revision：缓存比对返回 true（调用方跳过重建）
        server.enqueue(envelope(poolData(revision = "r1")))
        val same = Api.fetchModelPool(base(), "tok")!!
        assertTrue(Api.ModelPoolCache.store(same))

        // revision 变化（池被管理员改动）：false → 重建下拉
        server.enqueue(envelope(poolData(revision = "r2", defaultModel = "m-b")))
        val changed = Api.fetchModelPool(base(), "tok")!!
        assertFalse(Api.ModelPoolCache.store(changed))
        assertEquals("r2", Api.ModelPoolCache.lastRevision)
        assertEquals("m-b", Api.ModelPoolCache.lastPool!!.defaultModel)
    }

    // ---- policy_mode / policy_version / grants(decision) 解析（双格式信封已兼容） ----

    @Test
    fun fetchModelPool_parsesPolicyAndGrants() {
        val data = poolData()
            .put("policy_mode", "ALLOWLIST")
            .put("policy_version", "pv-7")
            .put("grants", JSONArray().put(grant("m-a", "ALLOW")).put(grant("m-b", "Deny")))
        server.enqueue(envelope(data))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals("allowlist", pool.policyMode)
        assertEquals("pv-7", pool.policyVersion)
        assertTrue(pool.isAllowlist())
        assertEquals(2, pool.grants.size)
        assertEquals("allow", pool.grants[0].decision)
        assertEquals(setOf("m-b"), pool.deniedModelIds())
    }

    @Test
    fun fetchModelPool_parsesGrantsWithModelKeyOnly() {
        // 账本 grants[] 真实形态：{realm_id, model_key, decision, enabled}，
        // 没有 model_id。只读 model_id 会把每行丢弃 → Deny 在选择器上失效。
        val data = poolData()
            .put("policy_mode", "ALLOWLIST")
            .put("grants", JSONArray()
                .put(JSONObject().put("model_key", "kimi:m-a")
                    .put("decision", "allow").put("enabled", true))
                .put(JSONObject().put("model_key", "kimi:m-b")
                    .put("decision", "deny").put("enabled", true)))
        server.enqueue(envelope(data))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals(setOf("m-a", "m-b"), pool.grants.map { it.modelId }.toSet())
        assertEquals(setOf("m-b"), pool.deniedModelIds())
    }

    @Test
    fun fetchModelPool_policyFieldsAbsent_defaultOpen() {
        server.enqueue(envelope(poolData()))
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals("", pool.policyMode)
        assertFalse(pool.isAllowlist())
        assertEquals("", pool.policyVersion)
        assertTrue(pool.grants.isEmpty())
    }

    @Test
    fun fetchModelPool_bareJson_parsesPolicyFields() {
        // 裸 JSON（无信封）双格式兼容：policy 字段同样就位
        server.enqueue(
            MockResponse().setResponseCode(200)
                .setHeader("Content-Type", "application/json")
                .setBody(poolData().put("policy_mode", "open").put("policy_version", "pv-1").toString())
        )
        val pool = Api.fetchModelPool(base(), "tok")!!
        assertEquals("open", pool.policyMode)
        assertEquals("pv-1", pool.policyVersion)
    }

    // ---- 三态选择器纯函数（客户端只做展示，服务端授权仍是权威） ----

    @Test
    fun poolToChoices_openMode_listsPoolWithCliDefaultFirst() {
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "m-a",
            models = listOf(
                Api.ModelPoolEntry("m-a", "模型A", "low"),
                Api.ModelPoolEntry("m-b", "模型B", "high")
            ),
            policyMode = "open"
        )
        val choices = Api.poolToChoices(pool, cliDefaultAvailable = true)
        assertEquals(listOf("", "m-a", "m-b"), choices.map { it.value })
        assertEquals(Api.MODEL_CLI_DEFAULT_LABEL, choices[0].label)
        assertEquals("模型A", choices[1].label)
    }

    @Test
    fun poolToChoices_openMode_kimiHostNoCliDefault() {
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = listOf(Api.ModelPoolEntry("m-a", "模型A", "low")),
            policyMode = ""
        )
        val choices = Api.poolToChoices(pool, cliDefaultAvailable = false)
        assertEquals(listOf("m-a"), choices.map { it.value })
    }

    @Test
    fun poolToChoices_allowlist_excludesDenied_showsCliDefaultWhenDefaultInList() {
        // 显式 Deny 不显示；默认解析（default_model）在白名单内 → 提供「跟随 CLI 默认」
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "m-c",
            models = listOf(
                Api.ModelPoolEntry("m-a", "模型A", "low"),
                Api.ModelPoolEntry("m-b", "模型B", "low"),
                Api.ModelPoolEntry("m-c", "模型C", "low")
            ),
            policyMode = "allowlist",
            grants = listOf(Api.ModelPoolGrant("m-b", "deny"))
        )
        val choices = Api.poolToChoices(pool, cliDefaultAvailable = true)
        assertEquals(listOf("", "m-a", "m-c"), choices.map { it.value })
    }

    @Test
    fun poolToChoices_allowlist_hidesCliDefaultWhenDefaultNotInList() {
        // 默认解析不在白名单内（default_model 不在 models / 被 deny）→ 不提供「跟随 CLI 默认」
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "m-z",
            models = listOf(
                Api.ModelPoolEntry("m-a", "模型A", "low"),
                Api.ModelPoolEntry("m-b", "模型B", "low")
            ),
            policyMode = "allowlist"
        )
        val choices = Api.poolToChoices(pool, cliDefaultAvailable = true)
        assertEquals(listOf("m-a", "m-b"), choices.map { it.value })
        assertFalse(choices.any { it.value == Api.MODEL_CLI_DEFAULT })
    }

    @Test
    fun poolToChoices_allowlistEmptyLocked_onlyEmptyWhenAllowlistZeroEnabled() {
        // ③ 锁定：仅 ALLOWLIST 零 enabled → 空列表（UI 据此禁用选择器）
        val locked = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = emptyList(),
            policyMode = "allowlist"
        )
        assertTrue(Api.poolToChoices(locked, cliDefaultAvailable = true).isEmpty())

        // OPEN 空池不锁：桥主机仍提供「跟随 CLI 默认」（UI 据此回落桥 /models 或可用态，不锁定）
        val openEmpty = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = emptyList(),
            policyMode = "open"
        )
        assertEquals(
            listOf(Api.MODEL_CLI_DEFAULT),
            Api.poolToChoices(openEmpty, cliDefaultAvailable = true).map { it.value }
        )
        // 官方 kimi 主机 OPEN 空池：无 CLI 默认路由可落 → 空（UI 维持锁定提示）
        assertTrue(Api.poolToChoices(openEmpty, cliDefaultAvailable = false).isEmpty())
    }

    // ---- 按主机后端过滤（2026-12-02 立项：kimi 主机不得显示 claude 池模型） ----

    private fun backendPool(): Api.ModelPool = Api.ModelPool(
        revision = "r1", defaultModel = "m-kimi",
        models = listOf(
            Api.ModelPoolEntry("m-kimi", "Kimi模型", "low", backend = "kimi"),
            Api.ModelPoolEntry("m-claude", "Claude模型", "low", backend = "claude"),
            Api.ModelPoolEntry("m-legacy", "旧账本模型", "low")  // backend 空 = 旧账本未下发
        ),
        policyMode = "open"
    )

    @Test
    fun forBackend_filtersOtherBackend_keepsSameAndUnmarked() {
        // 三分支一次锁定：同后端显示 / 异后端滤掉 / 空 backend 保留
        val filtered = backendPool().forBackend("kimi")
        assertEquals(listOf("m-kimi", "m-legacy"), filtered.models.map { it.modelId })
        // 原池不被改动（不可变 copy）
        assertEquals(3, backendPool().models.size)
    }

    @Test
    fun forBackend_emptyBackend_returnsPoolUnfiltered() {
        // 无桥后端（官方 kimi 主机/档案缺失）：不过滤，全量保留
        val pool = backendPool()
        assertEquals(pool.models.map { it.modelId }, pool.forBackend("").models.map { it.modelId })
    }

    @Test
    fun forBackend_allForeignFiltered_poolToChoicesEmptyForBridgeHost() {
        // 整池都是异后端：过滤后桥主机只剩「跟随 CLI 默认」可落
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = listOf(Api.ModelPoolEntry("m-claude", "Claude模型", "low", backend = "claude")),
            policyMode = "open"
        ).forBackend("kimi")
        assertTrue(pool.models.isEmpty())
        val choices = Api.poolToChoices(pool, cliDefaultAvailable = true)
        assertEquals(listOf(Api.MODEL_CLI_DEFAULT), choices.map { it.value })
    }

    // ---- routable_scope 过滤（model-pool-routable-scope-01：native 会话不得选网关别名） ----

    private fun scopePool(): Api.ModelPool = Api.ModelPool(
        revision = "r1", defaultModel = "m-both",
        models = listOf(
            Api.ModelPoolEntry("m-gw", "网关别名", "low", routableScope = "gateway"),
            Api.ModelPoolEntry("m-na", "原生真名", "low", routableScope = "native"),
            Api.ModelPoolEntry("m-both", "皆可模型", "low", routableScope = "both"),
            Api.ModelPoolEntry("m-legacy", "旧账本模型", "low")  // 旧服务端无字段 = 不过滤
        ),
        policyMode = "open"
    )

    @Test
    fun forSessionOrigin_native_dropsGatewayOnly_keepsNativeBothAndUnmarked() {
        val filtered = scopePool().forSessionOrigin("native")
        assertEquals(listOf("m-na", "m-both", "m-legacy"), filtered.models.map { it.modelId })
        // 原池不被改动（不可变 copy）
        assertEquals(4, scopePool().models.size)
    }

    @Test
    fun forSessionOrigin_nonNative_returnsPoolUnfiltered() {
        // bridge 会话 / 未知 origin / 新建会话（空串）：不过滤，网关别名照常可选
        for (origin in listOf("bridge", "")) {
            val pool = scopePool()
            assertEquals(
                pool.models.map { it.modelId },
                pool.forSessionOrigin(origin).models.map { it.modelId }
            )
        }
    }

    @Test
    fun forSessionOrigin_legacyPoolWithoutField_keepsAllEntries() {
        // 旧服务端响应无 routable_scope（全部空串）→ native 会话也不过滤，行为与现状一致
        val legacy = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = listOf(
                Api.ModelPoolEntry("m-a", "模型A", "low"),
                Api.ModelPoolEntry("m-b", "模型B", "low")
            ),
            policyMode = "open"
        )
        assertEquals(
            listOf("m-a", "m-b"),
            legacy.forSessionOrigin("native").models.map { it.modelId }
        )
    }

    @Test
    fun forSelector_native_filtersBackendAndGatewayTogether() {
        // 组合过滤：native 会话 + claude 主机 → 网关别名与异后端条目都不出现
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = listOf(
                Api.ModelPoolEntry("m-gw-kimi", "网关别名Kimi", "low", backend = "kimi", routableScope = "gateway"),
                Api.ModelPoolEntry("m-na-claude", "原生Claude", "low", backend = "claude", routableScope = "native"),
                Api.ModelPoolEntry("m-both-claude", "皆可Claude", "low", backend = "claude", routableScope = "both")
            ),
            policyMode = "open"
        )
        val filtered = pool.forSelector("native", "claude")
        assertEquals(listOf("m-na-claude", "m-both-claude"), filtered.models.map { it.modelId })
        // 非 native 会话不受 scope 影响（仅后端过滤）
        assertEquals(
            listOf("m-na-claude", "m-both-claude"),
            pool.forSelector("bridge", "claude").models.map { it.modelId }
        )
    }

    @Test
    fun forSessionOrigin_allGatewayEntries_poolToChoicesLeftWithCliDefault() {
        // 整池都是网关别名：native 会话选择器只剩「跟随 CLI 默认」可落（不锁死）
        val pool = Api.ModelPool(
            revision = "r1", defaultModel = "",
            models = listOf(
                Api.ModelPoolEntry("m-gw", "网关别名", "low", routableScope = "gateway")
            ),
            policyMode = "open"
        ).forSessionOrigin("native")
        assertTrue(pool.models.isEmpty())
        val choices = Api.poolToChoices(pool, cliDefaultAvailable = true)
        assertEquals(listOf(Api.MODEL_CLI_DEFAULT), choices.map { it.value })
    }

    @Test
    fun poolCache_policyVersionChangeTriggersRebuild() {
        // policy_version 变化（revision 未变）也必须重建选择器
        server.enqueue(envelope(poolData(revision = "r1").put("policy_version", "pv-1")))
        assertFalse(Api.ModelPoolCache.store(Api.fetchModelPool(base(), "tok")!!))

        server.enqueue(envelope(poolData(revision = "r1").put("policy_version", "pv-1")))
        assertTrue(Api.ModelPoolCache.store(Api.fetchModelPool(base(), "tok")!!))

        server.enqueue(envelope(poolData(revision = "r1").put("policy_version", "pv-2")))
        assertFalse(Api.ModelPoolCache.store(Api.fetchModelPool(base(), "tok")!!))
        assertEquals("pv-2", Api.ModelPoolCache.lastPolicyVersion)
    }

    @Test
    fun sendPrompt_modelNotAllowed_isRecognizedAsRejected() {
        val body = JSONObject()
            .put("code", MODEL_ERR_NOT_ALLOWED)
            .put("msg", "model 不在该 realm 可用集")
            .toString()
        server.enqueue(MockResponse().setResponseCode(200).setBody(body))
        try {
            Api.sendPrompt(base(), "tok", "s1", "hi", "m-x")
            throw AssertionError("must throw")
        } catch (e: ApiException) {
            assertEquals(MODEL_ERR_NOT_ALLOWED, e.errorCode)
            assertTrue(Api.isModelRejected(e))
        }
    }

    @Test
    fun sendPrompt_modelDisabledInHttpErrorBody_isRecognizedAsRejected() {
        val body = JSONObject()
            .put("detail", "model 已被禁用（MODEL_DISABLED）")
            .toString()
        server.enqueue(MockResponse().setResponseCode(409).setBody(body))
        try {
            Api.sendPrompt(base(), "tok", "s1", "hi", "m-x")
            throw AssertionError("must throw")
        } catch (e: ApiException) {
            assertEquals(MODEL_ERR_DISABLED, e.errorCode)
            assertTrue(Api.isModelRejected(e))
        }
    }

    @Test
    fun sendPrompt_otherError_isNotModelRejected() {
        server.enqueue(
            MockResponse().setResponseCode(200)
                .setBody(JSONObject().put("code", 40910).put("msg", "空历史不能 compact").toString())
        )
        try {
            Api.sendPrompt(base(), "tok", "s1", "hi", "m-x")
            throw AssertionError("must throw")
        } catch (e: ApiException) {
            assertEquals("", e.errorCode)
            assertFalse(Api.isModelRejected(e))
        }
    }
}
