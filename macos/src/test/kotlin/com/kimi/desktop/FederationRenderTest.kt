package com.kimi.desktop

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import org.junit.Rule
import org.junit.Test

/** 配对 QR 的真实 Compose 渲染冒烟；无网络与真实设备写入。 */
class FederationRenderTest {
    @get:Rule
    val compose = createComposeRule()

    @Test
    fun pairingQrRenders() {
        compose.setContent {
            KimiTheme {
                QrCodeImage("""{"v":1,"bridge_url":"http://127.0.0.1:9101","secret":"test-only"}""")
            }
        }
        compose.onNodeWithContentDescription("设备配对二维码，内容与服务端 qr_payload 一致").assertIsDisplayed()
    }
}
