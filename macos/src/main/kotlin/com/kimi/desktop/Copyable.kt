package com.kimi.desktop

import androidx.compose.foundation.ContextMenuArea
import androidx.compose.foundation.ContextMenuItem
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.MutableState
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Popup
import kotlinx.coroutines.delay

/** 标题与 ID 一起复制的统一格式：便于粘贴到飞书/对话（FIX-COPYABLE 2026-11-22） */
internal fun titleIdCopy(title: String, id: String): String = "$title | ${id.take(8)}"

private const val COPY_FEEDBACK_MS = 1500L

/** 复制成功后在文字上方短暂浮现「✓ 已复制」气泡，不占布局空间 */
@Composable
private fun CopyFeedback(visible: Boolean) {
    if (!visible) return
    Popup(alignment = Alignment.TopCenter, offset = IntOffset(0, -26)) {
        Text(
            "✓ 已复制", style = CotykTypography.metadata, color = StatusSuccess,
            modifier = Modifier.background(SurfaceRaised, ShapeSm).padding(horizontal = 8.dp, vertical = 2.dp)
        )
    }
}

/** 统一可复制文本：右键（或长按）弹「复制」菜单，复制后浮现已复制提示 */
@Composable
internal fun CopyableText(
    text: String,
    modifier: Modifier = Modifier,
    copyLabel: String = "复制",
    style: TextStyle = CotykTypography.body,
    color: Color = TextPrimary,
    maxLines: Int = Int.MAX_VALUE,
    overflow: TextOverflow = TextOverflow.Clip,
    extraItems: List<ContextMenuItem> = emptyList(),
    copiedState: MutableState<Boolean>? = null
) {
    val clipboard = LocalClipboardManager.current
    val copied = copiedState ?: remember { mutableStateOf(false) }
    LaunchedEffect(copied.value) {
        if (copied.value) {
            delay(COPY_FEEDBACK_MS)
            copied.value = false
        }
    }
    val markCopied = { copied.value = true }
    // ContextMenuArea 不接收 modifier，外层 Box 承接 RowScope.weight 等布局约束
    Box(modifier) {
        ContextMenuArea(items = {
            buildList {
                add(ContextMenuItem(copyLabel) {
                    clipboard.setText(androidx.compose.ui.text.AnnotatedString(text))
                    markCopied()
                })
                addAll(extraItems)
            }
        }) {
            Box {
                Text(text, style = style, color = color, maxLines = maxLines, overflow = overflow)
                CopyFeedback(copied.value)
            }
        }
    }
}

/** 标题 + ID 场景：菜单含 复制标题 / 复制 ID / 复制「标题 | id前8位」 */
@Composable
internal fun CopyableTitleId(
    title: String,
    id: String,
    modifier: Modifier = Modifier,
    style: TextStyle = CotykTypography.body,
    color: Color = TextPrimary,
    maxLines: Int = 1,
    idLabel: String = "ID",
    extraItems: List<ContextMenuItem> = emptyList()
) {
    val clipboard = LocalClipboardManager.current
    val copied = remember { mutableStateOf(false) }
    val items = buildList {
        add(ContextMenuItem("复制$idLabel") {
            clipboard.setText(androidx.compose.ui.text.AnnotatedString(id))
            copied.value = true
        })
        add(ContextMenuItem("复制「标题 | ${idLabel}前8位」") {
            clipboard.setText(androidx.compose.ui.text.AnnotatedString(titleIdCopy(title, id)))
            copied.value = true
        })
        addAll(extraItems)
    }
    CopyableText(
        text = title, modifier = modifier, style = style, color = color,
        maxLines = maxLines, overflow = TextOverflow.Ellipsis, extraItems = items, copiedState = copied
    )
}
