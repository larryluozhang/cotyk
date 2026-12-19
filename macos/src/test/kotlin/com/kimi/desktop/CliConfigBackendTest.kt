package com.kimi.desktop

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import java.io.File

/**
 * CLI 配置面板 UX 根治（owner 2026-12-01）：
 * - backend 只读自动跟随：从主机档案 route/name 解析（host:backend），无冒号按 type 兜底；
 * - model 下拉选项=桥 /api/v1/models 清单，当前值不在清单时出「自定义」项+警告；
 * - provider 下拉与清单 provider 字段去重 ∪ 已知 provider 联动，model 不属于所选 provider 时警告；
 * - proxy 档案经账本 bridge-proxy 拉模型清单（复用 Api.listModelsForProfile）。
 *
 * 隔离：user.home 已被 gradle 重定向 build/test-home；proxy 用例经 Prefs.inboxUrlOverride
 * 指向 LedgerTestServer，Keychain 注入内存后端防触真实钥匙串，tearDown 全量还原并清共享配置。
 */
class CliConfigBackendTest {

    private var oldInboxOverride: (() -> String)? = null
    private var oldKeychainBackend: Keychain.Backend? = null

    @Before
    fun setUp() {
        oldInboxOverride = Prefs.inboxUrlOverride
        oldKeychainBackend = Keychain.backend
        Api.modelsPath = "/api/v1/models"
        Keychain.backend = object : Keychain.Backend {
            private val store = mutableMapOf<String, String>()
            override fun get(account: String): String? = store[account]
            override fun set(account: String, value: String): Boolean { store[account] = value; return true }
            override fun delete(account: String) { store.remove(account) }
        }
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    @After
    fun tearDown() {
        Prefs.inboxUrlOverride = oldInboxOverride
        Keychain.backend = oldKeychainBackend
        Api.modelsPath = "/api/v1/models"
        File(System.getProperty("user.home"), ".cotyk/config.properties").delete()
    }

    private fun profile(name: String, route: String = "", type: String = "kimi", url: String = "http://127.0.0.1:9") =
        HostProfile(id = "p", name = name, url = url, token = "", type = type, route = route)

    // ---- backend 解析：命名即后端 ----

    @Test
    fun `backend parsed from name after colon`() {
        assertEquals("codex", FederationApi.resolveBackend(profile(name = "mac:codex", type = "codex")))
        assertEquals("claude", FederationApi.resolveBackend(profile(name = "x1:claude", type = "claude")))
        assertEquals("kimi", FederationApi.resolveBackend(profile(name = "x1:kimi", type = "kimi")))
    }

    @Test
    fun `route takes precedence over name`() {
        // proxy 档案命名可能是展示别名，身份键 route 才是后端真源
        assertEquals("claude", FederationApi.resolveBackend(profile(name = "我的 X1", route = "x1:claude", type = "kimi")))
    }

    @Test
    fun `name without colon falls back to type`() {
        assertEquals("claude", FederationApi.resolveBackend(profile(name = "MacBook", type = "claude")))
        assertEquals("kimi", FederationApi.resolveBackend(profile(name = "X1", type = "kimi")))
    }

    @Test
    fun `unknown backend segment falls back to type then codex`() {
        assertEquals("codex", FederationApi.resolveBackend(profile(name = "mac:official", type = "codex")))
        assertEquals("codex", FederationApi.resolveBackend(profile(name = "MacBook", type = "official")))
        assertEquals("codex", FederationApi.resolveBackend(null))
    }

    // ---- 切主机联动：backend 重解析 + 重载该后端 cli-config ----

    @Test
    fun `switching host reparses backend and reloads that backend cli config`() {
        var cliConfigCalls = 0
        val requestedModels = mutableListOf<String>()
        LedgerTestServer { req ->
            when {
                req.path == "/api/v1/cli-config" -> {
                    cliConfigCalls++
                    // 第 1 次=mac:codex，第 2 次=x1:kimi（query 不进 test server 的 path，用次序佐证重载）
                    LedgerTestResponse(
                        """{"code":0,"msg":"ok","data":{"backend":"b$cliConfigCalls","config":{"model":"m1","model_provider":"p","sandbox_mode":"workspace-write","approval_policy":"never","model_context_window":"272000"}}}"""
                    )
                }
                req.path == "/models-mac" || req.path == "/models-x1" -> {
                    requestedModels.add(req.path)
                    LedgerTestResponse("""{"code":0,"msg":"ok","data":{"items":[{"provider":"openai","model":"m1","display_name":"M1","max_context_size":1000}]}}""")
                }
                req.path == "/api/v1/config" ->
                    LedgerTestResponse("""{"code":0,"msg":"ok","data":{"restart_pending":false}}""")
                else -> LedgerTestResponse("""{"code":0,"msg":"ok","data":{}}""")
            }
        }.use { server ->
            val mac = HostProfile("a", "mac:codex", server.url, "", type = "codex")
            val x1 = HostProfile("b", "x1:kimi", server.url, "", type = "kimi")

            // 模拟面板 LaunchedEffect(profile?.id)：切主机 → 重解析 backend → 重载 cli-config 与模型清单
            Api.modelsPath = "/models-mac"
            val macBackend = FederationApi.resolveBackend(mac)
            val macConfig = FederationApi.loadCliConfig(mac, macBackend)
            Api.listModelsForProfile(mac)

            Api.modelsPath = "/models-x1"
            val x1Backend = FederationApi.resolveBackend(x1)
            val x1Config = FederationApi.loadCliConfig(x1, x1Backend)
            Api.listModelsForProfile(x1)

            assertEquals("codex", macBackend)
            assertEquals("kimi", x1Backend)
            assertEquals(2, cliConfigCalls)
            assertEquals("b1", macConfig.backend)
            assertEquals("b2", x1Config.backend)
            assertEquals(listOf("/models-mac", "/models-x1"), requestedModels)
            // 切主机草稿防回退：codex 专有键不得残留进 kimi 的 values（load() 内 drafts.clear() 后
            //  仅按 kimi 可见字段重建，数据层等价于草稿不残留上一后端字段）
            assertEquals(setOf("model", "model_provider"), x1Config.values.keys)
            for (codexOnly in listOf("sandbox_mode", "approval_policy", "model_context_window")) {
                assertTrue("切到 kimi 后不得残留 $codexOnly", codexOnly !in x1Config.values)
                assertTrue("切到 kimi 后 $codexOnly 应脱敏进 nested", codexOnly in x1Config.nested)
            }
        }
    }

    // ---- model 下拉：清单渲染 / 自定义值警告分支 ----

    @Test
    fun `model options are listed models without custom entry when current is listed`() {
        val models = listOf(
            Api.ModelItem("openai", "gpt-5-codex", "GPT-5 Codex", 400000),
            Api.ModelItem("openai", "gpt-5", "GPT-5", 272000)
        )
        val (options, custom) = FederationApi.modelOptions(models, "gpt-5")
        assertEquals(listOf("gpt-5-codex", "gpt-5"), options)
        assertNull(custom)
        assertNull(FederationApi.modelWarning(models, "gpt-5"))
    }

    @Test
    fun `current value outside list becomes custom entry with warning`() {
        val models = listOf(Api.ModelItem("openai", "gpt-5", "GPT-5", 272000))
        val (options, custom) = FederationApi.modelOptions(models, "gpt-99-turbo")
        assertEquals("gpt-99-turbo", options.first())
        assertTrue(options.contains("gpt-5"))
        assertEquals("gpt-99-turbo", custom)
        assertEquals("该值不在可用清单，保存后 CLI 可能无法识别", FederationApi.modelWarning(models, "gpt-99-turbo"))
    }

    @Test
    fun `empty current value yields plain listed options and no warning`() {
        val models = listOf(Api.ModelItem("openai", "gpt-5", "GPT-5", 272000))
        val (options, custom) = FederationApi.modelOptions(models, "")
        assertEquals(listOf("gpt-5"), options)
        assertNull(custom)
        assertNull(FederationApi.modelWarning(models, ""))
    }

    // ---- provider 联动：选项去重 ∪ 已知 provider；model/provider 不匹配警告 ----

    @Test
    fun `provider options union of listed and known providers`() {
        val models = listOf(
            Api.ModelItem("openai", "gpt-5", "GPT-5", 272000),
            Api.ModelItem("openai", "gpt-5-codex", "GPT-5 Codex", 400000),
            Api.ModelItem("azure", "gpt-5-az", "GPT-5 Azure", 272000)
        )
        assertEquals(listOf("openai", "azure"), FederationApi.providerOptions("codex", models, "openai"))
        // 清单无 provider 字段时仍有该后端已知 provider 可选
        assertEquals(listOf("anthropic"), FederationApi.providerOptions("claude", emptyList(), "anthropic"))
        // 当前自定义 provider 前置保留，不静默吞值
        assertEquals(listOf("my-proxy", "kimi"), FederationApi.providerOptions("kimi", emptyList(), "my-proxy"))
    }

    @Test
    fun `model not owned by selected provider warns`() {
        val models = listOf(
            Api.ModelItem("openai", "gpt-5", "GPT-5", 272000),
            Api.ModelItem("anthropic", "claude-sonnet", "Sonnet", 200000)
        )
        val warning = FederationApi.providerMismatchWarning(models, "gpt-5", "anthropic")
        assertTrue(warning != null && warning.contains("gpt-5") && warning.contains("anthropic"))
        assertNull(FederationApi.providerMismatchWarning(models, "gpt-5", "openai"))
        // 清单不含该模型（自定义值）时无法判定归属，不误报
        assertNull(FederationApi.providerMismatchWarning(models, "gpt-99-turbo", "anthropic"))
        assertNull(FederationApi.providerMismatchWarning(models, "gpt-5", ""))
    }

    // ---- B3：字段表按后端分派 + 空清单不假警告 + 越界本地拒写（owner 2026-12-14）----

    @Test
    fun `editable fields differ per backend - codex full kimi claude trimmed`() {
        val codex = FederationApi.editableFieldsFor("codex")
        val kimi = FederationApi.editableFieldsFor("kimi")
        val claude = FederationApi.editableFieldsFor("claude")

        assertEquals(
            listOf("model", "model_provider", "sandbox_mode", "approval_policy", "model_context_window"), codex
        )
        assertEquals(listOf("model", "model_provider"), kimi)
        assertEquals(listOf("model", "model_provider"), claude)
        // codex 专有键不得出现在 kimi/claude 可编辑集
        for (codexOnly in listOf("sandbox_mode", "approval_policy", "model_context_window")) {
            assertTrue("kimi 不应含 $codexOnly", codexOnly !in kimi)
            assertTrue("claude 不应含 $codexOnly", codexOnly !in claude)
        }
    }

    @Test
    fun `codex field set unchanged - regression anchor for B3`() {
        // B3 契约：codex 可编辑字段与改动前完全一致，防回归
        assertEquals(FederationApi.codexEditableFields(),
            listOf("model", "model_provider", "sandbox_mode", "approval_policy", "model_context_window"))
        // visible == editable（codex 无只读字段）
        assertEquals(FederationApi.visibleFieldsFor("codex"), FederationApi.editableFieldsFor("codex"))
    }

    @Test
    fun `claude provider is read-only but model stays editable`() {
        assertEquals(listOf("model_provider"), FederationApi.readOnlyFieldsFor("claude"))
        assertTrue(FederationApi.readOnlyFieldsFor("codex").isEmpty())
        assertTrue(FederationApi.readOnlyFieldsFor("kimi").isEmpty())
        // claude 可编辑（model）+ 只读（model_provider）均为可见字段
        assertEquals(listOf("model", "model_provider"), FederationApi.visibleFieldsFor("claude"))
    }

    @Test
    fun `load cli config only surfaces backend-scoped fields into values`() {
        LedgerTestServer { req ->
            when (req.path) {
                "/api/v1/cli-config" -> LedgerTestResponse(
                    """{"code":0,"msg":"ok","data":{"backend":"kimi","config":{
                        "model":"auto:kimi","model_provider":"kimi",
                        "sandbox_mode":"workspace-write","approval_policy":"never","model_context_window":"272000"}}}"""
                )
                "/api/v1/config" -> LedgerTestResponse("""{"code":0,"msg":"ok","data":{"restart_pending":false}}""")
                else -> LedgerTestResponse("""{"code":0,"msg":"ok","data":{}}""")
            }
        }.use { server ->
            val kimi = HostProfile("p", "mac:kimi", server.url, "", type = "kimi")
            val cfg = FederationApi.loadCliConfig(kimi, "kimi")
            // values 只含 kimi 可见字段；codex 专有键进 nested（脱敏只读）
            assertEquals(setOf("model", "model_provider"), cfg.values.keys)
            assertEquals("auto:kimi", cfg.values["model"])
            assertTrue("sandbox_mode" in cfg.nested)
            assertTrue("approval_policy" in cfg.nested)
            assertTrue("model_context_window" in cfg.nested)
        }
    }

    @Test
    fun `save rejects out-of-scope codex field for kimi locally without request`() {
        LedgerTestServer { req ->
            // 越界字段本地拒绝，不应发请求；到达即为失败
            error("kimi 保存 codex 专有字段不应发请求，实际 ${req.path}")
        }.use { server ->
            val kimi = HostProfile("p", "mac:kimi", server.url, "", type = "kimi")
            try {
                FederationApi.saveCliConfig(kimi, "kimi", mapOf("sandbox_mode" to "workspace-write"))
                fail("应本地拒绝越界字段")
            } catch (e: IllegalArgumentException) {
                assertTrue(e.message!!.contains("sandbox_mode"))
            }
        }
    }

    @Test
    fun `kimi save allows only model and provider`() {
        var calls = 0
        LedgerTestServer { req ->
            if (req.path == "/api/v1/config") LedgerTestResponse("""{"code":0,"msg":"ok","data":{"restart_pending":false}}""")
            else { calls++; LedgerTestResponse("""{"code":0,"msg":"ok","data":{"backend":"kimi","config":{"model":"auto:kimi","model_provider":"kimi"}}}""") }
        }.use { server ->
            val kimi = HostProfile("p", "mac:kimi", server.url, "", type = "kimi")
            FederationApi.saveCliConfig(kimi, "kimi", mapOf("model" to "auto:kimi"))
            // saveCliConfig = PATCH /cli-config + 内部 loadCliConfig 的 GET /cli-config（=2）；/config 读不计
            assertEquals(2, calls)
        }
    }

    @Test
    fun `empty model list does not produce custom warning`() {
        // 清单空（拉取失败/后端无清单）：不把当前 codex 值当「不在可用清单」假警告
        val (options, custom) = FederationApi.modelOptions(emptyList(), "auto:codex")
        assertEquals(listOf("auto:codex"), options)
        assertNull(custom)
        assertNull(FederationApi.modelWarning(emptyList(), "auto:codex"))
    }

    // ---- proxy 档案：模型清单经账本 bridge-proxy 拉取 ----

    @Test
    fun `proxy profile fetches models through ledger bridge proxy`() {
        LedgerTestServer { req ->
            assertTrue("应走 bridge-proxy，实际 ${req.path}", req.path.startsWith(LedgerProxy.PROXY_PREFIX))
            assertTrue("桥内路径应为 /api/v1/models，实际 ${req.path}", req.path.endsWith("/api/v1/models"))
            assertTrue("路由段应保留 host:backend，实际 ${req.path}",
                req.path.contains("mac:codex") || req.path.contains("mac%3Acodex"))
            LedgerTestResponse("""{"code":0,"msg":"ok","data":{"items":[{"provider":"openai","model":"gpt-5-codex","display_name":"GPT-5 Codex","max_context_size":400000}]}}""")
        }.use { server ->
            Prefs.inboxUrlOverride = { server.url }
            val proxy = HostProfile("p", "mac:codex", "", "", route = "mac:codex")
            val models = Api.listModelsForProfile(proxy)
            assertEquals(listOf("gpt-5-codex"), models.map { it.model })
            assertEquals("openai", models.first().provider)
        }
    }
}
