package com.kimi.desktop

import org.json.JSONObject

object SessionCapabilities {
    private val knownStates = setOf("supported", "degraded", "unsupported")

    fun parse(op: JSONObject): Map<String, String>? {
        val capabilities = op.optJSONObject("payload")?.optJSONObject("capabilities")
            ?: op.optJSONObject("capabilities")
            ?: return null
        val parsed = linkedMapOf<String, String>()
        val keys = capabilities.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            val value = capabilities.opt(key)?.toString()?.lowercase() ?: ""
            parsed[key] = if (value in knownStates) value else "unsupported"
        }
        return parsed
    }

    fun sessionIdOf(op: JSONObject): String {
        val payload = op.optJSONObject("payload")
        return op.optString("sessionId").ifEmpty {
            op.optString("session_id").ifEmpty {
                payload?.optString("sessionId", "")?.ifEmpty {
                    payload.optString("session_id", "")
                } ?: ""
            }
        }
    }

    fun isCompactSupported(caps: Map<String, String>?): Boolean =
        caps == null || caps["compact"] != "unsupported"

    fun shouldShowCompactCommand(caps: Map<String, String>?): Boolean =
        isCompactSupported(caps)

    fun filterSlashCommands(names: List<String>, caps: Map<String, String>?): List<String> =
        if (shouldShowCompactCommand(caps)) names else names.filterNot { it == "/compact" }
}

class ProviderEventRateLimiter(private val maxPerSecond: Int = 3) {
    private val timestamps = ArrayDeque<Long>()

    @Synchronized
    fun allow(nowMs: Long): Boolean {
        while (timestamps.isNotEmpty() && nowMs - timestamps.first() >= 1000L) {
            timestamps.removeFirst()
        }
        if (timestamps.size >= maxPerSecond) return false
        timestamps.addLast(nowMs)
        return true
    }
}
