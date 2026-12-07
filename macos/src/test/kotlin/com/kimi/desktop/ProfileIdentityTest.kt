package com.kimi.desktop

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * 配对档案身份键正典化回归（②双胞胎治理，2026-11-30 设计评审）：
 * - urlHost 剥端口根治：同 host 三端口三桥 upsert 不串；
 * - direct→proxy 跨形态双胞胎收敛：同 identity 旧 direct 档案软删除（retired 备份区可恢复）；
 * - 同名不同 identity（两台同名设备）不自动清理，报告交 UI 提示用户选择；
 * - 并发双配对写盘（tmp+rename + 进程内写锁）不产双胞胎、不留半写文件。
 *
 * 隔离：gradle test 任务 user.home 重定向 build/test-home（见 build.gradle.kts）；
 * Keychain 注入内存后端，不触碰真实配置与登录钥匙串。
 */
class ProfileIdentityTest {

    /** 内存 Keychain 后端（与 CredentialGuardTest 同款注入方式） */
    private class MemBackend : Keychain.Backend {
        val map = HashMap<String, String>()
        override fun get(account: String): String? = map[account]
        override fun set(account: String, value: String): Boolean { map[account] = value; return true }
        override fun delete(account: String) { map.remove(account) }
    }

    private lateinit var mem: MemBackend
    private var oldBackend: Keychain.Backend? = null

    @Before
    fun setUp() {
        oldBackend = Keychain.backend
        mem = MemBackend()
        Keychain.backend = mem
        resetState()
    }

    @After
    fun tearDown() {
        Keychain.backend = oldBackend
    }

    private fun propsFile(): File = File(System.getProperty("user.home"), ".cotyk/config.properties")

    private fun resetState() {
        PairingEnrollment.consumeApplyReport() // 清上一用例残留报告
        val p = java.util.Properties()
        p.setProperty("host_profiles", "[]")
        p.remove("retired_profiles")
        p.remove("active_profile_id")
        propsFile().parentFile.mkdirs()
        propsFile().outputStream().use { p.store(it, "test") }
    }

    private fun direct(id: String, name: String, url: String, type: String = "kimi") =
        HostProfile(id = id, name = name, url = url, token = "", type = type)

    private fun proxy(id: String, name: String, route: String, type: String = "kimi") =
        HostProfile(id = id, name = name, url = "", token = "", type = type, route = route)

    private fun enrollManifest(hosts: List<PairingEnrollment.ManifestHost>, visibleHosts: List<String>) =
        PairingEnrollment.applyEnrollment(
            PairingEnrollment.RedeemResult(
                sessionId = "dev-t", realmId = "default", targetRole = "client",
                deviceToken = "dvc_t", devicePrincipal = "device:dev-t",
                ledgerBaseUrl = "http://ledger:9300", visibleHosts = visibleHosts
            ),
            PairingEnrollment.Manifest(
                serverVersion = "1.0.0", realmId = "default", realmDisplay = "默认",
                targetRole = "client", hosts = hosts, ledgerUrl = "http://ledger:9300"
            )
        )

    // ---- 身份键正典化：urlAuthority / identityKeyOf ----

    @Test
    fun `urlAuthority keeps non default port`() {
        assertEquals("192.168.1.10:9100", Prefs.urlAuthority("http://192.168.1.10:9100"))
        assertEquals("192.168.1.10:9101", Prefs.urlAuthority("http://192.168.1.10:9101/"))
        assertEquals("MAC:9102", Prefs.urlAuthority("http://MAC:9102").uppercase())
    }

    @Test
    fun `urlAuthority omits default ports and normalizes`() {
        assertEquals("example.com", Prefs.urlAuthority("http://Example.COM:80/"))
        assertEquals("example.com", Prefs.urlAuthority("https://example.com:443"))
        assertEquals("example.com:8443", Prefs.urlAuthority("https://example.com:8443/"))
        assertEquals("", Prefs.urlAuthority("not a url"))
        assertEquals("", Prefs.urlAuthority(""))
    }

    @Test
    fun `identity key prefers route for proxy profiles`() {
        assertEquals("route:mac-kimi", Prefs.identityKeyOf(proxy("p1", "Mac", "mac-kimi")))
        assertEquals("url:mac:9102", Prefs.identityKeyOf(direct("p2", "Mac", "http://mac:9102")))
        assertNull(Prefs.identityKeyOf(direct("p3", "Ghost", "")))
    }

    // ---- 同 host 三端口三桥 upsert 不串（urlHost 剥端口根治） ----

