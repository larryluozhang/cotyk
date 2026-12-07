package com.kimi.mobile

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest

/**
 * ADR-REALM-v1 M2/M3 客户端数据层。
 *
 * Realm 是管理权边界：app 的 N 个旧主机档案收敛为 1 个 Realm Profile。
 * 服务端真源：桥 GET /api/v1/server-info（账本签署的 Realm Manifest，桥只传递不拥有）。
 * 端点缺失/验签失败时全部静默降级为旧行为（老客户端不坏）。
 */

/** 账本签署的 Realm Manifest（ADR-REALM-001）。签名覆盖 realm_id|realm_epoch|manifest_version|expires_at。 */
data class RealmManifest(
    val realmId: String,
    val realmEpoch: Long,
    val manifestVersion: Int,
    val expiresAt: String,
    val signature: String,
    /** Ed25519 签名公钥（X.509 SPKI，base64）；客户端 TOFU 首见钉住 */
    val publicKey: String
)

/** Host Directory 条目：身份三元组（匹配绝不按 IP，D2）。 */
data class HostDirectoryEntry(
    val hostId: String,
    val bridgeInstanceId: String,
    val publicKeyFingerprint: String,
    val name: String
)

/** M2 收敛产物：旧主机档案 → Realm Profile。 */
data class RealmProfile(
    val realmId: String,
    val realmEpoch: Long,
    /** true=至少一个旧档案验签通过并完成身份匹配 */
    val verified: Boolean,
    /** 验签通过并匹配成功的旧档案 id */
    val memberProfileIds: List<String>,
    /** 匹配不上/验签失败的旧档案 id：UNVERIFIED 保留，不注册进 Realm（M2 铁律） */
    val unverifiedProfileIds: List<String>,
    val pinnedPublicKey: String,
    val updatedAt: Long
)

/** Realm 侧持久化（独立 SharedPreferences；存 last-known-good，D1/D2）。 */
object RealmStore {
    private const val NAME = "realm_store"
    private const val KEY_PROFILES = "realm_profiles"     // realmId -> profile JSON
    private const val KEY_PINNED = "pinned_pubkeys"       // realmId -> base64 公钥（TOFU 钉住）
    private const val KEY_LEDGER = "ledger_urls"          // realmId -> 账本地址（D1：服务端下发，替代 :9300 推导）
    private const val KEY_BOUND = "bound_profile_ids"     // M3：已完成一次性绑定的旧档案 id
    private const val KEY_RETIRED = "retired_profile_ids" // M3：绑定后退役的旧身份（token 保留兼容）
    private const val KEY_CAPS = "capabilities"           // D3：realmId -> 能力集（last-known-good）
    private const val KEY_ACCEPTED = "accepted_manifests" // D1：realmId -> 已接受 Manifest 的 epoch/version（回退检测基线）

    private fun sp(ctx: Context) = ctx.getSharedPreferences(NAME, Context.MODE_PRIVATE)

    private fun map(sp: android.content.SharedPreferences, key: String): JSONObject =
        try { JSONObject(sp.getString(key, "{}") ?: "{}") } catch (e: Exception) { JSONObject() }

    private fun put(ctx: Context, key: String, obj: JSONObject) {
        sp(ctx).edit().putString(key, obj.toString()).apply()
    }

    fun pinnedKey(ctx: Context, realmId: String): String =
        map(sp(ctx), KEY_PINNED).optString(realmId, "")

    fun pinKey(ctx: Context, realmId: String, publicKey: String) {
        val m = map(sp(ctx), KEY_PINNED); m.put(realmId, publicKey); put(ctx, KEY_PINNED, m)
    }

    fun ledgerUrl(ctx: Context, realmId: String): String =
        map(sp(ctx), KEY_LEDGER).optString(realmId, "")

    fun setLedgerUrl(ctx: Context, realmId: String, url: String) {
        val m = map(sp(ctx), KEY_LEDGER); m.put(realmId, url.trimEnd('/')); put(ctx, KEY_LEDGER, m)
    }

    /** D1：某 Realm 已接受的最高 Manifest 基线（epoch, version）；null=从未接受。 */
    fun acceptedManifest(ctx: Context, realmId: String): Pair<Long, Int>? {
        val o = map(sp(ctx), KEY_ACCEPTED).optJSONObject(realmId) ?: return null
        return Pair(o.optLong("realm_epoch"), o.optInt("manifest_version"))
    }

    /** D1：记录已接受的 Manifest 基线（只在通过全部校验后调用）。 */
    fun noteAcceptedManifest(ctx: Context, realmId: String, realmEpoch: Long, manifestVersion: Int) {
        val m = map(sp(ctx), KEY_ACCEPTED)
        m.put(
            realmId,
            JSONObject().put("realm_epoch", realmEpoch).put("manifest_version", manifestVersion)
        )
        put(ctx, KEY_ACCEPTED, m)
    }

    /** 验证通过的最新收敛结果（last-known-good）；null=从未收敛成功 */
    fun profile(ctx: Context): RealmProfile? {
        val m = map(sp(ctx), KEY_PROFILES)
        if (m.length() == 0) return null
        // 单 Owner 多项目=一个 Realm（ADR §0）；多 key 时取 updatedAt 最新
        var best: JSONObject? = null
        for (k in m.keys()) {
            val o = m.optJSONObject(k) ?: continue
            if (best == null || o.optLong("updated_at") > best!!.optLong("updated_at")) best = o
        }
        val o = best ?: return null
        return RealmProfile(
            realmId = o.optString("realm_id"),
            realmEpoch = o.optLong("realm_epoch"),
            verified = o.optBoolean("verified"),
            memberProfileIds = o.optJSONArray("members")?.let { a -> (0 until a.length()).mapNotNull { a.optString(it) } } ?: emptyList(),
            unverifiedProfileIds = o.optJSONArray("unverified")?.let { a -> (0 until a.length()).mapNotNull { a.optString(it) } } ?: emptyList(),
            pinnedPublicKey = o.optString("pinned_public_key"),
            updatedAt = o.optLong("updated_at")
        )
    }

