package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.interaction.collectIsHoveredAsState
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ProvideTextStyle
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Shapes
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.TextButton
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.RectangleShape
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.drawOutline
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.translate
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

val CanvasBg = Color(0xFF0D1117)
val Canvas = CanvasBg  // 旧名沿用：跟随页等引用
val SidebarBg = Color(0xFF0F151D)
val SurfaceDefault = Color(0xFF131B25)
val SurfaceRaised = Color(0xFF19232F)
val SurfaceOverlay = Color(0xFF202C39)
val SurfaceHover = Color(0xFF1C2733)
val SurfaceSelected = Color(0xFF1B2B45)

val TextPrimary = Color(0xFFE8EDF5)

// FIX-DIALOG-1：弹窗正文最大高度跟随所在窗口——小窗口模式下按钮不被裁出可视区
@Composable
internal fun dialogTextMaxHeight(fraction: Float = 0.6f, cap: Dp = 420.dp): Dp {
    val windowPx = LocalWindowInfo.current.containerSize.height
    val windowHeight = with(LocalDensity.current) { windowPx.toDp() }
    val scaled = windowHeight * fraction
    val bounded = if (scaled > 200.dp) scaled else 200.dp
    return if (cap < bounded) cap else bounded
}
val TextSecondary = Color(0xFFB7C1CF)
val TextTertiary = Color(0xFF929EAE)
val TextDisabled = Color(0xFF788493)

val BorderSubtle = Color(0xFF202A36)
val BorderDefault = Color(0xFF293543)
val BorderStrong = Color(0xFF384657)
val BorderFocus = Color(0xFF7897FF)

val PrimaryButtonColor = Color(0xFF3A62CC)
val InteractionAccent = Color(0xFF82A0FF)
val StatusSuccess = Color(0xFF52C994)
val StatusWarning = Color(0xFFE6B86A)
val StatusDanger = Color(0xFFF07878)
val StatusInfo = Color(0xFF78A0FF)

val BrandCyan = Color(0xFF22D3EE)
val BrandBlue = Color(0xFF3B82F6)
val BrandPurple = Color(0xFF8B5CF6)
val BrandGradientBrush = Brush.horizontalGradient(listOf(BrandCyan, BrandBlue, BrandPurple))

val ShapeXs = RoundedCornerShape(4.dp)
val ShapeSm = RoundedCornerShape(6.dp)
val ShapeMd = RoundedCornerShape(8.dp)
val ShapeLg = RoundedCornerShape(10.dp)
val ShapeXl = RoundedCornerShape(12.dp)

val PopoverShadow = Color.Black.copy(alpha = 0.32f)
val DialogShadow = Color.Black.copy(alpha = 0.42f)
val PopoverElevation = 12.dp
val DialogElevation = 24.dp

val TextFaint = TextTertiary
val IndigoBackgroundBrush: Brush = SolidColor(CanvasBg)
val GlassShape = ShapeLg
val PillShape = ShapeMd
val CodeBg = SurfaceRaised
val CodeText = TextPrimary
val StatusBg = SurfaceDefault
val StatusText = TextSecondary

val MetadataTextStyle = CotykTypography.metadata.copy(color = TextTertiary)
val NumericTextStyle = CotykTypography.numeric.copy(color = TextTertiary)
val CodeTextStyle = CotykTypography.code.copy(color = CodeText)

/** 2dp 焦点描边：drawBehind 独立 overlay 绘制，不占布局（状态切换零跳动） */
fun Modifier.focusRing(focused: Boolean, shape: Shape = ShapeMd): Modifier =
    then(if (focused) Modifier.drawBehind {
        val stroke = 2.dp.toPx()
        val inset = shape.createOutline(
            Size(size.width - stroke, size.height - stroke),
            layoutDirection,
            this
        )
        translate(stroke / 2f, stroke / 2f) {
            drawOutline(outline = inset, color = BorderFocus, style = Stroke(width = stroke))
        }
    } else Modifier)

fun Modifier.glassCard(highlighted: Boolean = false): Modifier =
    clip(ShapeLg).background(if (highlighted) SurfaceRaised else SurfaceDefault)

fun Modifier.glassRow(selected: Boolean, hovered: Boolean = false, focused: Boolean = false): Modifier =
    background(
        when {
            selected -> SurfaceSelected
            hovered -> SurfaceHover
            else -> Color.Transparent
        }
    ).then(
        if (selected) Modifier.drawBehind {
            drawRect(
                color = InteractionAccent,
                topLeft = Offset.Zero,
                size = Size(3.dp.toPx(), size.height)
            )
        } else Modifier
    ).focusRing(focused, RectangleShape)

fun Modifier.popoverShadow(): Modifier = shadow(
    elevation = PopoverElevation,
    shape = ShapeLg,
    ambientColor = PopoverShadow,
    spotColor = PopoverShadow
)

