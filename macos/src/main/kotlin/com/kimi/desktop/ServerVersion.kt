package com.kimi.desktop

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

/**
 * 服务端版本联动（server-version 客户端侧，与 Android client-link 同款，见
 * kimi-mobile-app ServerVersion.kt）。
 *
 * 版本信息来源优先级：
 * 1. 主机 server-info（GET {主机}/api/v1/server-info 的 server_version/min_client_version）
 * 2. 回落 GET {账本}/api/v1/meta（无需鉴权，供升级协调）
 * 旧服务端（两处都无版本字段 / 404）→ null，无任何横幅，行为与现状一致。
 *
 * 兼容性横幅（判定进 app / inbox 刷新时各做一次，结果缓存到本次会话）：
 * - 服务端 min_client_version > 本客户端版本 → 提示到 GitHub 升级客户端
 * - 服务端 server_version < 客户端声明的 min_server_version → 提示联系管理员升级服务端
 */
object ServerVersion {

    /** 本客户端版本（version.properties，如 "1.1.16"） */
    val CLIENT_VERSION: String get() = AppVersion.CURRENT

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

    /** 信封 {code,msg,data}；code==0 才取 data。HTTP 非 2xx/异常/非信封 → null（静默降级）。 */
    private fun getEnvelope(url: String, token: String, timeoutMs: Long = 6_000): JSONObject? {
        return try {
            val headers = if (token.isEmpty()) emptyMap()
                else mapOf("Authorization" to "Bearer ${Prefs.sanitizeToken(token)}")
            val resp = MiniHttp.get(url, headers, timeoutMs = timeoutMs)
            if (resp.code !in 200..299) return null
            val obj = JSONObject(resp.body)
            if (obj.optInt("code", -1) != 0) return null
            obj.optJSONObject("data")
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
     * 阻塞探测（须在后台线程调用）：优先 {主机}/api/v1/server-info，回落 {账本}/api/v1/meta。
     * 两处都没有版本字段 → null（旧服务端，与现状一致）。
     */
    fun probe(profiles: List<HostProfile> = Prefs.profiles(), ledgerUrl: String = Prefs.inboxUrl()): Info? {
        // 1) 主机 server-info：逐个主机档案尝试
        for (p in profiles) {
            // direct 档案缺 url 的 fail-fast：跳过该档案（版本探测是增强信息，不该被配置缺失打断）
            val base = runCatching { Prefs.serverUrl(p) }.getOrNull() ?: continue
            val data = getEnvelope("$base/api/v1/server-info", Prefs.token(p), timeoutMs = 4_000) ?: continue
            val info = parseInfo(data, "manifest")
            if (info != null) return info
        }
        // 2) 回落：账本 /api/v1/meta（无需鉴权；404/旧服务端 → null）
        val meta = getEnvelope("${ledgerUrl.trimEnd('/')}/api/v1/meta", "")
        return meta?.let { parseInfo(it, "meta") }
    }

    /**
     * 进 app / inbox 刷新时调用：后台探测 + 判定，结果缓存到本次会话，
     * 完成后回到调用方上下文（协程作用域）回调结论（null = 无横幅）。回调只给结论，网络细节全部静默。
     */
    fun refreshAsync(scope: CoroutineScope, callback: (Banner?) -> Unit) {
        scope.launch(Dispatchers.IO) {
            val info = try { probe() } catch (e: Exception) { null }
            val banner = evaluate(info)
            cachedInfo = info
            cachedBanner = banner
            withContext(Dispatchers.Main) { callback(banner) }
        }
    }

    /** 设置页展示用：本次会话已缓存的服务端版本信息；null=未探测到（该行隐藏） */
    fun cachedInfo(): Info? = cachedInfo
}
