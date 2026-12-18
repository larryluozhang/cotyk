package com.kimi.mobile

import android.os.Bundle
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import java.time.OffsetDateTime
import java.time.format.DateTimeFormatter
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/** 待处理收件箱：跨主机待办聚合。按 kind 分组 Tab（待批准/待决策/待回答/异常），未知 kind 跳过不崩走通用卡 */
class InboxActivity : CotykActivity() {

    private data class Row(val item: InboxItem)

    /** 分组 Tab 定义：全部 + 四组；kind → 组映射（未知 kind 只出现在「全部」） */
    private val tabs: List<Pair<String, Set<String>>> = listOf(
        "全部" to emptySet(),
        "待批准" to setOf("merge_approval", "plan_approval", "batch_merge", "auto_merge", "g15_approval"),
        "待决策" to setOf("blocked_task", "plan_item"),
        "待回答" to setOf("contract_suggestions", "ideas_triage"),
        "异常" to setOf("lost_attempt", "lease_expired", "session_blocks")
    )
    private var activeTab = 0
    private var allItems: List<InboxItem> = emptyList()
    /** 自动合并放量状态（GET /auto-merge/status），shadow_progress 卡展示/按钮用 */
    private var autoMergeStatus: AutoMergeStatus? = null

    private class VH(v: View) : RecyclerView.ViewHolder(v) {
        val tvKindLabel: TextView = v.findViewById(R.id.tvKindLabel)
        val tvSeverity: TextView = v.findViewById(R.id.tvSeverity)
        val tvTaskTitle: TextView = v.findViewById(R.id.tvTaskTitle)
        val tvHostId: TextView = v.findViewById(R.id.tvHostId)
        val tvBody: TextView = v.findViewById(R.id.tvBody)
        val llmLlmReview: LinearLayout = v.findViewById(R.id.llmLlmReview)
        val tvLlmVerdict: TextView = v.findViewById(R.id.tvLlmVerdict)
        val tvLlmPrecheck: TextView = v.findViewById(R.id.tvLlmPrecheck)
        val tvLlmReason: TextView = v.findViewById(R.id.tvLlmReason)
        val tvLlmMeta: TextView = v.findViewById(R.id.tvLlmMeta)
        val actionRow: LinearLayout = v.findViewById(R.id.actionRow)
        val btnPrimary: Button = v.findViewById(R.id.btnActionPrimary)
        val btnSecondary: Button = v.findViewById(R.id.btnActionSecondary)
    }

    private inner class InboxAdapter : RecyclerView.Adapter<VH>() {
        private val rows = ArrayList<Row>()

        fun replace(items: List<InboxItem>) {
            rows.clear()
            rows.addAll(items.map { Row(it) })
            notifyDataSetChanged()
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
            val v = LayoutInflater.from(parent.context).inflate(R.layout.item_inbox, parent, false)
            return VH(v)
        }

        override fun onBindViewHolder(holder: VH, position: Int) {
            val item = rows[position].item
            holder.tvKindLabel.text = kindLabel(item)
            val color = severityColor(item.severity)
            holder.tvKindLabel.setTextColor(color)
            holder.tvSeverity.text = severityLabel(item.severity)
            holder.tvSeverity.setTextColor(color)
            holder.tvTaskTitle.text = cardTitle(item)
            holder.tvHostId.text = cardSubtitle(item)
            bindBody(holder, item)
            // merge_approval 点击进证据页；其余 kind 无详情页
            holder.itemView.setOnClickListener { v ->
                when (item.kind) {
                    "merge_approval" -> {
                        val ctx = v.context
                        ctx.startActivity(
                            Intent(ctx, EvidenceActivity::class.java)
                                .putExtra(EvidenceActivity.EXTRA_SESSION_ID, item.sessionId)
                                .putExtra(EvidenceActivity.EXTRA_HEAD_SHA, item.headSha)
                                .putExtra(EvidenceActivity.EXTRA_TARGET_BRANCH, item.targetBranch)
                                .putExtra(EvidenceActivity.EXTRA_MR_PREFIX, item.mrPrefix)
                                .putExtra(EvidenceActivity.EXTRA_SESSION_KEY, item.sessionKey)
                                .putExtra(EvidenceActivity.EXTRA_APPROVAL_TOKEN, item.approvalToken)
                        )
                    }
                    "ideas_triage" -> v.context.startActivity(Intent(v.context, IdeasActivity::class.java))
                    "plan_approval", "plan_item", "batch_merge" -> v.context.startActivity(
                        Intent(v.context, PlanDetailActivity::class.java)
                            .putExtra(PlanDetailActivity.EXTRA_PLAN_PREFIX, item.planId)
                    )
                }
            }
            // 长按复制：统一菜单（标题 | id前8位 / 纯单号 / 审批 token）
            holder.tvTaskTitle.setOnLongClickListener {
                showCopyMenu(it.context, cardTitle(item), copyableId(item), approvalToken(item))
            }
            holder.tvHostId.setOnLongClickListener {
                copyToClipboard(it.context, copyableId(item)); true
            }
            holder.itemView.setOnLongClickListener {
                showCopyMenu(it.context, cardTitle(item), copyableId(item), approvalToken(item))
            }
            // g15_approval 过期卡置灰不可点（含点击进详情）
            val expired = item.kind == "g15_approval" && isG15Expired(item)
            holder.itemView.isEnabled = !expired
            holder.itemView.alpha = if (expired) 0.5f else 1f
            bindActions(holder, item)
        }

        override fun getItemCount() = rows.size
    }

