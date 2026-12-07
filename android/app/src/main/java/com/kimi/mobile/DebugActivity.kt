package com.kimi.mobile

import android.content.Intent
import android.os.Bundle
import android.widget.Button
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast

/** AND-RT-06：实时性调试页——KPI 四时间戳环形缓冲 + 电池基线展示，支持导出最近 200 条 */
class DebugActivity : CotykActivity() {

    private lateinit var tvContent: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val pad = (16 * resources.displayMetrics.density).toInt()
        val root = ScrollView(this)
        val col = android.widget.LinearLayout(this).apply {
            orientation = android.widget.LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
        }
        tvContent = TextView(this).apply {
            textSize = 12f
            setTextColor(0xFFE0E0E0.toInt())
            typeface = android.graphics.Typeface.MONOSPACE
        }
        col.addView(tvContent)
        col.addView(Button(this).apply {
            text = "电池基线打点（息屏前/后各一次）"
            setOnClickListener { batteryMark() }
        })
        col.addView(Button(this).apply {
            text = "导出最近 200 条"
            setOnClickListener { export() }
        })
        col.addView(Button(this).apply {
            text = "刷新"
            setOnClickListener { refresh() }
        })
        root.addView(col)
        setContentView(root)
        title = "实时性调试"
        refresh()
    }

    override fun onResume() { super.onResume(); refresh() }

    private fun refresh() {
        val sb = StringBuilder("== KPI 最近记录 ==\n")
        val recs = KpiRecorder.snapshot()
        if (recs.isEmpty()) sb.append("（暂无记录）\n")
        // 环形缓冲尾部（最新）优先展示
        for (r in recs.asReversed()) {
            fun d(t: Long) = if (t > 0) "${t - r.clientReceivedAt}ms" else "-"
            sb.append("[${r.path}] ${r.event} recv=${d(r.clientReceivedAt)} " +
                "applied=+${d(r.clientAppliedAt)} rendered=+${d(r.clientRenderedAt)}\n")
        }
        sb.append("\n== ").append(KpiRecorder.summaryText())
        sb.append("\n== Push 通道（AND-RT-06B）==\n")
        sb.append("• ").append(PushChannelManager.lastReason).append('\n')
        sb.append("• 兜底退避曲线：${ChatActivity.FALLBACK_POLL_START_MS / 1000}s 起步，" +
            "+${ChatActivity.FALLBACK_POLL_STEP_MS / 1000}s/次，封顶 ${ChatActivity.FALLBACK_POLL_MAX_MS / 1000}s；" +
            "息屏降级短轮询 ${ChatActivity.BG_POLL_INTERVAL_MS / 1000}s × ${ChatActivity.BG_POLL_MAX_RUNS} 次封顶\n")
        sb.append("\n== ").append(KpiRecorder.batteryBaselineReport())
        tvContent.text = sb.toString()
    }

    /** AND-RT-06B：读 BatteryManager 电量计与百分比打点，息屏前/后各一次即出对比段 */
    private fun batteryMark() {
        try {
            val bm = getSystemService(android.os.BatteryManager::class.java)
            val uah = bm.getLongProperty(android.os.BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER)
            val pct = bm.getIntProperty(android.os.BatteryManager.BATTERY_PROPERTY_CAPACITY)
            KpiRecorder.recordBattery(uah, pct)
            Toast.makeText(this, "已打点：${uah}µAh / ${pct}%", Toast.LENGTH_SHORT).show()
            refresh()
        } catch (e: Exception) {
            Toast.makeText(this, "打点失败：${e.message}", Toast.LENGTH_LONG).show()
        }
    }

    private fun export() {
        try {
            val send = Intent(Intent.ACTION_SEND).apply {
                type = "text/plain"
                putExtra(Intent.EXTRA_TEXT, KpiRecorder.exportText())
                putExtra(Intent.EXTRA_SUBJECT, "kimi-mobile KPI 导出")
            }
            startActivity(Intent.createChooser(send, "导出 KPI 记录"))
        } catch (e: Exception) {
            Toast.makeText(this, "导出失败：${e.message}", Toast.LENGTH_LONG).show()
        }
    }
}