fun Modifier.dialogShadow(): Modifier = shadow(
    elevation = DialogElevation,
    shape = ShapeXl,
    ambientColor = DialogShadow,
    spotColor = DialogShadow
)

@Composable
fun primaryButtonColors() = ButtonDefaults.buttonColors(
    containerColor = PrimaryButtonColor,
    contentColor = TextPrimary,
    disabledContainerColor = SurfaceHover,
    disabledContentColor = TextDisabled
)

@Composable
fun quietButtonColors(accent: Boolean = false) = ButtonDefaults.textButtonColors(
    contentColor = if (accent) InteractionAccent else TextSecondary,
    disabledContentColor = TextDisabled
)

@Composable
fun PrimaryButton(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    content: @Composable RowScope.() -> Unit
) {
    val interactionSource = remember { MutableInteractionSource() }
    val focused by interactionSource.collectIsFocusedAsState()
    Button(
        onClick = onClick,
        modifier = modifier.focusRing(focused),
        enabled = enabled,
        shape = ShapeMd,
        colors = primaryButtonColors(),
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
        elevation = ButtonDefaults.buttonElevation(
            defaultElevation = 0.dp,
            pressedElevation = 0.dp,
            focusedElevation = 0.dp,
            hoveredElevation = 0.dp,
            disabledElevation = 0.dp
        ),
        interactionSource = interactionSource,
        content = content
    )
}

@Composable
fun QuietButton(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    accent: Boolean = false,
    contentPadding: PaddingValues = PaddingValues(horizontal = 12.dp, vertical = 8.dp),
    content: @Composable RowScope.() -> Unit
) {
    val interactionSource = remember { MutableInteractionSource() }
    val focused by interactionSource.collectIsFocusedAsState()
    TextButton(
        onClick = onClick,
        modifier = modifier.focusRing(focused, ShapeSm),
        enabled = enabled,
        shape = ShapeSm,
        colors = quietButtonColors(accent),
        contentPadding = contentPadding,
        interactionSource = interactionSource,
        content = content
    )
}

@Composable
fun QuietMenu(
    expanded: Boolean,
    onDismissRequest: () -> Unit,
    content: @Composable ColumnScope.() -> Unit
) = DropdownMenu(
    expanded = expanded,
    onDismissRequest = onDismissRequest,
    modifier = Modifier.popoverShadow(),
    shape = ShapeLg,
    containerColor = SurfaceOverlay,
    tonalElevation = 0.dp,
    shadowElevation = 0.dp,
    border = null,
    content = content
)

@Composable
fun QuietMenuItem(text: @Composable () -> Unit, onClick: () -> Unit) {
    val interactionSource = remember { MutableInteractionSource() }
    val focused by interactionSource.collectIsFocusedAsState()
    val hovered by interactionSource.collectIsHoveredAsState()
    DropdownMenuItem(
        text = { ProvideTextStyle(MaterialTheme.typography.labelLarge.copy(color = TextSecondary), text) },
        onClick = onClick,
        modifier = Modifier.heightIn(min = 36.dp)
            .background(if (hovered) SurfaceHover else Color.Transparent, ShapeSm)
            .focusRing(focused, ShapeSm),
        interactionSource = interactionSource
    )
}

@Composable
fun GradientButton(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    content: @Composable RowScope.() -> Unit
) = PrimaryButton(onClick = onClick, modifier = modifier, content = content)

@Composable
fun glassOutlinedButtonColors() = ButtonDefaults.outlinedButtonColors(
    containerColor = Color.Transparent,
    contentColor = TextSecondary,
    disabledContainerColor = Color.Transparent,
    disabledContentColor = TextDisabled
)

@Composable
fun glassTextFieldColors() = OutlinedTextFieldDefaults.colors(
    focusedTextColor = TextPrimary,
    unfocusedTextColor = TextPrimary,
    disabledTextColor = TextDisabled,
    errorTextColor = TextPrimary,
    focusedContainerColor = SurfaceRaised,
    unfocusedContainerColor = SurfaceRaised,
    disabledContainerColor = SurfaceRaised,
    errorContainerColor = SurfaceRaised,
    cursorColor = InteractionAccent,
    errorCursorColor = InteractionAccent,
    focusedBorderColor = BorderFocus,
    unfocusedBorderColor = BorderDefault,
    disabledBorderColor = BorderSubtle,
    errorBorderColor = BorderDefault,
    focusedLeadingIconColor = TextSecondary,
    unfocusedLeadingIconColor = TextTertiary,
    disabledLeadingIconColor = TextDisabled,
    errorLeadingIconColor = TextSecondary,
    focusedTrailingIconColor = TextSecondary,
    unfocusedTrailingIconColor = TextTertiary,
    disabledTrailingIconColor = TextDisabled,
    errorTrailingIconColor = TextSecondary,
    focusedLabelColor = InteractionAccent,
    unfocusedLabelColor = TextSecondary,
    disabledLabelColor = TextDisabled,
    errorLabelColor = TextSecondary,
    focusedPlaceholderColor = TextTertiary,
    unfocusedPlaceholderColor = TextTertiary,
    disabledPlaceholderColor = TextDisabled,
    errorPlaceholderColor = TextTertiary,
    focusedSupportingTextColor = TextTertiary,
    unfocusedSupportingTextColor = TextTertiary,
    disabledSupportingTextColor = TextDisabled,
    errorSupportingTextColor = TextTertiary
)

