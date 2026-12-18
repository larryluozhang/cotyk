package com.kimi.desktop

import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class PlanApiTest {
    @Test
    fun materializedPlanWithStartedAtAndRunningLabelIsRecognizedAsRunning(): Unit {
        // 账本 /plans 实际返回：status="materialized"、status_label="running"、无 materialized 布尔字段
        val plan = PlanApi.parsePlan(JSONObject("""{
          "id":"disp-79987305","objective":"dir_drift 诊断链根治",
          "status":"materialized","status_label":"running",
          "started_at":"2026-12-15T17:44:07.628915+08:00",
          "nodes":[{"id":"main","status":"running","agent":"codex","host":"146"}]
        }"""))
        assertEquals(PlanStatus.Running, plan.planStatus)
        assertEquals("运行中", plan.statusLabel)
        assertTrue(plan.dispatchRunning)
        assertTrue(plan.started)
        assertFalse(plan.canReassign)
    }

    @Test
    fun plansParseDependenciesAndAttemptEventStreams(): Unit {
        val plans = PlanApi.parsePlans(JSONObject("""{
          "items":[{
            "plan_id":"plan-1","objective":"多机计划","status":"parked","revision":3,
            "nodes":[
              {"id":"a","title":"上游","status":"completed","agent":"codex","host":"146","attempts":[{"attempt_id":"att-1","status":"completed","events":[{"id":"event-1","kind":"passed","message":"G0 通过","created_at":"2026-11-19T01:00:00Z"}]}]},
              {"id":"b","title":"下游","status":"pending","target":{"agent":"kimi","host":"deck"},"depends_on":["a"]}
            ],
            "attempts":[{"attempt_id":"att-2","node_id":"b","status":"pending","summary":"等待依赖"}]
          }]
        }"""))
        val plan = plans.single()
        assertEquals("多机计划", plan.title)
        assertEquals(2, plan.nodes.size)
        assertEquals(listOf("a"), plan.nodes[1].dependencies)
        assertEquals(PlanTarget("deck", "kimi"), plan.nodes[1].target)
        assertEquals(3, plan.revision)
        assertEquals(2, plan.attempts.size)
        assertTrue(plan.parked)
        assertFalse(plan.isNodeLocked(plan.nodes[1]))
        assertFalse(plan.isNodeLocked(plan.nodes[0]))
        assertEquals("att-1", plan.history.first().attemptId)
        assertEquals("G0 通过", plan.history.first().message)
        assertEquals("2026-11-19 09:00 北京时间", ledgerTimeLabel(plan.history.first().createdAt))
    }

    @Test
    fun edgeTableAndCyclesRemainSafeToDisplay() {
        val plan = PlanApi.parsePlan(JSONObject("""{"id":"edges","title":"边表","nodes":[{"id":"a","title":"甲"},{"id":"b","title":"乙"}],"dependencies":[{"from":"a","to":"b"}]}"""))
        assertEquals(listOf("a"), plan.nodes[1].dependencies)
        assertEquals(mapOf("a" to 0, "b" to 1), planDagDepths(plan.nodes))
        val cycle = listOf(
            PlanNode("a", "甲", dependencies = listOf("b")),
            PlanNode("b", "乙", dependencies = listOf("a"))
        )
        assertEquals(setOf("a", "b"), planDagDepths(cycle).keys)
    }

    @Test
    fun startScheduleAndReassignUsePlanEndpoints() {
        LedgerTestServer { request ->
            when {
                request.path.endsWith("/start") -> LedgerTestResponse("""{"id":"plan-1","title":"计划","status":"running","nodes":[{"id":"n","title":"节点"}]}""")
                request.path.endsWith("/schedule") -> LedgerTestResponse(JSONObject(request.body).put("id", "plan-1").put("title", "计划").toString())
                request.path.endsWith("/reassign") -> LedgerTestResponse(JSONObject(request.body).put("id", "plan-1").put("title", "计划").toString())
                else -> LedgerTestResponse("""{"items":[]}""")
            }
        }.use { server ->
            assertEquals("running", PlanApi.start(server.url, "plan-1").status)
            assertEquals("/api/v1/plans/plan-1/start", server.requests.last().path)
            PlanApi.schedule(server.url, "plan-1", "2026-11-19T23:00:00+08:00")
            assertEquals("2026-11-19T23:00:00+08:00", server.requests.last().json().getString("scheduled_at"))
            PlanApi.reassign(server.url, "plan-1", "node 1", PlanTarget("deck", "kimi"))
            assertEquals("/api/v1/plans/plan-1/nodes/node 1/reassign", server.requests.last().path)
            assertEquals("deck", server.requests.last().json().getString("host"))
            assertEquals("kimi", server.requests.last().json().getString("agent"))
        }
    }

    @Test
    fun conflict409RetainsEveryMissingDependencyAndApproval() {
        LedgerTestServer { LedgerTestResponse("""{
          "detail":"计划暂不可启动",
          "missing_dependencies":[{"node_id":"n2","reason":"上游 n1 尚未完成"},"n3"],
          "approval_required":true
        }""", 409) }.use { server ->
            val error = assertFailsWith<PlanStartConflictException> { PlanApi.start(server.url, "plan-1") }
            assertEquals("计划暂不可启动", error.conflict.message)
            assertEquals(listOf("上游 n1 尚未完成（n2）", "n3", "计划尚未获得批准"), error.conflict.missing)
            assertEquals(listOf("n2"), error.conflict.nodeIds)
            assertTrue(error.conflict.approvalRequired)
        }
    }

    @Test
    fun freeWindowAndCustomTimeUseBeijingOffset() {
        assertEquals("2026-11-19T23:00:00+08:00", planScheduleIso("2026-11-19 23:00"))
        assertEquals("2026-11-19 23:00", nextFreeWindow(java.time.LocalDateTime.of(2026, 11, 19, 15, 0)))
        assertEquals("2026-11-20 23:00", nextFreeWindow(java.time.LocalDateTime.of(2026, 11, 19, 23, 30)))
        assertFailsWith<java.time.format.DateTimeParseException> { planScheduleIso("2026-11-31 23:00") }
    }

    @Test
    fun missingPlanApiShowsUnavailableStateAndDemoOnlyWhenExplicit(): Unit = kotlinx.coroutines.runBlocking {
        LedgerTestServer { LedgerTestResponse("""{"detail":"Not Found"}""", 404) }.use { server ->
            // FIX-31：404 不再自动降级演示数据，改为明确不可用空态。
            val state = PlanState { server.url }
            state.reload()
            assertFalse(state.demoMode)
            assertTrue(state.apiUnavailable)
            assertEquals(0, state.items.size)
            // 显式开启演示模式后仍可交互预览。
            try {
                state.setDemoModeEnabled(true)
                state.reload()
                assertTrue(state.demoMode)
                assertTrue(state.items.size >= 7, "demo items=${state.items.map { it.id to it.status }} error=${state.error}")
                assertFalse(state.start(state.items.first { it.id == "demo-pending" }), "pending start error=${state.error} conflict=${state.startConflict}")
                assertFalse(state.startConflict == null)
                assertEquals("计划尚未获得批准", state.startConflict?.missing?.single())
                assertTrue(state.start(state.items.first { it.id == "demo-parked" }))
                assertTrue(state.runningView)
                assertEquals("running", state.selectedPlan?.status)
                assertFalse(state.selectedPlan?.canEditAssignments() ?: true)
                assertTrue(state.message?.contains("未向账本派发") == true)
            } finally {
                state.setDemoModeEnabled(false)
            }
        }
    }
}
