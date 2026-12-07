package com.kimi.mobile

import androidx.appcompat.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Handler
import android.os.Looper
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.AbsoluteSizeSpan
import android.text.style.BackgroundColorSpan
import android.text.style.ForegroundColorSpan
import android.text.style.TypefaceSpan
import android.util.Log
import android.util.TypedValue
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ImageView
import android.widget.PopupMenu
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.RecyclerView
import io.noties.markwon.AbstractMarkwonPlugin
import io.noties.markwon.Markwon
import io.noties.markwon.core.MarkwonTheme
import io.noties.markwon.core.spans.TextViewSpan
import io.noties.markwon.ext.tables.TablePlugin
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import kotlin.math.max

data class ChatMsg(
    val id: String,
    val role: String, // "user" / "assistant" / "tool"
    var text: String,
    var streaming: Boolean = false,
    var isError: Boolean = false,
    var queued: Boolean = false, // 服务端排队中（busy 时 queued 的 prompt 暂不进历史）
    var active: Boolean = false, // 执行中：data.active 的 prompt（v0.37.2，正在执行而非排队）
    var undelivered: Boolean = false, // 未送达：既不在历史也不在服务端队列且超 60s，视为已被服务端丢弃
    var awaitingTurn: Boolean = false, // 在服务端不可见队列排队（#3127）：busy 时超 60s 未确认但会话仍在跑 → 排队中等当前任务完成
    var timeMillis: Long = 0L,
    var imageFileId: String = "", // 图片块 file_id（""=无图）；二进制经 Api.fetchFile 拉回显示
    var queuedPromptId: String = "" // 服务端 queued prompt_id（用于实时注入；本地乐观回显为空）
)

class MessageAdapter : RecyclerView.Adapter<MessageAdapter.VH>() {

    companion object {
        /** 进入会话首屏渲染的最近消息条数上限（更早的由「加载更早消息」分页展开） */
        const val INITIAL_WINDOW_SIZE = 30
        /** 单次「加载更早消息」追加进列表的条数上限 */
        const val LOAD_EARLIER_STEP = 30

        /** markdown 表格启发式：连续两行以 | 开头且第二行含 ---（commonmark GFM 表格必需分隔行） */
        fun containsTableRow(md: String): Boolean {
            val lines = md.split('\n')
            for (i in 0 until lines.size - 1) {
                val a = lines[i].trimStart()
                val b = lines[i + 1].trimStart()
                if (a.startsWith("|") && b.startsWith("|") && b.contains("---")) return true
            }
            return false
        }
        /** 选择复制弹窗的展示上限（2 万字），超出截断——见 showSelectCopyDialog */
        private const val SELECT_COPY_MAX_CHARS = 20_000
        private const val TYPE_USER = 0
        private const val TYPE_ASSISTANT = 1
        private const val TYPE_TOOL = 2
        private val TIME_FORMAT = SimpleDateFormat("HH:mm", Locale.getDefault())
    }

    val items = ArrayList<ChatMsg>()

    /** FIX-DIFF-RACE：attach 后持有的 RecyclerView（isComputingLayout 防御与自愈校验用） */
    private var attachedRecyclerView: RecyclerView? = null

    override fun onAttachedToRecyclerView(recyclerView: RecyclerView) {
        super.onAttachedToRecyclerView(recyclerView)
        attachedRecyclerView = recyclerView
    }

    override fun onDetachedFromRecyclerView(recyclerView: RecyclerView) {
        attachedRecyclerView = null
        super.onDetachedFromRecyclerView(recyclerView)
    }

    /** 图片块加载所需的服务端地址/令牌（ChatActivity 注入；为空则图片不加载，只显示占位） */
    var serverUrl: String = ""
    var authToken: String = ""

    /** file_id -> Bitmap 简易内存缓存（主线程读写，解码在子线程） */
    private val imageCache = HashMap<String, Bitmap>()

    /** 气泡 Markdown 渲染（懒初始化，首个后台渲染任务用 applicationContext 创建；之后只在渲染线程触碰，主线程不调用） */
    private var markwon: Markwon? = null