    /** 可复制单号：计划类取 plan_id，其余取 mr_prefix → task_id（纯 ID，无前后缀） */
    private fun copyableId(item: InboxItem): String = when (item.kind) {
        "plan_approval", "plan_item", "batch_merge" -> item.planId
        else -> item.mrPrefix.ifEmpty { item.taskId.ifEmpty { item.planId } }
    }

    /** 可复制审批凭证：G1.5 卡取 g15_token，其余取 inbox 下发的一次性 token */
    private fun approvalToken(item: InboxItem): String =
        if (item.kind == "g15_approval") item.g15Token else item.approvalToken

    /** 确认弹窗：带单号时加「复制单号」按钮，点击复制但不关框 */
    private fun confirmDialog(
        title: String,
        message: String,
        idToCopy: String?,
        positive: String,
        onPositive: () -> Unit
    ) {
        val builder = AlertDialog.Builder(this)
            .setTitle(title)
            .setMessage(message)
            .setPositiveButton(positive) { _, _ -> onPositive() }
            .setNegativeButton("取消", null)
        if (!idToCopy.isNullOrEmpty()) builder.setNeutralButton("复制单号", null)
        val dlg = builder.create()
        dlg.show()
        if (!idToCopy.isNullOrEmpty()) {
            dlg.getButton(AlertDialog.BUTTON_NEUTRAL)
                .setOnClickListener { copyToClipboard(this, idToCopy) }
        }
    }

    /** kind 相关主操作按钮；未知 kind 不加按钮（通用卡只读） */
    private fun bindActions(holder: VH, item: InboxItem) {
        when (item.kind) {
            "merge_approval" -> {
                showActions(holder)
                holder.btnPrimary.text = "批准"
                holder.btnPrimary.setOnClickListener { confirmApproval(item) }
                holder.btnSecondary.visibility = View.GONE
            }
            "plan_approval" -> {
                showActions(holder)
                holder.btnPrimary.text = "批准"
                holder.btnPrimary.setOnClickListener { confirmPlanAction(item, "approve", "批准") }
                holder.btnSecondary.visibility = View.VISIBLE
                holder.btnSecondary.text = "驳回"
                holder.btnSecondary.setOnClickListener { confirmPlanAction(item, "reject", "驳回") }
            }
            "batch_merge" -> {
                showActions(holder)
                holder.btnPrimary.text = "批准整批"
                holder.btnPrimary.setOnClickListener { confirmBatch(item) }
                holder.btnSecondary.visibility = View.GONE
            }
            "plan_item" -> {
                showActions(holder)
                holder.btnPrimary.text = "启动"
                holder.btnPrimary.setOnClickListener { startPlan(item) }
                holder.btnSecondary.visibility = View.GONE
            }
            "blocked_task" -> {
                showActions(holder)
                holder.btnPrimary.text = "重派"
                holder.btnPrimary.setOnClickListener { confirmTaskAction(item, "redispatch", "重派") }
                holder.btnSecondary.visibility = View.VISIBLE
                holder.btnSecondary.text = "取消"
                holder.btnSecondary.setOnClickListener { confirmTaskAction(item, "cancel", "取消") }
            }
            "lost_attempt", "lease_expired" -> {
                showActions(holder)
                holder.btnPrimary.text = "接管"
                holder.btnPrimary.setOnClickListener { confirmTaskAction(item, "takeover", "接管") }
                holder.btnSecondary.visibility = View.GONE
            }
            "g15_approval" -> {
                val expired = isG15Expired(item) || item.g15Token.isEmpty()
                showActions(holder)
                holder.btnPrimary.text = if (isG15Expired(item)) "已过期" else "批准"
                // CP-ANOMALY：命中 anomaly_flags 时按钮文案提示需确认
                if (!isG15Expired(item) && item.anomalyFlags.isNotEmpty()) holder.btnPrimary.text = "批准（需确认）"
                holder.btnPrimary.isEnabled = !expired
                holder.btnPrimary.alpha = if (expired) 0.5f else 1f
                holder.btnPrimary.setOnClickListener {
                    if (!expired) onG15ApproveClicked(item)
                    else Toast.makeText(holder.itemView.context, "G1.5 二次批准已过期，等待重新出卡", Toast.LENGTH_SHORT).show()
                }
                holder.btnSecondary.visibility = View.GONE
            }
            "ideas_triage" -> {
                showActions(holder)
                holder.btnPrimary.text = "去分诊"
                holder.btnPrimary.setOnClickListener { v ->
                    v.context.startActivity(Intent(v.context, IdeasActivity::class.java))
                }
                holder.btnSecondary.visibility = View.GONE
            }
            "auto_merge", "shadow_progress" -> bindAutoMergeActions(holder)
            else -> holder.actionRow.visibility = View.GONE
        }
    }

