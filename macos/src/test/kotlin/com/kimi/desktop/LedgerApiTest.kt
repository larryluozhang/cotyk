package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotEquals
import kotlin.test.assertTrue

class LedgerApiTest {
    @Test
    fun captureKeepsOriginalWhitespaceAndSource() {
        val original = "  别改写我的创意：\"批量审查\"  \n保留第二行。  "
        LedgerTestServer { request ->
            LedgerTestResponse(JSONObject(request.body).put("id", "idea-original").put("status", "inbox").toString(), 201)
        }.use { server ->
            val idea = Api.createIdea(server.url + "/", original)
            val request = server.requests.single()
            assertEquals("POST", request.method)
            assertEquals("/api/v1/ideas", request.path)
            assertEquals(original, request.json().getString("content"))
            assertEquals("desktop", request.json().getString("source"))
            assertEquals(original, idea.content)
            assertEquals("idea-original", idea.id)
        }
    }

    @Test
    fun ideasAcceptBareArrayAndBothListEnvelopes() {
        val idea = JSONObject().put("id", "idea-1").put("content", "原文").put("source", "feishu")
            .put("created_at", "2026-11-18T01:30:00Z").put("status", "planned").put("linked_task_id", "draft-1")
        val entries = JSONArray().put(idea).put(JSONObject().put("content", "没有 ID")).put(idea)
        val expected = IdeaItem("idea-1", "原文", "feishu", "2026-11-18T01:30:00Z", "planned", "draft-1")
        for (body in listOf(
            entries.toString(), JSONObject().put("items", entries).toString(),
            JSONObject().put("ideas", entries).toString(),
            JSONObject().put("code", 0).put("data", JSONObject().put("items", entries)).toString(),
            JSONObject().put("code", 0).put("data", entries).toString()
        )) assertEquals(listOf(expected), parseIdeasResponse(body))
    }

