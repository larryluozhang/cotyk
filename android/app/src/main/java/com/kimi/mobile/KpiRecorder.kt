package com.kimi.mobile

import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicLong

/**
 * AND-RT-06：实时性 KPI 四时间戳埋点 + 电池基线统计。
 *
 * 四时间戳：server_event_at / client_received_at / client_applied_at / client_rendered_at。
 * 覆盖两条路径：bridge（WS 帧）与 poll（HTTP 轮询对账）。
 * 环形缓冲最近 200 条，调试页（DebugActivity）查看/导出。
 *
 * 关联方式：ConnectionManager（桥路径）与 ChatActivity（渲染点）无法共享回调参数
 * （WsClient.Listener 接口不动），按 path+event 匹配「最早一条已 apply 未 render」的记录
 * 打 rendered_at；同类型事件高频到达时允许少量关联偏移，KPI 只看分布不受影响。
 */
object KpiRecorder {
    const val CAPACITY = 200

    class KpiRecord(
        val path: String,           // "bridge" | "poll"
        val event: String,          // "frame.upsert"/"frame.append"/"turn.state"/"work_changed"/"history"
        val serverEventAt: Long,    // 服务端事件时间（桥帧带 ts 则用之；否则=receivedAt）
        val clientReceivedAt: Long,
        var clientAppliedAt: Long = 0L,
        var clientRenderedAt: Long = 0L
    ) {
        val id: Long = idGen.incrementAndGet()
        companion object { private val idGen = AtomicLong(1) }
    }

    private val buffer = ArrayDeque<KpiRecord>()
    /** (path,event) -> 未渲染记录队列，rendered 匹配用 */
    private val pendingRender = ArrayDeque<KpiRecord>()

    // ---------- 电池基线（每会话，进程内累计；为后续 A/B 提供基线） ----------
    class SessionStats {
        var fgsStarts = 0
        var fgsStops = 0
        var reconnects = 0
        var polls = 0
        var firstActiveAt = 0L
        var lastActiveAt = 0L
    }
    private val sessions = ConcurrentHashMap<String, SessionStats>()

    private fun now(): Long = System.currentTimeMillis()

    // ---------- KPI 记录 ----------

    @Synchronized
    fun begin(path: String, event: String, serverEventAt: Long, receivedAt: Long = now()): KpiRecord {
        val rec = KpiRecord(path, event,
            if (serverEventAt > 0) serverEventAt else receivedAt, receivedAt)
        rec.clientAppliedAt = now() // 默认同点；apply 点显式 markApplied 覆盖
        while (buffer.size >= CAPACITY) buffer.pollFirst()
        buffer.addLast(rec)
        pendingRender.addLast(rec)
        return rec
    }

    @Synchronized
    fun markApplied(rec: KpiRecord) { rec.clientAppliedAt = now() }

    /** 按 path+event 匹配最早一条未渲染记录打 rendered_at（ChatActivity 渲染点调用） */
    @Synchronized
    fun markRendered(path: String, event: String) {
        val it = pendingRender.iterator()
        while (it.hasNext()) {
            val r = it.next()
            if (r.path == path && r.event == event) {
                r.clientRenderedAt = now()
                it.remove()
                return
            }
        }
    }

    fun snapshot(): List<KpiRecord> = synchronized(this) { buffer.toList() }

    // ---------- 电池基线 ----------

    fun onPoll(sessionId: String) { stats(sessionId).polls++ }
    fun onReconnect(sessionId: String) { stats(sessionId).reconnects++ }
    fun onFgStart(sessionId: String) { stats(sessionId).fgsStarts++ }
    fun onFgStop(sessionId: String) { stats(sessionId).fgsStops++ }

    // ---------- 电池基线 A/B（AND-RT-06B：息屏前后各打一点，调试页出对比报告） ----------
    class BatteryPoint(val at: Long, val chargeCounterUah: Long, val levelPct: Int)
    private val batteryPoints = ArrayDeque<BatteryPoint>()

    /** 息屏前/后各调用一次（设置-实时性调试页），保留最近 20 点支持多段对比 */
    @Synchronized
    fun recordBattery(chargeCounterUah: Long, levelPct: Int) {
        while (batteryPoints.size >= 20) batteryPoints.pollFirst()
        batteryPoints.addLast(BatteryPoint(now(), chargeCounterUah, levelPct))
    }

    /** 相邻两点一段：Δ电量/Δ百分比/时长/折算 µAh/h；两点即完成一次息屏 2h 前后对比 */
    @Synchronized
    fun batteryBaselineReport(): String {
        if (batteryPoints.isEmpty()) return "（尚无电池打点：息屏前、息屏后各打一点）"
        val pts = batteryPoints.toList()
        val df = SimpleDateFormat("MM-dd HH:mm:ss", Locale.US)
        val sb = StringBuilder("电池基线 A/B（相邻打点对比，时间为北京时间）\n")
        var i = 1
        while (i < pts.size) {
            val a = pts[i - 1]; val b = pts[i]
            val duah = b.chargeCounterUah - a.chargeCounterUah
            val hours = (b.at - a.at) / 3_600_000.0
            sb.append("• 段$i：${df.format(Date(a.at))} → ${df.format(Date(b.at))}" +
                "，Δ${duah}µAh（${b.levelPct - a.levelPct}%）" +
                if (hours > 0.01) String.format(Locale.US, "，%.2fµAh/h", duah / hours) else "")
            sb.append('\n')
            i++
        }
        if (pts.size == 1) sb.append("• 已打 1 点，息屏结束后再打 1 点即出对比\n")
        return sb.toString()
    }

    private fun stats(sessionId: String): SessionStats {
        val s = sessions.getOrPut(sessionId) { SessionStats() }
        if (s.firstActiveAt == 0L) s.firstActiveAt = now()
        s.lastActiveAt = now()
        return s
    }

    fun summaryText(): String {
        val sb = StringBuilder("电池基线（每会话，进程内）\n")
        if (sessions.isEmpty()) sb.append("（暂无数据）\n")
        for ((sid, s) in sessions) {
            sb.append("• ${sid.takeLast(8)}: FG起 ${s.fgsStarts}/停 ${s.fgsStops}，重连 ${s.reconnects}，轮询 ${s.polls}")
            if (s.firstActiveAt > 0) sb.append("，活跃 ${fmtTime(s.firstActiveAt)} 起")
            sb.append('\n')
        }
        return sb.toString()
    }

    // ---------- 导出 ----------

    fun exportText(): String {
        val df = SimpleDateFormat("MM-dd HH:mm:ss.SSS", Locale.US)
        fun f(t: Long) = if (t > 0) df.format(Date(t)) else "-"
        val sb = StringBuilder("KPI 四时间戳（最近 ${buffer.size} 条，北京时间展示由查看方处理）\n")
        sb.append("path\tevent\tserver_event_at\tclient_received_at\tclient_applied_at\tclient_rendered_at\n")
        for (r in snapshot()) {
            sb.append("${r.path}\t${r.event}\t${f(r.serverEventAt)}\t${f(r.clientReceivedAt)}\t${f(r.clientAppliedAt)}\t${f(r.clientRenderedAt)}\n")
        }
        sb.append('\n').append(summaryText())
        sb.append('\n').append(batteryBaselineReport())
        return sb.toString()
    }

    private fun fmtTime(t: Long): String = SimpleDateFormat("MM-dd HH:mm", Locale.US).format(Date(t))
}
