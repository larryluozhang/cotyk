@file:OptIn(ExperimentalFoundationApi::class)

package com.kimi.desktop

import androidx.compose.foundation.ContextMenuArea
import androidx.compose.foundation.ContextMenuItem
import androidx.compose.foundation.ContextMenuState
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.Image
import androidx.compose.foundation.clickable
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.text.LocalTextContextMenu
import androidx.compose.foundation.text.TextContextMenu
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier

import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.res.loadImageBitmap
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.LineBreak
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.mikepenz.markdown.compose.Markdown
import com.mikepenz.markdown.compose.components.markdownComponents
import com.mikepenz.markdown.annotator.annotatorSettings
import com.mikepenz.markdown.annotator.buildMarkdownAnnotatedString
import com.mikepenz.markdown.compose.elements.MarkdownTable
import com.mikepenz.markdown.compose.elements.MarkdownTableRow
import com.mikepenz.markdown.model.DefaultMarkdownColors
import com.mikepenz.markdown.model.DefaultMarkdownTypography
import com.mikepenz.markdown.model.markdownDimens
import com.mikepenz.markdown.model.markdownAnnotator
import com.mikepenz.markdown.model.markdownPadding
import com.mikepenz.markdown.model.ReferenceLinkHandlerImpl
import org.intellij.markdown.MarkdownElementTypes
import java.io.ByteArrayInputStream
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/** 气泡图片内存缓存（file_id → ImageBitmap，LRU 上限 32 张）：滚动重组/历史刷新时避免重复回拉 */
private object ChatImageCache {
    private const val MAX = 32
    private val cache = object : LinkedHashMap<String, ImageBitmap>(16, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, ImageBitmap>?) = size > MAX
    }
    @Synchronized fun get(fileId: String): ImageBitmap? = cache[fileId]
    @Synchronized fun put(fileId: String, bmp: ImageBitmap) { cache[fileId] = bmp }
}

/** 按 file_id 拉回并显示服务端图片（子线程 GET /api/v1/files/{id} → ImageBitmap，走 ChatImageCache） */
@Composable
private fun RemoteBubbleImage(fileId: String) {
    var bmp by remember(fileId) { mutableStateOf(ChatImageCache.get(fileId)) }
    var failed by remember(fileId) { mutableStateOf(false) }
    LaunchedEffect(fileId) {
        if (bmp != null || failed) return@LaunchedEffect
        try {
            val bytes = withContext(Dispatchers.IO) {
                // direct 档案缺 url 的 fail-fast 走 catch 落 failed 占位，气泡不崩
                Api.downloadFile(Prefs.serverUrl(), Prefs.token(), fileId)
            }
            val decoded = loadImageBitmap(ByteArrayInputStream(bytes))
            ChatImageCache.put(fileId, decoded)
            bmp = decoded
        } catch (e: Exception) {
            AppLog.error("IMG", "拉回图片失败 fileId=$fileId", e)
            failed = true
        }
    }
    val b = bmp
    if (b != null) {
        Image(
            bitmap = b,
            contentDescription = "图片",
            contentScale = ContentScale.FillWidth,
            modifier = Modifier.widthIn(max = 320.dp).clip(ShapeMd)
        )
    } else {
        Text(
            if (failed) "⚠ 图片加载失败" else "图片加载中…",
            style = MetadataTextStyle
        )
    }
}

