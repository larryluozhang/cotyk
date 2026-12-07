package com.kimi.mobile

import android.content.Context

/** 计划区共享渲染语义（对齐桌面 FIX-31：运行中/已完成/待启动/已过期；炭黑系语义色） */
object PlanUi {

    /** 状态 → (chip 文案, 语义色)；blocked > 已过期 > status_label/status 语义 */
    fun statusChip(ctx: Context, item: PlanItem): Pair<String, Int> {
        if (item.blocked) return "被拦" to ctx.getColor(R.color.error)
        if (item.isExpired()) return "已过期" to ctx.getColor(R.color.text_disabled)
        val key = item.statusLabel.ifEmpty { item.status }
        return when (key) {
            "running" -> "执行中" to ctx.getColor(R.color.accent)
            "done", "completed" -> "已完成" to ctx.getColor(R.color.status_success)
            "awaiting_approval" -> "待批准" to ctx.getColor(R.color.status_warning)
            "materialized", "pending", "scheduled" -> "待启动" to ctx.getColor(R.color.status_info)
            "failed" -> "失败" to ctx.getColor(R.color.error)
            else -> key.ifEmpty { "未知" } to ctx.getColor(R.color.text_muted)
        }
    }

    /** 调度/时间行：定时 @ HH:mm / 手动 / 自动 + 启动/完成时间；已过期置首 */
    fun scheduleLine(item: PlanItem): String {
        val parts = ArrayList<String>()
        if (item.isExpired()) parts.add("已过期")
        when (item.runMode) {
            "scheduled" -> {
                val at = parseIsoTime(item.runAt)
                parts.add(if (at != null) "定时 @ %02d:%02d".format(at.hour, at.minute) else "定时")
            }
            "manual" -> parts.add("手动")
            "auto" -> parts.add("自动")
        }
        parseIsoTime(item.startedAt)?.let { parts.add("启动于 ${fmt(it)}") }
        parseIsoTime(item.completedAt)?.let { parts.add("完成于 ${fmt(it)}") }
        return parts.joinToString(" · ")
    }

    /** 节点状态 → 中文标签 */
    fun nodeStatusLabel(status: String): String = when (status) {
        "running" -> "执行中"
        "done", "completed", "merged" -> "已完成"
        "pending", "scheduled", "materialized" -> "待启动"
        "failed" -> "失败"
        else -> status
    }

    /** ISO 时间 → 北京时间（UTC+8）展示文案；空/解析失败返回原串，null 返回 ""。
     *  全局时间规矩：展示一律北京时间并注明时区。 */
    fun formatRunAtBeijing(iso: String): String {
        if (iso.isBlank()) return ""
        val t = parseIsoTime(iso) ?: return iso
        val bj = t.withZoneSameInstant(java.time.ZoneOffset.ofHours(8))
        return "%d-%02d-%02d %02d:%02d 北京时间".format(
            bj.year, bj.monthValue, bj.dayOfMonth, bj.hour, bj.minute)
    }

    /** 详情 nodes + stages 合成的派工目录兜底（eligible-targets 不可用时）：
     *  去重的 host×backend 对。 */
    fun routesFromDetail(nodes: org.json.JSONArray?, stages: org.json.JSONArray?): List<Pair<String, String>> {
        val out = LinkedHashSet<Pair<String, String>>()
        (nodes ?: org.json.JSONArray()).let { a ->
            for (i in 0 until a.length()) {
                val n = a.optJSONObject(i) ?: continue
                val host = n.optString("host", "")
                val backend = n.optString("backend", "").ifEmpty { n.optString("agent", "") }
                if (host.isNotEmpty() && backend.isNotEmpty()) out.add(host to backend)
            }
        }
        (stages ?: org.json.JSONArray()).let { a ->
            for (i in 0 until a.length()) {
                val s = a.optJSONObject(i) ?: continue
                val host = s.optString("host", "")
                val backend = s.optString("backend", "")
                if (host.isNotEmpty() && backend.isNotEmpty()) out.add(host to backend)
            }
        }
        return out.toList()
    }

    private fun fmt(t: java.time.ZonedDateTime): String =
        "%d-%d %02d:%02d".format(t.monthValue, t.dayOfMonth, t.hour, t.minute)
}
