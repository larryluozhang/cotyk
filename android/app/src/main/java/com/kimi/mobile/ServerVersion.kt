package com.kimi.mobile

import android.content.Context
import android.os.Handler
import android.os.Looper
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * 服务端版本联动（server-version 客户端侧）。
 *
 * 版本信息来源优先级：
 * 1. Realm Manifest（GET {主机}/api/v1/server-info，已验签的账本签署真源）
 * 2. 回落 GET {账本}/api/v1/meta（无需鉴权，供升级协调）
 * 旧服务端（无 meta 端点 404）→ 无任何横幅，行为与现状一致。
 *
 * 兼容性横幅（判定每次进 app / inbox 刷新时做一次，缓存到本次会话）：
 * - 服务端 min_client_version > 本客户端版本 → 提示到 GitHub 升级客户端
 * - 服务端 server_version < 客户端声明的 min_server_version → 提示联系管理员升级服务端
 */
object ServerVersion {

    /** 本客户端版本（BuildConfig，如 "1.1.16"） */
    const val CLIENT_VERSION: String = BuildConfig.VERSION_NAME

    /** 客户端能正常工作的最低服务端版本：服务端低于此值 → 「服务端版本过旧」横幅 */
    const val MIN_SERVER_VERSION: String = "0.1.0"

    /** 升级引导地址（与 AppUpdater 同仓库） */
    private const val UPGRADE_URL = "https://github.com/larryluozhang/cotyk/releases"

    /** 探测到的服务端版本信息；serverVersion 为空串表示服务端未上报（不可参与判定） */
    data class Info(
        val serverVersion: String,
        val minClientVersion: String,
        /** 数据来源：manifest / meta */
        val source: String,
        val fetchedAt: Long
    )

    /** 兼容性横幅；null=无横幅（含旧服务端无 meta/manifest 版本字段的情形） */
    sealed class Banner {
        abstract val text: String

        /** 服务端 min_client_version > 本客户端版本 */
        data class ClientTooOld(val required: String) : Banner() {
            override val text: String
                get() = "服务端要求客户端 ≥ $required，请到 GitHub 升级：$UPGRADE_URL"
        }

        /** 服务端版本 < 客户端声明的 min_server_version */
        data class ServerTooOld(val serverVersion: String) : Banner() {
            override val text: String
                get() = "服务端版本过旧（$serverVersion），请联系管理员升级"
        }
    }

    /** 会话级缓存：进程生命周期内有效，刷新时覆盖 */
    @Volatile private var cachedInfo: Info? = null
    @Volatile private var cachedBanner: Banner? = null

    private val executor = Executors.newSingleThreadExecutor()

    private fun client(): OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    /** 信封 {code,msg,data}；code==0 才取 data。HTTP 非 2xx/异常/非信封 → null（静默降级）。 */
    private fun getEnvelope(http: OkHttpClient, url: String, token: String): JSONObject? {
        return try {
            val b = Request.Builder().url(url)
            if (token.isNotEmpty()) b.header("Authorization", "Bearer ${Prefs.sanitizeToken(token)}")
            http.newCall(b.build()).execute().use { resp ->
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

    /** 版本号比较：按 "." 分段数值比较（缺段补 0；非数字段按 0）。
     *  返回 <0 a<b，0 相等，>0 a>b。非法输入不抛异常（宽松解析，版本字段不应致崩）。 */
    fun compareVersions(a: String, b: String): Int {
        val pa = a.trim().trimStart('v', 'V').split('.').map { it.toIntOrNull() ?: 0 }
        val pb = b.trim().trimStart('v', 'V').split('.').map { it.toIntOrNull() ?: 0 }
        for (i in 0 until maxOf(pa.size, pb.size)) {
            val x = pa.getOrElse(i) { 0 }
            val y = pb.getOrElse(i) { 0 }
            if (x != y) return x - y
        }
        return 0
    }

    /** 解析 server-info / meta 的 data：兼容 data 根与 data.manifest 两种承载。 */
    fun parseInfo(data: JSONObject, source: String, now: Long = System.currentTimeMillis()): Info? {
        val m = data.optJSONObject("manifest") ?: data
        val serverVersion = m.optString("server_version", "")
        val minClient = m.optString("min_client_version", "")
        if (serverVersion.isEmpty() && minClient.isEmpty()) return null
        return Info(serverVersion, minClient, source, now)
    }

    /** 兼容性判定（纯函数，便于单测）：info 缺失/版本未上报 → null（旧服务端零打扰）。 */
    fun evaluate(info: Info?, clientVersion: String = CLIENT_VERSION, minServerVersion: String = MIN_SERVER_VERSION): Banner? {
        if (info == null) return null
        // 服务端要求的最低客户端版本高于本客户端 → 客户端过旧（优先提示，升级客户端后自然解除服务端过旧误判）
        if (info.minClientVersion.isNotEmpty() && compareVersions(info.minClientVersion, clientVersion) > 0) {
            return Banner.ClientTooOld(info.minClientVersion)
        }
        if (info.serverVersion.isNotEmpty() && compareVersions(info.serverVersion, minServerVersion) < 0) {
            return Banner.ServerTooOld(info.serverVersion)
        }
        return null
    }

    /**
     * 阻塞探测（子线程调用）：优先 Realm Manifest（server-info），回落 {账本}/api/v1/meta。
     * 两处都没有版本字段 → null（旧服务端，与现状一致）。
     */
    fun probe(ctx: Context): Info? {
        val http = client()
        // 1) Realm Manifest：逐个主机档案尝试（token 鉴权；已验证成员优先）
        val profile = RealmStore.profile(ctx)
        val memberIds = profile?.memberProfileIds?.toSet() ?: emptySet()
        val candidates = Prefs.profiles(ctx)
            .sortedByDescending { if (memberIds.contains(it.id)) 1 else 0 }
        for (p in candidates) {
            if (p.proxy) continue   // M4 代理档案无直连桥，版本探测跳过
            val data = getEnvelope(http, "${p.url.trimEnd('/')}/api/v1/server-info", p.token) ?: continue
            val info = parseInfo(data, "manifest")
            if (info != null) return info
        }
        // 2) 回落：账本 /api/v1/meta（无需鉴权；404/旧服务端 → null）
        val ledger = RealmStore.profile(ctx)
            ?.takeIf { it.verified }
            ?.let { RealmStore.ledgerUrl(ctx, it.realmId) }
            ?.takeIf { it.isNotEmpty() }
            ?: Api.inboxBaseUrl
        val meta = getEnvelope(http, "${ledger.trimEnd('/')}/api/v1/meta", "")
        return meta?.let { parseInfo(it, "meta") }
    }

    /**
     * 进 app / inbox 刷新时调用：后台探测 + 判定，结果缓存到本次会话，
     * 完成后主线程回调（null = 无横幅）。回调只给结论，网络细节全部静默。
     */
    fun refreshAsync(ctx: Context, callback: (Banner?) -> Unit) {
        val app = ctx.applicationContext
        executor.execute {
            val info = try { probe(app) } catch (e: Exception) { null }
            val banner = evaluate(info)
            cachedInfo = info
            cachedBanner = banner
            Handler(Looper.getMainLooper()).post { callback(banner) }
        }
    }

    /** 设置页展示用：本次会话已缓存的服务端版本信息；null=未探测到（该行隐藏） */
    fun cachedInfo(): Info? = cachedInfo
}
