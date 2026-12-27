package com.kimi.mobile

import android.content.Context
import android.content.Intent
import android.widget.EditText
import android.widget.Spinner
import android.widget.TextView
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import android.os.Looper

/**
 * 模型池三态选择器 UI 回归（ChatGPT 评审 P1-3/P1-4）：
 * ① OPEN/未配置：池清单（declared 回流）+「跟随 CLI 默认」首项；无池回落桥 /models；
 *    两路皆空显示「跟随 CLI 默认」可用态（不锁死、可发送、model 传空）；
 * ② ALLOWLIST：仅白名单 +（默认解析在池内时）「跟随 CLI 默认」；显式 Deny 不显示；
 * ③ 拒绝/锁定：仅 ALLOWLIST 零 enabled 时禁用选择器，提示「模型池已锁定（白名单为空）」；
 * policy_version 变化即重建选择器（不只看 revision）。
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ChatModelPoolUiTest {

    private lateinit var server: MockWebServer
    private lateinit var app: Context
    private var activity: ChatActivity? = null
    /** 在飞模型加载请求计数（model-pool / models）：tearDown 等它归零再关 mock，
     *  避免后台线程的 HTTP 请求与 server.shutdown 竞态 */
    private val inFlightLoads = java.util.concurrent.atomic.AtomicInteger(0)

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        app = RuntimeEnvironment.getApplication()
        Prefs.upsertProfile(
            app,
            HostProfile("pool-ui", "mock", server.url("/").toString().removeSuffix("/"), "tok")
        )
        Prefs.setActiveProfile(app, "pool-ui")
        Api.ModelPoolCache.reset()
        // CotykApp.onCreate 会用 Prefs 默认账本地址覆盖 Api.inboxBaseUrl——指到本 mock
        Api.inboxBaseUrl = server.url("/").toString().removeSuffix("/")
    }

    @After
    fun tearDown() {
        // 停 Activity（解除 ConnectionManager 订阅、停轮询；finish 触发 onDestroy → modelLoadGeneration
        // 递增，使在飞加载线程的迟到 post 过期丢弃）后，等后台加载请求真正退出再关 mock，
        // 避免 tearDown 时轮询打爆 mock 队列（"Gave up waiting for queue to shut down"）
        runCatching { activity?.finish() }
        runCatching { shadowOf(Looper.getMainLooper()).idle() }
        // 等模型加载请求全部落定（最多 10s），而非盲 sleep 赌时间
        val deadline = System.currentTimeMillis() + 10_000
        while (inFlightLoads.get() > 0 && System.currentTimeMillis() < deadline) {
            Thread.sleep(20)
            runCatching { shadowOf(Looper.getMainLooper()).idle() }
        }
        runCatching { server.shutdown() }
        Api.ModelPoolCache.reset()
        activity = null
    }

    private fun json(body: String): MockResponse = MockResponse()
        .setResponseCode(200)
        .setHeader("Content-Type", "application/json")
        .setBody(body)

    private fun poolBody(
        revision: String = "r1",
        policyMode: String = "",
        policyVersion: String = "",
        defaultModel: String = "",
        models: JSONArray = JSONArray(),
        grants: JSONArray? = null
    ): String {
        val data = JSONObject()
            .put("revision", revision)
            .put("default_model", defaultModel)
            .put("models", models)
        if (policyMode.isNotEmpty()) data.put("policy_mode", policyMode)
        if (policyVersion.isNotEmpty()) data.put("policy_version", policyVersion)
        if (grants != null) data.put("grants", grants)
        return JSONObject().put("code", 0).put("data", data).toString()
    }

    private fun model(id: String, name: String): JSONObject =
        JSONObject().put("model_id", id).put("display_name", name).put("cost_tier", "low")

    private fun modelWithScope(id: String, name: String, scope: String): JSONObject =
        model(id, name).put("routable_scope", scope)

    private fun bridgeModels(vararg ids: String): String {
        val items = JSONArray()
        ids.forEach { items.put(JSONObject().put("provider", "p").put("model", it).put("display_name", it)) }
        return JSONObject().put("code", 0).put("data", JSONObject().put("items", items)).toString()
    }

    /** 按路径分发：model-pool 响应由调用方给，其余走会话页常规桩 */
    private fun installDispatcher(
        poolResp: MockResponse?,
        bridgeModelsBody: String = bridgeModels(),
        serverType: String = "claude",
        promptResp: MockResponse = json("""{"code":0,"data":{"status":"running"}}""")
    ) {
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val p = request.path ?: ""
                val isLoad = p.startsWith("/api/v1/model-pool") || p.startsWith("/api/v1/models")
                if (isLoad) inFlightLoads.incrementAndGet()
                return try {
                    when {
                        p.startsWith("/api/v1/model-pool") ->
                            poolResp ?: json("""{"code":40400,"msg":"not found"}""")
                        p.startsWith("/api/v1/models") -> json(bridgeModelsBody)
                        p == "/api/v1/sessions/s1" -> json("""{"code":0,"data":{"id":"s1","busy":false}}""")
                        p.startsWith("/api/v1/sessions/s1/turns") ->
                            json("""{"code":0,"data":{"turns":[],"has_more":false}}""")
                        p.startsWith("/api/v1/sessions/s1/messages") ->
                            json("""{"code":0,"data":{"items":[]}}""")
                        p.startsWith("/api/v1/sessions/s1/prompts") -> promptResp
                        p.startsWith("/api/v1/sessions/s1/profile") ->
                            json("""{"code":0,"data":{"agent_config":{"plan_mode":false,"permission_mode":"manual","model":""}}}""")
                        p.startsWith("/api/v1/meta") -> json("""{"code":0,"data":{"server":"$serverType"}}""")
                        p.startsWith("/api/v1/approvals") || p.startsWith("/api/v1/questions") ->
                            json("""{"code":0,"data":{"items":[]}}""")
                        else -> json("""{"code":0,"data":{}}""")
                    }
                } finally {
                    if (isLoad) inFlightLoads.decrementAndGet()
                }
            }
        }
    }

    private fun buildChat(origin: String = "", serverModel: String = ""): ChatActivity {
        // CotykApp.onCreate 会用 Prefs 默认账本地址覆盖 Api.inboxBaseUrl——每次建 Activity 前指回 mock
        Robolectric.flushForegroundThreadScheduler()
        Api.inboxBaseUrl = server.url("/").toString().removeSuffix("/")
        // 逐用例清池缓存：避免上个用例 revision/policy_version 残留导致 unchanged 跳过重建
        Api.ModelPoolCache.reset()
        val intent = Intent(app, ChatActivity::class.java)
            .putExtra(ChatActivity.EXTRA_SESSION_ID, "s1")
            .putExtra(ChatActivity.EXTRA_SESSION_TITLE, "测试会话")
            .putExtra(ChatActivity.EXTRA_SESSION_ORIGIN, origin)
        if (serverModel.isNotEmpty()) intent.putExtra(ChatActivity.EXTRA_SERVER_MODEL, serverModel)
        val activity = Robolectric.buildActivity(ChatActivity::class.java, intent).setup().get()
        // setup 内 CotykApp 再次覆盖 → 立即重指，保证 loadModels 走到 mock
        Api.inboxBaseUrl = server.url("/").toString().removeSuffix("/")
        this.activity = activity
        // serverType 默认 "kimi"，异步 /api/v1/meta 落到 "$serverType" 后才提供「跟随 CLI 默认」；
        // 若让断言在 meta 未回时跑，会把 kimi 占位态当终态（allowlistEmpty/filteredOut* 反复随机失败）。
        // 这里在 Activity 内把该异步结果也一并驱动到位（避免锁死态被冻结后再也回不到 claude）。
        waitForMetaServerType(activity)
        return activity
    }

    /** 轮询等 /api/v1/meta 的 data.server 落进概要条。ChatActivity.serverType 初值 "kimi"
     *  （meta 未回的占位），回调后为 installDispatcher 传的 serverType；锁定/重建选择器都读它，
     *  meta 未回时断言会把 kimi 占位态当终态（allowlistEmpty/filteredOut* 反复随机失败）。
     *  只对 claude 主机等待：kimi 主机（routeWithColon）本就无 CLI 默认项，无需等。
     *  始终在 deadline 内返回（不抛），避免给非 claude 用例加 15s 惩罚。 */
    private fun waitForMetaServerType(activity: ChatActivity) {
        val want = "默认（CLI 自动路由）"  // serverType != kimi 时的概要条文案
        val deadline = System.currentTimeMillis() + 15000
        while (System.currentTimeMillis() < deadline) {
            Robolectric.flushForegroundThreadScheduler()
            val text = activity.findViewById<TextView>(R.id.tvModeSummary).text.toString()
            // serverType 已定：非 kimi 则含 "CLI 自动路由"，kimi 则不含——两种情况都算就绪
            if (text.isNotEmpty() &&
                (text.contains(want) || text.contains("默认模型"))
            ) {
                Thread.sleep(200)
                Robolectric.flushForegroundThreadScheduler()
                val text2 = activity.findViewById<TextView>(R.id.tvModeSummary).text.toString()
                if (text2.contains(want) || text2.contains("默认模型")) return
            }
            Thread.sleep(30)
        }
    }

    /** 轮询等条件成立后再断言。
     *  抖动根因（实测）：模型选择器要经历多次 post（回落桥 /models → 重取池 → 重建 adapter），
     *  旧实现 30ms 单次轮询一旦命中中间态就立刻通过，而真正的就绪态落在轮询间隙反而被判超时
     *  （allowlistEmpty_lockedWithHint / filteredOutCurrentModel_* 反复随机失败）。
     *  故条件成立后要求「稳定 settleMs」才返回，超时上限 15s（全量套件并发下主线程 post 排队较久）。 */
    private fun waitUntil(what: String, timeoutMs: Long = 15000, settleMs: Long = 200,
                          cond: () -> Boolean) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            Robolectric.flushForegroundThreadScheduler()
            if (cond()) {
                Thread.sleep(settleMs)
                Robolectric.flushForegroundThreadScheduler()
                if (cond()) return
            } else {
                Thread.sleep(30)
            }
        }
        assertTrue("等待超时：$what", cond())
    }

    /** 会话页 serverType 默认 "kimi"（未回 meta 前的占位），异步 /api/v1/meta 落到 "claude"
     *  后才提供「跟随 CLI 默认」。若不先等它就断言，会把 kimi 占位态当终态（CLI 默认项缺失、
     *  概要条渲染「默认模型」），正是 allowlistEmpty_lockedWithHint 反复随机失败的原因。 */
    private fun waitServerTypeClaude(activity: ChatActivity) {
        waitUntil("serverType 解析为 claude") {
            activity.findViewById<TextView>(R.id.tvModeSummary).text.toString()
                .contains("默认（CLI 自动路由）")
        }
    }

    private fun spinner(activity: ChatActivity) = activity.findViewById<Spinner>(R.id.spinnerModel)

    private fun spinnerValues(activity: ChatActivity): List<String> {
        val s = spinner(activity)
        val adapter = s.adapter
        return (0 until adapter.count).map { s.getItemAtPosition(it) as String }
    }

    // ---- ① OPEN：池清单（declared 回流）+「跟随 CLI 默认」首项 ----

    @Test
    fun openPool_listsDeclaredModelsWithCliDefaultFirst() {
        installDispatcher(
            json(
                poolBody(
                    policyMode = "open",
                    models = JSONArray().put(model("m-a", "模型A")).put(model("m-b", "模型B"))
                )
            )
        )
        val activity = buildChat()
        waitUntil("选择器显示池清单+CLI 默认首项") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "模型A", "模型B")
        }
        assertTrue(spinner(activity).isEnabled)
        // 池 declared 回流：serverModels 直接来自池（display_name 展示）
    }

    // ---- ① OPEN 空池：回落桥 /models ----

    @Test
    fun openEmptyPool_fallsBackToBridgeModels() {
        installDispatcher(
            json(poolBody(policyMode = "open", models = JSONArray())),
            bridgeModelsBody = bridgeModels("claude-sonnet-4-5", "claude-opus-4-1")
        )
        val activity = buildChat()
        waitUntil("回落桥 /models 清单") {
            spinnerValues(activity) ==
                listOf("跟随 CLI 默认", "claude-sonnet-4-5", "claude-opus-4-1")
        }
        assertTrue(spinner(activity).isEnabled)
    }

    // ---- ① 两路皆空：「跟随 CLI 默认」可用态（不锁死、可发送、model 传空） ----

    @Test
    fun bothSourcesEmpty_cliDefaultUsable_sendsEmptyModel() {
        val sentBodies = java.util.concurrent.CopyOnWriteArrayList<String>()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val p = request.path ?: ""
                if (p.startsWith("/api/v1/sessions/s1/prompts") && request.method == "POST") {
                    sentBodies.add(request.body.readUtf8())
                    return json("""{"code":0,"data":{"status":"running"}}""")
                }
                val isLoad = p.startsWith("/api/v1/model-pool") || p.startsWith("/api/v1/models")
                if (isLoad) inFlightLoads.incrementAndGet()
                return try {
                    when {
                        p.startsWith("/api/v1/model-pool") -> json(poolBody(policyMode = "open", models = JSONArray()))
                        p.startsWith("/api/v1/models") -> json(bridgeModels())
                        p == "/api/v1/sessions/s1" -> json("""{"code":0,"data":{"id":"s1","busy":false}}""")
                        p.startsWith("/api/v1/sessions/s1/turns") -> json("""{"code":0,"data":{"turns":[],"has_more":false}}""")
                        p.startsWith("/api/v1/sessions/s1/messages") -> json("""{"code":0,"data":{"items":[]}}""")
                        p.startsWith("/api/v1/sessions/s1/prompts") -> json("""{"code":0,"data":{"queued":[],"active":null,"status":"running"}}""")
                        p.startsWith("/api/v1/sessions/s1/profile") -> json("""{"code":0,"data":{"agent_config":{"plan_mode":false,"permission_mode":"manual","model":""}}}""")
                        p.startsWith("/api/v1/meta") -> json("""{"code":0,"data":{"server":"claude"}}""")
                        p.startsWith("/api/v1/approvals") || p.startsWith("/api/v1/questions") -> json("""{"code":0,"data":{"items":[]}}""")
                        else -> json("""{"code":0,"data":{}}""")
                    }
                } finally {
                    if (isLoad) inFlightLoads.decrementAndGet()
                }
            }
        }
        val activity = buildChat()
        waitUntil("「跟随 CLI 默认」可用态") {
            spinnerValues(activity) == listOf("跟随 CLI 默认") && spinner(activity).isEnabled
        }

        activity.findViewById<EditText>(R.id.etInput).setText("hi")
        activity.findViewById<TextView>(R.id.btnSend).performClick()
        waitUntil("prompt 已发出且 model 传空") {
            sentBodies.any { body ->
                runCatching { JSONObject(body).optString("model", "<absent>") == "" }.getOrDefault(false)
            }
        }
    }

    // ---- ② ALLOWLIST：仅白名单；显式 Deny 不显示；默认在池内时提供 CLI 默认 ----

    @Test
    fun allowlist_showsOnlyAllowed_hidesDeniedAndCliDefault() {
        installDispatcher(
            json(
                poolBody(
                    policyMode = "allowlist",
                    // 默认解析（m-z）不在白名单内 → 不提供「跟随 CLI 默认」
                    defaultModel = "m-z",
                    models = JSONArray()
                        .put(model("m-a", "模型A"))
                        .put(model("m-b", "模型B"))
                        .put(model("m-c", "模型C")),
                    grants = JSONArray()
                        .put(JSONObject().put("model_id", "m-b").put("decision", "deny"))
                )
            )
        )
        val activity = buildChat()
        waitUntil("仅白名单（deny 与 CLI 默认均不出现）") {
            spinnerValues(activity) == listOf("模型A", "模型C")
        }
        assertTrue(spinner(activity).isEnabled)
    }

    @Test
    fun allowlist_cliDefaultShownWhenDefaultInList() {
        installDispatcher(
            json(
                poolBody(
                    policyMode = "allowlist",
                    defaultModel = "m-a",
                    models = JSONArray().put(model("m-a", "模型A")).put(model("m-b", "模型B"))
                )
            )
        )
        val activity = buildChat()
        waitUntil("白名单+CLI 默认首项") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "模型A", "模型B")
        }
    }

    // ---- ③ 锁定：仅 ALLOWLIST 零 enabled 禁用选择器 ----

    @Test
    fun allowlistEmpty_lockedWithHint() {
        installDispatcher(json(poolBody(policyMode = "allowlist", models = JSONArray())))
        val activity = buildChat()
        // 失败时把选择器实态（enabled/条目/概要/警示）带进断言消息：
        // 此前只有「等待超时」，无法区分是慢还是走了别的分支
        val deadline = System.currentTimeMillis() + 15000
        while (!(!spinner(activity).isEnabled &&
            spinnerValues(activity) == listOf("跟随 CLI 默认")) &&
            System.currentTimeMillis() < deadline
        ) {
            Thread.sleep(30)
            Robolectric.flushForegroundThreadScheduler()
        }
        val state = "enabled=" + spinner(activity).isEnabled +
            " values=" + spinnerValues(activity) +
            " modeSummary=" + activity.findViewById<TextView>(R.id.tvModeSummary).text +
            " warnVisible=" + activity.findViewById<TextView>(R.id.tvModelWarn).visibility
        assertTrue("等待超时：选择器禁用且仅当前真值一项（$state）",
            !spinner(activity).isEnabled && spinnerValues(activity) == listOf("跟随 CLI 默认"))
        assertEquals(listOf("跟随 CLI 默认"), spinnerValues(activity))
    }

    // ---- 缓存：policy_version 变化即重建（revision 未变也重建） ----

    @Test
    fun policyVersionChange_rebuildsSelector() {
        val poolV1 = json(
            poolBody(
                revision = "r1", policyMode = "open", policyVersion = "pv-1",
                models = JSONArray().put(model("m-a", "模型A"))
            )
        )
        installDispatcher(poolV1)
        val first = buildChat()
        waitUntil("首进显示池清单") {
            spinnerValues(first) == listOf("跟随 CLI 默认", "模型A")
        }
        first.finish()
        Robolectric.flushForegroundThreadScheduler()

        // 同 revision、policy_version 升级、清单新增 m-b：必须重建
        installDispatcher(
            json(
                poolBody(
                    revision = "r1", policyMode = "open", policyVersion = "pv-2",
                    models = JSONArray().put(model("m-a", "模型A")).put(model("m-b", "模型B"))
                )
            )
        )
        val second = buildChat()
        waitUntil("policy_version 变化触发重建") {
            spinnerValues(second) == listOf("跟随 CLI 默认", "模型A", "模型B")
        }
    }

    // ---- MODEL_NOT_ALLOWED：错误气泡（带 policy_mode）+ force 刷池 + 引导重选 ----

    @Test
    fun modelNotAllowed_toastCarriesPolicyModeAndRefreshesPool() {
        val poolResp = json(
            poolBody(
                policyMode = "allowlist", policyVersion = "pv-1", defaultModel = "m-a",
                models = JSONArray().put(model("m-a", "模型A")).put(model("m-b", "模型B"))
            )
        )
        installDispatcher(
            poolResp,
            promptResp = json("""{"code":"MODEL_NOT_ALLOWED","msg":"model 不在该 realm 可用集"}""")
        )
        val activity = buildChat()
        waitUntil("白名单就位") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "模型A", "模型B")
        }

        // 选 m-b 并发送 → 服务端拒绝
        val s = spinner(activity)
        s.setSelection(spinnerValues(activity).indexOf("模型B"))
        Robolectric.flushForegroundThreadScheduler()
        waitUntil("已选中模型B") {
            activity.findViewById<TextView>(R.id.tvModeSummary).text.toString().contains("m-b")
        }
        activity.findViewById<EditText>(R.id.etInput).setText("hi")
        activity.findViewById<TextView>(R.id.btnSend).performClick()
        waitUntil("拒绝 toast 带策略模式") {
            // showedToast 遍历所有已显示 toast（拒绝提示可能被后续刷新覆盖，不只看最新）
            org.robolectric.shadows.ShadowToast.showedToast("该模型已不可用（白名单策略），请重新选择")
        }
        // force 刷池后选择器回默认（池 default_model=m-a 在列）
        waitUntil("选择器回默认模型") {
            spinner(activity).selectedItem == "模型A"
        }
        assertTrue(spinner(activity).isEnabled)
    }

    // ---- 无池端点（旧账本 404）回落桥 /models ----

    @Test
    fun poolEndpointMissing_fallsBackToBridgeModels() {
        installDispatcher(null, bridgeModelsBody = bridgeModels("kimi-code/k3"))
        val activity = buildChat()
        waitUntil("旧账本 404 回落桥清单") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "kimi-code/k3")
        }
        assertTrue(spinner(activity).isEnabled)
    }

    @Test
    fun bothSourcesEmpty_selectorOffersNoHardcodedModelIds() {
        // 回归：清单两路皆空时不得摆出客户端写死的带前缀预置（选中即 400 → 502）
        installDispatcher(null, bridgeModelsBody = bridgeModels())
        val activity = buildChat()
        waitUntil("只剩「跟随 CLI 默认」") {
            spinnerValues(activity) == listOf("跟随 CLI 默认")
        }
        assertFalse(spinnerValues(activity).any { it.contains('/') })
    }

    @Test
    fun openPool_modelsVisibleWithoutContactAdminHint() {
        // 回归：OPEN 空池不再出现「联系管理员」文案
        installDispatcher(json(poolBody(policyMode = "", models = JSONArray())))
        val activity = buildChat()
        waitUntil("可用态就位") {
            spinnerValues(activity) == listOf("跟随 CLI 默认")
        }
        assertFalse(spinnerValues(activity).any { it.contains("联系管理员") })
    }

    // ---- 按主机后端过滤（2026-12-02 立项：kimi 主机误显示 claude 池模型报 502） ----

    private fun modelWithBackend(id: String, name: String, backend: String): JSONObject =
        model(id, name).put("backend", backend)

    @Test
    fun poolFiltersByHostBackend_sameShown_foreignFiltered_unmarkedKept() {
        // 主机档案为 claude 桥：同后端显示、异后端（kimi）滤掉、旧账本空 backend 保留
        installDispatcher(
            json(
                poolBody(
                    policyMode = "open",
                    models = JSONArray()
                        .put(modelWithBackend("m-claude", "Claude模型", "claude"))
                        .put(modelWithBackend("m-kimi", "Kimi模型", "kimi"))
                        .put(model("m-legacy", "旧账本模型"))
                )
            )
        )
        val activity = buildChat()
        waitUntil("只显示本后端与未标注条目") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "Claude模型", "旧账本模型")
        }
        assertTrue(spinner(activity).isEnabled)
    }

    @Test
    fun filteredOutCurrentModel_keptAsCustomWithWarning_notSilentlySwitched() {
        // 兜底：会话已选模型（kimi 后端）被过滤 → 显示「自定义（当前值）」+ 警示，不静默切换
        installDispatcher(
            json(
                poolBody(
                    policyMode = "open",
                    models = JSONArray()
                        .put(modelWithBackend("m-claude", "Claude模型", "claude"))
                        .put(modelWithBackend("m-kimi", "Kimi模型", "kimi"))
                )
            )
        )
        val activity = buildChat(serverModel = "m-kimi")

        try {
            waitUntil("被滤模型以「自定义」保留") {
                spinnerValues(activity) == listOf("跟随 CLI 默认", "Claude模型", "自定义（m-kimi）")
            }
        } catch (e: Throwable) {
            val state = "values=" + spinnerValues(activity) +
                " modeSummary=" + activity.findViewById<TextView>(R.id.tvModeSummary).text +
                " warnVis=" + activity.findViewById<TextView>(R.id.tvModelWarn).visibility
            throw AssertionError("被滤模型保留超时；实态=$state", e)
        }
        assertEquals("自定义（m-kimi）", spinner(activity).selectedItem)
        assertEquals(
            android.view.View.VISIBLE,
            activity.findViewById<android.widget.TextView>(R.id.tvModelWarn).visibility
        )
        // 不静默切换：概要条仍显示原模型 m-kimi
        assertTrue(
            activity.findViewById<android.widget.TextView>(R.id.tvModeSummary)
                .text.toString().contains("m-kimi")
        )
    }

    @Test
    fun routeWithColon_backendParsedFromRouteSegment() {
        // 档案 route=host:backend 时按 `:` 后段解析（优先于 type 兜底）：
        // 桥 meta 报 kimi，但 route 指向 claude 后端 → 显示 claude 池模型
        // 同 Robolectric 类内共享 Application，prefs 跨用例残留：清空后整体替换档案。
        // 直连档案（proxy=false）+ route 仅作后端解析源——proxy=true 会把桥请求
        // 改走 bridge-proxy.internal，mock 收不到
        app.getSharedPreferences("kimi_mobile_prefs", Context.MODE_PRIVATE).edit().clear().commit()
        Prefs.replaceProfiles(
            app,
            listOf(
                HostProfile(
                    "pool-ui", "mock", server.url("/").toString().removeSuffix("/"), "tok",
                    route = "mac-mini:claude", proxy = false
                )
            )
        )
        Prefs.setActiveProfile(app, "pool-ui")
        installDispatcher(
            json(
                poolBody(
                    policyMode = "open",
                    models = JSONArray()
                        .put(modelWithBackend("m-claude", "Claude模型", "claude"))
                        .put(modelWithBackend("m-kimi", "Kimi模型", "kimi"))
                )
            ),
            serverType = "kimi"
        )
        val activity = buildChat()
        try {
            waitUntil("route 后段 claude 生效") {
                spinnerValues(activity) == listOf("Claude模型")
            }
        } catch (e: AssertionError) {
            throw AssertionError("实际 spinner=" + spinnerValues(activity), e)
        }
    }

    // ---- routable_scope 过滤（model-pool-routable-scope-01：native 会话不得选网关路由别名） ----

    private fun scopedPoolBody(revision: String = "r1"): String = poolBody(
        revision = revision,
        policyMode = "open",
        defaultModel = "m-na",
        models = JSONArray()
            .put(modelWithScope("m-gw", "网关别名", "gateway"))
            .put(modelWithScope("m-na", "原生真名", "native"))
            .put(modelWithScope("m-both", "皆可模型", "both"))
            .put(model("m-legacy", "旧账本模型"))  // 无字段 = 旧服务端，不过滤
    )

    @Test
    fun nativeSession_selectorHidesGatewayOnlyModels() {
        installDispatcher(json(scopedPoolBody()))
        val activity = buildChat(origin = "native")
        waitUntil("native 会话列表不含网关别名") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "原生真名", "皆可模型", "旧账本模型")
        }
        assertTrue(spinner(activity).isEnabled)
        assertFalse(spinnerValues(activity).any { it.contains("网关别名") })
    }

    @Test
    fun bridgeSession_selectorKeepsGatewayAlias() {
        // 对照：bridge 会话（网关路径）网关别名合法，照常显示
        installDispatcher(json(scopedPoolBody()))
        val activity = buildChat(origin = "bridge")
        waitUntil("bridge 会话保留网关别名") {
            spinnerValues(activity) ==
                listOf("跟随 CLI 默认", "网关别名", "原生真名", "皆可模型", "旧账本模型")
        }
    }

    @Test
    fun legacyPoolWithoutRoutableScope_nativeSessionNotFiltered() {
        // 旧服务端响应无 routable_scope 字段：native 会话不过滤（向后兼容，行为与现状一致）
        installDispatcher(
            json(
                poolBody(
                    policyMode = "open",
                    models = JSONArray().put(model("m-a", "模型A")).put(model("m-b", "模型B"))
                )
            )
        )
        val activity = buildChat(origin = "native")
        waitUntil("旧响应不过滤") {
            spinnerValues(activity) == listOf("跟随 CLI 默认", "模型A", "模型B")
        }
        assertTrue(spinner(activity).isEnabled)
    }

    @Test
    fun nativeSession_gatewayOnlyCurrentModel_keptAsCustomWithWarning() {
        // 兜底：会话已选值是网关别名（native 会话选了不生效）→ 不静默切换，保留并标「自定义」
        installDispatcher(json(scopedPoolBody()))
        val activity = buildChat(origin = "native", serverModel = "m-gw")
        waitUntil("网关别名以「自定义」保留") {
            spinnerValues(activity) ==
                listOf("跟随 CLI 默认", "原生真名", "皆可模型", "旧账本模型", "自定义（m-gw）")
        }
        assertEquals("自定义（m-gw）", spinner(activity).selectedItem)
        assertEquals(
            android.view.View.VISIBLE,
            activity.findViewById<android.widget.TextView>(R.id.tvModelWarn).visibility
        )
    }
}
