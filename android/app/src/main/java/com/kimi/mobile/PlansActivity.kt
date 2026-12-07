package com.kimi.mobile

import android.content.Intent
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/** 计划区：计划列表（GET /api/v1/plans；404 时降级到 /inbox 计划卡合成）→ 点卡片进详情/启动 */
class PlansActivity : CotykActivity() {

    private class VH(v: View) : RecyclerView.ViewHolder(v) {
        val tvTitle: TextView = v.findViewById(R.id.tvTitle)
        val tvDispatch: TextView = v.findViewById(R.id.tvDispatch)
        val tvStatus: TextView = v.findViewById(R.id.tvStatus)
        val tvSchedule: TextView = v.findViewById(R.id.tvSchedule)
        val tvNodes: TextView = v.findViewById(R.id.tvNodes)
        val tvReason: TextView = v.findViewById(R.id.tvReason)
    }

    private inner class PlansAdapter : RecyclerView.Adapter<VH>() {
        val rows = ArrayList<PlanItem>()

        fun replace(items: List<PlanItem>) {
            rows.clear()
            rows.addAll(items)
            notifyDataSetChanged()
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
            val v = LayoutInflater.from(parent.context).inflate(R.layout.item_plan, parent, false)
            return VH(v)
        }

        override fun onBindViewHolder(holder: VH, position: Int) {
            val item = rows[position]
            holder.tvTitle.text = item.objective.ifEmpty { item.planId }
            holder.tvDispatch.visibility =
                if (item.planId.startsWith("disp-")) View.VISIBLE else View.GONE
            val (label, color) = PlanUi.statusChip(this@PlansActivity, item)
            CotykTypography.status(holder.tvStatus, label, color)
            val schedule = PlanUi.scheduleLine(item)
            holder.tvSchedule.visibility = if (schedule.isEmpty()) View.GONE else View.VISIBLE
            holder.tvSchedule.text = schedule
            holder.tvNodes.text = "节点 ${item.stageCount} · ${item.planId}"
            if (item.reason.isNotEmpty()) {
                holder.tvReason.visibility = View.VISIBLE
                holder.tvReason.text = item.reason
            } else {
                holder.tvReason.visibility = View.GONE
            }
            holder.itemView.setOnClickListener { v ->
                v.context.startActivity(
                    Intent(v.context, PlanDetailActivity::class.java)
                        .putExtra(PlanDetailActivity.EXTRA_PLAN_PREFIX, item.planId)
                )
            }
            // 长按复制：统一菜单（标题 | id前8位 / 纯单号）
            holder.tvTitle.setOnLongClickListener {
                showCopyMenu(it.context, item.objective.ifEmpty { item.planId }, item.planId)
            }
            holder.tvNodes.setOnLongClickListener {
                copyToClipboard(it.context, item.planId); true
            }
            holder.itemView.setOnLongClickListener {
                showCopyMenu(it.context, item.objective.ifEmpty { item.planId }, item.planId)
            }
        }

        override fun getItemCount() = rows.size
    }

    private val loadExecutor: ExecutorService = Executors.newSingleThreadExecutor()
    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var adapter: PlansAdapter
    private lateinit var emptyView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_plans)

        swipeRefresh = findViewById(R.id.swipeRefresh)
        emptyView = findViewById(R.id.tvEmpty)
        val recycler = findViewById<RecyclerView>(R.id.recyclerPlans)
        recycler.layoutManager = LinearLayoutManager(this)
        adapter = PlansAdapter()
        recycler.adapter = adapter

        swipeRefresh.setOnRefreshListener { loadPlans() }
        swipeRefresh.setColorSchemeResources(R.color.primary)

        loadPlans()
    }

    private fun loadPlans() {
        loadExecutor.submit {
            try {
                val items = try {
                    Api.fetchPlans()
                } catch (e: ApiException) {
                    if (e.httpCode != 404) throw e
                    // GET /api/v1/plans 未部署：降级到 /inbox 计划卡合成列表
                    Api.plansFromInbox(Api.fetchInbox())
                }
                runOnUiThread {
                    adapter.replace(items)
                    swipeRefresh.isRefreshing = false
                    emptyView.visibility = if (items.isEmpty()) View.VISIBLE else View.GONE
                }
            } catch (e: Exception) {
                runOnUiThread {
                    swipeRefresh.isRefreshing = false
                    Toast.makeText(this, "加载失败：${e.message ?: e.javaClass.simpleName}", Toast.LENGTH_LONG).show()
                    if (adapter.itemCount == 0) emptyView.visibility = View.VISIBLE
                }
            }
        }
    }
}