    /** 自动合并放量卡（FIX-AUTOM-1）：eligible 直接开 low canary（带二次确认）；
     *  未达标按钮置灰，点击 toast 还差几次；长按按钮走确认框兜底 */
    private fun bindAutoMergeActions(holder: VH) {
        val st = autoMergeStatus
        showActions(holder)
        holder.btnPrimary.text = "开启自动合并（low canary）"
        holder.btnSecondary.visibility = View.GONE
        if (st != null && st.canaryEnabled) {
            holder.btnPrimary.text = "已开启（low canary）"
            holder.btnPrimary.isEnabled = false
            holder.btnPrimary.alpha = 0.5f
            holder.btnPrimary.setOnClickListener(null)
            holder.btnPrimary.setOnLongClickListener(null)
            return
        }
        holder.btnPrimary.isEnabled = true
        holder.btnPrimary.alpha = 1f
        holder.btnPrimary.setOnLongClickListener {
            confirmEnableCanary(force = true)
            true
        }
        if (st != null && !st.eligible) {
            // 未达标：置灰外观，但保留点击提示还差几次
            holder.btnPrimary.alpha = 0.5f
            holder.btnPrimary.setOnClickListener { v ->
                val need = (st.shadowTarget - st.shadowTrueCount).coerceAtLeast(0)
                Toast.makeText(
                    v.context,
                    "影子观察未达标（${st.shadowTrueCount}/${st.shadowTarget}），还差 $need 次；长按按钮可强制开启",
                    Toast.LENGTH_LONG
                ).show()
            }
        } else {
            holder.btnPrimary.setOnClickListener { confirmEnableCanary() }
        }
    }

    /** 开启 canary 二次确认框。eligible 走正常门禁；force=长按强制（owner 通道，记审计） */
    private fun confirmEnableCanary(force: Boolean = false) {
        confirmDialog(
            if (force) "强制开启自动合并（owner）" else "开启自动合并",
            (if (force) "影子观察未达标，强制开启将记审计。仅自动合并 low tier，standard 及以上仍需人工批准。"
             else "确认开启 low canary？仅自动合并 low tier，standard 及以上仍需人工批准。"),
            null,
            "开启"
        ) {
            Toast.makeText(this, "提交中…", Toast.LENGTH_SHORT).show()
            loadExecutor.submit {
                val result = try {
                    // FIX-FORCE-FLAG：长按必须带 force=true，否则门禁未达标必被拒（原实现漏传=按钮变摆设）
                    Api.setAutoMergeCanary(enabled = true, force = force)
                    "已开启自动合并（low canary）"
                } catch (e: Exception) {
                    "开启失败：${e.message ?: e.javaClass.simpleName}"
                }
                handler.post {
                    Toast.makeText(this, result, Toast.LENGTH_LONG).show()
                    loadInbox()
                }
            }
        }
    }

    private fun showActions(holder: VH) {
        holder.actionRow.visibility = View.VISIBLE
        holder.btnPrimary.visibility = View.VISIBLE
    }

