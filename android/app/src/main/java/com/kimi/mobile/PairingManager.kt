package com.kimi.mobile

import android.content.Context
import android.content.SharedPreferences
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * 设备配对管理器：redeem / manifest / sessions 三端点封装 + 设备凭证持久化。
 *
 * 配对流程（新设备）：
 *   1. 扫码/短码 → 解析 qr_payload 或 short_code
 *   2. POST /pairing/redeem → 存 device_token / device_id / realm_id
 *   3. GET /pairing/manifest → 自动写入：账本地址、账本 token、realm、主机档案列表
 *
 * 代发流程（已配对设备）：
 *   POST /pairing/sessions → 生成二维码 + 短码（scope 限自己 realm）
 */
object PairingManager {
    private const val PREFS_NAME = "pairing_store"
    private const val KEY_DEVICE_ID = "device_id"
    private const val KEY_DEVICE_TOKEN = "device_token"
    private const val KEY_REALM_ID = "realm_id"
    private const val KEY_PAIRED_AT = "paired_at"

    private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()

    private fun client(): OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(10, TimeUnit.SECONDS)
        .writeTimeout(10, TimeUnit.SECONDS)
        .build()

    private fun sp(ctx: Context): SharedPreferences =
        ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    // ---- 设备凭证 ----

    data class DeviceCredentials(
        val deviceId: String,
        val deviceToken: String,
        val realmId: String,
        val pairedAt: Long
    )

    fun saveCredentials(ctx: Context, cred: DeviceCredentials) {
        sp(ctx).edit()
            .putString(KEY_DEVICE_ID, cred.deviceId)
            .putString(KEY_DEVICE_TOKEN, cred.deviceToken)
            .putString(KEY_REALM_ID, cred.realmId)
            .putLong(KEY_PAIRED_AT, cred.pairedAt)
            .apply()
    }

    fun loadCredentials(ctx: Context): DeviceCredentials? {
        val s = sp(ctx)
        val id = s.getString(KEY_DEVICE_ID, null) ?: return null
        val token = s.getString(KEY_DEVICE_TOKEN, null) ?: return null
        val realm = s.getString(KEY_REALM_ID, null) ?: return null
        return DeviceCredentials(id, token, realm, s.getLong(KEY_PAIRED_AT, 0))
    }

    fun clearCredentials(ctx: Context) {
        sp(ctx).edit().clear().apply()
    }

    /** 已配对 = 走过配对流程拿到设备凭证；或存量老用户已有可用主机档案
     * （配对功能上线前手工配置的装机——1.1.18 门控误伤实证：老用户被
     * 强制配对挡在门外，等于更新即锁死）。
     * 判别用"有 url 且有 token"：首装种子档只有默认 url 无 token，
     * 不会把真正的新用户误判为已配对。 */
    fun isPaired(ctx: Context): Boolean =
        loadCredentials(ctx) != null ||
            Prefs.profiles(ctx).any { it.url.isNotBlank() && it.token.isNotBlank() }

    // ---- 配对结果 ----

    data class RedeemResult(
        val deviceId: String,
        val deviceToken: String,
        val realmId: String,
        val role: String
    )

    data class ManifestResult(
        val ledgerUrl: String,
        val ledgerToken: String,
        val realmId: String,
        val visibleHosts: List<HostProfile>
    )

    data class SessionResult(
        val qrPayload: String,
        val shortCode: String,
        val expiresIn: Int
    )

    sealed class PairingError {
        object NetworkUnreachable : PairingError()
        object ExpiredCode : PairingError()
        object AlreadyUsed : PairingError()
        object InvalidCode : PairingError()
        data class ServerError(val code: Int, val msg: String) : PairingError()
        data class Unknown(val msg: String) : PairingError()
    }

    // ---- API 调用 ----

