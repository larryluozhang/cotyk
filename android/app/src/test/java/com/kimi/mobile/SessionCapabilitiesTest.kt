package com.kimi.mobile

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class SessionCapabilitiesTest {
    @Test
    fun parseFromStatusOp_readsTopLevelAndPayloadCapabilities() {
        val top = SessionCapabilities.parseFromStatusOp(
            JSONObject()
                .put("op", "session.status")
                .put("sessionId", "s1")
                .put("capabilities", JSONObject().put("compact", "supported"))
        )
        assertEquals(mapOf("compact" to "supported"), top)

        val nested = SessionCapabilities.parseFromStatusOp(
            JSONObject()
                .put("payload", JSONObject().put("capabilities", JSONObject().put("compact", "degraded")))
        )
        assertEquals(mapOf("compact" to "degraded"), nested)
    }

    @Test
    fun parseFromStatusOp_normalizesInvalidValues() {
        val caps = SessionCapabilities.parseFromStatusOp(
            JSONObject().put(
                "capabilities",
                JSONObject()
                    .put("compact", "nope")
                    .put("fork", "SUPPORTED")
                    .put("archive", "  degraded  ")
                    .put("unknown", 1)
            )
        )
        assertEquals(
            mapOf("compact" to "unsupported", "fork" to "supported", "archive" to "degraded", "unknown" to "unsupported"),
            caps
        )
    }

    @Test
    fun parseFromStatusOp_missingCapabilitiesReturnsNull() {
        assertNull(SessionCapabilities.parseFromStatusOp(JSONObject().put("op", "session.status")))
        assertNull(
            SessionCapabilities.parseFromStatusOp(
                JSONObject().put("payload", JSONObject().put("other", "value"))
            )
        )
        assertNull(
            SessionCapabilities.parseFromStatusOp(
                JSONObject().put("payload", JSONObject().put("capabilities", JSONObject.NULL))
            )
        )
        assertEquals(emptyMap<String, String>(), SessionCapabilities.parseFromStatusOp(JSONObject().put("capabilities", JSONObject())))
    }

    @Test
    fun parseFromSessionDetail_readsOptionalCapabilities() {
        val caps = SessionCapabilities.parseFromSessionDetail(
            JSONObject()
                .put("id", "s1")
                .put("capabilities", JSONObject().put("compact", "unsupported"))
        )
        assertEquals(mapOf("compact" to "unsupported"), caps)
        assertNull(SessionCapabilities.parseFromSessionDetail(JSONObject().put("id", "s1")))
        assertNull(
            SessionCapabilities.parseFromSessionDetail(
                JSONObject().put("id", "s1").put("capabilities", JSONObject.NULL)
            )
        )
        assertEquals(emptyMap<String, String>(), SessionCapabilities.parseFromSessionDetail(JSONObject().put("capabilities", JSONObject())))
        assertNull(SessionCapabilities.parseFromSessionDetail(null))
    }

    @Test
    fun isCompactSupported_treatsUnknownAsSupported() {
        assertTrue(SessionCapabilities.isCompactSupported(null))
        assertFalse(SessionCapabilities.isCompactSupported(mapOf("compact" to "unsupported")))
        assertTrue(SessionCapabilities.isCompactSupported(mapOf("compact" to "supported")))
        assertTrue(SessionCapabilities.isCompactSupported(mapOf("compact" to "degraded")))
    }

    @Test
    fun filterSlashCommands_hidesCompactOnlyWhenUnsupported() {
        val commands = listOf("/compact", "/archive", "/fork")
        assertEquals(commands, SessionCapabilities.filterSlashCommands(commands, null))
        assertEquals(commands, SessionCapabilities.filterSlashCommands(commands, mapOf("compact" to "supported")))
        assertEquals(
            listOf("/archive", "/fork"),
            SessionCapabilities.filterSlashCommands(commands, mapOf("compact" to "unsupported"))
        )
    }

    @Test
    fun filterCompactInList_preservesCommandDescriptions() {
        val commands = listOf(
            "/compact" to "压缩当前会话历史",
            "/archive" to "归档会话"
        )
        assertEquals(commands, SessionCapabilities.filterCompactInList(commands, null))
        assertEquals(
            listOf("/archive" to "归档会话"),
            SessionCapabilities.filterCompactInList(commands, mapOf("compact" to "unsupported"))
        )
        assertEquals(
            listOf("/archive" to "归档会话"),
            SessionCapabilities.filterCompactInList(
                listOf("/compact " to "压缩当前会话历史", "/archive" to "归档会话"),
                mapOf("compact" to "unsupported")
            )
        )
    }
}
