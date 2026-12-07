package com.kimi.mobile

import android.content.Context
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.net.URI
import java.util.concurrent.TimeUnit

/**
 * CP-SLIM-V2-AND：安卓侧可见主机清单消费（对齐桌面 CP-SLIM-V2-D DevicePairing.kt）。
 *
 * 主机档案（手填 token/地址）是安全盲区：终局为服务端按设备授权下发可见主机清单
 * （CP-AUTHZ-SRV 的 GET /admin/devices/{id}/visible-hosts）。
 * 安卓现状无桌面式设备配对身份（deviceId/device_token 未落地），对齐策略：
 * - 清单：有已验证 Realm 设备身份时优先 admin 端点（服务端未上线时 404 静默降级），
 *   回退 REALM-P2 已有的 GET /api/v1/server-info 的 data.visible_hosts（Bearer 桥 token 鉴权）
 * - 门禁：selectorGate 只保留清单内主机（按 URI host 匹配，安卓档案无 backend type 维度）；
 *   清单无法与本地档案匹配时整组回退，避免老用户升级后被锁空
 */
object DevicePairing {

    private const val ADMIN_VISIBLE_HOSTS = "/admin/devices/%s/visible-hosts"

    data class VisibleHosts(
        /** "host:backend" 清单（如 "mac:kimi"）；空 = 未下发 */
        val hostBackends: List<String>,
        /** 清单来源：admin（CP-AUTHZ-SRV 端点）/ server-info（REALM-P2 回退） */
        val source: String
    )

    data class GateResult(
        val profiles: List<HostProfile>,
        /** true = 已按清单收敛（清单外主机不再可选，手填入口隐藏） */
        val constrained: Boolean,
        /** true = 清单与本地档案完全对不上，整组回退兜底（老用户降级，手填保持可用） */
        val fellBack: Boolean
    )

    private fun client(): OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    /** 信封 {code,msg,data}；code==0 才取 data；非 0/异常/HTTP 非 2xx → null（静默降级）。 */
    private fun getEnvelope(url: String, token: String): JSONObject? {
        return try {
            val req = Request.Builder()
                .url(url)
                .header("Authorization", "Bearer ${Prefs.sanitizeToken(token)}")
                .build()
            client().newCall(req).execute().use { resp ->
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

    private fun stringList(a: org.json.JSONArray?): List<String> {
        if (a == null) return emptyList()
        return (0 until a.length()).mapNotNull { i -> a.optString(i).takeIf { it.isNotEmpty() } }
    }

    /** 已验证 Realm 的设备身份 id（公钥指纹）；无则空（admin 端点跳过） */
    private fun deviceId(ctx: Context): String {
        val profile = RealmStore.profile(ctx) ?: return ""
        if (!profile.verified) return ""
        return RealmDeviceKey.publicKeyFingerprint(ctx, profile.realmId)
    }

    /** 拉取本设备可见主机清单：无可用主机档案（未配对）返回 null。
     *  优先 CP-AUTHZ-SRV 端点（设备身份缺失/未上线时静默降级），回退 server-info 的 visible_hosts。 */
    fun fetchVisibleHosts(ctx: Context): VisibleHosts? {
        // M4：代理档案无直连桥——可见主机清单由配对 manifest 下发落档，
        // 门禁直接按本地档案（全部 proxy）收敛，不再请求桥 server-info
        if (Prefs.activeProfile(ctx)?.proxy == true) {
            val routes = Prefs.profiles(ctx).filter { it.proxy && it.route.isNotEmpty() }
                .map { it.route }
            return if (routes.isEmpty()) null else VisibleHosts(routes, "manifest")
        }
        val base = Prefs.serverUrl(ctx).trimEnd('/')
        val token = Prefs.token(ctx)
        val id = deviceId(ctx)
        // 1) CP-AUTHZ-SRV 目标端点（有设备身份才尝试）
        if (id.isNotEmpty()) {
            getEnvelope(base + ADMIN_VISIBLE_HOSTS.format(id), token)?.let { data ->
                val hosts = stringList(
                    data.optJSONArray("hosts")
                        ?: data.optJSONArray("visible_hosts")
                        ?: data.optJSONArray("items")
                )
                return VisibleHosts(hosts, "admin")
            }
        }
        // 2) REALM-P2：server-info 回带 visible_hosts
        val data = getEnvelope("$base/api/v1/server-info", token) ?: return null
        val hosts = stringList(data.optJSONArray("visible_hosts"))
        return VisibleHosts(hosts, "server-info")
    }

    /** 主机选择器门禁：清单内主机才可配。匹配规则（host 大小写不敏感）：
     *  清单条目 "host:backend" 的 host 段与本地档案 URL 的 host 比对（安卓档案无 type 维度）；
     *  清单非空但一个都匹配不上 → 整组回退（老用户降级，不锁空）。 */
    fun selectorGate(profiles: List<HostProfile>, visible: VisibleHosts?): GateResult {
        if (visible == null || visible.hostBackends.isEmpty()) {
            return GateResult(profiles, constrained = false, fellBack = false)
        }
        val allowed = visible.hostBackends.map { entry ->
            entry.trim().lowercase().substringBefore(':')
        }.toSet()
        val allowedRoutes = visible.hostBackends.map { it.trim().lowercase() }.toSet()
        fun profileHost(p: HostProfile): String? = try {
            URI(p.url.trimEnd('/')).host?.lowercase()
        } catch (e: Exception) {
            null
        }
        // M4：代理档案按 route 精确匹配清单条目；直连档案按 url host 段匹配
        val filtered = profiles.filter {
            if (it.proxy && it.route.isNotEmpty()) it.route.lowercase() in allowedRoutes
            else profileHost(it)?.let { h -> h in allowed } == true
        }
        if (filtered.isEmpty()) return GateResult(profiles, constrained = false, fellBack = true)
        return GateResult(filtered, constrained = true, fellBack = false)
    }
}
