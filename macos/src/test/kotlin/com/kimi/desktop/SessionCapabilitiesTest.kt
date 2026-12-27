package com.kimi.desktop

import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class SessionCapabilitiesTest {
    @Test
    fun parseReadsFlatCapabilitiesAndNormalizesValues() {
        val caps = SessionCapabilities.parse(
            JSONObject().put(
                "capabilities",
                JSONObject()
                    .put("compact", "supported")
                    .put("nativeCommands", "degraded")
                    .put("unknown", "future")
                    .put("disabled", JSONObject.NULL)
            )
        )

        assertEquals(
            mapOf(
                "compact" to "supported",
                "nativeCommands" to "degraded",
                "unknown" to "unsupported",
                "disabled" to "unsupported"
            ),
            caps
        )
    }

    @Test
    fun parseReadsPayloadCapabilitiesAndReturnsNullWhenAbsent() {
        val nested = SessionCapabilities.parse(
            JSONObject().put(
                "payload",
                JSONObject().put("capabilities", JSONObject().put("compact", "UNSUPPORTED"))
            )
        )

        assertEquals(mapOf("compact" to "unsupported"), nested)
        assertNull(SessionCapabilities.parse(JSONObject().put("sessionId", "s1")))
    }

    @Test
    fun sessionIdSupportsFlatAndPayloadFields() {
        assertEquals("flat", SessionCapabilities.sessionIdOf(JSONObject().put("sessionId", "flat")))
        assertEquals("snake", SessionCapabilities.sessionIdOf(JSONObject().put("session_id", "snake")))
        assertEquals(
            "nested",
            SessionCapabilities.sessionIdOf(JSONObject().put("payload", JSONObject().put("sessionId", "nested")))
        )
    }

    @Test
    fun compactSupportFallsBackWhenCapabilitiesAreMissing() {
        assertTrue(SessionCapabilities.isCompactSupported(null))
        assertTrue(SessionCapabilities.isCompactSupported(mapOf("compact" to "supported")))
        assertTrue(SessionCapabilities.isCompactSupported(mapOf("compact" to "degraded")))
        assertFalse(SessionCapabilities.isCompactSupported(mapOf("compact" to "unsupported")))
    }

    @Test
    fun slashCommandFilteringRespectsCompactCapability() {
        val commands = listOf("/compact", "/archive", "/help")

        assertEquals(commands, SessionCapabilities.filterSlashCommands(commands, null))
        assertEquals(
            listOf("/archive", "/help"),
            SessionCapabilities.filterSlashCommands(commands, mapOf("compact" to "unsupported"))
        )
        assertEquals(
            commands,
            SessionCapabilities.filterSlashCommands(commands, mapOf("compact" to "degraded"))
        )
    }

    @Test
    fun providerEventRateLimiterAllowsThreePerSecond() {
        val limiter = ProviderEventRateLimiter(maxPerSecond = 3)

        assertTrue(limiter.allow(1_000L))
        assertTrue(limiter.allow(1_100L))
        assertTrue(limiter.allow(1_200L))
        assertFalse(limiter.allow(1_300L))
        assertTrue(limiter.allow(2_000L))
    }

    @Test
    fun wsClientDispatchesProviderEvent() {
        val received = mutableListOf<JSONObject>()
        val listener = object : WsClient.Listener {
            override fun onOpen() {}
            override fun onClosed() {}
            override fun onAuthError() {}
            override fun onError(message: String) {}
            override fun onWorkChanged(busy: Boolean) {}
            override fun onPhase(kind: String, stream: String) {}
            override fun onFrameUpsert(turnId: String, frameId: String, kind: String, role: String, text: String) {}
            override fun onFrameAppend(frameId: String, offset: Long, text: String) {}
            override fun onToolFrame(turnId: String, frameId: String, name: String, state: String, summary: String) {}
            override fun onTurnState(state: String, error: String?) {}
            override fun onTranscriptReset() {}
            override fun onSessionStatus(sessionStatus: JSONObject) {}
            override fun onProviderEvent(event: JSONObject) { received.add(event) }
        }
        val client = WsClient("http://127.0.0.1:1", "token", "s1", listener).apply { forceNewProtoForTest() }
        val event = JSONObject()
            .put("op", "provider.event")
            .put("sessionId", "s1")
            .put("event", "status")
            .put("data", JSONObject().put("text", "ready"))

        client.handleNew(
            JSONObject().put("type", "transcript.op").put("session_id", "s1").put("op", event)
        )

        assertEquals(1, received.size)
        assertEquals("s1", received.single().optString("sessionId"))
    }
}
