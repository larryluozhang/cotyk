package com.kimi.desktop

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** ADR-DEVICE-ENROLLMENT-001：短码/深链/qr_payload 解析与规范化（纯逻辑，无网络）。 */
class PairingEnrollmentTest {

    // ---- normalizeCode ----

    @Test
    fun `normalize strips whitespace and uppercases`() {
        assertEquals("COTYK-PAIR-AB2C-D3E4", PairingEnrollment.normalizeCode("  cotyk-pair-ab2c-d3e4 \n"))
    }

    @Test
    fun `normalize completes missing prefix for 4-4 body`() {
        assertEquals("COTYK-PAIR-AB2C-D3E4", PairingEnrollment.normalizeCode("ab2c-d3e4"))
        assertEquals("COTYK-PAIR-AB2C-D3E4", PairingEnrollment.normalizeCode("AB2C D3E4"))
    }

    @Test
    fun `normalize leaves non code text untouched`() {
        assertEquals("HELLO", PairingEnrollment.normalizeCode("hello"))
    }

    @Test
    fun `isPairingCode validates shape`() {
        assertTrue(PairingEnrollment.isPairingCode("COTYK-PAIR-AB2C-D3E4"))
        assertFalse(PairingEnrollment.isPairingCode("COTYK-PAIR-AB2C"))       // 短一段
        assertFalse(PairingEnrollment.isPairingCode("COTYK-PAIR-AB0C-D3E4"))  // 含 0（字母表外）
        assertFalse(PairingEnrollment.isPairingCode("AB2C-D3E4"))             // 缺前缀
    }

    // ---- parseDeepLink ----

    @Test
    fun `deep link parses code and server`() {
        val p = PairingEnrollment.parseDeepLink("cotyk://pair?code=COTYK-PAIR-AB2C-D3E4&server=http%3A%2F%2Fdeck%3A9300")
        assertEquals("COTYK-PAIR-AB2C-D3E4", p!!.code)
        assertEquals("http://deck:9300", p.serverBaseUrl)
    }

    @Test
    fun `deep link normalizes lowercase code`() {
        val p = PairingEnrollment.parseDeepLink("cotyk://pair?code=cotyk-pair-ab2c-d3e4")
        assertEquals("COTYK-PAIR-AB2C-D3E4", p!!.code)
        assertEquals("", p.serverBaseUrl)
    }

    @Test
    fun `deep link rejects wrong host and scheme`() {
        assertNull(PairingEnrollment.parseDeepLink("cotyk://other?code=COTYK-PAIR-AB2C-D3E4"))
        assertNull(PairingEnrollment.parseDeepLink("https://pair?code=COTYK-PAIR-AB2C-D3E4"))
        assertNull(PairingEnrollment.parseDeepLink("cotyk://pair?foo=bar"))
    }

    // ---- parseInput ----

    @Test
    fun `parse qr payload json`() {
        val json = """{"v":1,"type":"cotyk_pair","server":{"base_url":"http://deck:9300","server_id":"default"},"pairing":{"code":"COTYK-PAIR-AB2C-D3E4","expires_at":"2026-11-28T01:00:00+00:00","target_role":"client"}}"""
        val p = PairingEnrollment.parseInput(json)
        assertEquals("COTYK-PAIR-AB2C-D3E4", p!!.code)
        assertEquals("http://deck:9300", p.serverBaseUrl)
    }

    @Test
    fun `parse bare short code`() {
        val p = PairingEnrollment.parseInput("COTYK-PAIR-AB2C-D3E4")
        assertEquals("COTYK-PAIR-AB2C-D3E4", p!!.code)
        assertEquals("", p.serverBaseUrl)
    }

    @Test
    fun `parse short code without prefix`() {
        val p = PairingEnrollment.parseInput("ab2c-d3e4")
        assertEquals("COTYK-PAIR-AB2C-D3E4", p!!.code)
    }

    @Test
    fun `parse rejects garbage`() {
        assertNull(PairingEnrollment.parseInput(""))
        assertNull(PairingEnrollment.parseInput("hello world"))
        assertNull(PairingEnrollment.parseInput("""{"pairing":{}}"""))
    }

    // ---- deriveLedgerBase ----

    @Test
    fun `derive ledger base prefers explicit`() {
        assertEquals("http://deck:9300", PairingEnrollment.deriveLedgerBase("http://deck:9300/", "http://mac:9102"))
    }

    @Test
    fun `derive ledger base follows host with 9300`() {
        assertEquals("http://mac:9300", PairingEnrollment.deriveLedgerBase("", "http://mac:9102"))
    }
}