    fun saveProfile(ctx: Context, p: RealmProfile) {
        val m = map(sp(ctx), KEY_PROFILES)
        m.put(
            p.realmId,
            JSONObject()
                .put("realm_id", p.realmId)
                .put("realm_epoch", p.realmEpoch)
                .put("verified", p.verified)
                .put("members", JSONArray(p.memberProfileIds))
                .put("unverified", JSONArray(p.unverifiedProfileIds))
                .put("pinned_public_key", p.pinnedPublicKey)
                .put("updated_at", p.updatedAt)
        )
        put(ctx, KEY_PROFILES, m)
    }

    fun boundProfileIds(ctx: Context, realmId: String): Set<String> {
        val inner = map(sp(ctx), KEY_BOUND).optJSONObject(realmId) ?: JSONObject()
        val out = LinkedHashSet<String>()
        val ks = inner.keys()
        while (ks.hasNext()) out.add(ks.next())
        return out
    }

    /** M3：旧档案一次性绑定到 Realm 设备密钥；已绑定则幂等跳过。返回是否本次新绑定。 */
    fun bindLegacyIdentity(ctx: Context, realmId: String, profileId: String): Boolean {
        val m = map(sp(ctx), KEY_BOUND)
        if (m.optJSONObject(realmId)?.has(profileId) == true) return false
        val inner = m.optJSONObject(realmId) ?: JSONObject()
        inner.put(profileId, System.currentTimeMillis())
        m.put(realmId, inner)
        put(ctx, KEY_BOUND, m)
        return true
    }

    /** D3：能力集 last-known-good（realmId 维度，与 Realm Profile 绑定）；缺省 null=旧桥。 */
    fun capabilities(ctx: Context, realmId: String): RealmCapabilities? {
        val o = map(sp(ctx), KEY_CAPS).optJSONObject(realmId) ?: return null
        val caps = o.optJSONArray("capabilities")?.let { a -> (0 until a.length()).mapNotNull { a.optString(it) } } ?: emptyList()
        val backends = o.optJSONArray("backends")?.let { a -> (0 until a.length()).mapNotNull { a.optString(it) } } ?: emptyList()
        return RealmCapabilities(o.optString("role"), caps, backends, o.optLong("fetched_at"))
    }

    fun saveCapabilities(ctx: Context, realmId: String, caps: RealmCapabilities) {
        val m = map(sp(ctx), KEY_CAPS)
        m.put(
            realmId,
            JSONObject()
                .put("role", caps.role)
                .put("capabilities", org.json.JSONArray(caps.capabilities))
                .put("backends", org.json.JSONArray(caps.backends))
                .put("fetched_at", caps.fetchedAt)
        )
        put(ctx, KEY_CAPS, m)
    }

    fun retiredProfileIds(ctx: Context): Set<String> =
        keysOf(sp(ctx), KEY_RETIRED)

    /** M3：旧身份退役（token 保留兼容，仅标记 canonical 归属 Realm Profile）。 */
    fun retireLegacyIdentity(ctx: Context, profileId: String) {
        val m = map(sp(ctx), KEY_RETIRED)
        m.put(profileId, System.currentTimeMillis())
        put(ctx, KEY_RETIRED, m)
    }
}


    private fun keysOf(sp: android.content.SharedPreferences, key: String): Set<String> {
        val m = try { JSONObject(sp.getString(key, "{}") ?: "{}") } catch (e: Exception) { JSONObject() }
        val out = LinkedHashSet<String>()
        val ks = m.keys()
        while (ks.hasNext()) out.add(ks.next())
        return out
    }

object RealmCrypto {
    /** Manifest 签名消息：字段串接（与桥端 M1 约定一致；M1 落地前此函数是唯一真相点）。 */
    fun manifestMessage(m: RealmManifest): ByteArray =
        "${m.realmId}|${m.realmEpoch}|${m.manifestVersion}|${m.expiresAt}".toByteArray(Charsets.UTF_8)

    /** Ed25519 验签（Android 13+/JVM 15+；低版本返回 false → 档案保持 UNVERIFIED，不拦截旧路径）。 */
    fun verifyEd25519(publicKeyBase64: String, message: ByteArray, signatureBase64: String): Boolean {
        return try {
            val kf = java.security.KeyFactory.getInstance("Ed25519")
            val pub = kf.generatePublic(
                java.security.spec.X509EncodedKeySpec(java.util.Base64.getDecoder().decode(publicKeyBase64))
            )
            val sig = java.security.Signature.getInstance("Ed25519")
            sig.initVerify(pub)
            sig.update(message)
            sig.verify(java.util.Base64.getDecoder().decode(signatureBase64))
        } catch (e: Exception) {
            false
        }
    }

    /** 公钥指纹：SHA-256 hex 前 16 位（身份三元组之一，不按 IP 匹配）。 */
    fun fingerprint(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes)
            .joinToString("") { "%02x".format(it) }
            .take(16)
}
