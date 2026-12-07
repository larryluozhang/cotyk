package com.kimi.mobile

import android.content.Context
import android.util.Base64
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * ADR-REALM-v1 M2：app 静默收敛。
 *
 * 任一旧主机档案可达桥 → GET /api/v1/server-info（旧 token 鉴权）→ 验签
 * → 拉 Host Directory → 按 host_id/bridge_instance_id/公钥指纹（不按 IP）
 * 匹配合成 Realm Profile；匹配不上的标 UNVERIFIED 保留不注册。
 *
 * 桥未升级（无 server-info，M1 未部署）时返回 null，旧路径零影响。
 */
object RealmConvergence {

    private fun client(): OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    /** 信封 {code,msg,data}；code==0 才取 data。非 0/异常/HTTP 非 2xx → null（静默降级）。 */
    private fun getEnvelope(client: OkHttpClient, url: String, token: String): JSONObject? {
        return try {
            val req = Request.Builder()
                .url(url)
                .header("Authorization", "Bearer ${Prefs.sanitizeToken(token)}")
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return null
                val body = resp.body?.string() ?: return null
                val o = JSONObject(body)
                if (o.optInt("code", -1) != 0) return null
                o.optJSONObject("data")
            }
        } catch (e: Exception) {
            null
        }
    }

    /** 解析 Manifest：data 根或 data.manifest 内找字段；字段缺失 → null。 */
    fun parseManifest(data: JSONObject): RealmManifest? {
        val m = data.optJSONObject("manifest") ?: data
        val realmId = m.optString("realm_id", "")
        val signature = m.optString("signature", "")
        val publicKey = m.optString("public_key", "")
        if (realmId.isEmpty() || signature.isEmpty() || publicKey.isEmpty()) return null
        return RealmManifest(
            realmId = realmId,
            realmEpoch = m.optLong("realm_epoch", 1),
            manifestVersion = m.optInt("manifest_version", 1),
            expiresAt = m.optString("expires_at", ""),
            signature = signature,
            publicKey = publicKey
        )
    }

    /** 解析 Host Directory：data.items / data.hosts / data 根数组均可。 */
    fun parseHostDirectory(data: JSONObject?): List<HostDirectoryEntry> {
        if (data == null) return emptyList()
        val arr = data.optJSONArray("items")
            ?: data.optJSONArray("hosts")
            ?: return emptyList()
        val out = ArrayList<HostDirectoryEntry>()
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            out.add(
                HostDirectoryEntry(
                    hostId = o.optString("host_id", ""),
                    bridgeInstanceId = o.optString("bridge_instance_id", ""),
                    publicKeyFingerprint = o.optString("public_key_fingerprint", ""),
                    name = o.optString("name", "")
                )
            )
        }
        return out
    }

    /**
     * 身份匹配（不按 IP）：server-info 自带的 host_id / bridge_instance_id /
     * public_key_fingerprint 任一非空并与目录条目一致即命中。
     */
    fun matchEntry(entry: HostDirectoryEntry, infoHostId: String, infoInstanceId: String, infoFingerprint: String): Boolean {
        if (infoHostId.isNotEmpty() && infoHostId == entry.hostId) return true
        if (infoInstanceId.isNotEmpty() && infoInstanceId == entry.bridgeInstanceId) return true
        if (infoFingerprint.isNotEmpty() && infoFingerprint == entry.publicKeyFingerprint) return true
        return false
    }

    /**
     * D1 硬校验（ADR §6 T1 / 验收要求）：验签通过后仍须满足——
     * ① realm_id 与 last-known-good Profile 一致（首次收敛无基线时放行，公钥由 TOFU 钉住）；
     * ② realm_epoch 不低于已接受基线（epoch 只增不减，回退=伪造/降级攻击）；
     * ③ manifest_version 不低于已接受基线（版本回退一律拒绝）。
     */
    fun acceptManifest(
        previousRealmId: String?,
        prevAcceptedEpoch: Long,
        prevAcceptedVersion: Int,
        manifest: RealmManifest
    ): Boolean {
        if (!previousRealmId.isNullOrEmpty() && manifest.realmId != previousRealmId) return false
        if (prevAcceptedEpoch > 0 && manifest.realmEpoch < prevAcceptedEpoch) return false
        if (prevAcceptedVersion > 0 && manifest.manifestVersion < prevAcceptedVersion) return false
        return true
    }

    /**
     * 全量收敛：阻塞调用（启动后台线程 / 设置页手动触发）。
     * 返回 last-known-good Realm Profile；无一验签通过 → null（旧档案全部 UNVERIFIED 保留）。
     */
    fun converge(ctx: Context): RealmProfile? {
        val http = client()
        val members = ArrayList<String>()
        val unverified = ArrayList<String>()
        var realm: RealmManifest? = null
        var ledgerUrl = ""

        for (p in Prefs.profiles(ctx)) {
            if (p.proxy) continue   // M4 代理档案无直连桥地址/凭证，不参与旧收敛
            val data = getEnvelope(http, "${p.url.trimEnd('/')}/api/v1/server-info", p.token)
            if (data == null) {
                // 桥未升级到 M1：旧档案保持 UNVERIFIED（保留不注册，老客户端不坏）
                unverified.add(p.id)
                continue
            }
            val manifest = parseManifest(data)
            if (manifest == null) {
                unverified.add(p.id)
                continue
            }
            // TOFU 公钥钉住：已钉但与本次不符 → 拒收（T1 反向测试的客户端防线）
            val pinned = RealmStore.pinnedKey(ctx, manifest.realmId)
            if (pinned.isNotEmpty() && pinned != manifest.publicKey) {
                unverified.add(p.id)
                continue
            }
            if (!RealmCrypto.verifyEd25519(manifest.publicKey, RealmCrypto.manifestMessage(manifest), manifest.signature)) {
                unverified.add(p.id)
                continue
            }
            // D1 硬拒绝：realm_id 漂移 / epoch 回退 / manifest_version 回退
            val accepted = RealmStore.acceptedManifest(ctx, manifest.realmId)
            if (!acceptManifest(RealmStore.profile(ctx)?.realmId, accepted?.first ?: 0, accepted?.second ?: 0, manifest)) {
                unverified.add(p.id)
                continue
            }
            realm = manifest
            RealmStore.pinKey(ctx, manifest.realmId, manifest.publicKey)
            RealmStore.setLedgerUrl(ctx, manifest.realmId, data.optString("ledger_url", ""))
            RealmStore.noteAcceptedManifest(ctx, manifest.realmId, manifest.realmEpoch, manifest.manifestVersion)

            // Host Directory 匹配（目录拉不到不影响成员判定：token 鉴权的 server-info 本身即成员凭证）
            val info = getEnvelope(http, "${p.url.trimEnd('/')}/api/v1/info", p.token)
            val dir = parseHostDirectory(getEnvelope(http, "${p.url.trimEnd('/')}/api/v1/hosts", p.token))
            val infoHostId = data.optString("host_id", "")
            val infoInstanceId = data.optString("bridge_instance_id", "")
            val infoFingerprint = data.optString("public_key_fingerprint", "")
            val matched = dir.any { matchEntry(it, infoHostId, infoInstanceId, infoFingerprint) }
            if (matched || dir.isEmpty()) {
                members.add(p.id)
                if (!RealmStore.retiredProfileIds(ctx).contains(p.id)) {
                    // M3：首次成为 verified member → 设备密钥绑定 + 旧身份退役
                    if (RealmDeviceKey.ensureKeyPair(ctx, manifest.realmId) != null) {
                        if (RealmStore.bindLegacyIdentity(ctx, manifest.realmId, p.id)) {
                            RealmStore.retireLegacyIdentity(ctx, p.id)
                        }
                    }
                }
            } else {
                unverified.add(p.id)
            }
        }

        val manifest = realm ?: return null
        val profile = RealmProfile(
            realmId = manifest.realmId,
            realmEpoch = manifest.realmEpoch,
            verified = members.isNotEmpty(),
            memberProfileIds = members,
            unverifiedProfileIds = unverified,
            pinnedPublicKey = manifest.publicKey,
            updatedAt = System.currentTimeMillis()
        )
        RealmStore.saveProfile(ctx, profile)
        return profile
    }
}
