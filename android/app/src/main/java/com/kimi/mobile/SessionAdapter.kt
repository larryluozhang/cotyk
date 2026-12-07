package com.kimi.mobile

import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import androidx.recyclerview.widget.RecyclerView

class SessionAdapter(
    private val onClick: (SessionItem) -> Unit,
    private val onLongClick: (SessionItem) -> Unit = {}
) : RecyclerView.Adapter<SessionAdapter.VH>() {

    private val items = ArrayList<SessionItem>()

    /** 当前选中会话（profileId:id），选中项=渐变左条+白 10% 高亮+主文字；其余透明底+次级文字 */
    var selectedKey: String? = null

    fun submit(list: List<SessionItem>) {
        items.clear()
        items.addAll(list)
        notifyDataSetChanged()
    }

    class VH(view: View) : RecyclerView.ViewHolder(view) {
        val title: TextView = view.findViewById(R.id.tvSessionTitle)
        val host: TextView = view.findViewById(R.id.tvSessionHost)
        val snippet: TextView = view.findViewById(R.id.tvSessionSnippet)
        val time: TextView = view.findViewById(R.id.tvSessionTime)
        val status: TextView = view.findViewById(R.id.tvSessionStatus)
        val selectedBar: View = view.findViewById(R.id.viewSelectedBar)
    }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
        val v = LayoutInflater.from(parent.context).inflate(R.layout.item_session, parent, false)
        return VH(v)
    }

    override fun getItemCount(): Int = items.size

    override fun onBindViewHolder(holder: VH, position: Int) {
        val s = items[position]
        holder.title.text = s.title
        val details = listOf(s.profileName, s.workspaceName).filter { it.isNotEmpty() }
        holder.host.text = details.joinToString(" · ")
        holder.host.visibility = if (details.isEmpty()) View.GONE else View.VISIBLE
        holder.snippet.text = s.lastPrompt
        holder.snippet.visibility = if (s.lastPrompt.isEmpty()) View.GONE else View.VISIBLE
        holder.time.text = formatTime(s.updatedAt)
        // 选中态：SurfaceSelected + 强调条；其余状态保留行 Divider 和明确状态文字。
        val ctx = holder.itemView.context
        val selected = selectedKey != null && selectedKey == sessionKey(s.profileId, s.id)
        holder.itemView.isSelected = selected
        holder.itemView.background = if (selected) {
            androidx.core.content.ContextCompat.getDrawable(ctx, R.drawable.bg_selected_item)
        } else {
            androidx.core.content.ContextCompat.getDrawable(ctx, R.drawable.bg_row)
        }
        holder.selectedBar.visibility = if (selected) View.VISIBLE else View.GONE
        CotykTypography.label(holder.title)
        holder.title.setTextColor(ctx.getColor(if (selected) R.color.text_primary else R.color.text_secondary))
        CotykTypography.metadata(holder.host)
        CotykTypography.metadata(holder.snippet)
        CotykTypography.numeric(holder.time)
        when {
            s.pendingInteraction != "none" -> CotykTypography.status(
                holder.status, "等待处理", ctx.getColor(R.color.status_warning)
            )
            s.busy -> CotykTypography.status(
                holder.status, "运行中", ctx.getColor(R.color.status_success)
            )
            else -> CotykTypography.status(
                holder.status, "空闲", ctx.getColor(R.color.text_muted)
            )
        }
        holder.itemView.setOnClickListener { onClick(s) }
        holder.itemView.setOnLongClickListener {
            onLongClick(s)
            true
        }
        // 标题长按复制：统一菜单（标题 | id前8位 / 会话ID），不影响整行的会话操作菜单
        holder.title.setOnLongClickListener {
            showCopyMenu(it.context, s.title, s.id)
        }
    }

    private fun sessionKey(profileId: String, sessionId: String) = "$profileId:$sessionId"

    private fun formatTime(iso: String): String {
        if (iso.length < 19) return iso
        return iso.substring(0, 19).replace('T', ' ')
    }
}
