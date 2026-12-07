package com.kimi.desktop

import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

class LedgerStateTest {
    @Test
    fun captureAndBatchPlanUpdateVisibleState() = runBlocking {
        val stored = mutableListOf<JSONObject>()
        LedgerTestServer { request ->
            when {
                request.method == "POST" && request.path == "/api/v1/ideas" -> {
                    val idea = request.json().put("id", "idea-${stored.size + 1}").put("status", "inbox")
                    stored.add(idea)
                    LedgerTestResponse(idea.toString(), 201)
                }
                request.path.endsWith("/triage") -> {
                    val ids = request.json().getJSONArray("ids").toList()
                    stored.filter { it.getString("id") in ids }.forEach { it.put("status", "planned").put("linked_task_id", "draft-1") }
                    LedgerTestResponse("""{"ok":true,"linked_task_id":"draft-1"}""")
                }
                else -> LedgerTestResponse(JSONObject().put("items", JSONArray(stored)).toString())
            }
        }.use { server ->
            val state = IdeasState { server.url }
            state.draft = "  原文第一条  "
            assertTrue(state.capture())
            state.draft = "第二条"
            assertTrue(state.capture())
            assertEquals("", state.draft)
            assertEquals(2, state.visibleItems.size)
            assertEquals("  原文第一条  ", state.items.first { it.id == "idea-1" }.content)
            state.changeTriageMode(true)
            state.toggleSelectAll()
            assertEquals(2, state.selectedIds.size)
            assertTrue(state.triage(IdeaTriageAction.Plan, "一句话计划"))
            assertTrue(state.visibleItems.isEmpty())
            assertTrue(state.message.orEmpty().startsWith("已落入计划"))
            assertTrue(state.selectedIds.isEmpty())
            assertFalse(state.triageMode)
            state.selectFilter(IdeaFilter.Planned)
            assertEquals(2, state.visibleItems.size)
            assertTrue(state.visibleItems.all { it.linkedTaskId == "draft-1" })
        }
    }

    @Test
    fun failedCaptureKeepsOriginalDraftForRetry() = runBlocking {
        LedgerTestServer { LedgerTestResponse("""{"detail":"账本暂不可用"}""", 503) }.use { server ->
            val state = IdeasState { server.url }
            val original = "  不可丢失的想法  "
            state.draft = original
            assertFalse(state.capture())
            assertEquals(original, state.draft)
            assertTrue(state.items.isEmpty())
            assertFalse(state.saving)
            assertTrue(state.error.orEmpty().contains("账本暂不可用"))
        }
    }

    @Test
    fun failedPlanKeepsSelectionAndDoesNotClaimSuccess() = runBlocking {
        LedgerTestServer { request ->
            if (request.path.endsWith("/triage")) LedgerTestResponse("""{"detail":"计划生成失败"}""", 409)
            else LedgerTestResponse("""{"items":[{"id":"idea-1","content":"原文","status":"inbox"}]}""")
        }.use { server ->
            val state = IdeasState { server.url }
            state.reload()
            state.changeTriageMode(true)
            state.toggleSelectAll()
            assertFalse(state.triage(IdeaTriageAction.Plan))
            assertEquals(setOf("idea-1"), state.selectedIds)
            assertTrue(state.triageMode)
            assertEquals("inbox", state.items.single().status)
            assertEquals(null, state.message)
            assertFalse(state.triaging)
        }
    }

