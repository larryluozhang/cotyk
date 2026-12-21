package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import org.json.JSONObject

/**
 * FIX-ACTIVE-SYSTEM（2026-12-16）：服务端 active 文本为系统注入（<notification> 后台任务回调 /
 * <system-reminder> / <cron-fire>）时，此前 promptText 滤成空串 → active=null → 对话页轮询
 * 误判「busy 消失」把「工作中」误清（日志实证：prompts body=951B 而 RECONCILE active=null）。
 * 修复：active 对象存在即产出 system=true 的 QueuedPrompt，忙闲判定只认 active 是否存在。
 */
class ActiveSystemPromptTest {

    private fun prompt(id: String, text: String): JSONObject = JSONObject()
        .put("prompt_id", id)
        .put("created_at", "2026-12-16T14:37:55Z")
        .put("content", org.json.JSONArray().put(JSONObject().put("type", "text").put("text", text)))

    @Test
    fun `native 后台任务失败通知作为 active 时仍判忙（system=true）`() {
        // 实证形状：kimi 原生服务把 task:bash-xxx:failed 通知作为 active 下发
        val data = JSONObject()
            .put("queued", org.json.JSONArray())
            .put("active", prompt("task:bash-ir65xa9n:failed",
                "<notification id=\"task:bash-ir65xa9n:failed\" category=\"task\" type=\"task.failed\">任务失败</notification>"))
        val q = Api.parsePromptQueue(data)
        val active = q.active
        assertNotNull(active, "active 对象存在即忙，绝不因幻影文本被滤空")
        assertTrue(active.system)
        assertEquals("", active.text)
        assertEquals("task:bash-ir65xa9n:failed", active.id)
    }

    @Test
    fun `system-reminder 与 cron-fire active 同样判忙`() {
        for (text in listOf("<system-reminder>date changed</system-reminder>", "  <cron-fire job=1>")) {
            val data = JSONObject()
                .put("queued", org.json.JSONArray())
                .put("active", prompt("p-$text".take(12), text))
            val q = Api.parsePromptQueue(data)
            assertNotNull(q.active)
            assertTrue(q.active.system)
        }
    }

    @Test
    fun `普通用户 active 原样透传不标 system`() {
        val data = JSONObject()
            .put("queued", org.json.JSONArray())
            .put("active", prompt("p1", "帮我看下这个报错"))
        val active = Api.parsePromptQueue(data).active
        assertNotNull(active)
        assertFalse(active.system)
        assertEquals("帮我看下这个报错", active.text)
    }

    @Test
    fun `active 为 null 才是空闲`() {
        val data = JSONObject()
            .put("queued", org.json.JSONArray())
            .put("active", JSONObject.NULL)
        assertNull(Api.parsePromptQueue(data).active)
    }

    @Test
    fun `空 active 对象也按忙处理（对象存在即忙）`() {
        val data = JSONObject()
            .put("queued", org.json.JSONArray())
            .put("active", JSONObject().put("prompt_id", "x").put("content", org.json.JSONArray()))
        val active = Api.parsePromptQueue(data).active
        assertNotNull(active)
        assertTrue(active.system)
    }

    @Test
    fun `queued 中的幻影条目不显示（保持旧行为）`() {
        val data = JSONObject()
            .put("queued", org.json.JSONArray().put(prompt("q1", "<system-reminder>x</system-reminder>")))
            .put("active", prompt("a1", "真正在跑的"))
        val q = Api.parsePromptQueue(data)
        assertTrue(q.queued.isEmpty())
        assertEquals("真正在跑的", q.active?.text)
    }

    @Test
    fun `reconcileHistory 遇 system active 计会话忙且不建执行中气泡`() {
        val state = AppState()
        state.pendingEchoes.add(PendingEcho("e1", "s1", "我的回显", queued = true, createdAt = System.currentTimeMillis() - 120_000))
        val sysActive = Api.QueuedPrompt("", "2026-12-16T14:37:55Z", "task:bash-ir65xa9n:failed", system = true)
        state.reconcileHistory(
            listOf(ChatMessage("m1", "assistant", "hi")),
            "s1",
            emptyList(),
            sysActive
        )
        // system active 不建「执行中」用户气泡（幻影文本不显示成用户消息）
        assertTrue(state.messages.none { it.executing })
        // 但也绝不标「未送达」：会话仍忙（不属于 executable idle）
        assertTrue(state.pendingEchoes.single().undelivered.not(), "system active ≠ 空闲，不能标未送达")
    }

    @Test
    fun `hook_result 前缀剥离后历史能确认回显且顺序正常`() {
        val hook = "<hook_result hook_event=\"UserPromptSubmit\">\n<<<HANDOFF\n# 交接\nHANDOFF>>>\n</hook_result>\n"
        val parsed = Api.parseCanonicalItem(JSONObject()
            .put("id", "u1").put("role", "user")
            .put("content", org.json.JSONArray().put(JSONObject().put("type", "text").put("text", hook + "我的回显")))
            .put("created_at", "2026-12-21T10:00:00Z"))
        assertEquals("我的回显", parsed?.text)

        val state = AppState()
        state.pendingEchoes.add(PendingEcho("e1", "s1", "我的回显", queued = false, createdAt = 1_000L))
        state.reconcileHistory(
            listOf(
                ChatMessage("u1", "user", parsed!!.text, timeMillis = 1_000L),
                ChatMessage("a1", "assistant", "收到", timeMillis = 2_000L)
            ),
            "s1", emptyList()
        )
        assertTrue(state.pendingEchoes.isEmpty(), "历史确认后回显必须移除，不得堆在列表尾部")
        assertEquals(listOf("u1", "a1"), state.messages.map { it.id })
    }
}
