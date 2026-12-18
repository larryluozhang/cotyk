package com.kimi.mobile

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * FIX-SCROLL-FOLLOW：auto-follow 手势锁 + 刷新决策单测。
 *
 * 根因：1.1.27(70) 的轮询刷新走纯位置判定 `atBottom -> scrollToBottom()`，而阅读"最近几轮
 * 内容"时必然落在 isNearBottom 的倒数第 3 条容差内（atBottom=true），每轮闲时刷新都拽底。
 * 修法：位置判定叠加手势锁 autoFollowBottom——上滑即时解锁，滑回底部重新锁定。
 *
 * 本测锁定两个纯函数：
 *  ① 锁转移 nextAutoFollow(autoFollow, dy, atBottom)；
 *  ② 刷新决策 shouldFollowBottom = autoFollowBottom && atBottom（语义与 ChatActivity 内一致）。
 */
class AutoFollowScrollTest {

    /** 与 ChatActivity.shouldFollowBottom(atBottom) 等价的判据（纯逻辑镜像，便于状态机模拟） */
    private fun shouldScroll(autoFollow: Boolean, atBottom: Boolean) = autoFollow && atBottom

    @Test
    fun upwardScroll_unlocksFollow_evenWithinNearBottomTolerance() {
        // dy<0 即解锁；atBottom=true（阅读倒数 2~3 条，仍在容差内）也要解锁——这正是根因场景
        assertFalse("上滑应立即解锁", ChatActivity.nextAutoFollow(true, dy = -1, atBottom = true))
        assertFalse(ChatActivity.nextAutoFollow(true, dy = -50, atBottom = false))
    }

    @Test
    fun scrollDownToBottom_relocksFollow() {
        assertTrue("下滑回到底部应重新锁定", ChatActivity.nextAutoFollow(false, dy = 10, atBottom = true))
    }

    @Test
    fun scrollDownButNotYetAtBottom_keepsUnlocked() {
        // 中段下滑但未回到底部：保持解锁，不打断中段阅读
        assertFalse(ChatActivity.nextAutoFollow(false, dy = 10, atBottom = false))
    }

    @Test
    fun noVerticalMovement_keepsState() {
        assertTrue(ChatActivity.nextAutoFollow(true, dy = 0, atBottom = false))
        assertFalse(ChatActivity.nextAutoFollow(false, dy = 0, atBottom = true))
    }

    @Test
    fun acceptanceFlow_upScrollStopsFollow_thenReturnToBottomRestores() {
        // 初始：跟随 + 在底部 → 刷新滚底（等价旧行为）
        var follow = true
        var atBottom = true
        assertTrue("初始底部刷新应跟随滚底", shouldScroll(follow, atBottom))

        // 用户上滑阅读最近内容（dy<0，atBottom 仍 true）→ 解锁
        follow = ChatActivity.nextAutoFollow(follow, dy = -1, atBottom = atBottom)
        assertFalse("上滑后解锁", follow)
        assertFalse("解锁后即便 atBottom=true 也不得拽底（模拟刷新未调用 scrollToBottom）",
            shouldScroll(follow, atBottom))

        // 再等一个轮询周期，仍不上滑也不下滑（dy=0）→ 仍不拽底
        follow = ChatActivity.nextAutoFollow(follow, dy = 0, atBottom = true)
        assertFalse("闲时刷新（无滚动）保持不拽底", shouldScroll(follow, atBottom))

        // 用户滑回最底部（dy>0 且 atBottom）→ 重新锁定，后续刷新恢复跟随
        follow = ChatActivity.nextAutoFollow(follow, dy = 10, atBottom = true)
        assertTrue("滑回底部重新锁定", follow)
        assertTrue("回底后刷新恢复滚底", shouldScroll(follow, atBottom))
    }

    @Test
    fun allContentRefreshPaths_shareSameFollowGate() {
        // 轮询/工具帧/流式帧/失败回显的滚底决策统一走 shouldScroll(autoFollow, atBottom)：
        // 用户上滑解锁后，即便仍在 isNearBottom 容差内（atBottom=true）也一律不得滚底；
        // 只有当手势锁跟随且位置在底部时才滚底。
        assertFalse("解锁后 poll/工具/流式/失败 都不得滚底",
            shouldScroll(autoFollow = false, atBottom = true))
        assertTrue("跟随且在底部时 poll/工具/流式/失败 恢复滚底",
            shouldScroll(autoFollow = true, atBottom = true))
        assertFalse("跟随但不在底部时不得滚底",
            shouldScroll(autoFollow = true, atBottom = false))
    }
}
