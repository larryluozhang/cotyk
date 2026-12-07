package com.kimi.mobile

import android.os.Bundle
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.app.AppCompatDelegate

/** Shared skin policy only: fixed dark scheme and real system font weights for all existing pages. */
abstract class CotykActivity : AppCompatActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        AppCompatDelegate.setDefaultNightMode(AppCompatDelegate.MODE_NIGHT_YES)
        super.onCreate(savedInstanceState)
    }

    override fun setContentView(layoutResID: Int) {
        super.setContentView(layoutResID)
        window.decorView.rootView.disableSyntheticTextStyles()
    }
}

private fun View.disableSyntheticTextStyles() {
    if (this is TextView) {
        paint.isFakeBoldText = false
        paint.textSkewX = 0f
    }
    if (this is ViewGroup) {
        for (index in 0 until childCount) getChildAt(index).disableSyntheticTextStyles()
    }
}