    @Test
    fun readAndNotifiedItemsNeverRingAgainAfterDisappearanceOrRestart() {
        var read = emptySet<String>()
        var notified = emptySet<String>()
        val tracker = InboxAttentionTracker(persist = { readKeys, notifiedKeys -> read = readKeys; notified = notifiedKeys })
        val first = InboxItem("agent_question", "medium", questionId = "q-1", question = "第一题")
        val second = InboxItem("agent_question", "medium", questionId = "q-2", question = "第二题")
        assertEquals(listOf(first, second), tracker.newItems("http://ledger:9300", listOf(first, second)))
        tracker.markRead("http://ledger:9300", listOf(first))
        assertTrue(tracker.isRead("http://ledger:9300", first))
        assertTrue(tracker.newItems("http://ledger:9300", emptyList()).isEmpty())
        assertTrue(tracker.newItems("http://ledger:9300", listOf(first, second)).isEmpty())
        val restarted = InboxAttentionTracker(read, notified)
        assertTrue(restarted.newItems("http://ledger:9300", listOf(first.copy(summary = "摘要已更新"), second)).isEmpty())
        assertEquals(listOf(first), restarted.newItems("http://different-ledger:9300", listOf(first)))
        assertEquals(listOf(first.copy(questionId = "q-3")), restarted.newItems("http://ledger:9300", listOf(first.copy(questionId = "q-3"))))
    }

    @Test
    fun openingInboxMarksVisibleGroupReadWithoutNotification(): Unit = runBlocking {
        val notifications = mutableListOf<List<InboxItem>>()
        LedgerTestServer { LedgerTestResponse("""{"items":[
            {"kind":"merge_approval","merge_request_id":"mr-1","task_title":"MR"},
            {"kind":"agent_question","question_id":"q-1","question":"问题"}
        ]}""") }.use { server ->
            val inbox = OwnerInboxState({ server.url }, notify = { notifications.add(it) })
            inbox.reload(visible = true)
            assertEquals(1, inbox.unreadCount)
            assertEquals(listOf("agent_question"), notifications.single().map { it.kind })
            inbox.selectedGroup = OwnerInboxGroup.Questions
            inbox.markVisibleRead()
            assertEquals(0, inbox.unreadCount)
            inbox.reload()
            assertEquals(1, notifications.size)
            assertNotNull(inbox.response)
        }
    }

    @Test
    fun changedPlanRevisionIsANewApprovalButTokenRefreshIsNot() {
        val tracker = InboxAttentionTracker()
        val plan = InboxItem("plan_approval", "high", planId = "plan-1", revision = 1, approvalToken = "token-1")
        assertEquals(1, tracker.newItems("ledger", listOf(plan)).size)
        assertTrue(tracker.newItems("ledger", listOf(plan.copy(approvalToken = "token-2"))).isEmpty())
        assertEquals(1, tracker.newItems("ledger", listOf(plan.copy(revision = 2))).size)
    }

    @Test
    fun captureDuringReloadIsNotOverwrittenByOlderList() = runBlocking {
        val started = CountDownLatch(1)
        val release = CountDownLatch(1)
        LedgerTestServer { request ->
            if (request.method == "GET") {
                started.countDown()
                release.await(5, TimeUnit.SECONDS)
                LedgerTestResponse("""{"items":[]}""")
            } else LedgerTestResponse(request.json().put("id", "idea-new").put("status", "inbox").toString(), 201)
        }.use { server ->
            val state = IdeasState { server.url }
            val reload = launch { state.reload() }
            assertTrue(withContext(Dispatchers.IO) { started.await(5, TimeUnit.SECONDS) })
            state.draft = "刷新途中捕获的创意"
            assertTrue(state.capture())
            release.countDown()
            reload.join()
            assertEquals("刷新途中捕获的创意", state.items.single().content)
        }
    }

    @Test
    fun switchingLedgerClearsOldItemsButKeepsUnsentDraft() = runBlocking {
        LedgerTestServer { LedgerTestResponse("""{"items":[{"id":"old-idea","content":"旧账本"}]}""") }.use { server ->
            val state = IdeasState { server.url }
            state.reload()
            state.draft = "尚未提交的草稿"
            state.changeTriageMode(true)
            state.toggleSelectAll()
            state.clearLedgerData()
            assertTrue(state.items.isEmpty())
            assertTrue(state.selectedIds.isEmpty())
            assertFalse(state.triageMode)
            assertEquals("尚未提交的草稿", state.draft)
        }
    }
}
