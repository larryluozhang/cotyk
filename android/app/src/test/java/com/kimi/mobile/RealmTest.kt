package com.kimi.mobile

import android.content.Context

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.security.KeyPairGenerator
import java.security.Signature
import java.util.Base64

/** ADR-REALM-v1 M2/M3 客户端逻辑回归：解析/匹配/TOFU/验签/绑定退役。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class RealmTest {
    private lateinit var ctx: Context

    @Before
    fun setUp() {
        ctx = RuntimeEnvironment.getApplication()
        ctx.getSharedPreferences("realm_store", Context.MODE_PRIVATE).edit().clear().commit()
    }

    private fun manifestJson(realmId: String = "r-1"): JSONObject = JSONObject()
        .put("realm_id", realmId)
        .put("realm_epoch", 1)
        .put("manifest_version", 1)
        .put("expires_at", "2027-01-01T00:00:00Z")
        .put("signature", "sig")
        .put("public_key", "pub")

    @Test
    fun parseManifest_rootAndNested() {
        val m = RealmConvergence.parseManifest(manifestJson())!!
        assertEquals("r-1", m.realmId)
        assertEquals(1, m.manifestVersion)
        val nested = RealmConvergence.parseManifest(JSONObject().put("manifest", manifestJson()))!!
        assertEquals(m, nested)
        assertNull(RealmConvergence.parseManifest(JSONObject().put("realm_id", "x")))
    }

    @Test
    fun parseHostDirectory_shapes() {
        val entry = JSONObject()
            .put("host_id", "h1")
            .put("bridge_instance_id", "bi-9")
            .put("public_key_fingerprint", "fp-abc")
            .put("name", "mac")
        assertEquals(1, RealmConvergence.parseHostDirectory(JSONObject().put("items", JSONArray().put(entry))).size)
        assertEquals(1, RealmConvergence.parseHostDirectory(JSONObject().put("hosts", JSONArray().put(entry))).size)
        assertEquals(0, RealmConvergence.parseHostDirectory(JSONObject()).size)
        assertEquals(0, RealmConvergence.parseHostDirectory(null).size)
    }

    @Test
    fun matchEntry_byIdentityNeverIp() {
        val e = HostDirectoryEntry("h1", "bi-9", "fp-abc", "mac")
        assertTrue(RealmConvergence.matchEntry(e, "h1", "", ""))
        assertTrue(RealmConvergence.matchEntry(e, "", "bi-9", ""))
        assertTrue(RealmConvergence.matchEntry(e, "", "", "fp-abc"))
        // IP/URL 不参与匹配
        assertFalse(RealmConvergence.matchEntry(e, "100.111.255.71", "", ""))
        assertFalse(RealmConvergence.matchEntry(e, "", "", ""))
    }

    // ---- ADR-REALM-v1 D1：realm_id/epoch/version 校验（回退一律拒绝） ----

    @Test
    fun acceptManifest_rejectsDriftAndRollback() {
        val m = RealmManifest("r-1", 2, 3, "2027-01-01T00:00:00Z", "sig", "pub")
        // 首次收敛（无基线）：放行
        assertTrue(RealmConvergence.acceptManifest(null, 0, 0, m))
        assertTrue(RealmConvergence.acceptManifest("", 0, 0, m))
        // 基线一致：放行（含 epoch/version 递增）
        assertTrue(RealmConvergence.acceptManifest("r-1", 2, 3, m))
        assertTrue(RealmConvergence.acceptManifest("r-1", 2, 3, m.copy(realmEpoch = 3)))
        assertTrue(RealmConvergence.acceptManifest("r-1", 2, 3, m.copy(manifestVersion = 4)))
        // realm_id 漂移：拒绝（T1）
        assertFalse(RealmConvergence.acceptManifest("r-2", 2, 3, m))
        // epoch 回退：拒绝
        assertFalse(RealmConvergence.acceptManifest("r-1", 3, 3, m))
        // manifest_version 回退：拒绝
        assertFalse(RealmConvergence.acceptManifest("r-1", 2, 4, m))
    }

    @Test
    fun store_acceptedManifestBaseline() {
        assertNull(RealmStore.acceptedManifest(ctx, "r-1"))
        RealmStore.noteAcceptedManifest(ctx, "r-1", 2, 3)
        assertEquals(Pair(2L, 3), RealmStore.acceptedManifest(ctx, "r-1"))
        // 基线按 Realm 独立
        assertNull(RealmStore.acceptedManifest(ctx, "r-2"))
    }

    @Test
    fun verifyEd25519_roundtripAndTamper() {
        val kp = KeyPairGenerator.getInstance("Ed25519").generateKeyPair()
        val pub = Base64.getEncoder().encodeToString(kp.public.encoded)
        val msg = "r-1|1|1|2027-01-01T00:00:00Z".toByteArray()
        val sig = Signature.getInstance("Ed25519").apply { initSign(kp.private); update(msg) }.sign()
        val sigB64 = Base64.getEncoder().encodeToString(sig)
        assertTrue(RealmCrypto.verifyEd25519(pub, msg, sigB64))
        assertFalse(RealmCrypto.verifyEd25519(pub, "tampered".toByteArray(), sigB64))
        assertFalse(RealmCrypto.verifyEd25519(pub, msg, Base64.getEncoder().encodeToString(ByteArray(64))))
    }

    @Test
    fun store_pinLedgerProfileBindRetire() {
        RealmStore.pinKey(ctx, "r-1", "pub-a")
        assertEquals("pub-a", RealmStore.pinnedKey(ctx, "r-1"))

        RealmStore.setLedgerUrl(ctx, "r-1", "http://x:9300/")
        assertEquals("http://x:9300", RealmStore.ledgerUrl(ctx, "r-1"))

        assertNull(RealmStore.profile(ctx))
        RealmStore.saveProfile(
            ctx,
            RealmProfile("r-1", 1, true, listOf("p1"), listOf("p2"), "pub-a", 42)
        )
        val p = RealmStore.profile(ctx)!!
        assertEquals("r-1", p.realmId)
        assertTrue(p.verified)
        assertEquals(listOf("p1"), p.memberProfileIds)
        assertEquals(listOf("p2"), p.unverifiedProfileIds)

        assertTrue(RealmStore.bindLegacyIdentity(ctx, "r-1", "p1"))
        assertFalse(RealmStore.bindLegacyIdentity(ctx, "r-1", "p1")) // 一次性：幂等
        assertEquals(setOf("p1"), RealmStore.boundProfileIds(ctx, "r-1"))
        RealmStore.retireLegacyIdentity(ctx, "p1")
        assertEquals(setOf("p1"), RealmStore.retiredProfileIds(ctx))
    }

    // ---- ADR-REALM-v1 D3：能力集（/me）解析 / 缓存 / fail-open ----

    @Test
    fun parseCapabilities_variants() {
        // 正常：role + caps + backends
        val caps = RealmCapabilitiesFetcher.parse(
            JSONObject().put("role", "operator")
                .put("capabilities", JSONArray(listOf("session.create")))
                .put("backends", JSONArray(listOf("claude"))),
            now = 7
        )!!
        assertEquals("operator", caps.role)
        assertEquals(listOf("session.create"), caps.capabilities)
        assertEquals(7, caps.fetchedAt)
        assertTrue(caps.has("session.create"))
        assertFalse(caps.has("config.write"))

        // owner 全能力（Bearer 桥 token 兼容期）
        val owner = RealmCapabilitiesFetcher.parse(JSONObject().put("role", "owner"))!!
        assertTrue(owner.has("config.write"))

        // 本后端未授权：全空 → null（不可解析成有效能力集）
        assertNull(RealmCapabilitiesFetcher.parse(JSONObject()))

        // role 为 JSON null（未授权语义）→ 空串
        val denied = RealmCapabilitiesFetcher.parse(
            JSONObject().put("role", JSONObject.NULL)
                .put("capabilities", JSONArray())
                .put("backends", JSONArray(listOf("claude")))
        )!!
        assertEquals("", denied.role)
        assertFalse(denied.has("session.create"))
    }

    @Test
    fun capabilities_storeAndFailOpen() {
        // 无缓存（旧桥无 /me）：fail-open，保持旧行为
        assertNull(RealmStore.profile(ctx))
        assertTrue(RealmCapabilitiesFetcher.can(ctx, "session.create"))
        assertNull(RealmCapabilitiesFetcher.cached(ctx))

        // 有缓存：严格按服务端真源（无权即无权）
        RealmStore.saveProfile(
            ctx, RealmProfile("r-1", 1, true, listOf("p1"), emptyList(), "pub", 1)
        )
        RealmStore.saveCapabilities(
            ctx, "r-1",
            RealmCapabilities("operator", listOf("session.create"), listOf("claude"), 42)
        )
        val cached = RealmCapabilitiesFetcher.cached(ctx)!!
        assertTrue(cached.has("session.create"))
        assertFalse(cached.has("config.write"))
        assertTrue(RealmCapabilitiesFetcher.can(ctx, "session.create"))
        assertFalse(RealmCapabilitiesFetcher.can(ctx, "config.write"))
    }
}
