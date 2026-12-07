package com.kimi.mobile

import android.content.Context
import android.util.AttributeSet
import android.view.View.MeasureSpec
import android.widget.ScrollView

/**
 * Keep long filters/errors scrollable without taking the session lists' entire viewport.
 * Only the header lives here; RecyclerViews are siblings, never nested scrolling children.
 */
class SessionsHeaderScrollView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0
) : ScrollView(context, attrs, defStyleAttr) {
    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val boundedHeightSpec = if (MeasureSpec.getMode(heightMeasureSpec) == MeasureSpec.UNSPECIFIED) {
            heightMeasureSpec
        } else {
            // The toolbar has already been measured by the parent LinearLayout. Leave at
            // least 40% of the remaining height for the ordinary and expanded dispatch lists.
            val maxHeight = (MeasureSpec.getSize(heightMeasureSpec) * 0.6f).toInt()
            MeasureSpec.makeMeasureSpec(maxHeight, MeasureSpec.AT_MOST)
        }
        super.onMeasure(widthMeasureSpec, boundedHeightSpec)
    }
}
