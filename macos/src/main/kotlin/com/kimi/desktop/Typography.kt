package com.kimi.desktop

import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontSynthesis
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.sp

/**
 * Cotyk 字体体系（Quiet Precision）：全 App 文本唯一样式来源，禁止各处散造 TextStyle。
 *
 * 家族策略：系统 Sans（macOS 上拉丁走系统字体、中文自动回退 PingFang SC）。
 * fontSynthesis = None：只用真实字重字形（400/500/600 macOS 系统字体齐备），
 * 绝不做伪粗体/伪斜体合成。numeric/code 为独立样式，代码块一律等宽族。
 */
object CotykTypography {
    /** 系统 Sans：macOS 拉丁 + 中文 PingFang SC 自动回退 */
    val Family: FontFamily = FontFamily.Default
    val MonoFamily: FontFamily = FontFamily.Monospace

    fun style(
        size: Int,
        lineHeight: Int,
        weight: FontWeight,
        family: FontFamily = Family,
        fontFeatureSettings: String = "tnum"
    ): TextStyle = TextStyle(
        fontFamily = family,
        fontWeight = weight,
        fontSize = size.sp,
        lineHeight = lineHeight.sp,
        letterSpacing = 0.sp,
        fontSynthesis = FontSynthesis.None,
        fontFeatureSettings = fontFeatureSettings
    )

    /** 页面主标题（对话页/设置页大标题） */
    val pageTitle = style(24, 32, FontWeight.SemiBold)
    /** 区块标题（面板内分组标题） */
    val sectionTitle = style(20, 28, FontWeight.SemiBold)
    /** 面板/卡片标题 */
    val panelTitle = style(16, 24, FontWeight.SemiBold)
    /** 正文 */
    val body = style(14, 21, FontWeight.Normal)
    /** 控件标签、按钮文字 */
    val label = style(13, 19, FontWeight.Medium)
    /** 元数据：次要但需读的信息（时间/Host/模型版本），Tertiary 色 */
    val metadata = style(12, 17, FontWeight.Normal)
    /** 数字列：tnum 保证数字等宽对齐 */
    val numeric = style(12, 17, FontWeight.Normal)
    /** 代码/等宽内容 */
    val code = style(13, 20, FontWeight.Normal, family = MonoFamily)
}
