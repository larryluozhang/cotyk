package com.kimi.mobile

import androidx.appcompat.app.AlertDialog
import org.json.JSONObject
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.DatePicker
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.TimePicker
import android.widget.Toast
import java.time.LocalDate
import java.time.LocalTime
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/** 计划详情：DAG 简版 + 三区块（定时 / 派工对象 / 合同摘要）+ 启动按钮（409 弹缺项）。
 *  端点真实能力对照账本 api.py：
 *  - POST /plans/{prefix}/schedule（run_mode/run_at/assigned_route）→ 已接入，定时可配；
 *  - POST /plans/{prefix}/nodes/{node}/reassign（host+backend）→ 已接入，节点行长按改派；
 *  - contract 要点：详情端点只回 allowed_paths（stages），prompt/gates/attempt 历史无端点 → 显"账本未提供"。 */
class PlanDetailActivity : CotykActivity() {

    companion object {
        const val EXTRA_PLAN_PREFIX = "plan_prefix"
    }

    private val loadExecutor: ExecutorService = Executors.newSingleThreadExecutor()

    /** 当前详情（改派/定时用）；null = 详情端点未部署（404），操作入口关闭 */
    private var detail: JSONObject? = null

    /** 派工目录（host×backend 对）：eligible-targets 优先，详情 nodes/stages 兜底 */
    private var routeCatalog: List<Pair<String, String>> = emptyList()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_plan_detail)

        val prefix = intent.getStringExtra(EXTRA_PLAN_PREFIX) ?: ""
        findViewById<Button>(R.id.btnStart).setOnClickListener { startPlan(prefix) }
        findViewById<Button>(R.id.btnSchedule).setOnClickListener { showScheduleDialog(prefix) }
        loadDetail(prefix)
    }

    /** 详情加载：优先 GET /api/v1/plans/{prefix}（含 nodes 渲染 DAG 简版），404 时展示降级卡字段 */
    private fun loadDetail(prefix: String) {
        loadExecutor.submit {
            var fetched: JSONObject? = null
            var fallback: PlanItem? = null
            var error: String? = null
            try {
                fetched = Api.fetchPlanDetail(prefix)
            } catch (e: ApiException) {
                if (e.httpCode != 404) error = e.message
            } catch (e: Exception) {
                error = e.message
            }
            if (fetched == null && error == null) {
                try {
                    fallback = Api.plansFromInbox(Api.fetchInbox())
                        .firstOrNull { it.planId == prefix || prefix.startsWith(it.planId) }
                } catch (_: Exception) {
                }
            }
            // 派工目录：eligible-targets（需 ledger token）失败则用详情/兜底字段合成
            var catalog: List<Pair<String, String>>? = null
            try {
                catalog = Api.fetchEligibleTargets()
            } catch (_: Exception) {
            }
            runOnUiThread {
                detail = fetched
                routeCatalog = catalog ?: PlanUi.routesFromDetail(
                    fetched?.optJSONArray("nodes") ?: fetched?.optJSONArray("plan_nodes"),
                    fetched?.optJSONArray("stages"))
                    .ifEmpty { listOf("mac" to "kimi", "mac" to "codex", "146" to "kimi", "deck" to "codex") }
                render(prefix, fetched, fallback, error)
            }
        }
    }

    private fun render(prefix: String, detail: JSONObject?, fallback: PlanItem?, error: String?) {
        val tvTitle = findViewById<TextView>(R.id.tvTitle)
        val tvMeta = findViewById<TextView>(R.id.tvMeta)
        val nodesBox = findViewById<LinearLayout>(R.id.nodesBox)
        nodesBox.removeAllViews()

        // 长按复制：标题复制原文，单号复制纯 ID（prefix，无前后缀）
        tvTitle.setOnLongClickListener { copyToClipboard(this, tvTitle.text); true }
        tvMeta.setOnLongClickListener { copyToClipboard(this, prefix); true }

        if (error != null) {
            tvTitle.text = prefix
            tvMeta.text = "加载失败：$error"
            renderScheduleBlock(null)
            findViewById<TextView>(R.id.tvRoute).text = "加载失败，派工对象未知"
            findViewById<TextView>(R.id.tvContract).text = "加载失败，合同信息未知"
            return
        }

        if (detail != null) {
            tvTitle.text = detail.optString("objective", "").ifEmpty { prefix }
            tvMeta.text = metaLine(detail)
            renderScheduleBlock(detail)
            renderContractBlock(detail)
            val nodes = detail.optJSONArray("nodes") ?: detail.optJSONArray("plan_nodes")
            if (nodes != null) {
                renderRouteBlock(detail, nodes)
                for (i in 0 until nodes.length()) {
                    val n = nodes.optJSONObject(i) ?: continue
                    nodesBox.addView(nodeRow(prefix, n))
                }
            } else {
                findViewById<TextView>(R.id.tvRoute).text = "账本未提供（服务端未返回 nodes）"
                nodesBox.addView(hintRow("节点数据缺席（服务端未返回 nodes）"))
            }
        } else {
            val item = fallback
            tvTitle.text = item?.objective?.ifEmpty { prefix } ?: prefix
            tvMeta.text = if (item != null)
                "状态 ${item.status} · 节点 ${item.stageCount}" +
                    (if (item.runMode.isNotEmpty()) " · ${item.runMode}" else "") +
                    (if (item.reason.isNotEmpty()) "\n${item.reason}" else "")
            else "详情端点未部署（GET /api/v1/plans/{prefix} 404），仅展示列表卡信息"
            renderScheduleBlock(null)
            findViewById<TextView>(R.id.tvRoute).text =
                "详情端点未部署（404），派工对象仅列表卡可见：${item?.runMode ?: ""}"
            findViewById<TextView>(R.id.tvContract).text = "详情端点未部署（404），账本未提供"
            nodesBox.addView(hintRow("DAG 详情端点未部署，暂无法渲染节点；改派/定时需详情端点"))
        }
    }

    /** 区块一：定时。run_at 北京时间展示；仅未启动且 materialized 的计划开放配置（与账本 configure_run 一致） */
    private fun renderScheduleBlock(d: JSONObject?) {
        val tvSchedule = findViewById<TextView>(R.id.tvSchedule)
        val btn = findViewById<Button>(R.id.btnSchedule)
        if (d == null) {
            tvSchedule.text = "账本未提供（详情端点未部署）"
            btn.isEnabled = false
            btn.text = "设置定时（需详情端点）"
            return
        }
        val runMode = d.optString("run_mode", "")
        val runAt = d.optString("run_at", "")
        val started = d.optString("started_at", "").isNotEmpty()
        val status = d.optString("status", "")
        tvSchedule.text = buildString {
            append("模式：")
            append(when (runMode) {
                "scheduled" -> "定时"
                "manual" -> "手动"
                "auto" -> "自动"
                else -> runMode.ifEmpty { "账本未提供" }
            })
            append(" · 定时：")
            append(if (runAt.isNotEmpty()) PlanUi.formatRunAtBeijing(runAt) else "未设置")
        }
        val configurable = !started && status == "materialized"
        btn.isEnabled = configurable
        btn.text = when {
            configurable -> "设置定时"
            started || status in listOf("running", "done", "completed", "failed") -> "已启动，不可改定时"
            else -> "状态 $status，不可配置发布"
        }
    }

    /** 区块三：合同摘要。allowed_paths 详情端点有；prompt/gates/attempt 历史账本无端点 → "账本未提供" */
    private fun renderContractBlock(d: JSONObject) {
        val sb = StringBuilder()
        val stages = d.optJSONArray("stages")
        val paths = LinkedHashSet<String>()
        if (stages != null) {
            for (i in 0 until stages.length()) {
                val s = stages.optJSONObject(i) ?: continue
                val arr = s.optJSONArray("allowed_paths") ?: continue
                for (j in 0 until arr.length()) {
                    val p = arr.optString(j, "")
                    if (p.isNotEmpty()) paths.add(p)
                }
            }
        }
        sb.append("允许路径：").append(if (paths.isEmpty()) "账本未提供" else paths.joinToString("、"))
        sb.append("\nprompt 摘要：账本未提供（详情端点无 prompt 字段）")
        sb.append("\ngates：账本未提供（详情端点无 gates 字段）")
        sb.append("\nattempt 历史：账本未提供（详情端点无 attempt 字段）")
        val token = when {
            d.has("approval_token") && d.optBoolean("approval_token", false) -> "已持有审批 token"
            d.has("approval_token") -> "无审批 token"
            else -> "账本未提供"
        }
        sb.append("\n审批 token：").append(token)
        val tv = findViewById<TextView>(R.id.tvContract)
        tv.text = sb.toString()
        tv.setOnLongClickListener { copyToClipboard(this, tv.text); true }
    }

    /** 区块二：派工对象。汇总各节点 assigned_route；节点可改派时提示长按操作 */
    private fun renderRouteBlock(d: JSONObject, nodes: org.json.JSONArray) {
        val sb = StringBuilder()
        for (i in 0 until nodes.length()) {
            val n = nodes.optJSONObject(i) ?: continue
            val title = n.optString("title", "").ifEmpty { n.optString("node_id", "") }
            val route = n.optString("assigned_route", "")
                .ifEmpty { listOf(n.optString("host", ""), n.optString("backend", "")).filter { it.isNotEmpty() }.joinToString(":") }
            val status = n.optString("status", "")
            sb.append(title).append(" → ").append(route.ifEmpty { "账本未提供" })
            if (status.isNotEmpty()) sb.append("（${PlanUi.nodeStatusLabel(status)}）")
            sb.append('\n')
        }
        val canReassign = d.optString("started_at", "").isEmpty()
        if (canReassign && routeCatalog.isNotEmpty()) {
            sb.append("\n长按节点行可改派（可选：")
            sb.append(routeCatalog.joinToString("、") { "${it.first}:${it.second}" })
            sb.append("）")
        } else if (!canReassign) {
            sb.append("\n计划已启动，节点改派须走运行期流程（账本限制）")
        }
        val tv = findViewById<TextView>(R.id.tvRoute)
        tv.text = sb.toString().trimEnd()
        tv.setOnLongClickListener { copyToClipboard(this, tv.text); true }
    }

    private fun metaLine(detail: JSONObject): String {
        val parts = ArrayList<String>()
        val status = detail.optString("status_label", "").ifEmpty { detail.optString("status", "") }
        val statusText = PlanUi.nodeStatusLabel(status)
        if (status.isNotEmpty()) parts.add("状态 $statusText")
        val revision = detail.optInt("revision", 0)
        if (revision > 0) parts.add("rev$revision")
        val item = PlanItem(
            planId = detail.optString("plan_id", ""),
            status = detail.optString("status", ""),
            statusLabel = detail.optString("status_label", ""),
            runMode = detail.optString("run_mode", ""),
            runAt = detail.optString("run_at", ""),
            startedAt = detail.optString("started_at", ""),
            completedAt = detail.optString("completed_at", "")
        )
        val schedule = PlanUi.scheduleLine(item)
        if (schedule.isNotEmpty()) parts.add(schedule)
        val route = detail.optString("assigned_route", "")
        if (route.isNotEmpty()) parts.add(route)
        return parts.joinToString(" · ")
    }

    /** 单节点行：标题 + 状态（语义色）+ 依赖缩进 + 派发目标 host:backend（assigned_route 优先）+ repo 缩写 + 未满足依赖灰显。
     *  点击弹改派对话框（详情已加载且计划未启动时）。 */
    private fun nodeRow(prefix: String, n: JSONObject): View {
        val row = TextView(this)
        val title = n.optString("title", "").ifEmpty { n.optString("node_id", "") }
        val deps = n.optJSONArray("depends_on") ?: n.optJSONArray("dependencies")
        val unmet = n.optBoolean("deps_unsatisfied", n.optBoolean("blocked", false))
        val indent = if (deps != null && deps.length() > 0) "  ".repeat(deps.length().coerceAtMost(4)) + "↳ " else ""
        val status = n.optString("status", "")
        val colorRes = when {
            unmet -> R.color.text_disabled
            status in listOf("done", "completed", "merged") -> R.color.status_success
            status == "running" -> R.color.accent
            status == "failed" -> R.color.error
            else -> R.color.status_info
        }
        val target = n.optString("assigned_route", "")
            .ifEmpty { listOf(n.optString("host", ""), n.optString("backend", "")).filter { it.isNotEmpty() }.joinToString(":") }
        val repo = n.optString("repo", "")
        val extras = ArrayList<String>()
        if (target.isNotEmpty()) extras.add("→ $target")
        if (repo.isNotEmpty()) extras.add(repo.substringAfterLast('/').substringAfterLast('\\'))
        if (status.isNotEmpty()) extras.add("[${PlanUi.nodeStatusLabel(status)}]")
        row.text = indent + title + (if (extras.isEmpty()) "" else "  " + extras.joinToString(" · "))
        row.setTextColor(getColor(colorRes))
        row.textSize = 15f
        row.setPadding(dp(16), dp(8), dp(16), dp(8))
        row.gravity = Gravity.CENTER_VERTICAL
        row.setOnClickListener {
            val d = detail
            if (d != null && d.optString("started_at", "").isEmpty()) {
                showReassignDialog(prefix, title, target)
            } else {
                Toast.makeText(this, "计划已启动或详情未加载，不可改派", Toast.LENGTH_SHORT).show()
            }
        }
        return row
    }

    private fun hintRow(text: String): View = TextView(this).apply {
        this.text = text
        setTextColor(getColor(R.color.text_muted))
        textSize = 13f
        setPadding(dp(16), dp(12), dp(16), dp(12))
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    /** 改派对话框：host×backend 两级选择器（选项来自派工目录），确认后 POST reassign */
    private fun showReassignDialog(planPrefix: String, nodeTitle: String, currentRoute: String) {
        val hosts = routeCatalog.map { it.first }.distinct()
        val backends = routeCatalog.map { it.second }.distinct()
        if (hosts.isEmpty() || backends.isEmpty()) {
            Toast.makeText(this, "派工目录为空，无法改派", Toast.LENGTH_SHORT).show()
            return
        }
        val curHost = currentRoute.substringBefore(':', "")
        val curBackend = currentRoute.substringAfter(':', "")
        val hostPicker = androidx.appcompat.widget.AppCompatSpinner(this).also { spinner ->
            spinner.adapter = android.widget.ArrayAdapter(
                this, android.R.layout.simple_spinner_dropdown_item,
                hosts.map { h -> if (h == curHost) "$h（当前）" else h })
        }
        val backendPicker = androidx.appcompat.widget.AppCompatSpinner(this).also { spinner ->
            spinner.adapter = android.widget.ArrayAdapter(
                this, android.R.layout.simple_spinner_dropdown_item,
                backends.map { b -> if (b == curBackend) "$b（当前）" else b })
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(12), dp(20), 0)
            addView(TextView(this@PlanDetailActivity).apply {
                text = "节点 $nodeTitle（当前 ${currentRoute.ifEmpty { "未设置" }}）"
                setTextColor(getColor(R.color.text_secondary))
                textSize = 13f
            })
            addView(TextView(this@PlanDetailActivity).apply { text = "主机：" })
            addView(hostPicker)
            addView(TextView(this@PlanDetailActivity).apply { text = "后端：" })
            addView(backendPicker)
        }
        AlertDialog.Builder(this)
            .setTitle("改派节点")
            .setView(box)
            .setPositiveButton("改派") { _, _ ->
                val host = hosts[hostPicker.selectedItemPosition.coerceAtMost(hosts.size - 1)]
                val backend = backends[backendPicker.selectedItemPosition.coerceAtMost(backends.size - 1)]
                doReassign(planPrefix, nodeTitle, host, backend)
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun doReassign(planPrefix: String, nodeTitle: String, host: String, backend: String) {
        Toast.makeText(this, "改派中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val message = try {
                Api.reassignPlanNode(planPrefix, nodeTitle, host, backend)
                "已改派到 $host:$backend"
            } catch (e: ApiException) {
                when (e.httpCode) {
                    404 -> "改派失败：端点未部署或节点不存在"
                    409 -> "改派失败：${e.message}"
                    401, 403 -> "改派失败：无权限（HTTP ${e.httpCode}），需在设置页配置账本 token"
                    else -> "改派失败：${e.message}"
                }
            } catch (e: Exception) {
                "改派失败：${e.message}"
            }
            runOnUiThread {
                Toast.makeText(this, message, Toast.LENGTH_LONG).show()
                loadDetail(planPrefix)
            }
        }
    }

    /** 定时对话框：日期 + 时间选择，按北京时间（UTC+8）拼 ISO 提交 POST /plans/{prefix}/schedule */
    private fun showScheduleDialog(planPrefix: String) {
        val d = detail ?: return
        val existing = PlanUi.formatRunAtBeijing(d.optString("run_at", ""))
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(12), dp(20), 0)
        }
        if (existing.isNotEmpty()) {
            box.addView(TextView(this).apply {
                text = "当前定时：$existing"
                setTextColor(getColor(R.color.text_secondary))
                textSize = 13f
            })
        }
        val datePicker = DatePicker(this)
        val timePicker = TimePicker(this)
        timePicker.setIs24HourView(true)
        box.addView(TextView(this).apply { text = "日期（北京时间）：" })
        box.addView(datePicker)
        box.addView(TextView(this).apply { text = "时间（北京时间）：" })
        box.addView(timePicker)
        AlertDialog.Builder(this)
            .setTitle("设置定时启动")
            .setView(box)
            .setPositiveButton("确定") { _, _ ->
                val date = LocalDate.of(datePicker.year, datePicker.month + 1, datePicker.dayOfMonth)
                val time = LocalTime.of(timePicker.hour, timePicker.minute)
                // 北京时间 = UTC+8，ISO 带偏移提交（账本 run_at 存 ISO，含时区偏移）
                val iso = java.time.OffsetDateTime.of(date, time, java.time.ZoneOffset.ofHours(8))
                    .toString()
                doSchedule(planPrefix, iso)
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun doSchedule(planPrefix: String, isoRunAt: String) {
        Toast.makeText(this, "提交定时…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val message = try {
                Api.schedulePlan(planPrefix, "scheduled", isoRunAt)
                "已定时：${PlanUi.formatRunAtBeijing(isoRunAt)}"
            } catch (e: ApiException) {
                when (e.httpCode) {
                    404 -> "定时失败：端点未部署"
                    409 -> "定时失败：${e.message}"
                    401, 403 -> "定时失败：无权限（HTTP ${e.httpCode}），需在设置页配置账本 token"
                    else -> "定时失败：${e.message}"
                }
            } catch (e: Exception) {
                "定时失败：${e.message}"
            }
            runOnUiThread {
                Toast.makeText(this, message, Toast.LENGTH_LONG).show()
                loadDetail(planPrefix)
            }
        }
    }

    /** 启动：POST /plans/{prefix}/start；409 把缺项弹给用户 */
    private fun startPlan(prefix: String) {
        Toast.makeText(this, "启动中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val result = try {
                Api.startPlan(prefix)
            } catch (e: Exception) {
                null
            }
            runOnUiThread {
                when {
                    result == null -> Toast.makeText(this, "启动失败", Toast.LENGTH_LONG).show()
                    result.ok -> {
                        Toast.makeText(this, "已启动", Toast.LENGTH_LONG).show()
                        loadDetail(prefix)
                    }
                    result.missing.isNotEmpty() -> AlertDialog.Builder(this)
                        .setTitle("启动被拦：缺项（点击条目可复制）")
                        .setItems(result.missing.toTypedArray()) { _, which ->
                            copyToClipboard(this, result.missing[which])
                        }
                        .setPositiveButton("知道了", null)
                        .show()
                    else -> Toast.makeText(this, "启动被拦：${result.message}", Toast.LENGTH_LONG).show()
                }
            }
        }
    }
}
