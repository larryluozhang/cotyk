package com.kimi.mobile

import org.json.JSONObject

/** 桥下发的会话能力快照：三态值归一（supported / degraded / unsupported），未知值按 unsupported。 */
object SessionCapabilities {
    private val STATES = setOf("supported", "degraded", "unsupported")

    fun parseFromStatusOp(op: JSONObject): Map<String, String>? {
        val caps = op.optJSONObject("capabilities")
            ?: op.optJSONObject("payload")?.optJSONObject("capabilities")
            ?: return null
        return parse(caps)
    }

    fun parseFromSessionDetail(detailData: JSONObject?): Map<String, String>? {
        return parse(detailData?.optJSONObject("capabilities") ?: return null)
    }

    fun isCompactSupported(caps: Map<String, String>?): Boolean {
        return caps == null || caps["compact"] != "unsupported"
    }

    fun filterSlashCommands(commands: List<String>, caps: Map<String, String>?): List<String> {
        return if (isCompactSupported(caps)) commands else commands.filter { it != "/compact" }
    }

    fun filterCompactInList(
        commands: List<Pair<String, String>>,
        caps: Map<String, String>?
    ): List<Pair<String, String>> {
        return if (isCompactSupported(caps)) commands else commands.filter {
            it.first.substringBefore(' ').substringBefore('\n').lowercase() != "/compact"
        }
    }

    private fun parse(caps: JSONObject): Map<String, String> {
        val out = LinkedHashMap<String, String>()
        val keys = caps.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            val raw = caps.opt(key)
            val state = if (raw is String) raw.trim().lowercase() else ""
            out[key] = if (state in STATES) state else "unsupported"
        }
        return out
    }
}
