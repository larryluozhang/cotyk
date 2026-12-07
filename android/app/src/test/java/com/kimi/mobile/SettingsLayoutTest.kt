package com.kimi.mobile

import android.view.View
import android.widget.Button
import android.widget.TextView
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.annotation.Config
import org.robolectric.annotation.LooperMode

/** 设置页瘦身（2026-11-29 owner 拍板）布局回归：首屏区块收敛 + 高级组折叠记忆 + 调试入口隐藏。 */
@RunWith(org.robolectric.RobolectricTestRunner::class)
@Config(sdk = [34])
@LooperMode(LooperMode.Mode.PAUSED)
class SettingsLayoutTest {

    private fun newActivity(): SettingsActivity =
        Robolectric.buildActivity(SettingsActivity::class.java).create().get()

    @Test
    fun firstScreenKeepsOnlySlimBlocks() {
        val activity = newActivity()
        try {
            // 首屏保留：主机档案（含配对/添加设备）、新会话默认值、版本+检查更新
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.profileList).visibility)
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.btnPairing).visibility)
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.spinnerDefaultPermission).visibility)
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.spinnerDefaultModel).visibility)
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.tvVersion).visibility)
            assertEquals(View.VISIBLE, activity.findViewById<View>(R.id.btnCheckUpdate).visibility)
            // 已删：导入服务器入口
            assertEquals(
                "导入服务器入口必须移除",
                0,
                activity.resources.getIdentifier("btnImportProfile", "id", activity.packageName)
            )
        } finally {
            activity.finish()
        }
    }

    @Test
    fun advancedGroupCollapsedByDefaultAndRemembersExpansion() {
        val activity = newActivity()
        try {
            val container = activity.findViewById<View>(R.id.containerAdvanced)
            val toggle = activity.findViewById<TextView>(R.id.tvAdvancedToggle)
            // 默认收起
            assertEquals(View.GONE, container.visibility)
            assertEquals("展开 ▾", toggle.text.toString())
            // 高级组内的既有控件仍在（空闲刷新/后台能力/管理台/账本 token）
            assertNotNull(activity.findViewById<View>(R.id.rgRefreshInterval))
            assertNotNull(activity.findViewById<View>(R.id.btnBgCapability))
            assertNotNull(activity.findViewById<View>(R.id.btnConsole))
            assertNotNull(activity.findViewById<View>(R.id.etLedgerToken))
            // 点头部展开并持久记忆
            activity.findViewById<View>(R.id.headerAdvanced).performClick()
            assertEquals(View.VISIBLE, container.visibility)
            assertEquals("收起 ▴", toggle.text.toString())
            assertTrue(Prefs.advancedSettingsExpanded(activity))
        } finally {
            activity.finish()
        }
        // 新实例恢复展开态
        val reopened = newActivity()
        try {
            assertEquals(View.VISIBLE, reopened.findViewById<View>(R.id.containerAdvanced).visibility)
        } finally {
            Prefs.setAdvancedSettingsExpanded(reopened, false)
            reopened.finish()
        }
    }

    @Test
    fun debugEntryHiddenUntilVersionTappedSevenTimes() {
        val activity = newActivity()
        try {
            val btnDebug = activity.findViewById<Button>(R.id.btnDebug)
            val tvVersion = activity.findViewById<TextView>(R.id.tvVersion)
            assertEquals(View.GONE, btnDebug.visibility)
            repeat(6) { tvVersion.performClick() }
            assertEquals(View.GONE, btnDebug.visibility)
            tvVersion.performClick()
            assertEquals(View.VISIBLE, btnDebug.visibility)
        } finally {
            activity.finish()
        }
    }
}