@Composable
fun MessageBubble(
    role: String,
    text: String,
    streaming: Boolean = false,
    queued: Boolean = false,
    executing: Boolean = false,
    undelivered: Boolean = false,
    awaitingTurn: Boolean = false, // 不可见队列排队（#3127）：busy 时超 60s 未确认，turn 结束自动执行
    onForkFromHere: (() -> Unit)? = null,
    onSteerQueued: (() -> Unit)? = null,
    /** 服务端 image 块的 file_id 列表（无 localImageBytes 时逐个回拉显示） */
    imageFileIds: List<String> = emptyList(),
    /** 对话内搜索关键词：非空且气泡文本含匹配时，关键词在原文内以亮色块高亮（整词级） */
    highlightQuery: String = "",
    /** 本地回显的待发图片字节（已上传未确认期间直接显示本地图） */
    localImageBytes: ByteArray? = null,
    /** markdown 同步解析：仅末屏消息置 true（保证滚到底时高度已确定）；更早消息异步解析，滚到才组合 */
    parseImmediate: Boolean = true,
    /** wire 历史直读：工具调用卡片名（非空时整条渲染为工具卡，对齐流式 ToolActivityRow 样式） */
    toolName: String = "",
    /** wire 历史直读：工具卡是否已有结果回填 */
    toolDone: Boolean = true,
    /** wire 历史直读：origin 注入/notify 来源弱化显示 */
    muted: Boolean = false
) {
    // wire 直读工具调用 → 工具卡片（结果文本已回填为摘要）
    if (toolName.isNotEmpty()) {
        Row(modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 4.dp), horizontalArrangement = Arrangement.Start) {
            ToolActivityRow(toolName, text, done = toolDone, muted = muted)
        }
        return
    }
    // canonical 桥 tool 记录（tool_name 未透出时兜底）：同样弱化摘要行呈现，原始 JSON 绝不进正文气泡
    if (role == "tool") {
        Row(modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 4.dp), horizontalArrangement = Arrangement.Start) {
            ToolActivityRow("tool", toolResultSummary(text), done = toolDone, muted = true)
        }
        return
    }
    val isUser = role == "user"
    val isThinking = role == "thinking"
    var thinkExpanded by remember { mutableStateOf(false) }
    val isError = role == "error"
    val clipboard = LocalClipboardManager.current

    Row(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 8.dp).alpha(if (muted) 0.55f else 1f),
        horizontalArrangement = if (isUser) Arrangement.End else Arrangement.Start
    ) {
        ContextMenuArea(
            items = {
                buildList {
                    add(ContextMenuItem("复制") { clipboard.setText(AnnotatedString(text)) })
                    // 「从这里分叉」：仅 user 气泡（fork 全量克隆 + 新会话 undo 掉该消息之后的内容）
                    if (isUser && onForkFromHere != null) {
                        add(ContextMenuItem("从这里分叉") { onForkFromHere() })
                    }
                    if (isUser && queued && onSteerQueued != null) {
                        add(ContextMenuItem("立即注入当前轮") { onSteerQueued() })
                    }
                }
            }
        ) {
            BoxWithConstraints {
            // 宽度上限：user 保持固定；assistant 跟随窗口宽度的 85%——
            // 纯文本可读性与宽表格都有余量（固定 560dp 会让宽表格列被挤窄、文字裁切）
            val bubbleMax = if (isUser) 560.dp else maxWidth * 0.85f
            Box(
                modifier = Modifier
                    .widthIn(max = bubbleMax)
                    .clip(ShapeLg)
                    .background(
                        when {
                            isUser -> SurfaceRaised
                            isThinking -> SurfaceDefault
                            else -> CanvasBg
                        }
                    )
                    .padding(horizontal = if (isUser || isThinking) 16.dp else 0.dp, vertical = 16.dp)
            ) {
                Column {
                    if (isUser && undelivered) {
                        // 未送达警示：服务端幻影 busy 丢弃了排队 prompt（上游 MoonshotAI/kimi-code#3127）
                        RunStatus("未送达（服务端已丢弃）", StatusDanger)
                        Spacer(Modifier.height(4.dp))
                    } else if (isUser && awaitingTurn) {
                        // 不可见队列排队（#3127）：busy 时超 60s 未确认但会话仍在跑，turn 结束会自动执行
                        RunStatus("排队中（当前任务完成后自动执行）", StatusInfo)
                        Spacer(Modifier.height(4.dp))
                    } else if (isUser && executing) {
                        // 服务端执行中标记：prompt 正在被执行（data.active，v0.37.2 起不在 queued[] 里）
                        RunStatus("执行中", StatusSuccess, breathing = true)
                        Spacer(Modifier.height(4.dp))
                    } else if (isUser && queued) {
                        // 服务端排队中标记：会话 busy 时消息已入队但未开始执行
                        RunStatus("排队中", StatusInfo)
                        Spacer(Modifier.height(4.dp))
                    }
                    if (isThinking) {
                        // think 默认折叠（对齐安卓：推理原文不进正文流）；点击标题行展开/收起
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier.clickable { thinkExpanded = !thinkExpanded }
                        ) {
                            Text("思考过程", style = MetadataTextStyle)
                            Spacer(Modifier.width(6.dp))
                            Text(if (thinkExpanded) "▾" else "▸", style = MetadataTextStyle)
                        }
                        if (!thinkExpanded) return@Column
                        Spacer(Modifier.height(4.dp))
                    }
                    if (isError) {
                        RunStatus("错误", StatusDanger)
                        Spacer(Modifier.height(8.dp))
                    }
                    // 图片：本地回显直接解码本地字节；已确认的历史消息按 file_id 回拉
                    val localBmp = remember(localImageBytes) {
                        localImageBytes?.let { runCatching { loadImageBitmap(ByteArrayInputStream(it)) }.getOrNull() }
                    }
                    if (localBmp != null) {
                        Image(
                            bitmap = localBmp,
                            contentDescription = "图片",
                            contentScale = ContentScale.FillWidth,
                            modifier = Modifier.widthIn(max = 320.dp).clip(ShapeMd)
                        )
                        if (text.isNotEmpty()) Spacer(Modifier.height(8.dp))
                    } else if (imageFileIds.isNotEmpty()) {
                        Column {
                            for (fid in imageFileIds) {
                                RemoteBubbleImage(fid)
                                Spacer(Modifier.height(4.dp))
                            }
                        }
                        if (text.isNotEmpty()) Spacer(Modifier.height(4.dp))
                    }
                    // 对话内搜索：关键词级高亮（原文内亮色块）——命中气泡走 AnnotatedString 纯文本渲染，
                    // 保证关键词色块精确到词；未命中走下方 markdown 渲染
                    val hlQuery = highlightQuery.trim()
                    if (text.isNotEmpty() && hlQuery.isNotEmpty() && text.contains(hlQuery, ignoreCase = true)) {
                        val annotated = buildAnnotatedString {
                            var i = 0
                            val lower = text.lowercase()
                            val q = hlQuery.lowercase()
                            while (i < text.length) {
                                val hit = lower.indexOf(q, i)
                                if (hit < 0) { append(text.substring(i)); break }
                                append(text.substring(i, hit))
                                withStyle(SpanStyle(background = InteractionAccent.copy(alpha = 0.45f), color = Color.White, fontWeight = FontWeight.SemiBold)) {
                                    append(text.substring(hit, hit + hlQuery.length))
                                }
                                i = hit + hlQuery.length
                            }
                        }
                        SelectionContainer {
                            Text(annotated, style = MaterialTheme.typography.bodyMedium, color = TextPrimary)
                        }
                    } else if (text.isNotEmpty()) {
                    // 所有气泡统一用中文文本选择菜单（SelectionContainer 的内建菜单是英文 "Copy"）；
                    // user 气泡额外挂「从这里分叉」，排队气泡额外挂「立即注入当前轮」
                    val textMenu = forkTextContextMenu(
                        if (isUser) onForkFromHere else null,
                        if (isUser && queued) onSteerQueued else null
                    )
                    CompositionLocalProvider(LocalTextContextMenu provides textMenu) {
                        SelectionContainer {
                            BubbleText(text = text, streaming = streaming, isThinking = isThinking, parseImmediate = parseImmediate)
                        }
                    }
                    } // if (text.isNotEmpty())
                }
            }
            }
        }
    }
}

