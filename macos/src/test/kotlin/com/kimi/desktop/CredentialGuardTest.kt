package com.kimi.desktop

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.junit.runners.Parameterized
import java.io.File
import java.nio.file.Files
import java.nio.file.attribute.PosixFilePermissions

/**
 * 凭据写入不变量回归（2026-11-30 设计评审收口）：
 * 所有 local-owned 凭据字段 × 所有刷新路径参数化——任何凭据字段由有值变无值即失败。
 *
 * 覆盖路径：setLedgerConfig / setRegistryConfig / setDeviceInfo（配对重写）/ saveProfiles
 * （manifest·配对批量 upsert 落盘）/ applyEnrollment（redeem+manifest 全量落盘）。
 * Keychain 注入「set 成功 get 失败」假后端模拟锁屏/无头写假成功：迁移不得丢值。
 *
 * 隔离：gradle test 任务已把 user.home 重定向到 build/test-home（见 build.gradle.kts），
 * Keychain 注入内存后端，不触碰真实配置与登录钥匙串。
 */
@RunWith(Parameterized::class)
class CredentialGuardTest(
    private val field: String,
    private val path: String
) {
    companion object {
        private const val DEVICE_TOKEN = "dvc_token_aaa"
        private const val LEDGER_TOKEN = "ledger_token_bbb"
        private const val REGISTRY_TOKEN = "registry_token_ccc"
        private const val BRIDGE_TOKEN = "bridge_token_ddd"

        /** local-owned 凭据字段 × 刷新路径（笛卡尔积，逐格断言有值不得变无值） */
        @JvmStatic
        @Parameterized.Parameters(name = "{0} × {1}")
        fun cases(): List<Array<String>> {
            val fields = listOf("device_token", "inbox_token", "registry_token", "bridge_token")
            val paths = listOf("setLedgerConfig", "setRegistryConfig", "setDeviceInfo", "saveProfiles", "applyEnrollment")
            return fields.flatMap { f -> paths.map { p -> arrayOf(f, p) } }
        }

        private fun propsFile(): File = File(System.getProperty("user.home"), ".cotyk/config.properties")

        private fun readProps(): java.util.Properties {
            val p = java.util.Properties()
            val f = propsFile()
            if (f.isFile) f.inputStream().use { p.load(it) }
            return p
        }

        private fun writeProps(mutate: (java.util.Properties) -> Unit) {
            val p = readProps()
            mutate(p)
            propsFile().parentFile.mkdirs()
            propsFile().outputStream().use { p.store(it, "test") }
        }
    }

    /** 内存 Keychain 后端（可注入故障） */
    private class MemBackend(
        var failSet: Boolean = false,
        var lieOnSet: Boolean = false // set 返回成功但实际不落（锁屏/无头写假成功）
    ) : Keychain.Backend {
        val map = HashMap<String, String>()
        override fun get(account: String): String? = map[account]
        override fun set(account: String, value: String): Boolean {
            if (failSet) return false
            if (!lieOnSet) map[account] = value
            return true
        }
        override fun delete(account: String) { map.remove(account) }
    }

    private lateinit var mem: MemBackend
    private var oldBackend: Keychain.Backend? = null
    private var oldRejectHook: ((String, String) -> Unit)? = null
    private var oldMigrationHook: ((String, String) -> Unit)? = null
    private val rejectEvents = mutableListOf<Pair<String, String>>()
    private val migrationEvents = mutableListOf<Pair<String, String>>()

    @Before
    fun setUp() {
        oldBackend = Keychain.backend
        mem = MemBackend()
        Keychain.backend = mem
        oldRejectHook = Prefs.onCredentialGuardReject
        Prefs.onCredentialGuardReject = { account, source -> rejectEvents.add(account to source) }
        oldMigrationHook = Prefs.onKeychainMigrationFailure
        Prefs.onKeychainMigrationFailure = { account, source -> migrationEvents.add(account to source) }
        resetState()
    }

    @After
    fun tearDown() {
        Keychain.backend = oldBackend
        Prefs.onCredentialGuardReject = oldRejectHook
        Prefs.onKeychainMigrationFailure = oldMigrationHook
    }

    /** 每个用例从「全部凭据已就位」的干净状态出发 */
    private fun resetState() {
        rejectEvents.clear()
        mem.map.clear()
        writeProps { p ->
            p.clear()
            p.setProperty("host_profiles", "[]")
        }
        // 设备身份（Keychain 路径）
        Prefs.setDeviceInfo("dev-1", DEVICE_TOKEN, "pub-1", "priv-1", "http://ledger:9300", "client")
        // 账本写 token（Keychain 路径）
        Prefs.setLedgerConfig("http://ledger:9300", LEDGER_TOKEN)
        // registry token（Keychain 路径）
        Prefs.setRegistryConfig("http://registry:9400", "default", REGISTRY_TOKEN)
        // 桥 token（档案 + Keychain）
        Prefs.upsertProfile(HostProfile(id = "p-1", name = "Mac", url = "http://mac:9102", token = BRIDGE_TOKEN, type = "kimi"))
        assertEquals(DEVICE_TOKEN, Prefs.deviceToken())
        assertEquals(LEDGER_TOKEN, Prefs.ledgerToken())
        assertEquals(REGISTRY_TOKEN, Prefs.registryToken())
        assertEquals(BRIDGE_TOKEN, Prefs.profiles().first { it.id == "p-1" }.token)
    }

    private fun assertAllCredentialsIntact(context: String, bridgeExpected: String = BRIDGE_TOKEN) {
        assertEquals("$context: device_token 丢值", DEVICE_TOKEN, Prefs.deviceToken())
        assertEquals("$context: inbox token 丢值", LEDGER_TOKEN, Prefs.ledgerToken())
        assertEquals("$context: registry token 丢值", REGISTRY_TOKEN, Prefs.registryToken())
        assertEquals("$context: bridge token 丢值", bridgeExpected, Prefs.profiles().first { it.id == "p-1" }.token)
    }

    /** 按路径执行「刷新」，token 参数为空（对端未下发/刷新未携带的常态） */
    private fun runRefresh(p: String) {
        when (p) {
            "setLedgerConfig" -> Prefs.setLedgerConfig("http://ledger:9300", "")
            "setRegistryConfig" -> Prefs.setRegistryConfig("http://registry:9400", "default", "")
            "setDeviceInfo" -> Prefs.setDeviceInfo("dev-1", "", "pub-1", "priv-1", "http://ledger:9300", "client")
            "saveProfiles" -> Prefs.saveProfiles(
                // manifest 刷新批量重写：档案列表不含 token（新契约 proxy 形态 / 对端未下发）
                listOf(HostProfile(id = "p-1", name = "Mac", url = "http://mac:9102", token = "", type = "kimi"))
            )
            "applyEnrollment" -> {
                // redeem 响应带 device_token，但 manifest 主机项不含桥 token（P1c 新契约）
                val redeem = PairingEnrollment.RedeemResult(
                    sessionId = "dev-1", realmId = "default", targetRole = "client",
                    deviceToken = DEVICE_TOKEN, devicePrincipal = "device:dev-1",
                    ledgerBaseUrl = "http://ledger:9300", visibleHosts = listOf("mac:kimi")
                )
                val manifest = PairingEnrollment.Manifest(
                    serverVersion = "1.0.0", realmId = "default", realmDisplay = "默认",
                    targetRole = "client",
                    hosts = listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "", token = "", route = "mac-kimi", proxy = true)),
                    ledgerUrl = "http://ledger:9300"
                )
                PairingEnrollment.applyEnrollment(redeem, manifest)
            }
        }
    }

    @Test
    fun refreshNeverClearsLocalOwnedCredentials() {
        runRefresh(path)
        // applyEnrollment 的 manifest 用 proxy 档案重写 p-1（route 非空、token 空是契约形态，
        // 桥凭证改由服务端持有）——bridge token 不在该路径的 local-owned 断言范围
        // applyEnrollment 按 ADR-DEVICE-ENROLLMENT-001 用设备凭证覆盖 inbox token
        // （设备凭证即账本写凭证，属值轮换非丢值）——断言「非空」而非旧值
        if (path == "applyEnrollment") {
            assertEquals("device_token 丢值", DEVICE_TOKEN, Prefs.deviceToken())
            assertTrue("inbox token 被清空", Prefs.ledgerToken().isNotEmpty())
            assertEquals("registry token 丢值", REGISTRY_TOKEN, Prefs.registryToken())
            // ②双胞胎治理后：manifest proxy 档案（visible_hosts=["mac:kimi"]，与 p-1 同 identity）
            // 按 M4 契约收敛——p-1 旧 direct 档案软删除入 retired 备份区（可恢复，非丢档案；
            // 桥 token 留 Keychain 随恢复完整复原）。不变量断言相应落点：
            // - proxy 档案落盘（新契约形态，token 空由服务端持桥凭证）
            // - p-1 不在活动列表（被顶替），但在 retired 备份区可恢复（软删除 ≠ 真删）
            assertTrue("manifest proxy 档案未落盘", Prefs.profiles().any { it.route == "mac-kimi" })
            assertTrue("同 identity 旧 direct 档案应被收敛（proxy 优先）", Prefs.profiles().none { it.id == "p-1" })
            val retired = Prefs.retiredProfiles()
            assertTrue("被顶替档案必须入 retired 备份区（可恢复，不得真删）", retired.any { it.profile.id == "p-1" })
            assertEquals(
                "retired 档案必须可完整恢复（同 id 回活动列表）",
                true,
                Prefs.restoreRetiredProfile("p-1")
            )
            assertEquals("bridge token 丢值（恢复后）", BRIDGE_TOKEN, Prefs.profiles().first { it.id == "p-1" }.token)
            // 清理恢复出的档案，避免影响同进程其他参数化用例
            Prefs.saveProfiles(Prefs.profiles().filterNot { it.id == "p-1" })
            return
        }
        assertAllCredentialsIntact("$field × $path")
        // 被守卫拦截的空值写入必须产生告警事件（路径确实尝试过清凭据时）
        val guardedField = when (path) {
            "setLedgerConfig" -> "inbox_token"
            "setRegistryConfig" -> "registry_token"
            "setDeviceInfo" -> "device_token"
            else -> null
        }
        if (guardedField != null && field == guardedField) {
            assertTrue("$path 空 token 应触发凭据守卫事件", rejectEvents.isNotEmpty())
        }
    }

    @Test
    fun explicitNewValueStillWrites() {
        // 守卫只拦「有值→无值」；显式新值必须照常写入（防误伤正常轮换）
        when (field) {
            "device_token" -> {
                Prefs.setDeviceInfo("dev-1", "dvc_token_new", "pub-1", "priv-1", "http://ledger:9300", "client")
                assertEquals("dvc_token_new", Prefs.deviceToken())
            }
            "inbox_token" -> {
                Prefs.setLedgerConfig("http://ledger:9300", "ledger_token_new")
                assertEquals("ledger_token_new", Prefs.ledgerToken())
            }
            "registry_token" -> {
                Prefs.setRegistryConfig("http://registry:9400", "default", "registry_token_new")
                assertEquals("registry_token_new", Prefs.registryToken())
            }
            "bridge_token" -> {
                Prefs.setProfileToken("p-1", "bridge_token_new")
                assertEquals("bridge_token_new", Prefs.profiles().first { it.id == "p-1" }.token)
            }
        }
    }

    @Test
    fun keychainFakeSuccessMigrationKeepsLegacyValue() {
        // Keychain 假后端「set 成功 get 读不出」（锁屏/无头写假成功）：
        // 迁移不得删 Properties 旧明文，读路径继续从文件读到旧值（功能不中断）
        mem.map.clear()
        writeProps { p ->
            p.clear()
            p.setProperty("host_profiles", "[]")
            p.setProperty("prefs_device_token", DEVICE_TOKEN)
            p.setProperty("prefs_inbox_token", LEDGER_TOKEN)
            p.setProperty("prefs_registry_token", REGISTRY_TOKEN)
        }
        mem.lieOnSet = true
        assertEquals("device_token 迁移假成功丢值", DEVICE_TOKEN, Prefs.deviceToken())
        assertEquals("inbox token 迁移假成功丢值", LEDGER_TOKEN, Prefs.ledgerToken())
        assertEquals("registry token 迁移假成功丢值", REGISTRY_TOKEN, Prefs.registryToken())
        val p = readProps()
        assertEquals("device_token 旧明文被误删", DEVICE_TOKEN, p.getProperty("prefs_device_token"))
        assertEquals("inbox token 旧明文被误删", LEDGER_TOKEN, p.getProperty("prefs_inbox_token"))
        assertEquals("registry token 旧明文被误删", REGISTRY_TOKEN, p.getProperty("prefs_registry_token"))
    }

    @Test
    fun keychainFailureKeepsWritesOnPropertiesFallback() {
        // Keychain 完全不可写（非 mac/后端故障）：新值落 Properties 兜底，不丢
        mem.failSet = true
        Prefs.setLedgerConfig("http://ledger:9300", "ledger_token_fallback")
        assertEquals("ledger_token_fallback", Prefs.ledgerToken())
        assertEquals("ledger_token_fallback", readProps().getProperty("prefs_inbox_token"))
    }

    @Test
    fun configFileIsOwnerOnly() {
        Prefs.setLedgerConfig("http://ledger:9300", LEDGER_TOKEN)
        val perms = Files.getPosixFilePermissions(propsFile().toPath())
        assertEquals("config.properties 必须 0600（含凭据兜底）", PosixFilePermissions.fromString("rw-------"), perms)
    }

    @Test
    fun explicitClearStillAllowed() {
        // 显式清除路径（用户解绑/吊销）不受守卫拦截
        Prefs.setProfileToken("p-1", "")
        assertEquals("", Prefs.profiles().first { it.id == "p-1" }.token)
        Prefs.clearDevice()
        assertEquals("", Prefs.deviceToken())
        assertFalse(Prefs.devicePaired())
    }

    @Test
    fun emptyToEmptyIsNotARejection() {
        // 空→空无操作不算拒绝（新装首配对前 repeated 空写不刷告警）
        Prefs.clearDevice()
        mem.map.remove(Keychain.ACCOUNT_DEVICE_TOKEN) // clearDevice 走真实后端时未必清掉注入后端，显式清
        rejectEvents.clear()
        Prefs.setDeviceInfo("dev-1", "", "pub-1", "priv-1", "http://ledger:9300", "client")
        assertTrue("空→空不应产生守卫事件", rejectEvents.isEmpty())
    }

    @Test
    fun guardDoesNotBlockNonCredentialFields() {
        // merge-not-replace 不误伤非凭据字段：URL/role/主机列表等照常更新
        Prefs.setLedgerConfig("http://ledger2:9300", "")
        assertEquals("http://ledger2:9300", readProps().getProperty("prefs_inbox_url"))
        Prefs.setDeviceInfo("dev-2", "", "pub-1", "priv-1", "http://ledger:9300", "admin")
        assertEquals("dev-2", Prefs.deviceId())
        assertEquals("admin", Prefs.deviceRole())
        // saveProfiles 重写主机列表（URL 变更）照常生效，且空 token 不清桥 token
        Prefs.saveProfiles(listOf(HostProfile(id = "p-1", name = "Mac", url = "http://mac2:9102", token = "", type = "kimi")))
        assertEquals("http://mac2:9102", Prefs.profiles().first { it.id == "p-1" }.url)
        assertAllCredentialsIntact("非凭据字段更新后", bridgeExpected = BRIDGE_TOKEN)
        // 设备/账本/registry token 均未受影响
        assertEquals(DEVICE_TOKEN, Prefs.deviceToken())
        assertEquals(LEDGER_TOKEN, Prefs.ledgerToken())
        assertEquals(REGISTRY_TOKEN, Prefs.registryToken())
    }

    @Test
    fun profilesJsonNeverPersistsTokenPlaintextWhenKeychainWorks() {
        val raw = readProps().getProperty("host_profiles", "[]")
        val arr = org.json.JSONArray(raw)
        for (i in 0 until arr.length()) {
            val o = arr.getJSONObject(i) as JSONObject
            assertFalse("档案 JSON 不得落 token 明文", o.has("token"))
        }
        assertNotEquals("", Prefs.profiles().first { it.id == "p-1" }.token)
    }

    // ---- 缺陷 2 回归：manifest 刷新（saveProfiles 批量重写）不得清掉 device_token ----

    @Test
    fun manifestRefreshPreservesLegacyDeviceTokenInProperties() {
        // device_token 只存在于 Properties 兜底（Keychain 未写入的旧安装形态）：
        // manifest 刷新批量重写档案（merge-not-replace）后必须原样保留，绝不静默清空 → 全量 401
        mem.map.remove(Keychain.ACCOUNT_DEVICE_TOKEN)
        writeProps { p -> p.setProperty("prefs_device_token", DEVICE_TOKEN) }
        assertEquals(DEVICE_TOKEN, Prefs.deviceToken())
        Prefs.saveProfiles(
            listOf(HostProfile(id = "p-1", name = "Mac", url = "http://mac:9102", token = "", type = "kimi"))
        )
        assertEquals("manifest 刷新后 device_token 丢值", DEVICE_TOKEN, Prefs.deviceToken())
    }

    @Test
    fun manifestRefreshPreservesKeychainDeviceToken() {
        // device_token 在 Keychain（正常形态）：manifest 刷新批量重写后照常可读
        assertEquals(DEVICE_TOKEN, Prefs.deviceToken())
        Prefs.saveProfiles(
            listOf(HostProfile(id = "p-1", name = "Mac", url = "http://mac:9102", token = "", type = "kimi"))
        )
        assertEquals("manifest 刷新后 device_token 丢值", DEVICE_TOKEN, Prefs.deviceToken())
        assertTrue("设备配对态不得因刷新失效", Prefs.devicePaired())
    }

    // ---- 缺陷 3 回归：Keychain 迁移失败必须告警（UI 可见）+ 留 .bak 副本，绝不静默当成功 ----

    @Test
    fun migrationFailureAlertsAndKeepsBackupCopy() {
        mem.map.clear()
        writeProps { p ->
            p.clear()
            p.setProperty("host_profiles", "[]")
            p.setProperty("prefs_device_token", DEVICE_TOKEN)
        }
        mem.lieOnSet = true // 写假成功：set 返回 true 但读回不符 → 迁移必须判失败
        migrationEvents.clear()
        assertEquals("迁移失败不得丢值", DEVICE_TOKEN, Prefs.deviceToken())
        assertTrue("迁移失败必须告警（UI 可见事件）", migrationEvents.any { it.first == Keychain.ACCOUNT_DEVICE_TOKEN })
        val bak = File(propsFile().parentFile, "config.properties.bak")
        assertTrue("迁移失败必须保留 .bak 副本", bak.isFile)
        assertTrue(".bak 副本必须含原凭据（绝不静默清空）", bak.readText().contains(DEVICE_TOKEN))
        // 原文件兜底值原样保留（功能不中断）
        assertEquals(DEVICE_TOKEN, readProps().getProperty("prefs_device_token"))
    }

    @Test
    fun successfulMigrationWritesNoBackupAndNoAlert() {
        // 成功迁移不得误报：无告警事件、无 .bak 产生
        mem.map.clear()
        writeProps { p ->
            p.clear()
            p.setProperty("host_profiles", "[]")
            p.setProperty("prefs_device_token", "dvc_migrate_ok")
        }
        migrationEvents.clear()
        val bak = File(propsFile().parentFile, "config.properties.bak")
        if (bak.isFile) bak.delete()
        assertEquals("dvc_migrate_ok", Prefs.deviceToken())
        assertEquals("dvc_migrate_ok", mem.map[Keychain.ACCOUNT_DEVICE_TOKEN])
        assertTrue("成功迁移不得告警", migrationEvents.isEmpty())
        assertFalse("成功迁移不得产生 .bak", bak.isFile)
    }
}
