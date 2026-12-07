package com.kimi.mobile

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** AND-RT-06B：Push 通道裁决与兜底退避曲线锁定。 */
class PushChannelManagerTest {

    @Test
    fun `无GMS国产ROM落降级短轮询`() {
        val ch = PushChannelManager.resolve(false, "vivo")
        assertEquals(PushChannelManager.Channel.DEGRADED_POLL, ch)
        assertTrue(PushChannelManager.lastReason.contains("vivo"))
    }

    @Test
    fun `GMS可用但服务端未就绪仍降级`() {
        val ch = PushChannelManager.resolve(true, "google")
        assertEquals(PushChannelManager.Channel.DEGRADED_POLL, ch)
        assertTrue(PushChannelManager.lastReason.contains("push"))
    }

    @Test
    fun `曲线封顶与起步`() {
        assertEquals(5_000L, ChatActivity.fallbackDelayMs(1))
        assertEquals(5_000L, ChatActivity.fallbackDelayMs(0))
        assertEquals(8_000L, ChatActivity.fallbackDelayMs(2))
        assertEquals(15_000L, ChatActivity.fallbackDelayMs(10))
    }
}
