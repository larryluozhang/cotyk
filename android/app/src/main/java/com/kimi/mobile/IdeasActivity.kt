package com.kimi.mobile

import android.content.Intent
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.LinearLayout
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/** 创意箱：顶部单行捕获框回车即存（原文留档）+ 收件箱列表 + 长按多选批量分诊（KEEP/MERGE/PLAN/REJECT） */
class IdeasActivity : CotykActivity() {

    /** 列表过滤：null=全部 */
    private var filter: String? = null

    /** 多选模式与选中集合 */
    private val selected = LinkedHashSet<IdeaItem>()
    private var selectMode = false

    private class VH(v: View) : RecyclerView.ViewHolder(v) {
        val tvContent: TextView = v.findViewById(R.id.tvContent)
        val tvSource: TextView = v.findViewById(R.id.tvSource)
        val tvTime: TextView = v.findViewById(R.id.tvTime)
        val tvStatus: TextView = v.findViewById(R.id.tvStatus)
        val tvSelect: TextView = v.findViewById(R.id.tvSelect)
    }

    private inner class IdeasAdapter : RecyclerView.Adapter<VH>() {
        val rows = ArrayList<IdeaItem>()

        fun replace(items: List<IdeaItem>) {
            rows.clear()
            rows.addAll(items)
            // 多选模式下被分诊掉的条目移出选中集合
            selected.retainAll(rows.toSet())
            if (selected.isEmpty()) exitSelectMode()
            notifyDataSetChanged()
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
            val v = LayoutInflater.from(parent.context).inflate(R.layout.item_idea, parent, false)
            return VH(v)
        }

        override fun onBindViewHolder(holder: VH, position: Int) {
            val item = rows[position]
            holder.tvContent.text = item.content
            holder.tvSource.text = sourceLabel(item.source)
            holder.tvTime.text = item.createdAt
            val (label, color) = statusChip(item.status)
            CotykTypography.status(holder.tvStatus, label, color)
            // 多选指示：文本符号 + 颜色，不依赖单独控件
            holder.tvSelect.text = if (selected.contains(item)) "☑" else "☐"
            holder.tvSelect.visibility = if (selectMode) View.VISIBLE else View.GONE
            holder.itemView.isActivated = selected.contains(item)
            holder.itemView.setOnClickListener {
                if (selectMode) toggleSelect(item)
                else startActivity(
                    Intent(it.context, IdeaDetailActivity::class.java)
                        .putExtra(IdeaDetailActivity.EXTRA_IDEA_ID, item.id)
                        .putExtra(IdeaDetailActivity.EXTRA_IDEA_CONTENT, item.content)
                )
            }
            holder.itemView.setOnLongClickListener {
                if (!selectMode) {
                    enterSelectMode()
                    toggleSelect(item)
                    true
                } else false
            }
            // 创意正文长按：二级菜单（复制内容 / 多选分诊），原分诊操作保留
            holder.tvContent.setOnLongClickListener {
                if (selectMode) return@setOnLongClickListener false
                val ctx = it.context
                AlertDialog.Builder(ctx)
                    .setTitle("创意操作")
                    .setItems(arrayOf("复制内容", "多选分诊")) { _, which ->
                        if (which == 0) copyToClipboard(ctx, item.content)
                        else {
                            enterSelectMode()
                            toggleSelect(item)
                        }
                    }
                    .show()
                true
            }
        }

        override fun getItemCount() = rows.size
    }

