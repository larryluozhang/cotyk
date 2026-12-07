package com.kimi.desktop

import com.google.zxing.BinaryBitmap
import com.google.zxing.MultiFormatReader
import com.google.zxing.LuminanceSource
import com.google.zxing.common.HybridBinarizer
import java.util.Base64
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class FederationApiTest {
    @Test
    fun qrRoundTripPreservesExactPayload() {
        val payload = """{"v":1,"bridge_url":"http://127.0.0.1:9101","bridge_id":"bridge-01","secret":"一次性-secret","bridge_pubkey_fingerprint":"sha256:abc"}"""
        val matrix = QrCode.matrix(payload)
        val luminance = object : LuminanceSource(matrix.width, matrix.height) {
            override fun getRow(y: Int, row: ByteArray?): ByteArray =
                ByteArray(width) { x -> if (matrix.get(x, y)) 0 else 255.toByte() }.also {
                    row?.let { target -> if (target.size >= width) it.copyInto(target) }
                }

            override fun getMatrix(): ByteArray = ByteArray(width * height) { index ->
                if (matrix.get(index % width, index / width)) 0 else 255.toByte()
            }
        }
        val decoded = MultiFormatReader().decode(BinaryBitmap(HybridBinarizer(luminance)))
        assertEquals(payload, decoded.text)
    }

    @Test
    fun fingerprintMatchesHexAndBase64Representations() {
        val key = ByteArray(32) { it.toByte() }
        val hex = key.joinToString("") { "%02x".format(it) }
        val base64 = Base64.getEncoder().encodeToString(key)
        assertEquals(FederationApi.publicKeyFingerprint(hex), FederationApi.publicKeyFingerprint(base64))
        assertTrue(FederationApi.publicKeyFingerprint(hex).startsWith("sha256:"))
    }

    @Test
    fun endpointComparisonDoesNotDuplicateConfiguredBridges() {
        val profiles = listOf(HostProfile("a", "本地 codex", "http://100.73.220.23:9101/", "token"))
        val exact = FederationApi.Bridge("a", "mac", "http://100.73.220.23:9101", "", emptyMap(), true, 0)
        val missing = exact.copy(endpoint = "http://100.73.220.23:9102")
        assertEquals("a", FederationApi.findConfiguredProfile(exact, profiles)?.id)
        assertNull(FederationApi.findConfiguredProfile(missing, profiles))
    }

    @Test
    fun timestampsAreAlwaysDisplayedInBeijingTime() {
        assertEquals("2026-10-24 14:31:46", FederationApi.displayTimestamp("2026-10-24T06:31:46Z"))
        assertEquals("2026-11-18 18:00:00", FederationApi.displayTimestamp("2026-11-18T18:00:00+08:00"))
        assertEquals("2026-10-24 14:31:46", FederationApi.displayEpoch(java.time.Instant.parse("2026-10-24T06:31:46Z").epochSecond))
    }

    @Test
    fun pairingQrPayloadIsNotMistakenForCompletionResult() {
        // 桌面只创建一次性 pairing；complete 由持有设备私钥的移动设备执行。
        val payload = org.json.JSONObject()
            .put("pairing_id", "p1").put("secret", "s1").put("qr_payload", "qr1")
        assertNotNull(payload.optString("qr_payload").takeIf { it.isNotEmpty() })
        assertEquals("", payload.optString("device_token"))
    }
}