    @Test
    fun `same host three ports enroll as three distinct profiles`() {
        enrollManifest(
            listOf(
                PairingEnrollment.ManifestHost(name = "桥一", url = "http://192.168.1.10:9100", token = ""),
                PairingEnrollment.ManifestHost(name = "桥二", url = "http://192.168.1.10:9101", token = ""),
                PairingEnrollment.ManifestHost(name = "桥三", url = "http://192.168.1.10:9102", token = "")
            ),
            emptyList()
        )
        val profiles = Prefs.profiles()
        assertEquals("同 host 三端口必须落三条档案（剥端口时代互相误判同一台）", 3, profiles.size)
        assertEquals(
            setOf("http://192.168.1.10:9100", "http://192.168.1.10:9101", "http://192.168.1.10:9102"),
            profiles.map { it.url }.toSet()
        )
    }

    @Test
    fun `re-enroll same host port upserts in place without duplicate`() {
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "桥二", url = "http://192.168.1.10:9101", token = "")),
            emptyList()
        )
        val first = Prefs.profiles().single()
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "桥二", url = "http://192.168.1.10:9101", token = "")),
            emptyList()
        )
        val profiles = Prefs.profiles()
        assertEquals("同 host:port 重复配对不得新增档案", 1, profiles.size)
        assertEquals(first.id, profiles.single().id)
    }

    @Test
    fun `re-enroll direct twin of retired proxy profile revives the retired one`() {
        // 同身份档案在 retired 备份区时再次配对同一直连：应恢复原档案（同 id 别名/排序延续）
        // 而非新建——软删除不等于身份释放
        Prefs.upsertProfile(direct("p-old", "Mac", "http://mac:9102"))
        Prefs.retireProfile("p-old", "test-setup")
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "http://mac:9102", token = "")),
            emptyList()
        )
        val profiles = Prefs.profiles()
        assertEquals("retired 同身份档案必须复活而非新建双胞胎", 1, profiles.size)
        assertEquals("p-old", profiles.single().id)
        assertTrue(Prefs.retiredProfiles().isEmpty())
    }

    // ---- direct→proxy 双胞胎收敛：软删除 + 可恢复 ----

    @Test
    fun `proxy enrollment retires same identity direct twin into retired backup`() {
        Prefs.upsertProfile(direct("p-direct", "Mac", "http://mac:9102"))
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "", token = "", route = "mac-kimi", proxy = true)),
            listOf("mac:kimi")
        )
        val profiles = Prefs.profiles()
        assertEquals("同 identity 旧 direct 档案必须收敛（proxy 优先）", 1, profiles.size)
        assertEquals("mac-kimi", profiles.single().route)
        assertFalse("proxy 档案不得复用被顶替 direct 的 id", profiles.single().id == "p-direct")
        // 旧 direct 档案进 retired 备份区（软删除，非真删）
        val retired = Prefs.retiredProfiles()
        assertEquals(1, retired.size)
        assertEquals("p-direct", retired.single().profile.id)
        assertEquals("http://mac:9102", retired.single().profile.url)
        assertTrue(Prefs.retiredProfiles().none { it.profile.route.isNotEmpty() })
        // 收敛报告供 UI 一次性横幅
        val report = PairingEnrollment.consumeApplyReport()
        assertEquals(listOf("Mac"), report.retiredDuplicates)
        assertTrue(report.nameConflicts.isEmpty())
    }

    @Test
    fun `retired profile is restorable`() {
        Prefs.upsertProfile(direct("p-direct", "Mac", "http://mac:9102"))
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "", token = "", route = "mac-kimi", proxy = true)),
            listOf("mac:kimi")
        )
        assertTrue(Prefs.restoreRetiredProfile("p-direct"))
        val profiles = Prefs.profiles()
        // 恢复 = 撤销收敛：direct 回活动列表，顶替它的 proxy 再退役（不并存双胞胎）
        assertEquals(1, profiles.size)
        val restored = profiles.single()
        assertEquals("p-direct", restored.id)
        assertEquals("http://mac:9102", restored.url)
        assertEquals("Mac", restored.name)
        assertEquals(listOf("mac-kimi"), Prefs.retiredProfiles().map { it.profile.route })
    }

    @Test
    fun `restoring retired direct retires the proxy that superseded it`() {
        // 收敛可整对撤销：恢复 direct 时顶替它的同 identity proxy 再退役——
        // 不允许恢复后直连/代理双胞胎并存
        Prefs.upsertProfile(direct("p-direct", "Mac", "http://mac:9102"))
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "", token = "", route = "mac-kimi", proxy = true)),
            listOf("mac:kimi")
        )
        assertEquals(listOf("p-direct"), Prefs.retiredProfiles().map { it.profile.id })
        assertTrue(Prefs.restoreRetiredProfile("p-direct"))
        val profiles = Prefs.profiles()
        assertEquals("恢复后活动列表只剩 direct（proxy 顶替者再退役）", 1, profiles.size)
        assertEquals("p-direct", profiles.single().id)
        assertEquals(listOf("mac-kimi"), Prefs.retiredProfiles().map { it.profile.route })
    }

    @Test
    fun `retired profile stays out of active profile fallback`() {
        Prefs.upsertProfile(direct("p-direct", "Mac", "http://mac:9102"))
        Prefs.setActiveProfile("p-direct")
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "", token = "", route = "mac-kimi", proxy = true)),
            listOf("mac:kimi")
        )
        // 活动档案指向被软删的 direct：activeProfile 不得回落到 retired 区档案
        val active = Prefs.activeProfile()
        assertNotNull(active)
        assertTrue("活动档案不得是被软删的旧 direct", active!!.route.isNotEmpty())
    }

    // ---- 同名不同 identity：不自动清理，报告交用户选择 ----

    @Test
    fun `same name different identity is never auto retired`() {
        // 两台同名「Mac」真实存在：一台在 mac:9102（清单内），一台在 mac2:9102（清单外）
        Prefs.upsertProfile(direct("p-a", "Mac", "http://mac:9102"))
        Prefs.upsertProfile(direct("p-b", "Mac", "http://mac2:9102"))
        enrollManifest(
            listOf(PairingEnrollment.ManifestHost(name = "Mac", url = "", token = "", route = "mac-kimi", proxy = true)),
            listOf("mac:kimi")
        )
        val profiles = Prefs.profiles()
        // p-a 与 proxy 同 identity → 收敛；p-b 同名不同 identity → 保留待用户选择
        assertEquals(2, profiles.size)
        assertTrue(profiles.any { it.id == "p-b" })
        assertTrue(profiles.any { it.route == "mac-kimi" })
        assertEquals(listOf("p-a"), Prefs.retiredProfiles().map { it.profile.id })
        val report = PairingEnrollment.consumeApplyReport()
        assertEquals(listOf("Mac"), report.retiredDuplicates)
        assertEquals("同名异 identity 必须报告（UI 提示用户选择）", listOf("Mac"), report.nameConflicts)
    }

    @Test
    fun `convergeDirectTwins pure logic without ledger manifest identity`() {
        // 清单对不上（identity 未知）：同名也不自动删——宁可漏收敛也不错杀
        val proxyProfile = proxy("p-new", "Mac", "mac-kimi")
        Prefs.upsertProfile(direct("p-old", "Mac", "http://mac:9102"))
        val (retired, conflicts) = PairingEnrollment.convergeDirectTwins(
            proxyProfile, "",
            Prefs.profiles()
        )
        assertTrue(retired.isEmpty())
        assertEquals(listOf("Mac"), conflicts)
        assertEquals("未命中 identity 不得软删", 1, Prefs.profiles().size)
        assertTrue(Prefs.retiredProfiles().isEmpty())
    }

    // ---- 并发双配对写盘：不产双胞胎、不留半写文件 ----

    @Test
    fun `concurrent double enrollment produces no twins and no torn file`() {
        val hosts = listOf(
            PairingEnrollment.ManifestHost(name = "桥一", url = "http://192.168.1.10:9100", token = ""),
            PairingEnrollment.ManifestHost(name = "桥二", url = "http://192.168.1.10:9101", token = "")
        )
        val pool = Executors.newFixedThreadPool(2)
        val start = CountDownLatch(1)
        val done = CountDownLatch(2)
        val errors = java.util.concurrent.CopyOnWriteArrayList<Throwable>()
        repeat(2) {
            pool.submit {
                try {
                    start.await()
                    enrollManifest(hosts, emptyList())
                } catch (t: Throwable) {
                    errors.add(t)
                } finally {
                    done.countDown()
                }
            }
        }
        start.countDown()
        assertTrue("并发配对超时", done.await(60, TimeUnit.SECONDS))
        pool.shutdownNow()
        assertTrue("并发配对不得抛异常：$errors", errors.isEmpty())
        val profiles = Prefs.profiles()
        // 不产双胞胎的判定：同身份键（host:port）档案唯一（两线程各自生成新 id 属正常，
        // 后写 upsert 前写——身份唯一性由写锁串行化的「读-改-写」保证）
        val identityKeys = profiles.mapNotNull { Prefs.identityKeyOf(it) }
        assertEquals("并发双配对不得产双胞胎（同身份档案唯一）", identityKeys.size, identityKeys.toSet().size)
        assertEquals(2, identityKeys.toSet().size)
        // 原子写：无临时文件残留，config.properties 可完整解析
        assertFalse("写盘临时文件不得残留", File(propsFile().parentFile, "config.properties.tmp").exists())
        val p = java.util.Properties()
        propsFile().inputStream().use { p.load(it) }
        val arr = org.json.JSONArray(p.getProperty("host_profiles", "[]"))
        assertEquals(2, arr.length())
    }
}
