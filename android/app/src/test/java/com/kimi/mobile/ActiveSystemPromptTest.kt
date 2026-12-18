package com.kimi.mobile

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/**
 * FIX-ACTIVE-SYSTEM（对等桌面端 2026-12-16）：kimi 原生服务把后台任务回调通知
 * （<notification id="task:bash-xxx:failed" …>）作为会话 active prompt 下发时，
 * 此前文本会被当幻影滤空 → active=null → 对话页轮询误判「busy 消失」把「工作中」误清。
 * 修复：active 对象存在即忙——文本全为系统注入时产出 QueuedPrompt(system=true, text="")，
 * 绝不返回 null。纯 JVM 单测（JSONObject，不依赖 Robolectric）。
 */
@RunWith(RobolectricTestRunner::class)
class ActiveSystemPromptTest {

    private fun prompt(id: String, text: String): JSONObject = JSONObject()
        .put("prompt_id", id)
        .put("created_at", "2026-12-16T14:37:55Z")
        .put("content", JSONArray().put(JSONObject().put("type", "text").put("text", text)))

    private fun data(queued: List<JSONObject>, active: Any?): JSONObject {
        val arr = JSONArray()
        queued.forEach { arr.put(it) }
        return JSONObject().put("queued", arr).put("active", active ?: JSONObject.NULL)
    }

    @Test
    fun nativeNotificationActiveCountsAsBusyWithSystemFlag() {
        val d = data(
            emptyList(),
            prompt(
                "task:bash-ir65xa9n:failed",
                "<notification id=\"task:bash-ir65xa9n:failed\" category=\"task\" type=\"task.failed\">任务失败</notification>"
            )
        )
        val q = Api.parsePromptQueue(d)
        val active = q.active
        assertNotNull("active 对象存在即忙，不能因幻影文本被滤空而返回 null", active)
        assertTrue(active!!.system)
        assertEquals("", active.text)
        assertEquals("task:bash-ir65xa9n:failed", active.id)
    }

    @Test
    fun systemReminderAndCronFireActiveAlsoBusy() {
        for (text in listOf("<system-reminder>date changed</system-reminder>", "  <cron-fire job=1>")) {
            val q = Api.parsePromptQueue(data(emptyList(), prompt("p1", text)))
            assertNotNull(q.active)
            assertTrue(q.active!!.system)
        }
    }

    @Test
    fun normalUserActivePassesThroughWithoutSystemFlag() {
        val q = Api.parsePromptQueue(data(emptyList(), prompt("p1", "帮我看下这个报错")))
        val active = q.active
        assertNotNull(active)
        assertFalse(active!!.system)
        assertEquals("帮我看下这个报错", active.text)
    }

    @Test
    fun nullActiveMeansIdle() {
        val q = Api.parsePromptQueue(data(emptyList(), null))
        assertNull(q.active)
    }

    @Test
    fun emptyActiveObjectStillBusy() {
        val active = JSONObject().put("prompt_id", "x").put("content", JSONArray())
        val q = Api.parsePromptQueue(data(emptyList(), active))
        assertNotNull(q.active)
        assertTrue(q.active!!.system)
    }

    @Test
    fun phantomQueuedItemsHidden() {
        val q = Api.parsePromptQueue(
            data(listOf(prompt("q1", "<system-reminder>x</system-reminder>")), prompt("a1", "真正在跑的"))
        )
        assertTrue(q.queued.isEmpty())
        assertEquals("真正在跑的", q.active?.text)
    }

    @Test
    fun busySemanticsHoldForSystemActive() {
        // 与 ChatActivity 闲→忙/忙→闲判定同口径：active != null || queued 非空
        val sys = Api.parsePromptQueue(data(emptyList(), prompt("n1", "<notification id=\"x\">y</notification>")))
        assertTrue(sys.active != null || sys.queued.isNotEmpty())
        val idle = Api.parsePromptQueue(data(emptyList(), null))
        assertFalse(idle.active != null || idle.queued.isNotEmpty())
    }
}
