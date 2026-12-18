package com.kimi.desktop

import org.junit.Test

/**
 * 自动跟随手势锁纯逻辑回归（FIX-FOLLOW-LOCK）。
 *
 * 缺陷 A/B 根因：稳态与 3 秒窗口的自动滚底只看 listNearBottom（纯位置阈值，无手势锁），
 * 用户上滑读最近几条/尾部内容时一有新内容追加就被拽回底。修复引入 autoFollowBottom 手势锁，
 * 滚底仅在 shouldFollowBottom(autoFollowBottom, listNearBottom) 时发生。此处测其门控与滚动方向判定。
 */
class AutoFollowBottomTest {
    @Test
    fun shouldFollowBottom_onlyWhenLockOpenAndNearBottom() {
        // 跟随锁关闭时，即使位置在底部也不滚底（缺陷 A/B 的核心门控）
        assert(!shouldFollowBottom(autoFollowBottom = false, listNearBottom = true))
        // 跟随锁开启但不在底部（用户停在尾部上方）不跟随
        assert(!shouldFollowBottom(autoFollowBottom = true, listNearBottom = false))
        // 两者皆真才跟随（稳态 / 3 秒窗口滚底）
        assert(shouldFollowBottom(autoFollowBottom = true, listNearBottom = true))
    }

    @Test
    fun scrollDirection_indexChangeDominates() {
        // 索引变则按索引判向：向下滚向底部
        assert(scrollDirection(3, 0, 4, 0) == 1)
        // 索引变则按索引判向：向上滚开底部
        assert(scrollDirection(4, 0, 3, 0) == -1)
    }

    @Test
    fun scrollDirection_offsetUsedWhenIndexSame() {
        // 索引不变则按偏移判向（同一首可见项内精细滚动）
        assert(scrollDirection(3, 10, 3, 20) == 1)
        assert(scrollDirection(3, 20, 3, 10) == -1)
        // 位置未变 → 0（程序化滚动复位 / 无移动）
        assert(scrollDirection(3, 10, 3, 10) == 0)
    }
}