    /** markdown→Spanned 单线程池：串行出队（Markwon 非线程安全），主线程只做缓存命中回填 */
    private val renderExecutor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "bubble-md-render").apply { isDaemon = true }
    }
    private val mainHandler = Handler(Looper.getMainLooper())
    private val mainPoster: (Runnable) -> Unit = { r -> mainHandler.post(r) }
    /** render 结果缓存（key = id + 文本长度/哈希/图片态）：命中后主线程零解析直接回填 */
    private val renderCache = object : LinkedHashMap<String, CharSequence>(128, 0.75f, true) {
        override fun removeEldestEntry(eldest: Map.Entry<String, CharSequence>?): Boolean = size > 200
    }
    /** 正在后台渲染中的 key，防止同一 key 被重复入队 */
    private val renderPending = HashSet<String>()

    private fun markwon(ctx: Context): Markwon =
        markwon ?: Markwon.builder(ctx)
            .usePlugin(TablePlugin.create(ctx))
            .usePlugin(object : AbstractMarkwonPlugin() {
                override fun configureTheme(builder: MarkwonTheme.Builder) {
                    // 代码块/行内代码沿用气泡原有的配色
                    val bg = ctx.getColor(R.color.code_bg)
                    val fg = ctx.getColor(R.color.code_text)
                    builder.codeBackgroundColor(bg)
                        .codeBlockBackgroundColor(bg)
                        .codeTextColor(fg)
                        .codeBlockTextColor(fg)
                        .codeTextSize(TypedValue.applyDimension(
                            TypedValue.COMPLEX_UNIT_SP, 13f, ctx.resources.displayMetrics
                        ).toInt())
                        .codeBlockTextSize(TypedValue.applyDimension(
                            TypedValue.COMPLEX_UNIT_SP, 13f, ctx.resources.displayMetrics
                        ).toInt())
                        .codeTypeface(android.graphics.Typeface.MONOSPACE)
                        .codeBlockTypeface(android.graphics.Typeface.MONOSPACE)
                        .blockQuoteColor(ctx.getColor(R.color.divider))
                        .blockQuoteWidth(1)
                        .headingBreakColor(ctx.getColor(R.color.divider))
                        .headingBreakHeight(1)
                        .thematicBreakColor(ctx.getColor(R.color.divider))
                        .thematicBreakHeight(1)
                }
            })
            .build().also { markwon = it }

    /** 渲染缓存 key：同一消息文本/图片态变化即失效，重渲染覆盖旧 key（LRU 上限 200 条） */
    private fun markdownCacheKey(m: ChatMsg): String =
        "${m.id}|${m.text.length}|${m.text.hashCode()}|${m.imageFileId.isNotEmpty()}"

    /**
     * 气泡 markdown → Spanned 异步渲染：命中缓存立即同步回填；未命中先占位（保留原文），
     * 丢到单线程池渲染（Markwon 非线程安全，串行出队），完成后主线程按 tag 校验回填。
     * 返回 true 表示本次 bind 的文本已确定（缓存命中或纯文本），false 表示已入队等回填。
     */
    /**
     * 表格宽度修复（2026-11-30）：TableRowSpan 列宽取 SpanUtils.width(canvas,text)——
     * 缺 TextViewSpan 时退化为整幅 canvas 宽（RecyclerView 宽），表格溢出气泡右缘被裁。
     * 回填前手动挂 TextViewSpan 使其取 textView.getWidth()-padding；含表格的消息气泡
     * 用 MATCH_PARENT（wrap_content 下 span 首测宽为 0，气泡撑不开，表格被挤死）。
     */
    private fun applyRendered(holder: VH, rendered: CharSequence, source: String) {
        val text = holder.text
        text.layoutParams = text.layoutParams.also {
            if (it.width != ViewGroup.LayoutParams.MATCH_PARENT && containsTableRow(source)) {
                it.width = ViewGroup.LayoutParams.MATCH_PARENT
            }
        }
        val spannable = if (rendered is android.text.Spannable) rendered else android.text.SpannableString(rendered)
        TextViewSpan.applyTo(spannable, text)
        text.text = spannable
    }

    private fun renderMarkdownAsync(holder: VH, m: ChatMsg, display: String): Boolean {
        val key = markdownCacheKey(m)
        renderCache[key]?.let {
            applyRendered(holder, it, m.text)
            return true
        }
        // 占位先显示原文（避免闪空白），渲染完成按 tag 校验回填；tag 含 key，复用不错位
        holder.text.tag = key
        holder.text.text = display
        if (renderPending.add(key)) {
            try {
                val appCtx = holder.itemView.context.applicationContext
                renderExecutor.execute {
                    val spanned = try {
                        markwon(appCtx).toMarkdown(display)
                    } catch (e: Exception) {
                        null
                    }
                    mainPoster(Runnable {
                        renderPending.remove(key)
                        if (spanned != null) {
                            renderCache[key] = spanned
                            // 同一气泡可能已复用到别的消息：tag 对得上才回填
                            if (holder.text.tag == key) applyRendered(holder, spanned, m.text)
                        }
                    })
                }
            } catch (e: RejectedExecutionException) {
                renderPending.remove(key)
            }
        }
        return false
    }

    /** user 气泡长按菜单「从这里分叉」回调（由 ChatActivity 注入，fork+undo 流程） */
    var onForkFrom: ((ChatMsg) -> Unit)? = null

    /** 排队气泡长按菜单「立即注入当前轮」回调 */
    var onSteerPrompt: ((ChatMsg) -> Unit)? = null

    /** 首屏只保留最近 [INITIAL_WINDOW_SIZE] 条（更早的留在原始全集里，由 [expandWindow] 按 [LOAD_EARLIER_STEP] 步进展开） */
    private var windowLimit = INITIAL_WINDOW_SIZE

    /** 原始全集（时间正序，含全部已加载历史 + 排队/回显气泡）；[items] 永远是它的尾部窗口 */
    private val fullItems = ArrayList<ChatMsg>()

    private fun windowOf(list: List<ChatMsg>): List<ChatMsg> =
        if (list.size <= windowLimit) list else list.subList(list.size - windowLimit, list.size)

    /** 当前窗口之前还有多少条已加载未显示的历史（>0 时「加载更早消息」先展开窗口，不发起网络分页） */
    fun hiddenCount(): Int = max(0, fullItems.size - items.size)

    /**
     * 展开窗口（「加载更早消息」）：返回本次新露出的条数（0 = 已全量显示，调用方继续走网络分页）。
     * 前插不触发整表重绑——仅 notifyItemRangeInserted(0, n)，已有气泡位置与内容不动。
     */
    fun expandWindow(step: Int = LOAD_EARLIER_STEP): Int {
        val hidden = hiddenCount()
        if (hidden <= 0) return 0
        val reveal = minOf(hidden, step)
        windowLimit = items.size + reveal
        val start = fullItems.size - windowLimit
        items.addAll(0, fullItems.subList(start, start + reveal))
        notifyItemRangeInserted(0, reveal)
        return reveal
    }

    /**
     * 历史调和后的整体替换：先更新原始全集，再对当前窗口做 DiffUtil 增量派发（不再 notifyDataSetChanged
     * 全量重建）。busy 轮询期间由 ChatActivity 提前 return 不走到这里，turn 结束统一刷新一次性出 Diff。
     *
     * 注意：调用方（loadHistory）每轮新建 ChatMsg，Diff 基于旧快照对比；同 id 同内容不派发通知，
     * 避免轮询重复 bind。不要复用列表里的 ChatMsg 就地改字段后再 setAll——那会令 Diff 看不到差异。
     *
     * FIX-DIFF-RACE（2026-11-29）：busy 大会话中 WS 帧/15s 轮询/justActivated 连续触发 setAll，
     * DiffUtil.dispatchUpdatesTo 与 RecyclerView 异步布局竞争（mutation during layout）会把
     * child 数与 itemCount 打到脱节的中间态（首屏只剩 2-3 条、滑不动）。故：
     * ① dispatch 期间/上一帧 dispatch 未消费时，只保留最新数据，合并 post 到下一帧派发一次；
     * ② dispatch 后下一帧校验 childCount 与 itemCount，严重脱节时 notifyDataSetChanged 自愈一次。
     */
    fun setAll(list: List<ChatMsg>) {
        fullItems.clear()
        fullItems.addAll(list)
        if (dispatchScheduled) {
            // 上一帧派发尚未消费：只记最新数据，合并为一次派发
            pendingSetAll = list
            return
        }
        val rv = attachedRecyclerView
        if (rv != null && rv.isComputingLayout) {
            // 正在布局/计算中：禁止此刻派发通知，post 到下一帧
            pendingSetAll = list
            dispatchScheduled = true
            mainHandler.post { consumePendingSetAll() }
            return
        }
        dispatchSetAll(list)
    }

    /** 待派发的最新数据（合并窗口内只保留最后一次 setAll 的结果） */
    private var pendingSetAll: List<ChatMsg>? = null

    private var dispatchScheduled = false

    private fun consumePendingSetAll() {
        dispatchScheduled = false
        val list = pendingSetAll ?: return
        pendingSetAll = null
        setAll(list)
    }

    private fun dispatchSetAll(list: List<ChatMsg>) {
        val old = ArrayList(items)
        val new = ArrayList(windowOf(fullItems))
        items.clear()
        items.addAll(new)
        val result = androidx.recyclerview.widget.DiffUtil.calculateDiff(object : androidx.recyclerview.widget.DiffUtil.Callback() {
            override fun getOldListSize(): Int = old.size
            override fun getNewListSize(): Int = new.size
            override fun areItemsTheSame(oldPos: Int, newPos: Int): Boolean =
                old[oldPos].id == new[newPos].id
            override fun areContentsTheSame(oldPos: Int, newPos: Int): Boolean {
                val o = old[oldPos]
                val n = new[newPos]
                return o.text == n.text && o.role == n.role && o.streaming == n.streaming &&
                    o.isError == n.isError && o.queued == n.queued && o.active == n.active &&
                    o.undelivered == n.undelivered && o.timeMillis == n.timeMillis &&
                    o.imageFileId == n.imageFileId && o.queuedPromptId == n.queuedPromptId
            }
        })
        result.dispatchUpdatesTo(this)
        scheduleSelfHealCheck()
    }

    /** 自愈校验排程中标记（一帧一次，避免连环 notifyDataSetChanged） */
    private var selfHealCheckScheduled = false

    /**
     * dispatch 后下一帧校验 RecyclerView 实际 child 数与 itemCount：
     * childCount<=3 且 itemCount>=10 且非滚动中 → 派发序列与布局脱节（mutation during layout），
     * notifyDataSetChanged 全量重建一次自愈。正常满窗口 30 条不会触发；触发即记 Log.w 便于统计。
     */
    private fun scheduleSelfHealCheck() {
        val rv = attachedRecyclerView ?: return
        if (selfHealCheckScheduled) return
        selfHealCheckScheduled = true
        // 用 mainHandler 而非 rv.post：rv 未 attach 到 window 时 HandlerActionQueue 不执行，校验会丢失
        mainHandler.post {
            selfHealCheckScheduled = false
            if (itemCount >= 10 && rv.childCount * 3 <= itemCount &&
                rv.scrollState == RecyclerView.SCROLL_STATE_IDLE && !rv.isComputingLayout
            ) {
                Log.w("MessageAdapter", "self-heal: childCount=${rv.childCount} itemCount=$itemCount → notifyDataSetChanged fallback")
                notifyDataSetChanged()
            }
        }
    }

    fun add(msg: ChatMsg): Int {
        fullItems.add(msg)
        val idx = items.size
        items.add(msg)
        notifyItemInserted(idx)
        return idx
    }

    fun updateText(index: Int, text: String) {
        if (index in items.indices) {
            items[index].text = text
            fullItems.firstOrNull { it.id == items[index].id }?.let { it.text = text }
            notifyItemChanged(index)
        }
    }

    /** 按 id 移除条目（如发送失败撤回乐观回显），返回被移除的下标，未找到返回 -1 */
    fun removeById(id: String): Int {
        fullItems.removeAll { it.id == id }
        val idx = items.indexOfFirst { it.id == id }
        if (idx >= 0) {
            items.removeAt(idx)
            notifyItemRemoved(idx)
        }
        return idx
    }

    /** POST 返回 queued 时给本地回显打“排队中”标记 */
    fun markQueued(id: String) {
        fullItems.firstOrNull { it.id == id }?.queued = true
        val idx = items.indexOfFirst { it.id == id }
        if (idx >= 0) {
            items[idx].queued = true
            notifyItemChanged(idx)
        }
    }

    class VH(view: View) : RecyclerView.ViewHolder(view) {
        val text: TextView = view.findViewById(R.id.tvMessage)
        val time: TextView = view.findViewById(R.id.tvTime)
        // tool 布局无图片视图，可能为 null
        val image: ImageView? = view.findViewById(R.id.ivImage)
    }

    override fun getItemViewType(position: Int): Int =
        when (items[position].role) {
            "user" -> TYPE_USER
            "tool" -> TYPE_TOOL
            else -> TYPE_ASSISTANT
        }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
        val layout = when (viewType) {
            TYPE_USER -> R.layout.item_message_user
            TYPE_TOOL -> R.layout.item_message_tool
            else -> R.layout.item_message_assistant
        }
        val v = LayoutInflater.from(parent.context).inflate(layout, parent, false)
        return VH(v)
    }

    override fun getItemCount(): Int = items.size

    override fun onBindViewHolder(holder: VH, position: Int) {
        val m = items[position]
        val ctx = holder.itemView.context
        val display = if (m.streaming && m.text.isEmpty()) "…" else m.text
        // markdown→Spanned 在后台渲染线程完成，主线程只做缓存命中回填/原文占位（大会话首屏 bind 不再卡主线程）
        renderMarkdownAsync(holder, m, display)
        // 纯图片消息（text 为空）隐藏文本气泡，避免空气泡占位
        holder.text.visibility = if (display.isEmpty() && m.imageFileId.isNotEmpty()) View.GONE else View.VISIBLE
        bindImage(holder, m)
        val color = when {
            m.isError || m.undelivered -> ctx.getColor(R.color.error)
            m.role == "user" -> ctx.getColor(R.color.on_primary)
            m.role == "tool" -> ctx.getColor(R.color.text_secondary)
            else -> ctx.getColor(R.color.text_primary)
        }
        holder.text.setTextColor(color)
        holder.text.typeface = android.graphics.Typeface.create("sans", android.graphics.Typeface.NORMAL)
        CotykTypography.numeric(holder.time)
        if (m.undelivered && m.role == "user") {
            holder.time.text = if (m.timeMillis > 0L)
                "未送达（服务端已丢弃）· " + TIME_FORMAT.format(Date(m.timeMillis))
            else
                "未送达（服务端已丢弃）"
            holder.time.visibility = View.VISIBLE
        } else if (m.active && m.role == "user") {
            // 执行中的小字标记（复用时间戳位置，样式随现有）
            holder.time.text = if (m.timeMillis > 0L)
                "执行中 · " + TIME_FORMAT.format(Date(m.timeMillis))
            else
                "执行中"
            holder.time.visibility = View.VISIBLE
        } else if (m.awaitingTurn && m.role == "user") {
            // 不可见队列排队（#3127）：busy 时超 60s 未确认，turn 结束会自动执行
            holder.time.text = if (m.timeMillis > 0L)
                "排队中（当前任务完成后自动执行）· " + TIME_FORMAT.format(Date(m.timeMillis))
            else
                "排队中（当前任务完成后自动执行）"
            holder.time.visibility = View.VISIBLE
        } else if (m.queued && m.role == "user") {
            // 排队中的小字标记（复用时间戳位置，样式随现有）
            holder.time.text = if (m.timeMillis > 0L)
                "排队中 · " + TIME_FORMAT.format(Date(m.timeMillis))
            else
                "排队中"
            holder.time.visibility = View.VISIBLE
        } else if (m.timeMillis > 0L) {
            holder.time.text = TIME_FORMAT.format(Date(m.timeMillis))
            holder.time.visibility = View.VISIBLE
        } else {
            holder.time.visibility = View.GONE
        }
        val longClick = View.OnLongClickListener { anchor ->
            if (m.role == "user" && onForkFrom != null) {
                // user 气泡：弹菜单（复制 / 排队中可实时注入 / 从这里分叉 / 选择复制）
                PopupMenu(ctx, anchor).apply {
                    menu.add(0, 1, 0, "复制")
                    if (m.queued && onSteerPrompt != null) {
                        menu.add(0, 4, 1, "立即注入当前轮")
                    }
                    menu.add(0, 2, 2, "从这里分叉")
                    menu.add(0, 3, 3, "选择复制")
                    setOnMenuItemClickListener { item ->
                        when (item.itemId) {
                            1 -> { copyText(ctx, m.text); true }
                            2 -> { onForkFrom?.invoke(m); true }
                            3 -> { showSelectCopyDialog(ctx, m.text); true }
                            4 -> { onSteerPrompt?.invoke(m); true }
                            else -> false
                        }
                    }
                    show()
                }
            } else {
                // assistant/tool 气泡：弹菜单（复制 / 选择复制），与 user 侧对称
                PopupMenu(ctx, anchor).apply {
                    menu.add(0, 1, 0, "复制")
                    menu.add(0, 3, 1, "选择复制")
                    setOnMenuItemClickListener { item ->
                        when (item.itemId) {
                            1 -> { copyText(ctx, m.text); true }
                            3 -> { showSelectCopyDialog(ctx, m.text); true }
                            else -> false
                        }
                    }
                    show()
                }
            }
            true
        }
        holder.text.setOnLongClickListener(longClick)
        // 纯图片消息文本气泡已隐藏，长按入口挂到图片上
        holder.image?.setOnLongClickListener(longClick)
    }

    override fun onViewRecycled(holder: VH) {
        super.onViewRecycled(holder)
        // 清掉渲染回填校验 tag：复用后若新 bind 与旧 key 相同（极端同文同 id）也不被旧结果误填
        holder.text.tag = null
    }

    /** 图片块绑定：缓存命中直接显示；否则子线程 GET /api/v1/files/{id} 拉回解码，tag 防回收错位 */
    private fun bindImage(holder: VH, m: ChatMsg) {
        val iv = holder.image ?: return
        if (m.imageFileId.isEmpty()) {
            iv.tag = null
            iv.setImageDrawable(null)
            iv.visibility = View.GONE
            return
        }
        iv.visibility = View.VISIBLE
        iv.tag = m.imageFileId
        val cached = imageCache[m.imageFileId]
        if (cached != null) {
            iv.setImageBitmap(cached)
            return
        }
        iv.setImageDrawable(null)
        val fid = m.imageFileId
        val activity = holder.itemView.context as? android.app.Activity
        Thread {
            val bmp = loadImage(fid)
            if (bmp != null) {
                val post: () -> Unit = {
                    imageCache[fid] = bmp
                    if (iv.tag == fid) iv.setImageBitmap(bmp)
                }
                if (activity != null) activity.runOnUiThread(post) else iv.post(post)
            }
        }.start()
    }

    /** 子线程拉取并解码图片（降采样到长边 ~1280px 以内），失败返回 null（气泡仅留空图位） */
    private fun loadImage(fileId: String): Bitmap? {
        if (serverUrl.isEmpty() || authToken.isEmpty()) return null
        return try {
            val bytes = Api.fetchFile(serverUrl, authToken, fileId)
            if (bytes.isEmpty()) return null
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
            var sample = 1
            val maxDim = maxOf(bounds.outWidth, bounds.outHeight)
            while (maxDim / (sample * 2) > 1280) sample *= 2
            val opts = BitmapFactory.Options().apply { inSampleSize = sample }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
        } catch (e: Exception) {
            null
        }
    }

    private fun copyText(ctx: Context, text: String) {
        val cm = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(ClipData.newPlainText("message", text))
        Toast.makeText(ctx, R.string.copied, Toast.LENGTH_SHORT).show()
    }

    /**
     * 选择复制：弹窗内展示可选中的原文（markdown 源，与全文复制一致），
     * 用户长按选中片段后经系统复制。气泡 TextView 不设 selectable，避免吞掉长按手势。
     * 限高模式与 ChatActivity.showNextQuestion 一致：ScrollView + 最高约 60% 屏幕。
     *
     * 内容截断 2 万字上限：超长文本（尤其 base64/压缩代码等无空格长 token）直接进可选中
     * TextView 会在主线程触发接近 O(n²) 的行折计算，实测长消息点「选择复制」直接卡死
     * （ANR）；截断展示 + 「复制全文」按钮（直接进剪贴板，无布局成本）兜底完整内容。
     */
    private fun showSelectCopyDialog(ctx: Context, text: String) {
        val display = if (text.length > SELECT_COPY_MAX_CHARS) text.take(SELECT_COPY_MAX_CHARS) else text
        val tv = TextView(ctx).apply {
            this.text = if (display.length < text.length)
                display + "\n\n（内容过长，仅显示前 2 万字；完整内容请点「复制全文」）"
            else display
            setTextIsSelectable(true)
        }
        val scroll = ScrollView(ctx).apply { addView(tv) }
        val maxH = (ctx.resources.displayMetrics.heightPixels * 0.6).toInt()
        tv.post {
            scroll.layoutParams = scroll.layoutParams.apply {
                height = if (tv.height > maxH) maxH else ViewGroup.LayoutParams.WRAP_CONTENT
            }
            scroll.requestLayout()
        }
        AlertDialog.Builder(ctx)
            .setTitle("选择复制")
            .setView(scroll)
            .setPositiveButton("复制全文") { _, _ -> copyText(ctx, text) }
            .setNegativeButton("关闭", null)
            .show()
    }

    /**
     * 渲染 Markdown 代码段：``` 代码块 ``` 与 `行内代码`，
     * 等宽字体 + 深色底 + 稍小字号，剥离围栏符号。
     */
    internal fun decorateCode(ctx: Context, raw: String): CharSequence {
        if (!raw.contains('`')) return raw
        val codeBg = ctx.getColor(R.color.code_bg)
        val codeFg = ctx.getColor(R.color.code_text)
        val out = SpannableStringBuilder()

        fun appendCode(seg: String) {
            if (seg.isEmpty()) return
            val start = out.length
            out.append(seg)
            out.setSpan(TypefaceSpan("monospace"), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            out.setSpan(BackgroundColorSpan(codeBg), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            out.setSpan(ForegroundColorSpan(codeFg), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            out.setSpan(AbsoluteSizeSpan(13, true), start, out.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }

        fun appendPlain(seg: String) {
            // 处理行内 `code`
            var j = 0
            while (j < seg.length) {
                val t1 = seg.indexOf('`', j)
                if (t1 < 0) {
                    out.append(seg.substring(j))
                    return
                }
                val t2 = seg.indexOf('`', t1 + 1)
                if (t2 < 0) {
                    out.append(seg.substring(j))
                    return
                }
                out.append(seg.substring(j, t1))
                appendCode(seg.substring(t1 + 1, t2))
                j = t2 + 1
            }
        }

        var i = 0
        while (i < raw.length) {
            val fence = raw.indexOf("```", i)
            if (fence < 0) {
                appendPlain(raw.substring(i))
                break
            }
            appendPlain(raw.substring(i, fence))
            val end = raw.indexOf("```", fence + 3)
            if (end < 0) {
                appendPlain(raw.substring(fence))
                break
            }
            var code = raw.substring(fence + 3, end)
            // 去掉围栏后的语言标记行（如 kotlin、bash）
            val nl = code.indexOf('\n')
            if (nl > 0 && !code.substring(0, nl).contains(' ')) {
                code = code.substring(nl + 1)
            }
            code = code.trim('\n')
            if (out.isNotEmpty() && out.last() != '\n') out.append('\n')
            appendCode(code)
            out.append('\n')
            i = end + 3
        }
        return out
    }
}
