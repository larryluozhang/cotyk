package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNull
import kotlin.test.assertTrue

/**
 * FIX-AUTH-1D：账本统一 Bearer 注入（CP-AUTH-01）回归测试。
 * 通过覆写 LedgerAuth 的基地址/token 提供者，把拦截层指向本地 LedgerTestServer，
 * 不断言用户真实 ~/.cotyk/config.properties。
 */
class LedgerAuthTest {

    private fun <T> withLedgerAuth(base: String, token: String, block: () -> T): T {
        val oldBase = LedgerAuth.ledgerBaseProvider
        val oldToken = LedgerAuth.tokenProvider
        val oldExplicit = LedgerAuth.explicitTokenProvider
        LedgerAuth.ledgerBaseProvider = { base }
        LedgerAuth.tokenProvider = { token }
        LedgerAuth.explicitTokenProvider = { "" }  // FIX-AUTH-2：隔离真实用户配置（inbox_token 优先会盖过注入 token）
        try {
            return block()
        } finally {
            LedgerAuth.ledgerBaseProvider = oldBase
            LedgerAuth.tokenProvider = oldToken
            LedgerAuth.explicitTokenProvider = oldExplicit
        }
    }

    /** 全部账本写端点：拦截层统一带上 Bearer，覆盖 MR 描述的端点矩阵 */
    @Test
    fun ledgerWritesCarryBearerTokenAcrossAllEndpoints() {
        LedgerTestServer { request ->
            when {
                request.path == "/api/v1/ideas" ->
                    LedgerTestResponse("""{"id":"idea-1","content":"原文","source":"desktop"}""")
                request.path.startsWith("/api/v1/plans") ->
                    LedgerTestResponse("""{"plan":{"id":"plan-1","status":"running"}}""")
                else -> LedgerTestResponse("""{"ok":true}""")
            }
        }.use { server ->
            withLedgerAuth(server.url, "test-registry-token") {
                Api.approveInbox(server.url, "mr-1", "approval-token")
                Api.taskAction(server.url, "task-1", "takeover")
                Api.createIdea(server.url, "创意一")
                Api.triageIdeas(server.url, listOf("idea-1", "idea-2"), IdeaTriageAction.Merge)

                val plan = InboxItem("plan_approval", "high", planPrefix = "plan-1", approvalToken = "plan-token")
                Api.performOwnerInboxAction(server.url, plan, ownerInboxActions(plan).last(), "需要拆小")
                val batch = InboxItem("batch_merge", "high", planPrefix = "plan-1", batchToken = "batch-token")
                Api.performOwnerInboxAction(server.url, batch, ownerInboxActions(batch).first())
                val question = parseInboxItem(
                    org.json.JSONObject("""{"kind":"agent_question","question_id":"q-1","actions":[{"action":"answer","path":"/api/v1/owner/questions/q-1/action"}]}""")
                )
                Api.performOwnerInboxAction(server.url, question, ownerInboxActions(question).first(), "回答")

                PlanApi.start(server.url, "plan-1")
                PlanApi.schedule(server.url, "plan-1", "2026-11-22T23:00:00+08:00")
                PlanApi.reassign(server.url, "plan-1", "node-1", PlanTarget("deck", "kimi"))
            }
            val paths = server.requests.map { it.path }
            assertTrue("/api/v1/approve" in paths)
            assertTrue("/api/v1/tasks/task-1/action" in paths)
            assertTrue("/api/v1/ideas" in paths)
            assertTrue("/api/v1/ideas/idea-1/triage" in paths)
            assertTrue("/api/v1/plans/plan-1/action" in paths)
            assertTrue("/api/v1/plans/plan-1/merge-batch" in paths)
            assertTrue("/api/v1/owner/questions/q-1/action" in paths)
            assertTrue("/api/v1/plans/plan-1/start" in paths)
            assertTrue("/api/v1/plans/plan-1/schedule" in paths)
            assertTrue("/api/v1/plans/plan-1/nodes/node-1/reassign" in paths)
            assertEquals(server.requests.size, paths.toSet().size)
            for (request in server.requests) {
                assertEquals("Bearer test-registry-token", request.authorization, "缺 Bearer：${request.method} ${request.path}")
            }
        }
    }

    /** 读端点：有 token 带头（一致），空 token 不带头且照常工作 */
    @Test
    fun ledgerReadsCarryTokenAndStillWorkWithoutIt() {
        LedgerTestServer { request ->
            when {
                request.path == "/api/v1/inbox" -> LedgerTestResponse("""{"counts":{},"items":[]}""")
                request.path == "/api/v1/ideas" -> LedgerTestResponse("""{"items":[]}""")
                request.path == "/api/v1/plans" -> LedgerTestResponse("""{"items":[]}""")
                else -> LedgerTestResponse("""{"ok":true}""")
            }
        }.use { server ->
            withLedgerAuth(server.url, "read-token") {
                Api.fetchInbox(server.url)
                Api.fetchIdeas(server.url)
                PlanApi.list(server.url)
                for (request in server.requests) {
                    assertEquals("Bearer read-token", request.authorization, "读端点未带头：${request.path}")
                }
            }
            server.requests.clear()
            withLedgerAuth(server.url, "") {
                Api.fetchInbox(server.url)
                Api.fetchIdeas(server.url)
                PlanApi.list(server.url)
                for (request in server.requests) {
                    assertNull(request.authorization, "空 token 读端点不应带头：${request.path}")
                }
            }
        }
    }