    private val loadExecutor: ExecutorService = Executors.newSingleThreadExecutor()
    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var adapter: IdeasAdapter
    private lateinit var emptyView: TextView
    private lateinit var inputCapture: EditText
    private lateinit var selectBar: View
    private lateinit var tvSelectCount: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_ideas)

        swipeRefresh = findViewById(R.id.swipeRefresh)
        emptyView = findViewById(R.id.tvEmpty)
        inputCapture = findViewById(R.id.inputCapture)
        selectBar = findViewById(R.id.selectBar)
        tvSelectCount = findViewById(R.id.tvSelectCount)
        CotykTypography.numeric(tvSelectCount)

        val recycler = findViewById<RecyclerView>(R.id.recyclerIdeas)
        recycler.layoutManager = LinearLayoutManager(this)
        adapter = IdeasAdapter()
        recycler.adapter = adapter

        swipeRefresh.setOnRefreshListener { loadIdeas() }
        swipeRefresh.setColorSchemeResources(R.color.primary)

        // FIX-IDEA-SAVE：手机软键盘多行模式下没有"完成"键（actionDone 被换行吞掉），
        // 补显式"存"按钮双通道；回车保存保留给桌面/外接键盘。
        findViewById<Button>(R.id.btnCaptureSave).setOnClickListener { submitCapture() }
        inputCapture.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE || actionId == EditorInfo.IME_ACTION_SEND) {
                submitCapture()
                true
            } else false
        }

        // 过滤 chips：全部/收件箱/已分诊/已计划/已驳回
        val chipRow = findViewById<LinearLayout>(R.id.chipRow)
        val filters: List<Pair<String?, String>> = listOf(
            null to "全部", "inbox" to "收件箱", "discussing" to "讨论中", "triaged" to "已分诊",
            "planned" to "已计划", "rejected" to "已驳回"
        )
        for ((status, label) in filters) {
            val chip = TextView(this)
            chip.text = label
            chip.setPadding(dp(14), dp(6), dp(14), dp(6))
            chip.setBackgroundResource(R.drawable.bg_chip)
            chip.textSize = 13f
            chip.setOnClickListener {
                filter = status
                syncChips(chipRow, filters)
                loadIdeas()
            }
            chip.tag = status
            chipRow.addView(chip)
        }
        syncChips(chipRow, filters)

        findViewById<Button>(R.id.btnKeep).setOnClickListener { confirmTriage("keep", "保留") }
        findViewById<Button>(R.id.btnMerge).setOnClickListener { confirmTriage("merge", "合并") }
        findViewById<Button>(R.id.btnPlan).setOnClickListener { planDialog() }
        findViewById<Button>(R.id.btnReject).setOnClickListener { confirmTriage("reject", "驳回") }
        findViewById<Button>(R.id.btnSelectCancel).setOnClickListener { exitSelectMode(); adapter.notifyDataSetChanged() }

        loadIdeas()
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun syncChips(row: LinearLayout, filters: List<Pair<String?, String>>) {
        for (i in 0 until row.childCount) {
            val chip = row.getChildAt(i) as TextView
            val active = chip.tag == filter
            chip.setTextColor(getColor(if (active) R.color.on_primary else R.color.text_secondary))
            chip.setBackgroundResource(if (active) R.drawable.btn_primary_gradient else R.drawable.bg_chip)
        }
    }

    private fun submitCapture() {
        val text = inputCapture.text.toString().trim()
        if (text.isEmpty()) return
        inputCapture.setText("")
        Toast.makeText(this, "留档中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val result = try {
                Api.createIdea(text, "android")
                "已留档"
            } catch (e: Exception) {
                inputCapture.setText(text)  // 失败回填，避免丢内容
                "留档失败：${e.message ?: e.javaClass.simpleName}"
            }
            runOnUiThread {
                Toast.makeText(this, result, Toast.LENGTH_LONG).show()
                loadIdeas()
            }
        }
    }

    private fun loadIdeas() {
        loadExecutor.submit {
            try {
                val items = Api.fetchIdeas(filter)
                runOnUiThread { adapter.replace(items); swipeRefresh.isRefreshing = false
                    emptyView.visibility = if (items.isEmpty()) View.VISIBLE else View.GONE }
            } catch (e: Exception) {
                runOnUiThread {
                    swipeRefresh.isRefreshing = false
                    Toast.makeText(this, "加载失败：${e.message ?: e.javaClass.simpleName}", Toast.LENGTH_LONG).show()
                    if (adapter.itemCount == 0) emptyView.visibility = View.VISIBLE
                }
            }
        }
    }

    private fun enterSelectMode() {
        selectMode = true
        selectBar.visibility = View.VISIBLE
        syncSelectCount()
    }

    private fun exitSelectMode() {
        selectMode = false
        selected.clear()
        selectBar.visibility = View.GONE
    }

    private fun toggleSelect(item: IdeaItem) {
        if (selected.contains(item)) selected.remove(item) else selected.add(item)
        if (selected.isEmpty()) exitSelectMode() else syncSelectCount()
        adapter.notifyDataSetChanged()
    }

    private fun syncSelectCount() {
        tvSelectCount.text = "已选 ${selected.size} 条"
    }

    /** 非 PLAN 动作确认后直接批量分诊 */
    private fun confirmTriage(action: String, label: String) {
        if (selected.isEmpty()) return
        AlertDialog.Builder(this)
            .setTitle(label)
            .setMessage("对已选 ${selected.size} 条创意执行 $label？")
            .setPositiveButton(label) { _, _ -> doTriage(action, null) }
            .setNegativeButton("取消", null)
            .show()
    }

    /** PLAN 弹窗：可补任务名（必填） */
    private fun planDialog() {
        if (selected.isEmpty()) return
        val input = EditText(this)
        input.hint = "任务名（必填）"
        input.setSingleLine(true)
        AlertDialog.Builder(this)
            .setTitle("生成计划任务")
            .setMessage("将 ${selected.size} 条创意合并生成 draft 任务")
            .setView(input)
            .setPositiveButton("PLAN") { _, _ ->
                val title = input.text.toString().trim()
                if (title.isEmpty()) {
                    Toast.makeText(this, "任务名不能为空", Toast.LENGTH_SHORT).show()
                    planDialog()
                } else {
                    doTriage("plan", title)
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun doTriage(action: String, taskTitle: String?) {
        val ids = selected.map { it.id }
        Toast.makeText(this, "分诊中…", Toast.LENGTH_SHORT).show()
        loadExecutor.submit {
            val result = try {
                val taskId = Api.triageIdeas(ids, action, taskTitle)
                if (action == "plan" && taskId != null) "已生成任务 $taskId" else "分诊成功"
            } catch (e: Exception) {
                "分诊失败：${e.message ?: e.javaClass.simpleName}"
            }
            runOnUiThread {
                Toast.makeText(this, result, Toast.LENGTH_LONG).show()
                exitSelectMode()
                loadIdeas()
            }
        }
    }

    private fun sourceLabel(source: String): String = when (source) {
        "android" -> "📱 本机"
        "feishu" -> "💬 飞书"
        "desktop" -> "🖥 桌面"
        "mac" -> "🖥 桌面"
        else -> "· $source"
    }

    /** 状态 → (chip 文案, 语义色)；颜色与文字同时呈现 */
    private fun statusChip(status: String): Pair<String, Int> = when (status) {
        "inbox" -> "收件箱" to getColor(R.color.status_info)
        "discussing" -> "讨论中" to getColor(R.color.status_warning)
        "triaged" -> "已分诊" to getColor(R.color.status_success)
        "planned" -> "已计划" to getColor(R.color.accent)
        "rejected" -> "已驳回" to getColor(R.color.text_muted)
        else -> status to getColor(R.color.text_muted)
    }
}