    /** POST /api/v1/pairing/redeem：用配对码兑换设备凭证。
     *  契约以服务端+桌面端为准（2026-11-28 对齐）：裸 JSON 响应（无 code/data
     *  信封）、字段 pairing_code、错误=HTTP 状态码+{"detail":...}。1.1.18 曾按
     *  臆想契约实现（无 /api/v1、short_code、信封解析）→ 全部 404/解析失败。 */
    fun redeem(baseUrl: String, qrPayload: String?, shortCode: String?): Result<RedeemResult> {
        val body = JSONObject().apply {
            qrPayload?.let { put("qr_payload", it) }
            shortCode?.let { put("pairing_code", it) }
        }
        return postRaw("$baseUrl/api/v1/pairing/redeem", body, null) { data ->
            RedeemResult(
                deviceId = data.optString("device_principal", data.optString("device_id", "")),
                deviceToken = data.optString("device_token", ""),
                realmId = data.optString("realm_id", ""),
                role = data.optString("target_role", data.optString("role", ""))
            )
        }
    }

    /** GET /api/v1/pairing/manifest?code=…（Bearer device_token 双重校验） */
    fun fetchManifest(baseUrl: String, deviceToken: String, code: String): Result<ManifestResult> {
        val q = java.net.URLEncoder.encode(code, "UTF-8")
        return getRaw("$baseUrl/api/v1/pairing/manifest?code=$q", deviceToken) { data ->
            val hosts = mutableListOf<HostProfile>()
            val arr = data.optJSONArray("visible_hosts") ?: data.optJSONArray("hosts")
            if (arr != null) {
                for (i in 0 until arr.length()) {
                    val o = arr.optJSONObject(i) ?: continue
                    val route = o.optString("route", "")
                    // ADR-REALM-v1 M4 新契约：{route, name, proxy:true}——桥地址/token
                    // 不出服务端，经账本 bridge-proxy 访问；旧服务端仍下发
                    // {url, token} 时维持直连现状（兼容，不炸）。
                    val proxy = o.optBoolean("proxy", false) && route.isNotEmpty()
                    val url = o.optString("url", "")
                    val token = o.optString("token", "")
                    if (!proxy && url.isEmpty()) continue   // 既无 route 代理也无直连地址：无效条目
                    hosts.add(HostProfile(
                        id = o.optString("id", route.ifEmpty { "host-$i" }),
                        name = o.optString("name", route.ifEmpty { o.optString("host_id", "主机 ${i + 1}") }),
                        url = url,
                        token = token,
                        route = route,
                        proxy = proxy
                    ))
                }
            }
            ManifestResult(
                ledgerUrl = data.optString("ledger_url", ""),
                ledgerToken = data.optString("ledger_token", ""),
                realmId = data.optString("realm_id", ""),
                visibleHosts = hosts
            )
        }
    }

    /** POST /api/v1/pairing/sessions：已配对设备代发新配对会话（二维码+短码） */
    fun createSession(baseUrl: String, deviceToken: String, realmId: String): Result<SessionResult> {
        val body = JSONObject()
            .put("realm_id", realmId)
            .put("target_role", "client")
        return postRaw("$baseUrl/api/v1/pairing/sessions", body, deviceToken) { data ->
            SessionResult(
                qrPayload = data.optString("qr_payload", ""),
                shortCode = data.optString("pairing_code", data.optString("short_code", "")),
                expiresIn = data.optInt("ttl_seconds", data.optInt("expires_in", 900))
            )
        }
    }

    // ---- HTTP 封装 ----

    private fun <T> postRaw(
        url: String,
        body: JSONObject,
        token: String?,
        parse: (JSONObject) -> T
    ): Result<T> {
        return try {
            val req = Request.Builder()
                .url(url)
                .post(body.toString().toRequestBody(JSON_MEDIA))
                .apply { token?.let { header("Authorization", "Bearer ${Prefs.sanitizeToken(it)}") } }
                .build()
            client().newCall(req).execute().use { resp ->
                val respBody = resp.body?.string() ?: ""
                if (!resp.isSuccessful) {
                    val detail = try { JSONObject(respBody).optString("detail", "") } catch (_: Exception) { "" }
                    return when (resp.code) {
                        410 -> Result.failure(PairingException(PairingError.ExpiredCode))
                        409 -> Result.failure(PairingException(PairingError.AlreadyUsed))
                        400, 404 -> Result.failure(PairingException(
                            if (detail.isNotEmpty()) PairingError.ServerError(resp.code, detail)
                            else PairingError.InvalidCode))
                        else -> Result.failure(PairingException(
                            PairingError.ServerError(resp.code, detail.ifEmpty { "HTTP ${resp.code}" })
                        ))
                    }
                }
                // 裸 JSON（无信封）：2xx 即成功；错误信息在 {"detail":...}
                Result.success(parse(JSONObject(respBody.ifEmpty { "{}" })))
            }
        } catch (e: java.net.SocketTimeoutException) {
            Result.failure(PairingException(PairingError.NetworkUnreachable))
        } catch (e: java.net.ConnectException) {
            Result.failure(PairingException(PairingError.NetworkUnreachable))
        } catch (e: Exception) {
            Result.failure(PairingException(PairingError.Unknown(e.message ?: "未知错误")))
        }
    }