    /** 空 token 写操作：请求不发出，直接抛引导文案，不裸透传 401 */
    @Test
    fun writeWithoutTokenFailsFastWithGuidance() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            withLedgerAuth(server.url, "") {
                val error = assertFailsWith<ApiException> { Api.approveInbox(server.url, "mr-1", "token") }
                assertEquals(401, error.httpCode)
                assertEquals(LedgerAuth.MISSING_TOKEN_MESSAGE, error.message)
                assertFailsWith<ApiException> { Api.createIdea(server.url, "创意") }
                assertFailsWith<ApiException> { Api.triageIdeas(server.url, listOf("idea-1", "idea-2"), IdeaTriageAction.Merge) }
                assertFailsWith<ApiException> { Api.taskAction(server.url, "task-1", "cancel") }
                val plan = InboxItem("plan_approval", "high", planPrefix = "plan-1", approvalToken = "plan-token")
                assertFailsWith<ApiException> { Api.performOwnerInboxAction(server.url, plan, ownerInboxActions(plan).first()) }
                assertFailsWith<ApiException> { PlanApi.start(server.url, "plan-1") }
                assertFailsWith<ApiException> { PlanApi.schedule(server.url, "plan-1", "2026-11-22T23:00:00+08:00") }
                assertFailsWith<ApiException> { PlanApi.reassign(server.url, "plan-1", "node-1", PlanTarget("mac", "claude")) }
            }
            assertTrue(server.requests.isEmpty(), "空 token 写操作不应发出任何请求")
        }
    }

    /** 热生效：token 改动下一次请求即新值，无需重启 */
    @Test
    fun tokenChangesTakeEffectOnNextRequest() {
        LedgerTestServer {
            LedgerTestResponse("""{"id":"idea-1","content":"原文","source":"desktop"}""")
        }.use { server ->
            val oldToken = LedgerAuth.tokenProvider
            val oldBase = LedgerAuth.ledgerBaseProvider
            val oldExplicit = LedgerAuth.explicitTokenProvider
            LedgerAuth.ledgerBaseProvider = { server.url }
            LedgerAuth.explicitTokenProvider = { "" }  // 隔离真实用户配置
            try {
                LedgerAuth.tokenProvider = { "first-token" }
                Api.createIdea(server.url, "一")
                LedgerAuth.tokenProvider = { "second-token" }
                Api.createIdea(server.url, "二")
            } finally {
                LedgerAuth.tokenProvider = oldToken
                LedgerAuth.ledgerBaseProvider = oldBase
                LedgerAuth.explicitTokenProvider = oldExplicit
            }
            assertEquals("Bearer first-token", server.requests[0].authorization)
            assertEquals("Bearer second-token", server.requests[1].authorization)
        }
    }

    /** 只有账本基地址命中才注入；调用方显式 Authorization 不被拦截层覆盖 */
    @Test
    fun onlyLedgerBaseUrlsGetAuthAndExplicitHeaderWins() {
        val oldBase = LedgerAuth.ledgerBaseProvider
        val oldToken = LedgerAuth.tokenProvider
        LedgerAuth.ledgerBaseProvider = { "http://ledger.example:9300" }
        LedgerAuth.tokenProvider = { "tok" }
        try {
            assertEquals(emptyMap(), LedgerAuth.headersFor("POST", "http://ledger.example:9400/api/v1/approve"))
            assertEquals(emptyMap(), LedgerAuth.headersFor("POST", "http://ledger.example:9300.evil.api/v1/approve"))
            assertEquals(emptyMap(), LedgerAuth.headersFor("GET", "http://session.example:58627/api/v1/sessions"))
            assertEquals(
                mapOf("Authorization" to "Bearer tok"),
                LedgerAuth.headersFor("POST", "http://ledger.example:9300/api/v1/approve")
            )
        } finally {
            LedgerAuth.ledgerBaseProvider = oldBase
            LedgerAuth.tokenProvider = oldToken
        }

        LedgerTestServer { LedgerTestResponse("""{"counts":{},"items":[]}""") }.use { server ->
            withLedgerAuth(server.url, "hook-token") {
                MiniHttp.get("${server.url}/api/v1/inbox", mapOf("Authorization" to "Bearer explicit"), timeoutMs = 10_000)
            }
            assertEquals("Bearer explicit", server.requests.single().authorization)
        }
    }
}
