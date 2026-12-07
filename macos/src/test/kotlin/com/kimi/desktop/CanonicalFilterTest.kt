package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import org.json.JSONObject

/**
 * 桥 canonical 记录（wire_canonical.read_page）渲染过滤回归：
 * 正文流只允许 user/assistant 文本；thinking 角色透传给 UI 折叠块；
 * tool 记录透传给工具卡片，原始 JSON 绝不以正文气泡呈现。
 */
class CanonicalFilterTest {

    private fun record(role: String, text: String, extra: JSONObject? = null): JSONObject {
        val o = JSONObject()
            .put("id", "t1")
            .put("role", role)
            .put("content", org.json.JSONArray().put(JSONObject().put("type", "text").put("text", text)))
            .put("created_at", "2026-11-25T18:00:00+08:00")
        extra?.let { for (k in it.keySet()) o.put(k, it.get(k)) }
        return o
    }

    @Test
    fun `assistant 正文原样透传（含 markdown）`() {
        val md = "## 标题\n\n- 列表\n\n```\ncode\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        val m = Api.parseCanonicalItem(record("assistant", md))
        assertNotNull(m)
        assertEquals("assistant", m.role)
        assertEquals(md, m.text)
    }

    @Test
    fun `thinking 角色透传但不进正文角色`() {
        val think = "Let me analyze the window state. The output shows multiple windows..."
        val m = Api.parseCanonicalItem(record("thinking", think))
        assertNotNull(m)
        // 角色必须是 thinking（UI 折叠块），绝不能被归并为 assistant 正文
        assertEquals("thinking", m.role)
        assertEquals(think, m.text)
    }

    @Test
    fun `tool 记录以 tool 角色透传，原始 JSON 不作 assistant 正文`() {
        // 本会话实证：get_app_state 的 {"output": "{\"window_id\":14897,...}" 原始 JSON
        val rawJson = "{\"output\": \"{\\\"window_id\\\":14897,\\\"app\\\":\\\"Finder\\\"}\"}"
        val m = Api.parseCanonicalItem(record("tool", rawJson))
        assertNotNull(m)
        assertEquals("tool", m.role)
        // 透传记录保留 role=tool（UI 据此走卡片/摘要行），绝不归并为 assistant 正文
        assertTrue(m.role != "assistant")
    }

    @Test
    fun `tool 记录携带 tool_name 时透传供卡片标题`() {
        val extra = JSONObject().put("tool_name", "get_app_state").put("tool_done", true)
        val m = Api.parseCanonicalItem(record("tool", "{\"window_id\":1}", extra))
        assertNotNull(m)
        assertEquals("tool", m.role)
        assertEquals("get_app_state", m.toolName)
        assertTrue(m.toolDone)
    }

    @Test
    fun `未知角色整条隐藏`() {
        assertNull(Api.parseCanonicalItem(record("system", "metadata")))
        assertNull(Api.parseCanonicalItem(record("usage", "{}")))
    }

    @Test
    fun `幻影注入 user 文本整条隐藏`() {
        assertNull(Api.parseCanonicalItem(record("user", "<system-reminder>date changed</system-reminder>")))
        assertNull(Api.parseCanonicalItem(record("user", "  <cron-fire job=1>")))
    }

    @Test
    fun `空文本且无图片整条隐藏`() {
        assertNull(Api.parseCanonicalItem(record("assistant", "")))
    }

    @Test
    fun `user 正文原样透传`() {
        val m = Api.parseCanonicalItem(record("user", "帮我看下这个报错"))
        assertNotNull(m)
        assertEquals("user", m.role)
        assertEquals("帮我看下这个报错", m.text)
    }
}