    private fun <T> getRaw(
        url: String,
        token: String,
        parse: (JSONObject) -> T
    ): Result<T> {
        return try {
            val req = Request.Builder()
                .url(url)
                .header("Authorization", "Bearer ${Prefs.sanitizeToken(token)}")
                .build()
            client().newCall(req).execute().use { resp ->
                val respBody = resp.body?.string() ?: ""
                if (!resp.isSuccessful) {
                    return Result.failure(PairingException(
                        PairingError.ServerError(resp.code, "HTTP ${resp.code}")
                    ))
                }
                Result.success(parse(JSONObject(respBody.ifEmpty { "{}" })))
            }
        } catch (e: java.net.SocketTimeoutException) {
            Result.failure(PairingException(PairingError.NetworkUnreachable))
        } catch (e: java.net.ConnectException) {
            Result.failure(PairingException(PairingError.NetworkUnreachable))
        } catch (e: Exception) {
            Result.failure(PairingException(PairingError.Unknown(e.message ?: "未知错误")))
        }
    }

    class PairingException(val error: PairingError) : Exception(error.toString())

    // ---- 配对后自动写入 ----

    /** 配对成功后自动写入：账本地址、账本 token、realm、主机档案列表 */
    fun applyManifest(ctx: Context, manifest: ManifestResult) {
        // 1. 账本地址
        if (manifest.ledgerUrl.isNotEmpty()) {
            RealmStore.setLedgerUrl(ctx, manifest.realmId, manifest.ledgerUrl)
            Prefs.setInboxUrl(ctx, manifest.ledgerUrl)
        }
        // 2. 账本 token
        if (manifest.ledgerToken.isNotEmpty()) {
            Prefs.setLedgerToken(ctx, manifest.ledgerToken)
        }
        // 3. 主机档案列表（visible_hosts 直接落成 host_profiles，用户零输入）——
        //    manifest 为权威清单整体替换：逐个 upsert 会先触发 ensureSeeded
        //    把种子默认档混进清单（applyManifestWritesAll expected 2 was 3 实证）。
        //    代理档案（proxy:true）无 url/token，只凭 route 经 bridge-proxy 访问。
        val hosts = manifest.visibleHosts.filter { it.proxy || it.url.isNotEmpty() }
        if (hosts.isNotEmpty()) {
            Prefs.replaceProfiles(ctx, hosts)
            // M4 配套：档案已切代理形态，桥 token 再无用途——清除旧档案残留的
            // 桥 token 落盘（含 legacy 单主机字段），新配对全程桥 token 不落盘
            Prefs.purgeLegacyBridgeTokens(ctx)
        }
        // 4. 激活第一个主机档案
        val profiles = Prefs.profiles(ctx)
        if (profiles.isNotEmpty()) {
            Prefs.setActiveProfile(ctx, profiles.first().id)
        }
    }

    /** 错误转中文提示 */
    fun errorMessage(error: PairingError): String = when (error) {
        PairingError.NetworkUnreachable -> "网络不可达，请检查网络连接或稍后重试"
        PairingError.ExpiredCode -> "配对码已过期，请让对方重新生成"
        PairingError.AlreadyUsed -> "配对码已被使用，请让对方重新生成"
        PairingError.InvalidCode -> "配对码无效，请检查后重试"
        is PairingError.ServerError -> "服务器错误（${error.code}）：${error.msg}"
        is PairingError.Unknown -> "配对失败：${error.msg}"
    }
}