@Composable
fun glassChipColors() = FilterChipDefaults.filterChipColors(
    containerColor = Color.Transparent,
    labelColor = TextSecondary,
    iconColor = TextSecondary,
    disabledContainerColor = Color.Transparent,
    disabledLabelColor = TextDisabled,
    disabledLeadingIconColor = TextDisabled,
    disabledTrailingIconColor = TextDisabled,
    selectedContainerColor = SurfaceSelected,
    disabledSelectedContainerColor = SurfaceHover,
    selectedLabelColor = TextSecondary,
    selectedLeadingIconColor = TextSecondary,
    selectedTrailingIconColor = TextSecondary
)

@Composable
fun glassSwitchColors() = SwitchDefaults.colors(
    checkedTrackColor = InteractionAccent,
    checkedThumbColor = TextPrimary,
    checkedBorderColor = Color.Transparent,
    uncheckedTrackColor = SurfaceRaised,
    uncheckedThumbColor = TextSecondary,
    uncheckedBorderColor = BorderDefault,
    disabledCheckedTrackColor = SurfaceHover,
    disabledCheckedThumbColor = TextDisabled,
    disabledCheckedBorderColor = Color.Transparent,
    disabledUncheckedTrackColor = SurfaceRaised,
    disabledUncheckedThumbColor = TextDisabled,
    disabledUncheckedBorderColor = BorderSubtle
)

private val AppColors = darkColorScheme(
    primary = PrimaryButtonColor,
    onPrimary = TextPrimary,
    primaryContainer = SurfaceSelected,
    onPrimaryContainer = TextPrimary,
    secondary = InteractionAccent,
    onSecondary = CanvasBg,
    secondaryContainer = SurfaceSelected,
    onSecondaryContainer = TextPrimary,
    tertiary = TextSecondary,
    onTertiary = CanvasBg,
    tertiaryContainer = SurfaceRaised,
    onTertiaryContainer = TextPrimary,
    background = CanvasBg,
    onBackground = TextPrimary,
    surface = SurfaceDefault,
    onSurface = TextPrimary,
    surfaceVariant = SurfaceRaised,
    onSurfaceVariant = TextSecondary,
    surfaceTint = Color.Transparent,
    surfaceContainerLowest = CanvasBg,
    surfaceContainerLow = SurfaceDefault,
    surfaceContainer = SurfaceRaised,
    surfaceContainerHigh = SurfaceOverlay,
    surfaceContainerHighest = SurfaceOverlay,
    surfaceBright = SurfaceOverlay,
    surfaceDim = CanvasBg,
    outline = BorderDefault,
    outlineVariant = BorderSubtle,
    error = StatusDanger,
    onError = CanvasBg,
    errorContainer = SurfaceRaised,
    onErrorContainer = TextPrimary,
    inverseSurface = TextPrimary,
    inverseOnSurface = CanvasBg,
    inversePrimary = PrimaryButtonColor,
    scrim = Color.Black
)

private fun textStyle(size: Int, lineHeight: Int, weight: FontWeight) =
    CotykTypography.style(size, lineHeight, weight)

private val AppTypography = Typography(
    displayLarge = textStyle(24, 36, FontWeight.SemiBold),
    displayMedium = textStyle(24, 36, FontWeight.SemiBold),
    displaySmall = textStyle(24, 36, FontWeight.SemiBold),
    headlineLarge = textStyle(24, 36, FontWeight.SemiBold),
    headlineMedium = textStyle(22, 33, FontWeight.SemiBold),
    headlineSmall = textStyle(20, 30, FontWeight.SemiBold),
    titleLarge = textStyle(20, 30, FontWeight.SemiBold),
    titleMedium = textStyle(16, 24, FontWeight.SemiBold),
    titleSmall = textStyle(16, 24, FontWeight.SemiBold),
    bodyLarge = textStyle(14, 21, FontWeight.Normal),
    bodyMedium = textStyle(14, 21, FontWeight.Normal),
    bodySmall = MetadataTextStyle,
    labelLarge = textStyle(13, 19, FontWeight.Medium),
    labelMedium = textStyle(13, 19, FontWeight.Medium),
    labelSmall = textStyle(12, 17, FontWeight.Medium)
)

private val AppShapes = Shapes(
    extraSmall = ShapeXs,
    small = ShapeSm,
    medium = ShapeMd,
    large = ShapeLg,
    extraLarge = ShapeXl
)

@Composable
fun KimiTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = AppColors,
        typography = AppTypography,
        shapes = AppShapes,
        content = content
    )
}
