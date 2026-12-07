package com.kimi.desktop

import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay

@Composable
internal fun LedgerInput(
    value: String,
    onValueChange: (String) -> Unit,
    placeholder: String,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    singleLine: Boolean = true,
    onSubmit: (() -> Unit)? = null,
    trailing: (@Composable RowScope.() -> Unit)? = null
) {
    val interaction = remember { MutableInteractionSource() }
    val focused by interaction.collectIsFocusedAsState()
    BasicTextField(
        value = value,
        onValueChange = onValueChange,
        singleLine = singleLine,
        enabled = enabled,
        interactionSource = interaction,
        textStyle = CotykTypography.label.copy(color = if (enabled) TextPrimary else TextDisabled),
        cursorBrush = SolidColor(InteractionAccent),
        modifier = modifier.fillMaxWidth().heightIn(min = 36.dp)
            .background(SurfaceRaised, ShapeMd)
            .border(1.dp, if (focused) Color.Transparent else BorderDefault, ShapeMd)
            .focusRing(focused)
            .semantics { contentDescription = placeholder }
            .onPreviewKeyEvent { event ->
                if (enabled && onSubmit != null && event.type == KeyEventType.KeyDown &&
                    (event.key == Key.Enter || event.key == Key.NumPadEnter)) {
                    onSubmit()
                    true
                } else false
            },
        decorationBox = { inner ->
            Row(
                Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Box(Modifier.weight(1f)) {
                    if (value.isEmpty()) Text(placeholder, style = CotykTypography.label, color = if (enabled) TextTertiary else TextDisabled)
                    inner()
                }
                trailing?.invoke(this)
            }
        }
    )
}

@Composable
internal fun LedgerFeedback(error: String?, message: String?, modifier: Modifier = Modifier) {
    if (error == null && message == null) return
    Column(
        modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp)
            .semantics { liveRegion = LiveRegionMode.Polite },
        verticalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        error?.let { text ->
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                StatusDot(StatusDanger)
                Text(text, style = CotykTypography.metadata, color = TextSecondary, modifier = Modifier.testTag("ledger-error"))
            }
        }
        message?.let { text ->
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                StatusDot(StatusSuccess)
                Text(text, style = CotykTypography.metadata, color = TextSecondary, modifier = Modifier.testTag("ledger-message"))
            }
        }
    }
}

@Composable
internal fun LedgerLoading(label: String, modifier: Modifier = Modifier) {
    Row(modifier.fillMaxWidth().padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
        CircularProgressIndicator(Modifier.size(18.dp), color = InteractionAccent, strokeWidth = 2.dp)
        Spacer(Modifier.width(8.dp))
        Text(label, style = CotykTypography.metadata, color = TextTertiary)
    }
}

/** 空态诚实化用：去掉协议头，向用户展示 host:port 形式的账本端点。 */
internal fun ledgerEndpointLabel(address: String): String =
    address.removePrefix("https://").removePrefix("http://").trimEnd('/')

/** 统一折叠箭头：收起 ▸（0°），展开 ▾（90° 旋转），带过渡动画。 */
@Composable
internal fun CollapseChevron(expanded: Boolean, modifier: Modifier = Modifier) {
    val rotation by animateFloatAsState(
        targetValue = if (expanded) 90f else 0f,
        label = "collapse-chevron"
    )
    Icon(
        Icons.Default.PlayArrow,
        contentDescription = if (expanded) "收起" else "展开",
        tint = TextSecondary,
        modifier = modifier.size(16.dp).rotate(rotation)
    )
}

@Composable
internal fun LedgerStatusChip(label: String, color: Color, modifier: Modifier = Modifier) {
    Row(
        modifier.background(SurfaceRaised, ShapeXs).padding(horizontal = 8.dp, vertical = 4.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(6.dp)
    ) {
        StatusDot(color)
        Text(label, style = CotykTypography.metadata, color = TextSecondary)
    }
}

@Composable
internal fun ExpireLedgerMessage(message: String?, clear: () -> Unit) {
    LaunchedEffect(message) {
        if (message != null) {
            delay(5_000)
            clear()
        }
    }
}
