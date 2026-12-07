package com.kimi.desktop

import org.json.JSONObject

/**
 * P1c（manifest 新契约消费）：主机档案改经账本 bridge-proxy 访问桥。
 *
 * ADR-REALM-v1 M4 收口后 manifest 不再下发桥长期 token：client 角色主机项只收
 * {route, name, proxy:true}。桌面端把这类档案落成 proxy 档案（HostProfile.route 非空、
 * token 为空），运行时经账本控制面代理端点访问桥：
 *
 *   {ledger}/api/v1/bridge-proxy/{route}{桥内路径}
 *
 * 鉴权用 client token（device token，Keychain 优先）；桥凭证由服务端持有转发，
 * 不出服务端。代理白名单（服务端）：/api/v1/sessions|heartbeat|healthz|devices|artifacts，
 * 仅 GET/POST。
 *
 * 兼容：旧服务端 manifest 仍下发 {url, token} 直连档案时，本层不参与（档案 route 为空
 * 走原直连路径），行为与现状一致。
 */
object LedgerProxy {
    const val PROXY_PREFIX = "/api/v1/bridge-proxy"

    /** proxy 档案判定：有 route 即经 bridge-proxy 访问（token 为空由服务端持桥凭证转发）。 */
    fun isProxyProfile(profile: HostProfile): Boolean = profile.route.isNotEmpty()

    /** proxy 档案代理基址（账本 bridge-proxy 根）：proxy 档案的唯一规范构造函数。
     *  档案 url 为 M4 契约设计常态（LedgerProxy.toHostProfile 显式置空），运行时 URL 一律经此生成，
     *  不在别处拼接/回落。basePath 语义与 Prefs.serverUrl 的 url 一致（不含具体端点路径）。 */
    fun bridgeProxyUrl(ledgerBase: String, route: String): String {
        val base = ledgerBase.trim().trimEnd('/')
        return "$base$PROXY_PREFIX/${FederationApi.encode(route)}"
    }

    /** proxy 档案的桥内路径 → 代理 URL。path 须以 /api/v1/ 开头（服务端白名单裁决）。 */
    fun proxyUrl(ledgerBase: String, route: String, path: String): String {
        val base = bridgeProxyUrl(ledgerBase, route)
        val p = if (path.startsWith("/")) path else "/$path"
        return base + p
    }

    /** proxy 档案请求鉴权：client token（device token），非桥 token。 */
    fun proxyHeaders(): Map<String, String> {
        val t = Prefs.deviceToken()
        return if (t.isEmpty()) emptyMap() else mapOf("Authorization" to "Bearer $t")
    }

    /** 旧服务端兼容探测：manifest host 项是否为新契约 proxy 形态（无 url/token，proxy:true）。 */
    fun isProxyHostEntry(host: JSONObject): Boolean =
        host.optBoolean("proxy", false) && host.optString("route").isNotEmpty()

    /** 解析 manifest visible_hosts 单项：新契约 {route,name,proxy} → proxy 档案；
     *  旧契约 {url,token} → 直连档案（route 空）。返回 null = 无效项。 */
    fun parseHostEntry(h: JSONObject, index: Int): ManifestHost? {
        if (isProxyHostEntry(h)) {
            val route = h.optString("route").trim()
            if (route.isEmpty()) return null
            return ManifestHost(
                name = h.optString("name").ifEmpty { route },
                url = "",
                token = "",
                route = route,
                proxy = true
            )
        }
        // 旧契约：直连 url + token；无 url 的项无效（新契约 proxy 项已在上面拦截）
        val url = h.optString("url").trim().trimEnd('/')
        if (url.isEmpty()) return null
        return ManifestHost(
            name = h.optString("name").ifEmpty { url },
            url = url,
            token = h.optString("token")
        )
    }

    data class ManifestHost(
        val name: String,
        val url: String,
        val token: String,
        val route: String = "",
        val proxy: Boolean = false
    )

    /** manifest 主机项 → 主机档案（新契约 proxy 项 url 空、route 非空；旧契约直连项照旧）。 */
    fun toHostProfile(h: ManifestHost, id: String, existing: HostProfile?): HostProfile =
        if (h.proxy) {
            HostProfile(
                id = id,
                // name 空回退 route（不沿用旧档案名——proxy 档案以服务端清单名为准）
                name = h.name.ifEmpty { h.route },
                url = "",
                // proxy 档案 token 恒空（M4 契约：桥凭证由服务端持有转发，不出服务端）——
                // 不沿用 existing.token：M4 前遗留 proxy 档案的本地 token 属应清理的残留，
                // 与 cred-invariants 的 putCredential 守卫互补（守卫拦「有值→无值」误清，
                // 此处是契约形态的显式正典化，非误清）
                token = "",
                type = existing?.type ?: "kimi",
                defaultModel = existing?.defaultModel ?: "",
                defaultPermission = existing?.defaultPermission ?: "",
                route = h.route
            )
        } else {
            HostProfile(
                id = id,
                name = h.name.ifEmpty { existing?.name ?: h.url },
                url = h.url,
                token = h.token.ifEmpty { existing?.token ?: "" },
                type = existing?.type ?: "kimi",
                defaultModel = existing?.defaultModel ?: "",
                defaultPermission = existing?.defaultPermission ?: ""
            )
        }
}