/** tool 结果 → 一行摘要：非 JSON 取首行；JSON 取 size 字节数/键列表，绝不把原始 JSON 整段塞进摘要 */
internal fun toolResultSummary(raw: String): String {
    val t = raw.trim()
    if (t.isEmpty()) return ""
    if (!t.startsWith("{") && !t.startsWith("[")) {
        return t.lineSequence().firstOrNull { it.isNotBlank() }?.take(80) ?: ""
    }
    // JSON：给语义摘要（长度 + 顶层键），不裸显原文
    val keys = runCatching {
        if (t.startsWith("{")) org.json.JSONObject(t).keys().asSequence().take(5).joinToString(", ")
        else org.json.JSONArray(t).let { "array(${it.length()})" }
    }.getOrDefault("")
    return if (keys.isNotEmpty()) "结果 ${t.length}B · $keys" else "结果 ${t.length}B"
}

/** 工具活动条目（流式期间的临时行，turn 结束随 frames 清空而消失） */
@Composable
fun ToolActivityRow(name: String, summary: String, done: Boolean, muted: Boolean = false) {
    Row(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 4.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Row(
            modifier = Modifier
                .widthIn(max = 560.dp)
                .padding(vertical = 4.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            StatusDot(if (done) StatusSuccess else StatusInfo, breathing = !done)
            Spacer(Modifier.width(8.dp))
            Text(
                buildString {
                    append("工具 · ")
                    append(name.ifEmpty { "tool" })
                    if (summary.isNotEmpty()) append(": ").append(summary)
                    if (done) append("  ✓")
                },
                style = NumericTextStyle,
                color = if (muted) TextTertiary else Color.Unspecified,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
        }
    }
}

/** 气泡正文（从 MessageBubble 抽出）：整段 markdown 交给 mikepenz renderer 渲染（粗体/标题/列表/表格/引用/链接/代码块），
 * 流式期间每帧重组渲染未完成 markdown 也能容错；样式按气泡类型取色保证可读性 */
@Composable
private fun BubbleText(text: String, streaming: Boolean, isThinking: Boolean, parseImmediate: Boolean = true) {
    val textColor = when {
        isThinking -> TextSecondary
        else -> TextPrimary
    }
    val body = MaterialTheme.typography.bodyMedium.copy(color = textColor)
    val mdColors = DefaultMarkdownColors(
        text = textColor,
        codeBackground = CodeBg,
        inlineCodeBackground = CodeBg,
        dividerColor = BorderSubtle,
        tableBackground = SurfaceDefault
    )
    val mdTypography = DefaultMarkdownTypography(
        h1 = body.copy(fontSize = 24.sp, lineHeight = 36.sp, fontWeight = FontWeight.SemiBold),
        h2 = body.copy(fontSize = 20.sp, lineHeight = 30.sp, fontWeight = FontWeight.SemiBold),
        h3 = body.copy(fontSize = 16.sp, lineHeight = 24.sp, fontWeight = FontWeight.SemiBold),
        h4 = body.copy(fontSize = 16.sp, lineHeight = 24.sp, fontWeight = FontWeight.SemiBold),
        h5 = body.copy(fontSize = 14.sp, lineHeight = 21.sp, fontWeight = FontWeight.SemiBold),
        h6 = body.copy(fontSize = 14.sp, lineHeight = 21.sp, fontWeight = FontWeight.SemiBold),
        text = body,
        code = CodeTextStyle,
        inlineCode = CodeTextStyle,
        quote = body.copy(fontStyle = FontStyle.Italic),
        paragraph = body,
        ordered = body,
        bullet = body,
        list = body,
        textLink = TextLinkStyles(
            style = SpanStyle(
                color = InteractionAccent,
                fontWeight = FontWeight.Medium,
                textDecoration = TextDecoration.Underline
            )
        ),
        alertTitle = body.copy(fontWeight = FontWeight.SemiBold),
        table = body.copy(
            // 表格单元格允许字符级折行：长英文单词/路径无空格处分词失败会被列宽裁掉右侧，
            // LineBreak.Simple 让超长 token 按字符折行，保证内容完整可见
            lineBreak = LineBreak.Simple
        )
    )
    val inlineSettings = annotatorSettings(
        linkTextSpanStyle = mdTypography.textLink,
        codeSpanStyle = mdTypography.inlineCode.toSpanStyle(),
        referenceLinkHandler = remember { ReferenceLinkHandlerImpl() }
    )
    val annotator = markdownAnnotator(config = inlineSettings.annotator.config, annotate = { content, node ->
        if (node.type == MarkdownElementTypes.STRONG) {
            val start = length
            buildMarkdownAnnotatedString(content, node, inlineSettings)
            addStyle(SpanStyle(fontWeight = FontWeight.SemiBold), start, length)
            true
        } else false
    })
    Column {
        Markdown(
            content = text,
            colors = mdColors,
            typography = mdTypography,
            annotator = annotator,
            padding = markdownPadding(
                block = 4.dp,
                codeBlock = PaddingValues(16.dp),
                blockQuoteBar = PaddingValues.Absolute(left = 4.dp, top = 4.dp, right = 4.dp, bottom = 4.dp)
            ),
            // 库默认 tableMaxWidth=600dp 会把宽表格二次压窄；放开上限让表格吃满气泡宽度
            dimens = markdownDimens(dividerThickness = Dp.Hairline, tableMaxWidth = Dp.Infinity),
            modifier = Modifier.fillMaxWidth(),
            // 表格单元格库默认 maxLines=1+Ellipsis（长文本被截断成省略号，0.45.0/0.46.0 均如此）：
            // 覆写 table 组件放开行数限制改为换行显示全内容（库无横向滚动，超宽只能靠折行+加宽气泡）
            components = markdownComponents(
                table = { model ->
                    MarkdownTable(
                        content = model.content,
                        node = model.node,
                        style = model.typography.table,
                        headerBlock = { content, header, width, style ->
                            Column(Modifier.semantics { heading() }) {
                                MarkdownTableRow(content, header, width, style.copy(fontWeight = FontWeight.SemiBold), rowIndex = 0, maxLines = Int.MAX_VALUE, overflow = TextOverflow.Clip)
                            }
                        },
                        rowBlock = { content, row, width, style ->
                            MarkdownTableRow(content, row, width, style, maxLines = Int.MAX_VALUE, overflow = TextOverflow.Clip)
                        }
                    )
                }
            ),
            // 流式期间每帧重解析：保留上一帧渲染结果，避免 loading 空白闪烁
            retainState = true,
            // FIX-ASYNC-PARSE：历史气泡一律同步解析。原"仅末屏 20 条同步、更早异步"策略中，
            // 库异步路径对新滚入项永不完成（气泡占行但内容空白——用户消息"发出不显示"的渲染层根因）；
            // LazyColumn 本就只组合可见项，同步解析无整页卡顿成本
            immediate = !streaming
        )
        if (streaming) {
            Text("▍", color = InteractionAccent, style = MaterialTheme.typography.bodyMedium)
        }
    }
}

/** 气泡文本选择上下文菜单：复制；按气泡状态再加分叉或实时注入 */
private fun forkTextContextMenu(onFork: (() -> Unit)?, onSteerQueued: (() -> Unit)?): TextContextMenu = object : TextContextMenu {
    @Composable
    override fun Area(
        textManager: TextContextMenu.TextManager,
        state: ContextMenuState,
        content: @Composable () -> Unit
    ) {
        ContextMenuArea(
            items = {
                buildList {
                    textManager.copy?.let { copy ->
                        add(ContextMenuItem("复制") { copy(); state.status = ContextMenuState.Status.Closed })
                    }
                    if (onFork != null) {
                        add(ContextMenuItem("从这里分叉") { onFork(); state.status = ContextMenuState.Status.Closed })
                    }
                    if (onSteerQueued != null) {
                        add(ContextMenuItem("立即注入当前轮") { onSteerQueued(); state.status = ContextMenuState.Status.Closed })
                    }
                }
            },
            state = state,
            content = content
        )
    }
}