    private val handler = Handler(Looper.getMainLooper())
    private val loadExecutor: ExecutorService = Executors.newSingleThreadExecutor()
    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var adapter: InboxAdapter
    private lateinit var tvCounts: TextView
    private lateinit var emptyView: TextView
    private lateinit var tabRow: LinearLayout
    private lateinit var tvCompatBanner: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_inbox)

        swipeRefresh = findViewById(R.id.swipeRefresh)
        tvCounts = findViewById(R.id.tvCounts)
        CotykTypography.numeric(tvCounts)
        emptyView = findViewById(R.id.tvEmpty)
        tabRow = findViewById(R.id.tabRow)
        tvCompatBanner = findViewById(R.id.tvCompatBanner)
        val recycler = findViewById<RecyclerView>(R.id.recyclerInbox)
        recycler.layoutManager = LinearLayoutManager(this)
        adapter = InboxAdapter()
        recycler.adapter = adapter

        swipeRefresh.setOnRefreshListener { loadInbox() }
        swipeRefresh.setColorSchemeResources(R.color.primary)

        buildTabs()
        refreshCompatBanner()
        loadInbox()
    }

    /** 服务端版本联动：进 app / 刷新时探测一次（缓存到本次会话），有横幅则展示 */
    private fun refreshCompatBanner() {
        ServerVersion.refreshAsync(this) { banner ->
            if (isDestroyed) return@refreshAsync
            if (banner == null) {
                tvCompatBanner.visibility = View.GONE
            } else {
                tvCompatBanner.text = banner.text
                tvCompatBanner.visibility = View.VISIBLE
            }
        }
    }

    private fun buildTabs() {
        tabRow.removeAllViews()
        for ((index, tab) in tabs.withIndex()) {
            val chip = TextView(this)
            chip.text = tab.first
            chip.setPadding(dp(14), dp(6), dp(14), dp(6))
            chip.textSize = 13f
            chip.setOnClickListener {
                activeTab = index
                syncTabs()
                refilter()
            }
            chip.tag = index
            tabRow.addView(chip)
        }
        syncTabs()
    }

    private fun syncTabs() {
        for (i in 0 until tabRow.childCount) {
            val chip = tabRow.getChildAt(i) as TextView
            val active = i == activeTab
            chip.setTextColor(getColor(if (active) R.color.on_primary else R.color.text_secondary))
            chip.setBackgroundResource(if (active) R.drawable.btn_primary_gradient else R.drawable.bg_chip)
        }
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    override fun onResume() {
        super.onResume()
        // 从证据页/详情页返回后自动刷新
        loadInbox()
    }

    override fun onDestroy() {
        super.onDestroy()
        loadExecutor.shutdownNow()
    }

    /** MR 审批：POST /api/v1/approve {mr_prefix, token}（inbox 下发的一次性凭证） */
    private fun confirmApproval(item: InboxItem) {
        if (item.approvalToken.isEmpty()) {
            Toast.makeText(this, "缺少批准凭证", Toast.LENGTH_SHORT).show()
            return
        }
        confirmDialog(
            "批准合并",
            "确认批准 ${item.mrPrefix}（${item.taskTitle.ifEmpty { "无标题任务" }}）？",
            item.mrPrefix,
            "批准"
        ) { runAction("批准") { Api.approveInbox(item.mrPrefix, item.approvalToken) } }
    }

    /** 计划审批：POST /api/v1/plans/{prefix}/action {approve|reject, token} */
    private fun confirmPlanAction(item: InboxItem, action: String, label: String) {
        if (item.approvalToken.isEmpty()) {
            Toast.makeText(this, "缺少批准凭证", Toast.LENGTH_SHORT).show()
            return
        }
        confirmDialog(
            label,
            "确认对「${cardTitle(item)}」执行 $label？",
            item.planId,
            label
        ) { runAction(label) { Api.planAction(item.planId, action, item.approvalToken) } }
    }

    private fun confirmBatch(item: InboxItem) {
        if (item.approvalToken.isEmpty()) {
            Toast.makeText(this, "缺少批准凭证", Toast.LENGTH_SHORT).show()
            return
        }
        confirmDialog(
            "批组批准",
            "确认整批批准 ${item.planId}？",
            item.planId,
            "批准"
        ) { runAction("批组批准") { Api.mergeBatch(item.planId, item.approvalToken) } }
    }

    /** 计划启动：409 缺项弹给用户 */
    private fun startPlan(item: InboxItem) {
        Toast.makeText(this, "启动中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val result = try {
                Api.startPlan(item.planId)
            } catch (e: Exception) {
                null
            }
            handler.post {
                when {
                    result == null -> Toast.makeText(this, "启动失败", Toast.LENGTH_LONG).show()
                    result.ok -> {
                        Toast.makeText(this, "已启动", Toast.LENGTH_LONG).show()
                        loadInbox()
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

    /** G1.5 风险二次确认卡正文：risk_tier（红/黄分级色）+ hits 明细 + 过期时间；其他 kind 隐藏 */
    private fun bindBody(holder: VH, item: InboxItem) {
        if (item.kind != "g15_approval") {
            holder.tvBody.visibility = View.GONE
            bindLlmReview(holder, null)
            return
        }
        holder.tvBody.visibility = View.VISIBLE
        val lines = StringBuilder("风险分级：").append(riskTierLabel(item.riskTier))
        for (hit in item.riskHits) {
            lines.append("\n· ").append(hit.check)
            if (hit.severity.isNotEmpty()) lines.append("[").append(hit.severity).append("]")
            if (hit.detail.isNotEmpty()) lines.append("：").append(hit.detail)
        }
        if (item.riskHits.isEmpty()) lines.append("\n· （无明细）")
        lines.append("\n过期时间：").append(formatExpires(item.g15ExpiresAt.ifEmpty { item.approvalExpiresAt }))
        holder.tvBody.text = lines
        holder.tvBody.setTextColor(riskTierColor(item.riskTier))
        bindLlmReview(holder, item.llmReview)
    }

    /** LLM 预审意见渲染（样式对齐 desktop 定稿 548ad6d）：置于批准按钮上方，理由默认全文展开；review 为 null 时整块隐藏 */
    private fun bindLlmReview(holder: VH, review: LlmReview?) {
        if (review == null) {
            holder.llmLlmReview.visibility = View.GONE
            return
        }
        holder.llmLlmReview.visibility = View.VISIBLE
        holder.tvLlmVerdict.text = "LLM 预审 ${review.verdict.ifEmpty { "待定" }}"
        holder.tvLlmVerdict.setTextColor(llmVerdictColor(review.verdict))
        if (review.isPrecheck) {
            holder.tvLlmPrecheck.visibility = View.VISIBLE
            holder.tvLlmPrecheck.text = "预检"
        } else {
            holder.tvLlmPrecheck.visibility = View.GONE
        }
        if (review.reason.isNotEmpty()) {
            holder.tvLlmReason.visibility = View.VISIBLE
            holder.tvLlmReason.text = review.reason
        } else {
            holder.tvLlmReason.visibility = View.GONE
        }
        val meta = listOfNotNull(
            review.modelId.ifEmpty { null },
            review.elapsedS.takeIf { it.isNotEmpty() }?.let { "${it}s" }
        ).joinToString(" · ")
        if (meta.isNotEmpty()) {
            holder.tvLlmMeta.visibility = View.VISIBLE
            holder.tvLlmMeta.text = meta
        } else {
            holder.tvLlmMeta.visibility = View.GONE
        }
    }

    /** llm_review verdict 徽标配色（对齐 desktop）：APPROVE 绿 / REJECT 红 / 其他黄 */
    private fun llmVerdictColor(verdict: String): Int = getColor(
        when (verdict.uppercase()) {
            "APPROVE" -> R.color.status_success
            "REJECT" -> R.color.error
            else -> R.color.status_warning
        }
    )

    /** G1.5 过期判断：g15_expires_at（ISO 带时区）早于当前时间即过期；解析失败视为未过期（交由服务端 410 兜底） */
    private fun isG15Expired(item: InboxItem): Boolean {
        val iso = item.g15ExpiresAt.ifEmpty { item.approvalExpiresAt }
        if (iso.isEmpty()) return false
        return try {
            OffsetDateTime.parse(iso).toInstant().isBefore(java.time.Instant.now())
        } catch (e: Exception) {
            false
        }
    }

    /** risk_tier → 中文标签 */
    private fun riskTierLabel(tier: String): String = when (tier) {
        "critical" -> "critical（极高风险·红）"
        "high" -> "high（高风险·红）"
        "medium" -> "medium（中风险·黄）"
        "low" -> "low（低风险）"
        else -> tier.ifEmpty { "未知" }
    }

    /** risk_tier → 分级色：红（error）/黄（status_warning）/灰（text_muted） */
    private fun riskTierColor(tier: String): Int = getColor(
        when (tier) {
            "critical", "high" -> R.color.error
            "medium" -> R.color.status_warning
            else -> R.color.text_muted
        }
    )

    /** ISO 时间 → 北京时间展示文本（yyyy-MM-dd HH:mm:ss），解析失败原样返回 */
    private fun formatExpires(iso: String): String = try {
        OffsetDateTime.parse(iso).atZoneSameInstant(java.time.ZoneId.of("Asia/Shanghai"))
            .format(DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss"))
    } catch (e: Exception) {
        iso
    }

    /** G1.5 批准按钮入口（CP-ANOMALY）：命中 anomaly_flags → 显式确认弹窗；无命中走现有一键批准（无弹窗）。
     *  批2 请求始终带 kind=g15_approval（服务端对 approved 态 MR 收 merge_approval 会 409）。 */
    private fun onG15ApproveClicked(item: InboxItem) {
        if (item.g15Token.isEmpty()) {
            Toast.makeText(this, "缺少 G1.5 批准凭证", Toast.LENGTH_SHORT).show()
            return
        }
        if (item.anomalyFlags.isNotEmpty()) {
            showAnomalyConfirmDialog(item)
        } else {
            confirmG15(item)
        }
    }

    /** CP-ANOMALY 显式确认弹窗：标题「该单命中交付异常启发式」+ flag 列表（单行截断点击展开）
     *  + 理由输入（≥10字）+ 「确认合并/再想想」；服务端 409 detail 原样展示在底部，不关窗可改理由重试。
     *  internal 仅供回归测试直接驱动（G15ApproveTest）。 */
    internal fun showAnomalyConfirmDialog(item: InboxItem) {
        val view = LayoutInflater.from(this).inflate(R.layout.dialog_g15_anomaly, null)
        val tvFlags = view.findViewById<TextView>(R.id.tvAnomalyFlags)
        val etNote = view.findViewById<EditText>(R.id.etConfirmNote)
        val tvNoteError = view.findViewById<TextView>(R.id.tvNoteError)
        val tvServerDetail = view.findViewById<TextView>(R.id.tvServerDetail)

        // flag 单行截断可展开：默认每条最多一行（ellipsize end），点击整条列表切换全文
        fun renderFlags() {
            tvFlags.text = buildString {
                append("该 MR 命中以下交付异常启发式，批2 合并前需显式确认：")
                for (f in item.anomalyFlags) append("\n· ").append(f.display)
            }
        }
        renderFlags()
        var expanded = false
        tvFlags.setOnClickListener {
            expanded = !expanded
            if (expanded) {
                tvFlags.maxLines = Int.MAX_VALUE
                tvFlags.ellipsize = null
            } else {
                tvFlags.maxLines = 1
                tvFlags.ellipsize = TextUtils.TruncateAt.END
            }
            renderFlags()
        }

        val dialog = AlertDialog.Builder(this)
            .setTitle("该单命中交付异常启发式")
            .setView(view)
            .setPositiveButton("确认合并", null)
            .setNegativeButton("再想想", null)
            .create()
        dialog.show()

        val btnConfirm = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
        btnConfirm.setOnClickListener {
            val note = etNote.text.toString().trim()
            if (note.length < 10) {
                tvNoteError.visibility = View.VISIBLE
                return@setOnClickListener
            }
            tvNoteError.visibility = View.GONE
            btnConfirm.isEnabled = false
            tvServerDetail.visibility = View.GONE
            Toast.makeText(this, "提交批准中…", Toast.LENGTH_SHORT).show()
            loadExecutor.submit {
                val result = try {
                    makeG15ApproveCall(item, confirmAnomaly = true, confirmNote = note)
                    null
                } catch (e: Exception) {
                    e
                }
                handler.post {
                    when {
                        result == null -> {
                            Toast.makeText(this, "已放行，进入合并管道", Toast.LENGTH_LONG).show()
                            dialog.dismiss()
                            loadInbox()
                        }
                        result is ApiException && result.httpCode == 409 -> {
                            // 服务端提示即用户指引：detail 原样展示在对话框底部，按钮恢复可改理由重试
                            tvServerDetail.text = result.message
                            tvServerDetail.visibility = View.VISIBLE
                            btnConfirm.isEnabled = true
                        }
                        else -> {
                            tvServerDetail.text = "批准失败：${result.message ?: result.javaClass.simpleName}"
                            tvServerDetail.visibility = View.VISIBLE
                            btnConfirm.isEnabled = true
                        }
                    }
                }
            }
        }
    }

    /** G1.5 二次批准：POST /approve {mr_prefix, token, kind:"g15_approval"}；成功 toast「已放行，进入合并管道」并刷新 */
    private fun confirmG15(item: InboxItem) {
        val msg = buildString {
            append("确认批准「${item.taskTitle.ifEmpty { item.mrPrefix }}」？\n")
            append("风险分级：${riskTierLabel(item.riskTier)}")
            for (hit in item.riskHits) append("\n· ${hit.check}：${hit.detail}")
        }
        confirmDialog("风险二次确认", msg, item.mrPrefix, "批准") {
            submitG15Approve(item, confirmAnomaly = false, confirmNote = "")
        }
    }

    /** 批2 批准统一调用（两个入口共享）：POST /api/v1/approve
     *  {mr_prefix, token, kind:"g15_approval"}（+可选 confirm_anomaly/confirm_note）。
     *  非 2xx 时 Api.approveG15 抛 ApiException，message 即服务端 body.detail 原文
     *  （如「批2须显式确认:confirm_anomaly=true」「token 不匹配」），由调用方展示。 */
    private fun makeG15ApproveCall(
        item: InboxItem,
        confirmAnomaly: Boolean,
        confirmNote: String
    ) = Api.approveG15(
        mrPrefix = item.mrPrefix,
        token = item.g15Token,
        confirmAnomaly = confirmAnomaly,
        confirmNote = confirmNote
    )

    /** G1.5 批准请求提交：无 anomaly 一键路径；409（含 CP-ANOMALY 门槛）服务端 detail 弹出并刷新 */
    internal fun submitG15Approve(item: InboxItem, confirmAnomaly: Boolean, confirmNote: String) {
        Toast.makeText(this, "提交批准中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val result = try {
                makeG15ApproveCall(item, confirmAnomaly, confirmNote)
                "已放行，进入合并管道"
            } catch (e: ApiException) {
                // 409 等错误：detail 原样展示（服务端提示即用户指引）
                "批准失败：${e.message ?: "HTTP ${e.httpCode}"}"
            } catch (e: Exception) {
                "批准失败：${e.message ?: e.javaClass.simpleName}"
            }
            handler.post {
                Toast.makeText(this, result, Toast.LENGTH_LONG).show()
                loadInbox()
            }
        }
    }

    /** 通用动作执行：确认后调 API，结果 Toast 并刷新 */
    private fun runAction(label: String, action: () -> Unit) {
        Toast.makeText(this, "${label}中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val result = try {
                action()
                "${label}成功"
            } catch (e: Exception) {
                "${label}失败：${e.message ?: e.javaClass.simpleName}"
            }
            handler.post {
                Toast.makeText(this, result, Toast.LENGTH_LONG).show()
                loadInbox()
            }
        }
    }

    /** 任务动作前二次确认，确认后调 POST /api/v1/tasks/{prefix}/action，结果 Toast 并刷新。
     *  重派类动作额外收集一句可选附言（note），服务端注入工人下一轮 prompt。 */
    private fun confirmTaskAction(item: InboxItem, action: String, label: String) {
        val prefix = item.mrPrefix.ifEmpty { item.taskId }
        if (prefix.isEmpty()) {
            Toast.makeText(this, "缺少任务前缀，无法执行", Toast.LENGTH_SHORT).show()
            return
        }
        if (action == "cancel") {
            confirmDialog(
                label,
                "确认对「${item.taskTitle.ifEmpty { prefix }}」执行 $label？",
                prefix,
                label
            ) { runAction(label) { Api.taskAction(prefix, action) } }
            return
        }
        val etNote = EditText(this).apply {
            hint = "重派附言（可选，如「先 rebase 到当前 main」）"
            setSingleLine(false)
            minLines = 2
        }
        AlertDialog.Builder(this)
            .setTitle(label)
            .setMessage("对「${item.taskTitle.ifEmpty { prefix }}」执行 $label？附言会写进工人下一轮的指令。")
            .setView(etNote)
            .setPositiveButton(label) { _, _ ->
                val note = etNote.text.toString().trim()
                runAction(label) { Api.taskAction(prefix, action, note) }
            }
            .setNegativeButton("取消", null)
            .setNeutralButton("复制单号", null)
            .create()
            .also { dlg ->
                dlg.setOnShowListener {
                    dlg.getButton(AlertDialog.BUTTON_NEUTRAL)
                        .setOnClickListener { copyToClipboard(this, prefix) }
                }
            }
            .show()
    }

    private fun loadInbox() {
        loadExecutor.submit {
            // 服务端版本联动：每次刷新重新判定（结果缓存到本次会话）
            try { ServerVersion.refreshAsync(this) { banner ->
                if (isDestroyed) return@refreshAsync
                if (banner == null) tvCompatBanner.visibility = View.GONE
                else { tvCompatBanner.text = banner.text; tvCompatBanner.visibility = View.VISIBLE }
            } } catch (e: Exception) { /* 版本探测失败不影响 inbox 主流程 */ }
            // 放量状态并行拉取：失败不影响 inbox 主流程（卡面回退 raw 字段）
            autoMergeStatus = try {
                Api.fetchAutoMergeStatus()
            } catch (e: Exception) {
                null
            }
            try {
                val resp = Api.fetchInbox()
                handler.post { render(resp) }
            } catch (e: Exception) {
                handler.post {
                    Toast.makeText(this, "加载失败：${e.message ?: e.javaClass.simpleName}", Toast.LENGTH_LONG).show()
                    swipeRefresh.isRefreshing = false
                    if (adapter.itemCount == 0) emptyView.visibility = View.VISIBLE
                }
            }
        }
    }

    private fun render(resp: InboxResponse) {
        swipeRefresh.isRefreshing = false
        val c = resp.counts
        tvCounts.text = "审批 ${c.mergeApprovals} · 批2 ${c.g15Approvals} · 阻塞 ${c.blockedTasks} · 异常 ${c.lostAttempts + c.leaseExpiredAttempts}"
        allItems = resp.items
        refilter()
    }

    private fun refilter() {
        // severity 按 high > medium > low 排序
        val order = mapOf("high" to 0, "medium" to 1, "low" to 2)
        val groupKinds = tabs[activeTab].second
        val filtered = if (groupKinds.isEmpty()) allItems
        else allItems.filter { it.kind in groupKinds }
        val sorted = filtered.sortedBy { order[it.severity] ?: 3 }
        adapter.replace(sorted)
        emptyView.visibility = if (sorted.isEmpty()) View.VISIBLE else View.GONE
    }

    /** kind → 展示标签；未知 kind 直接显示原始值（通用卡，不崩） */
    private fun kindLabel(item: InboxItem): String = when (item.kind) {
        "merge_approval" -> "待审批"
        "g15_approval" -> "风险二次确认"
        "plan_approval" -> "计划待批"
        "batch_merge" -> "批组待批"
        "plan_item" -> "计划待启"
        "blocked_task" -> "已阻塞"
        "lost_attempt" -> "执行失联"
        "lease_expired" -> "超时"
        "session_blocks" -> "会话拦截"
        "ideas_triage" -> "创意待分诊"
        "contract_suggestions" -> "合同建议"
        "auto_merge" -> "自动合并"
        "auto_merge_audit" -> "自动合并审计"
        "shadow_progress" -> "自动合并放量"
        else -> item.kind
    }

    /** 放量卡门禁数据：优先 GET /auto-merge/status 的最新值，缺席回退卡内 raw 字段 */
    private fun shadowGate(item: InboxItem): Quadruple {
        val st = autoMergeStatus
        if (st != null) return Quadruple(st.shadowTrueCount, st.shadowTarget, st.wrongCount, st.eligible)
        val raw = item.raw ?: return Quadruple(0, 20, 0, false)
        val target = raw.optInt("shadow_target", raw.optInt("target", 20))
        return Quadruple(
            raw.optInt("shadow_true_count", 0),
            target,
            raw.optInt("wrong_count", 0),
            raw.optBoolean("eligible", false)
        )
    }

    private data class Quadruple(val trueCount: Int, val target: Int, val wrongCount: Int, val eligible: Boolean)

    /** 卡片标题：优先业务标题，未知 kind 退化为原始 JSON 摘要 */
    private fun cardTitle(item: InboxItem): String = when {
        item.kind == "g15_approval" ->
            item.taskTitle.ifEmpty { item.mrPrefix.ifEmpty { "（无标题任务）" } }
        item.kind == "plan_approval" || item.kind == "plan_item" || item.kind == "batch_merge" ->
            item.objective.ifEmpty { item.planId.ifEmpty { "（无标题计划）" } }
        item.kind == "auto_merge_audit" ->
            (item.raw?.optString("action") ?: "").let { a ->
                when {
                    a == "canary_enable_rejected" -> "⚠️ 开启自动合并被拒（放量门禁未达标，属正常拦截记录，无需处理）"
                    a.startsWith("canary_") -> "自动合并开关变更：$a"
                    else -> "自动合并审计：$a"
                }
            }
        item.kind == "shadow_progress" -> {
            val g = shadowGate(item)
            "自动合并放量：影子观察 ${g.trueCount}/${g.target} · 证明错 ${g.wrongCount}"
        }
        item.taskTitle.isNotEmpty() -> item.taskTitle
        item.kind == "ideas_triage" -> "有 ${item.count} 条创意超过 7 天未分诊"
        item.raw != null -> item.raw.toString().take(120)
        else -> "（无标题任务）"
    }

    private fun cardSubtitle(item: InboxItem): String = when {
        item.kind == "plan_approval" || item.kind == "plan_item" || item.kind == "batch_merge" ->
            listOfNotNull(
                item.planId,
                if (item.runMode.isNotEmpty()) item.runMode else null,
                if (item.assignedRoute.isNotEmpty()) item.assignedRoute else null,
                if (item.stageCount > 0) "节点 ${item.stageCount}" else null
            ).joinToString(" · ")
        item.kind == "shadow_progress" ->
            if (shadowGate(item).eligible) "✅ 可开启 low canary"
            else if (autoMergeStatus?.canaryEnabled == true) "已开启（low canary）"
            else ""
        item.hostId.isNotEmpty() -> item.hostId
        else -> ""
    }

    private fun severityLabel(severity: String): String = when (severity) {
        "high" -> "高"
        "medium" -> "中"
        "low" -> "低"
        else -> severity
    }

    /** 语义色与状态文字同时展示，不依赖颜色区分严重度。 */
    private fun severityColor(severity: String): Int = getColor(
        when (severity) {
            "high" -> R.color.error
            "medium" -> R.color.status_warning
            else -> R.color.text_muted
        }
    )
}