    @Test
    fun planSendsEverySelectedIdAndOptionalTaskTitle() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true,"task":{"task_id":"draft-1","status":"draft"}}""") }.use { server ->
            val result = Api.triageIdeas(server.url, listOf("idea-1", "idea-2", "idea-1"), IdeaTriageAction.Plan, "  统一审查入口  ")
            val request = server.requests.single()
            assertEquals("/api/v1/ideas/idea-1/triage", request.path)
            assertEquals(listOf("idea-1", "idea-2"), request.json().getJSONArray("ids").toList())
            assertEquals("plan", request.json().getString("action"))
            assertEquals("统一审查入口", request.json().getString("task_title"))
            assertEquals("draft-1", result.linkedTaskId)
            Api.triageIdeas(server.url, listOf("idea-3"), IdeaTriageAction.Plan)
            assertFalse(server.requests.last().json().has("task_title"))
        }
    }

    @Test
    fun mergeRequiresTwoIdeasAndPathIdentifiersAreEncoded() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            assertFailsWith<IllegalArgumentException> { Api.triageIdeas(server.url, listOf("idea-1"), IdeaTriageAction.Merge) }
            assertTrue(server.requests.isEmpty())
            Api.triageIdeas(server.url, listOf("id with space", "idea-2"), IdeaTriageAction.Merge)
            assertEquals("/api/v1/ideas/id with space/triage", server.requests.single().path)
            assertEquals("merge", server.requests.single().json().getString("action"))
        }
    }

    @Test
    fun inboxParsesExistingMrAndExtendedCategories() {
        val response = Api.parseInboxResponse("""{
          "counts":{"merge_approvals":1,"plan_approvals":1,"batch_merges":1,"agent_questions":2,"quota_holds":1},
          "items":[
            {"kind":"merge_approval","severity":"high","merge_request_id":"mr-1","task_id":"task-1","task_title":"原有 MR","approval_token":"test-token","target_branch":"main"},
            {"kind":"plan_approval","plan_id":"plan-1","objective":"扩展计划","revision":2,"stage_count":3,"reviewer_verdict":null},
            {"kind":"batch_merge","plan_id":"plan-1","revision":2,"mr_count":4,"batch_token":"test-batch"},
            {"kind":"agent_question","question_id":"q-1","question":"要使用哪个模型？","source":{"type":"agent","id":"agent-a","summary":"等待主控回答"}},
            {"kind":"agent_question","question_id":"q-2","question":"是否继续？"},
            {"kind":"quota_hold","hold_id":"hold-1","task_id":"task-1","reason":"配额耗尽"},
            {"kind":"lease_expired_attempt","attempt_id":"attempt-1","task_id":"task-1"},
            {"kind":"future_kind","id":"future-1","title":"新类型事项","summary":"仍能阅读"}
          ]
        }""")
        assertEquals(8, response.items.size)
        assertEquals(1, response.counts.mergeApprovals)
        assertEquals(2, response.counts.agentQuestions)
        assertEquals("mr-1", response.items.first().mrPrefix)
        assertEquals("test-token", response.items.first().approvalToken)
        assertEquals("扩展计划", response.items[1].displayTitle)
        assertEquals("", response.items[1].reviewerVerdict)
        assertEquals(3, response.items.count { it.group == OwnerInboxGroup.Approvals })
        assertEquals(2, response.items.count { it.group == OwnerInboxGroup.Questions })
        assertEquals(1, response.items.count { it.group == OwnerInboxGroup.Decisions })
        assertEquals(2, response.items.count { it.group == OwnerInboxGroup.Exceptions })
        assertNotEquals(response.items[3].stableKey, response.items[4].stableKey)
        assertTrue(ownerInboxActions(response.items.last()).isEmpty())
    }

    @Test
    fun missingLegacyIdsStillProduceUniqueUnknownCards() {
        val response = Api.parseInboxResponse("""{"items":[
            {"kind":"future_kind","title":"卡片甲"},
            {"kind":"future_kind","title":"卡片乙"},
            {"kind":"plan_approval","objective":"计划甲"},
            {"kind":"plan_approval","objective":"计划乙"}
        ]}""")
        assertEquals(4, response.items.size)
        assertEquals(4, response.items.map { it.stableKey }.toSet().size)
    }

    @Test
    fun ownerActionsKeepExistingMrAndPlanProtocols() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            val mr = InboxItem("merge_approval", "high", mrPrefix = "mr-1", approvalToken = "test-token")
            Api.performOwnerInboxAction(server.url, mr, ownerInboxActions(mr).first())
            assertEquals("/api/v1/approve", server.requests.last().path)
            assertEquals("mr-1", server.requests.last().json().getString("mr_prefix"))
            assertEquals("test-token", server.requests.last().json().getString("token"))
            val plan = InboxItem("plan_approval", "high", planPrefix = "plan-1", approvalToken = "plan-token")
            Api.performOwnerInboxAction(server.url, plan, ownerInboxActions(plan).last(), "需要拆小")
            assertEquals("/api/v1/plans/plan-1/action", server.requests.last().path)
            assertEquals("reject", server.requests.last().json().getString("action"))
            assertEquals("需要拆小", server.requests.last().json().getString("reason"))
            val expired = InboxItem("lease_expired_attempt", "low", taskId = "task-1")
            Api.performOwnerInboxAction(server.url, expired, ownerInboxActions(expired).first())
            assertEquals("/api/v1/tasks/task-1/action", server.requests.last().path)
            assertEquals("takeover", server.requests.last().json().getString("action"))
        }
    }

    @Test
    fun redispatchCarriesOperatorNote() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            val item = InboxItem("blocked_task", "medium", taskId = "task-note")
            val action = ownerInboxActions(item).first()
            // 不填附言：不得出现 note 字段（旧行为不变）
            Api.performOwnerInboxAction(server.url, item, action)
            assertEquals("/api/v1/tasks/task-note/action", server.requests.last().path)
            assertEquals("redispatch", server.requests.last().json().getString("action"))
            assertFalse(server.requests.last().json().has("note"))
            // 填附言：原样进 body.note（服务端注入工人下一轮 prompt）
            Api.performOwnerInboxAction(server.url, item, action, note = " 请先 rebase 到当前 main ")
            assertEquals("/api/v1/tasks/task-note/action", server.requests.last().path)
            assertEquals("请先 rebase 到当前 main", server.requests.last().json().getString("note"))
        }
    }

    @Test
    fun redispatchBudgetExhaustedSendsExplicitAmendment() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            val item = InboxItem("blocked_task", "medium", taskId = "task-budget", reason = "attempts_exhausted")
            val action = ownerInboxActions(item).first()
            Api.performOwnerInboxAction(server.url, item, action, note = "先对齐 main", amendReason = "需要追加预算完成模型池修复")
            val body = server.requests.last().json()
            assertEquals("/api/v1/tasks/task-budget/action", server.requests.last().path)
            assertEquals("redispatch", body.getString("action"))
            assertEquals("先对齐 main", body.getString("note"))
            assertEquals(true, body.getBoolean("budget_amendment"))
            assertEquals("需要追加预算完成模型池修复", body.getString("amend_reason"))

            val normal = InboxItem("blocked_task", "medium", taskId = "task-normal", reason = "merge_conflict")
            Api.performOwnerInboxAction(server.url, normal, ownerInboxActions(normal).first(), amendReason = "不应发送")
            assertFalse(server.requests.last().json().has("budget_amendment"))
            assertFalse(server.requests.last().json().has("amend_reason"))
        }
    }

    @Test
    fun g15ApprovalParsesRiskCardAndApprovesWithKindToken() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            val item = parseInboxItem(JSONObject("""{"kind":"g15_approval","severity":"high","mr_prefix":"mr-g15","task_id":"task-g15","task_title":"G1.5 批2 入账","risk_tier":"high","risk":{"summary":"命中高危规则","hits":[{"rule":"危险删除","severity":"high","detail":"rm -rf 目标目录"},{"rule":"外发数据","severity":"medium","detail":"外网上传凭据"},{"rule":"第三条","detail":"不进列表"},{"rule":"第四条","detail":"不进列表"}]},"g15_token":"g15-token","g15_expires_at":"2026-11-19T20:00:00+08:00"}"""))
            assertEquals(OwnerInboxGroup.Approvals, item.group)
            assertEquals("风险二次确认", inboxKindLabel(item.kind))
            assertEquals("high", item.riskTier)
            assertEquals("命中高危规则", item.riskSummary)
            assertEquals(2, item.riskHits.size)
            assertEquals("危险删除：rm -rf 目标目录", item.riskHits[0].text)
            assertEquals("high", item.riskHits[0].severity)
            assertEquals("g15-token", item.approvalToken)
            assertEquals("2026-11-19T20:00:00+08:00", item.approvalExpiresAt)
            assertEquals(listOf("approve", "reject"), ownerInboxActions(item).map { it.name })
            assertEquals("拒绝", ownerInboxActions(item)[1].label)
            assertTrue(ownerInboxActions(item)[1].destructive)
            Api.performOwnerInboxAction(server.url, item, ownerInboxActions(item).first())
            assertEquals("/api/v1/approve", server.requests.single().path)
            val body = server.requests.single().json()
            assertEquals("mr-g15", body.getString("mr_prefix"))
            assertEquals("g15-token", body.getString("token"))
            assertEquals("g15_approval", body.getString("kind"))
        }
    }

    @Test
    fun g15RejectPostsOutcomeReasonAndForceToMrRejectEndpoint() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true,"mr_status":"revoked","task_status":"changes_requested"}""") }.use { server ->
            val item = InboxItem("g15_approval", "high", mrPrefix = "mr-g15", approvalToken = "g15-token")
            val reject = ownerInboxActions(item).first { it.name == "reject" }
            Api.performOwnerInboxAction(server.url, item, reject, "  高危命中未解释，打回补充证据链  ")
            val request = server.requests.single()
            assertEquals("/api/v1/mr/mr-g15/reject", request.path)
            val body = request.json()
            assertEquals("g15-token", body.getString("token"))
            assertEquals("changes_requested", body.getString("outcome"))
            assertEquals("高危命中未解释，打回补充证据链", body.getString("reason"))
            assertEquals(true, body.getBoolean("force"))
            assertFalse(body.has("kind"))
            // 取消任务路径：outcome=cancelled
            Api.performOwnerInboxAction(server.url, item, reject.copy(g15RejectOutcome = "cancelled"), "owner 决定不做")
            assertEquals("cancelled", server.requests.last().json().getString("outcome"))
            // 理由必填：空白理由不上线
            val before = server.requests.size
            assertFailsWith<IllegalArgumentException> {
                Api.performOwnerInboxAction(server.url, item, reject, "   ")
            }
            assertEquals(before, server.requests.size)
        }
    }

    @Test
    fun g15RejectSurfacesServerDetailVerbatim() {
        LedgerTestServer { LedgerTestResponse("""{"detail":"任务状态为 done，不可回 changes_requested（仅 blocked/awaiting_merge）"}""", 409) }.use { server ->
            val item = InboxItem("g15_approval", "high", mrPrefix = "mr-g15", approvalToken = "g15-token")
            val reject = ownerInboxActions(item).first { it.name == "reject" }
            val failure = assertFailsWith<ApiException> {
                Api.performOwnerInboxAction(server.url, item, reject, "拒因十个字以上没问题")
            }
            assertEquals(409, failure.httpCode)
            assertEquals("任务状态为 done，不可回 changes_requested（仅 blocked/awaiting_merge）", failure.message)
        }
    }

    @Test
    fun advertisedQuestionActionSendsAnswerOnlyToLedgerOrigin() {
        LedgerTestServer { LedgerTestResponse("""{"ok":true}""") }.use { server ->
            val question = parseInboxItem(JSONObject("""{"kind":"agent_question","question_id":"q-1","actions":[{"action":"answer","path":"/api/v1/owner/questions/q-1/action"}]}"""))
            Api.performOwnerInboxAction(server.url, question, ownerInboxActions(question).first(), "  使用 Codex  ")
            assertEquals("/api/v1/owner/questions/q-1/action", server.requests.single().path)
            assertEquals("  使用 Codex  ", server.requests.single().json().getString("answer"))
            assertFailsWith<IllegalArgumentException> { ledgerActionUrl(server.url, "http://external.invalid/api/v1/action") }
            assertFailsWith<IllegalArgumentException> { ledgerActionUrl(server.url, "/admin/action") }
            assertFailsWith<IllegalArgumentException> { ledgerActionUrl(server.url, "/api/v1/../../admin") }
            assertFailsWith<IllegalArgumentException> { ledgerActionUrl(server.url, "/api/v1/%2e%2e/%2e%2e/admin") }
        }
    }

    @Test
    fun ledgerErrorsExposeFastApiDetailAndRejectBusinessFailure() {
        assertEquals("审批已过期", assertFailsWith<ApiException> { checkLedgerResponse(410, """{"detail":"审批已过期"}""") }.message)
        assertFailsWith<ApiException> { checkLedgerResponse(200, """{"code":7,"msg":"分诊失败"}""") }
        assertFailsWith<ApiException> { checkLedgerResponse(200, """{"ok":false,"message":"未保存"}""") }
        assertEquals(0, checkLedgerResponse(204, "").length())
    }

    @Test
    fun timestampsAlwaysShowBeijingTime() {
        assertEquals("2026-11-18 09:30 北京时间", ledgerTimeLabel("2026-11-18T01:30:00Z"))
        assertEquals("2026-11-18 09:30 北京时间", ledgerTimeLabel("2026-11-18T09:30:00+08:00"))
        assertEquals("2026-11-18 09:30 北京时间", ledgerTimeLabel("2026-11-18 09:30:00"))
        assertEquals("无法解析的时间", ledgerTimeLabel("无法解析的时间"))
    }
}
