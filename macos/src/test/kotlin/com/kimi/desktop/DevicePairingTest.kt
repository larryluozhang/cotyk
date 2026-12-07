package com.kimi.desktop

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** CP-SLIM-V2-D：配对码解析与主机清单门禁的纯逻辑测试（无网络）。 */
class DevicePairingTest {

    // ---- parsePairingInput ----

    @Test
    fun `parse qr payload with pairing_id`() {
        val json = """{"v":1,"bridge_url":"http://mac:9101","bridge_id":"b1","pairing_id":"pid123","secret":"sec456"}"""
        val input = DevicePairing.parsePairingInput(json, "http://fallback:1")
        assertEquals("pid123", input!!.pairingId)
        assertEquals("sec456", input.secret)
        assertEquals("http://mac:9101", input.bridgeUrl)
    }

    @Test
    fun `parse qr payload without pairing_id rejected`() {
        val json = """{"v":1,"bridge_url":"http://mac:9101","secret":"sec456"}"""
        assertNull(DevicePairing.parsePairingInput(json, "http://fallback:1"))
    }

    @Test
    fun `parse id colon secret`() {
        val input = DevicePairing.parsePairingInput("pid123:sec456", null)
        assertEquals("pid123", input!!.pairingId)
        assertEquals("sec456", input.secret)
        assertNull(input.bridgeUrl)
    }

    @Test
    fun `parse id secret with bridge url in text`() {
        val input = DevicePairing.parsePairingInput("http://mac:9101 pid123|sec456", null)
        assertEquals("pid123", input!!.pairingId)
        assertEquals("sec456", input.secret)
        assertEquals("http://mac:9101", input.bridgeUrl)
    }

    @Test
    fun `parse bare secret without pairing_id rejected`() {
        assertNull(DevicePairing.parsePairingInput("just-a-long-secret-value", null))
        assertNull(DevicePairing.parsePairingInput("", null))
    }

    // ---- selectorProfiles ----

    private fun profile(name: String, url: String, type: String) =
        HostProfile(id = "p-$name", name = name, url = url, token = "", type = type)

    @Test
    fun `constrained filters hosts outside the visible list`() {
        val visible = DevicePairing.VisibleHosts(
            bridgeUrl = "http://mac:9101", bridgeId = "b", hostBackends = listOf("mac:kimi"),
            thisHostBackend = "mac:kimi", source = "server-info"
        )
        val r = DevicePairing.selectorProfiles(
            listOf(profile("Mac", "http://mac:9101", "kimi"), profile("Dev", "http://dev:9101", "kimi")),
            visible
        )
        assertTrue(r.constrained)
        assertFalse(r.fellBack)
        assertEquals(listOf("Mac"), r.profiles.map { it.name })
    }

    @Test
    fun `host matching is case insensitive`() {
        val visible = DevicePairing.VisibleHosts(
            bridgeUrl = "http://mac:9101", bridgeId = "b", hostBackends = listOf("Mac:Kimi"),
            thisHostBackend = "mac:kimi", source = "admin"
        )
        val r = DevicePairing.selectorProfiles(listOf(profile("Mac", "http://MAC:9101/", "Kimi")), visible)
        assertTrue(r.constrained)
        assertEquals(1, r.profiles.size)
    }

    @Test
    fun `empty visible list means no constraint`() {
        val visible = DevicePairing.VisibleHosts("http://mac:9101", "b", emptyList(), "", "server-info")
        val profiles = listOf(profile("Mac", "http://mac:9101", "kimi"))
        val r = DevicePairing.selectorProfiles(profiles, visible)
        assertFalse(r.constrained)
        assertFalse(r.fellBack)
        assertEquals(profiles, r.profiles)
    }

    @Test
    fun `null visible means no constraint`() {
        val profiles = listOf(profile("Mac", "http://mac:9101", "kimi"))
        val r = DevicePairing.selectorProfiles(profiles, null)
        assertFalse(r.constrained)
        assertEquals(profiles, r.profiles)
    }

    @Test
    fun `fallback keeps all profiles when nothing matches`() {
        // 老用户升级降级：清单与本地档案完全对不上时不锁空
        val visible = DevicePairing.VisibleHosts(
            bridgeUrl = "http://other:9101", bridgeId = "b", hostBackends = listOf("other:codex"),
            thisHostBackend = "other:codex", source = "server-info"
        )
        val profiles = listOf(profile("Mac", "http://mac:9101", "kimi"))
        val r = DevicePairing.selectorProfiles(profiles, visible)
        assertTrue(r.fellBack)
        assertFalse(r.constrained)
        assertEquals(profiles, r.profiles)
    }
}
