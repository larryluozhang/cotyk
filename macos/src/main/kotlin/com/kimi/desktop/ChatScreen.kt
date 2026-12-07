package com.kimi.desktop

import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Send
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.isShiftPressed
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp

@Composable
internal fun StatusDot(color: Color, breathing: Boolean = false, hollow: Boolean = false) {
    val radiusScale = if (breathing) {
        val transition = rememberInfiniteTransition(label = "run-status")
        val scale by transition.animateFloat(
            initialValue = 0.65f,
            targetValue = 1f,
            // 低频呼吸（2.4s 往返）；窗口不可见/最小化时 Compose 桌面帧时钟停摆，动画自动暂停
            animationSpec = infiniteRepeatable(tween(2400), RepeatMode.Reverse),
            label = "status-dot-radius"
        )
        scale
    } else 1f
    // 状态不只靠颜色：实心=进行/空闲，空心=等待处理（需人工介入），符号不同可一瞥区分
    Box(Modifier.size(6.dp).drawBehind {
        val radius = size.minDimension / 2f * radiusScale
        if (hollow) {
            drawCircle(color = color, radius = radius, style = Stroke(width = size.minDimension / 6f))
        } else {
            drawCircle(color = color, radius = radius)
        }
    })
}

@Composable
internal fun RunStatus(label: String, color: Color, breathing: Boolean = false, hollow: Boolean = false) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        StatusDot(color, breathing, hollow)
        Text(label, style = MaterialTheme.typography.bodySmall, color = TextSecondary)
    }
}

@Composable
internal fun ChatScreen(modifier: Modifier, content: @Composable ColumnScope.() -> Unit) {
    Column(modifier = modifier.background(CanvasBg), content = content)
}

@Composable
internal fun RunHeader(
    title: String,
    host: String,
    workspace: String,
    sessionId: String,
    contextUsage: String?,
    runningStatus: String?,
    actions: @Composable RowScope.() -> Unit
) {
    Column(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 24.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            Text(
                title,
                style = MaterialTheme.typography.headlineMedium,
                color = TextPrimary,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f)
            )
            if (runningStatus != null) {
                RunStatus(runningStatus, StatusSuccess, breathing = true)
            }
            actions()
        }
        if (sessionId.isNotEmpty()) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(16.dp)
            ) {
                Text(
                    listOf(host, workspace).filter { it.isNotEmpty() }.joinToString(" · "),
                    style = MetadataTextStyle,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f)
                )
                Text("ID ${sessionId.take(12)}", style = NumericTextStyle)
                if (contextUsage != null) Text(contextUsage, style = NumericTextStyle)
            }
        }
    }
}

@Composable
internal fun RunComposer(
    input: String,
    onInputChange: (String) -> Unit,
    enabled: Boolean,
    sendEnabled: Boolean,
    onSend: () -> Unit,
    hint: String?,
    attachmentAction: @Composable () -> Unit,
    steeringAction: @Composable () -> Unit
) {
    Column(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 32.dp, vertical = 24.dp)
    ) {
        Row(
            verticalAlignment = Alignment.Bottom,
            horizontalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            attachmentAction()
            OutlinedTextField(
                value = input,
                onValueChange = onInputChange,
                modifier = Modifier.weight(1f).onPreviewKeyEvent { event ->
                    if (event.type == KeyEventType.KeyDown && event.key == Key.Enter && !event.isShiftPressed) {
                        onSend()
                        true
                    } else false
                },
                textStyle = MaterialTheme.typography.bodyMedium,
                placeholder = {
                    Text(
                        if (enabled) "输入消息…（Enter 发送，Shift+Enter 换行）" else "先选择会话",
                        style = MaterialTheme.typography.bodyMedium,
                        color = if (enabled) TextTertiary else TextDisabled
                    )
                },
                enabled = enabled,
                maxLines = 5,
                shape = ShapeMd,
                colors = glassTextFieldColors()
            )
            steeringAction()
            PrimaryButton(
                onClick = onSend,
                enabled = sendEnabled,
                modifier = Modifier.heightIn(min = 48.dp)
            ) {
                Icon(Icons.Default.Send, contentDescription = null, modifier = Modifier.size(16.dp))
                Spacer(Modifier.width(8.dp))
                Text("发送")
            }
        }
        if (hint != null) {
            Spacer(Modifier.height(8.dp))
            Text(hint, style = MetadataTextStyle)
        }
    }
}
