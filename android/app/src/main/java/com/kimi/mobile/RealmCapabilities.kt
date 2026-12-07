package com.kimi.mobile

import android.content.Context
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * ADR-REALM-v1 D3 客户端侧：权限真源在服务端。
 *
 * 启动/切 Realm 后台拉取桥 GET /api/v1/me（角色 + capabilities + backends），
 * 缓存 last-known-good（RealmStore，与 Realm Profile 同 key：realm_id）。
 * 按 capability 显隐入口：无权的入口不画而非报错。
 *
 * 降级：旧桥无 /me 端点 → 缓存 null，UI 按旧行为渲染（fail-open，老客户端不坏）；
 * role=owner（Bearer 桥 token 兼容期）视为全能力。
 */

data class RealmCapabilities(
    /** owner/operator/viewer；"" 表示有 grant 但本后端未授权（一律按无权渲染） */
    val role: String,
    val capabilities: List<String>,
    val backends: List<String>,
    val fetchedAt: Long
) {
    fun has(cap: String): Boolean = role == "owner" || cap in capabilities
}

object RealmCapabilitiesFetcher {

    private val executor = Executors.newSingleThreadExecutor()

    /** 解析 /me 信封 data：role 缺失视为 ""（后端未授权）；其余字段缺失容错。 */
    fun parse(data: JSONObject, now: Long = System.currentTimeMillis()): RealmCapabilities? {
        // JSON null（本后端未授权语义）：optString 会返回字面 "null"，归一为 ""
        var role = data.optString("role", "")
        if (role == "null") role = ""
        val caps = data.optJSONArray("capabilities")?.let { a ->
            (0 until a.length()).mapNotNull { a.optString(it) }
        } ?: emptyList()
        val backends = data.optJSONArray("backends")?.let { a ->
            (0 until a.length()).mapNotNull { a.optString(it) }
        } ?: emptyList()
        if (role.isEmpty() && caps.isEmpty() && backends.isEmpty()) return null
        return RealmCapabilities(role, caps, backends, now)
    }

    /**
     * 阻塞拉取（启动后台线程/设置页触发）：优先已验证 Realm Profile 的成员档案，
     * 无 Realm Profile（未收敛）时遍历全部旧档案。首个成功响应入库。
     * 全部失败 → 保留 last-known-good，返回缓存值。
     */
    fun refresh(ctx: Context): RealmCapabilities? {
        val http = OkHttpClient.Builder()
            .connectTimeout(4, TimeUnit.SECONDS)
            .readTimeout(6, TimeUnit.SECONDS)
            .build()
        val profile = RealmStore.profile(ctx)
        val memberIds = profile?.memberProfileIds?.toSet() ?: emptySet()
        val candidates = Prefs.profiles(ctx)
            .sortedByDescending { if (memberIds.contains(it.id)) 1 else 0 }
        for (p in candidates) {
            if (p.proxy) continue   // M4 代理档案无直连桥，能力拉取走账本（后续 M4 段补）
            try {
                val req = Request.Builder()
                    .url("${p.url.trimEnd('/')}/api/v1/me")
                    .header("Authorization", "Bearer ${Prefs.sanitizeToken(p.token)}")
                    .build()
                http.newCall(req).execute().use { resp ->
                    if (!resp.isSuccessful) return@use
                    val body = resp.body?.string() ?: return@use
                    val o = JSONObject(body)
                    if (o.optInt("code", -1) != 0) return@use
                    val data = o.optJSONObject("data") ?: return@use
                    val caps = parse(data) ?: return@use
                    val realmId = profile?.realmId.orEmpty().ifEmpty { "default" }
                    RealmStore.saveCapabilities(ctx, realmId, caps)
                    return caps
                }
            } catch (e: Exception) {
                // 下一档案
            }
        }
        return cached(ctx)
    }

    /** 异步刷新：后台拉取后主线程回调（callback 可空仅刷缓存）。 */
    fun refreshAsync(ctx: Context, callback: ((RealmCapabilities?) -> Unit)? = null) {
        val app = ctx.applicationContext
        executor.execute {
            val caps = refresh(app)
            if (callback != null) {
                android.os.Handler(android.os.Looper.getMainLooper()).post { callback(caps) }
            }
        }
    }

    /** last-known-good；null=从未拉到（旧桥）→ UI fail-open。 */
    fun cached(ctx: Context): RealmCapabilities? {
        val profile = RealmStore.profile(ctx)
        val realmId = profile?.realmId.orEmpty().ifEmpty { "default" }
        return RealmStore.capabilities(ctx, realmId)
    }

    /** 能力判定：无缓存（旧桥）fail-open；有缓存严格按服务端真源。 */
    fun can(ctx: Context, cap: String): Boolean = cached(ctx)?.has(cap) ?: true
}
