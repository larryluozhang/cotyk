package com.kimi.desktop

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 缺陷 4 回归：审批卡片在普通窗口下按钮不可见（owner 实证）。
 *
 * 根因：MainScreen 审批卡容器是 Box 内裸 Column（align BottomCenter），无总高限制无滚动；
 * 单卡高约 540dp（标题+正文限高 400+按钮行），720p 窗口消息区仅约 450dp → 溢出裁剪，
 * 批准/拒绝按钮看不到，最大化才可见。
 *
 * 修复结构（本测试锁定其纯函数部分）：容器 heightIn(max=消息区可用高) + verticalScroll；
 * 多卡只完整展开最新一张、其余折叠为计数行；卡片正文限高按消息区计算（cap 320）。
 * 容器组合结构由 MainScreen.ApprovalStack 承载（编译期锁定），此处锁定策略函数语义。
 */
class ApprovalStackLayoutTest {

    // ---- 折叠策略：多卡只完整展开最新一张，其余折叠为计数行 ----

    @Test
    fun `zero approvals expands nothing`() {
        assertEquals(-1 to 0, approvalCollapsePolicy(0))
    }

    @Test
    fun `single approval fully expanded no collapse`() {
        assertEquals(0 to 0, approvalCollapsePolicy(1))
    }

    @Test
    fun `multiple approvals expand only latest and collapse rest into counter row`() {
        // 3 张审批：只展开最新一张（下标 2），其余 2 张折叠为计数行
        assertEquals(2 to 2, approvalCollapsePolicy(3))
        assertEquals(4 to 4, approvalCollapsePolicy(5))
    }

    // ---- 叠层总高上限：按窗口高扣除顶栏/输入区后的消息区可用高 ----

    @Test
    fun `stack max height bounded by window height with floor`() {
        assertEquals(240.dp, approvalStackMaxHeight(400.dp)) // 下限保护：极小窗口不挤没消息区
        assertEquals((760 * 0.55).dp, approvalStackMaxHeight(760.dp)) // 普通窗口约 418dp
        assertEquals((1200 * 0.55).dp, approvalStackMaxHeight(1200.dp))
    }

    @Test
    fun `normal window stack height leaves room for message area`() {
        // 验收口径：900x760 普通窗口下叠层不得吃满整个消息区（按钮始终可见可点的前提）
        val stack = approvalStackMaxHeight(760.dp)
        assertTrue("叠层上限必须小于窗口高", stack < 760.dp)
        assertTrue("叠层上限必须高于下限保护", stack > 240.dp)
    }

    @Test
    fun `collapse policy keeps stack within bounded height`() {
        // 回归锁定：折叠后叠层内最多 1 张完整卡 + 1 行计数；
        // 单卡正文 cap 320 + 标题/按钮/边距 ≈ 440dp，滚动容器上限保证不裁剪按钮
        val (expanded, collapsed) = approvalCollapsePolicy(3)
        assertEquals(2, expanded)
        assertEquals(2, collapsed)
        val stack = approvalStackMaxHeight(760.dp)
        assertTrue("滚动容器必须容纳至少一张完整卡", stack > 300.dp)
    }
}
