package com.kimi.mobile

import android.content.Context
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.util.TypedValue
import android.view.View
import android.widget.TextView
import androidx.core.widget.TextViewCompat
import androidx.recyclerview.widget.RecyclerView

/** View 层的 CotykTypography 映射：系统 CJK、真实字重、tnum、等宽代码，不合成伪粗体。 */
object CotykTypography {
    /** TextView.setLineHeight 是 API 28+；低版本走 TextViewCompat（小米5X/API27 闪退实证） */
    private fun TextView.lineHeightPx(px: Int) = TextViewCompat.setLineHeight(this, px)

    fun label(view: TextView) {
        view.typeface = Typeface.create("sans", Typeface.NORMAL)
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        view.lineHeightPx(view.sp(19))
    }

    fun metadata(view: TextView) {
        view.typeface = Typeface.create("sans", Typeface.NORMAL)
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        view.lineHeightPx(view.sp(17))
        view.setTextColor(view.context.getColor(R.color.text_muted))
    }

    fun numeric(view: TextView) {
        metadata(view)
        view.fontFeatureSettings = "tnum"
    }

    fun code(view: TextView) {
        view.typeface = Typeface.MONOSPACE
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        view.lineHeightPx(view.sp(20))
        view.setTextColor(view.context.getColor(R.color.code_text))
        view.fontFeatureSettings = "tnum"
    }

    fun status(view: TextView, label: String, color: Int) {
        val dot = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setSize(view.dp(6), view.dp(6))
            setColor(color)
        }
        view.text = label
        view.setCompoundDrawablesRelativeWithIntrinsicBounds(dot, null, null, null)
        view.compoundDrawablePadding = view.dp(5)
        view.gravity = android.view.Gravity.CENTER_VERTICAL
        view.setTextColor(color)
        view.setBackgroundColor(view.context.getColor(android.R.color.transparent))
        view.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_YES
        view.contentDescription = label
        label(view)
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
    }
}

fun RecyclerView.cotykRowDividers() {
    val divider = androidx.recyclerview.widget.DividerItemDecoration(context, RecyclerView.VERTICAL)
    divider.setDrawable(androidx.core.content.ContextCompat.getDrawable(context, R.drawable.bg_row_divider)!!)
    addItemDecoration(divider)
}

private fun View.sp(value: Int): Int = TypedValue.applyDimension(
    TypedValue.COMPLEX_UNIT_SP, value.toFloat(), resources.displayMetrics
).toInt()

private fun View.dp(value: Int): Int = TypedValue.applyDimension(
    TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics
).toInt()
