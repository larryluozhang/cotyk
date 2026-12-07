package com.kimi.desktop

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** P1c：Keychain 抽象（内存后端注入，不触碰真实登录钥匙串）。 */
class KeychainTest {

    private class MemBackend : Keychain.Backend {
        val map = HashMap<String, String>()
        override fun get(account: String): String? = map[account]
        override fun set(account: String, value: String): Boolean { map[account] = value; return true }
        override fun delete(account: String) { map.remove(account) }
    }

    private fun <T> withMemBackend(block: (MemBackend) -> T): T {
        val mem = MemBackend()
        val old = Keychain.backend
        Keychain.backend = mem
        try {
            return block(mem)
        } finally {
            Keychain.backend = old
        }
    }

    @Test
    fun `set get roundtrip via backend`() = withMemBackend { mem ->
        assertTrue(Keychain.set("device_token", "dvc_abc"))
        assertEquals("dvc_abc", Keychain.get("device_token"))
        assertEquals("dvc_abc", mem.map["device_token"])
    }

    @Test
    fun `get missing returns null`() = withMemBackend {
        assertNull(Keychain.get("nope"))
    }

    @Test
    fun `empty value treated as missing`() = withMemBackend { mem ->
        mem.map["k"] = ""
        assertNull(Keychain.get("k"))
    }

    @Test
    fun `delete removes entry`() = withMemBackend {
        Keychain.set("k", "v")
        Keychain.delete("k")
        assertNull(Keychain.get("k"))
    }

    @Test
    fun `set overwrites existing`() = withMemBackend {
        Keychain.set("k", "v1")
        Keychain.set("k", "v2")
        assertEquals("v2", Keychain.get("k"))
    }

    @Test
    fun `account names for profiles are stable`() {
        assertEquals("host_profile_token.p-1", Keychain.accountForProfile("p-1"))
        assertEquals("device_token", Keychain.ACCOUNT_DEVICE_TOKEN)
        assertEquals("prefs_inbox_token", Keychain.ACCOUNT_LEDGER_TOKEN)
        assertEquals("prefs_registry_token", Keychain.ACCOUNT_REGISTRY_TOKEN)
    }

    @Test
    fun `supported true when backend injected regardless of platform`() = withMemBackend {
        assertTrue(Keychain.supported)
    }

    // ---- setVerified（事务化写入：写后读回比对一致才算成功） ----

    /** set 返回成功但读不回（锁屏/无头 Keychain 写假成功场景） */
    private class LyingBackend : Keychain.Backend {
        override fun get(account: String): String? = null
        override fun set(account: String, value: String): Boolean = true
        override fun delete(account: String) {}
    }

    /** set 直接失败（Keychain 不可写） */
    private class FailingBackend : Keychain.Backend {
        override fun get(account: String): String? = null
        override fun set(account: String, value: String): Boolean = false
        override fun delete(account: String) {}
    }

    @Test
    fun `setVerified true on real roundtrip`() = withMemBackend {
        assertTrue(Keychain.setVerified("k", "v"))
        assertEquals("v", Keychain.get("k"))
    }

    @Test
    fun `setVerified false when write succeeds but readback missing`() {
        val old = Keychain.backend
        Keychain.backend = LyingBackend()
        try {
            assertFalse(Keychain.setVerified("k", "v"))
        } finally {
            Keychain.backend = old
        }
    }

    @Test
    fun `setVerified false when write fails`() {
        val old = Keychain.backend
        Keychain.backend = FailingBackend()
        try {
            assertFalse(Keychain.setVerified("k", "v"))
        } finally {
            Keychain.backend = old
        }
    }

    @Test
    fun `setVerified false for empty value`() = withMemBackend {
        assertFalse(Keychain.setVerified("k", ""))
    }

    @Test
    fun `setVerified false when readback mismatches`() {
        val old = Keychain.backend
        Keychain.backend = object : Keychain.Backend {
            override fun get(account: String): String? = "stale-value"
            override fun set(account: String, value: String): Boolean = true
            override fun delete(account: String) {}
        }
        try {
            assertFalse(Keychain.setVerified("k", "new-value"))
        } finally {
            Keychain.backend = old
        }
    }
}
