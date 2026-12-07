package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

/**
 * ADR-DEVICE-ENROLLMENT-001：统一设备入网协议客户端（配对码短码 / 深链 / 代发）。
 *
 * 与 Android 段同语义：redeem（配对码即凭证，无鉴权）→ 设备凭证（device_token，
 * 仅此一次回显）→ manifest（code + device_token 双重校验）→ 自动写 config.properties
 * 的 host_profiles / 账本（prefs_inbox_url / prefs_inbox_token）/ realm
 * （prefs_registry_url / prefs_registry_realm / prefs_registry_token）。
 *
 * 短码格式 COTYK-PAIR-XXXX-XXXX（Crockford 无歧义字母表，人工可抄）；
 * 深链 cotyk://pair?code=<code>（macOS Info.plist CFBundleURLTypes /
 * Windows 注册表 HKCU\Software\Classes\cotyk 由安装包注册，见 PairingDeepLink）。
 */
object PairingEnrollment {

    private fun str(o: JSONObject, key: String, def: String = ""): String = o.optString(key, def)

    const val DEEP_LINK_SCHEME = "cotyk"

    /** 账本默认端口（与 Prefs.inboxUrl 的约定一致：服务端与控制面同机部署） */
    private const val LEDGER_PORT = 9300

    data class ParsedCode(
        val code: String,
        /** qr_payload.server.base_url / 深链附带的服务端地址；空 = 需用当前账本/主机地址兜底 */
        val serverBaseUrl: String,
        /** 深链附带的目标 realm 展示名（可选，App 级配对确认对话框展示用）；空 = 未携带 */
        val realmId: String = "",
        /** 深链附带的可见主机数（可选，确认对话框展示用）；<=0 = 未携带 */
        val hostCount: Int = 0
    )

    data class RedeemResult(
        val sessionId: String,
        val realmId: String,
        val targetRole: String,
        val deviceToken: String,
        val devicePrincipal: String,
        val ledgerBaseUrl: String,
        val visibleHosts: List<String>
    )

    /** P1c：proxy=true 时 url/token 为空、route 非空（新契约，经 bridge-proxy 访问）；
     *  proxy=false 时 url 非空（旧契约直连档案，兼容不炸）。 */
    data class ManifestHost(
        val name: String,
        val url: String,
        val token: String,
        val route: String = "",
        val proxy: Boolean = false
    )

    data class Manifest(
        val serverVersion: String,
        val realmId: String,
        val realmDisplay: String,
        val targetRole: String,
        val hosts: List<ManifestHost>,
        /** P1c 新契约：服务端下发的账本公开地址（client 据此落 prefs_inbox_url）；
         *  旧服务端无此字段 → 空串，调用方回退既有推导（deriveLedgerBase）。 */
        val ledgerUrl: String = ""
    )

    data class IssuedSession(
        val sessionId: String,
        val pairingCode: String,
        val qrPayload: String,
        val deepLink: String,
        val expiresAt: String,
        val ttlSeconds: Int,
        val targetRole: String,
        val realmId: String,
        val visibleHosts: List<String>
    )

    data class ApplySummary(
        val realmId: String,
        val ledgerBaseUrl: String,
        val hostsWritten: Int,
        val activeHost: String
    )

    // ---- 配对码解析（纯函数，可测） ----

    /** 规范化人工输入：去空白、转大写、剥尖括号；COTYK-PAIR 前缀缺失时按字母表特征补全。 */
    fun normalizeCode(raw: String): String {
        var s = raw.trim().trim('<', '>').replace(Regex("\\s+"), "").uppercase()
        if (s.isEmpty()) return s
        if (!s.startsWith("COTYK-PAIR-")) {
            // 人工输入可省前缀与连字符：4-4 或连续 8 位字母表体一律补全为标准短码
            val body = s.removePrefix("COTYK-").removePrefix("PAIR-")
            if (body.matches(Regex("[A-Z2-9]{4}-[A-Z2-9]{4}"))) {
                s = "COTYK-PAIR-$body"
            } else if (body.matches(Regex("[A-Z2-9]{8}"))) {
                s = "COTYK-PAIR-${body.substring(0, 4)}-${body.substring(4)}"
            }
        }
        return s
    }

    fun isPairingCode(s: String): Boolean = s.matches(Regex("COTYK-PAIR-[A-Z2-9]{4}-[A-Z2-9]{4}"))

    /** 深链解析：cotyk://pair?code=<code>[&server=<url>]；非配对深链返回 null。 */
    fun parseDeepLink(url: String): ParsedCode? {
        val s = url.trim()
        if (!s.lowercase().startsWith("$DEEP_LINK_SCHEME://")) return null
        val rest = s.substringAfter("://")
        val host = rest.substringBefore('/').substringBefore('?').lowercase()
        if (host != "pair") return null
        val query = rest.substringAfter('?', "")
        val params = HashMap<String, String>()
        for (kv in query.split('&')) {
            if (kv.isEmpty()) continue
            val k = kv.substringBefore('=')
            val v = kv.substringAfter('=', "")
            params[k.lowercase()] = try {
                java.net.URLDecoder.decode(v, Charsets.UTF_8)
            } catch (_: Exception) { v }
        }
        val code = normalizeCode(params["code"] ?: return null)
        if (code.isEmpty()) return null
        return ParsedCode(
            code,
            params["server"]?.trim()?.trimEnd('/') ?: "",
            realmId = params["realm"]?.trim() ?: "",
            hostCount = params["hosts"]?.toIntOrNull() ?: 0
        )
    }

    /** 统一输入解析：qr_payload JSON（type=cotyk_pair）/ cotyk:// 深链 / 裸短码。 */
    fun parseInput(text: String): ParsedCode? {
        val s = text.trim()
        if (s.isEmpty()) return null
        if (s.startsWith("{")) {
            val o = try { JSONObject(s) } catch (_: Exception) { null }
            if (o != null) {
                val pairing = o.optJSONObject("pairing")
                val code = normalizeCode(pairing?.optString("code") ?: str(o, "pairing_code"))
                if (code.isEmpty()) return null
                val server = o.optJSONObject("server")?.optString("base_url")?.trim()?.trimEnd('/') ?: ""
                return ParsedCode(code, server)
            }
        }
        if (s.lowercase().startsWith("$DEEP_LINK_SCHEME://")) return parseDeepLink(s)
        val code = normalizeCode(s)
        return if (isPairingCode(code)) ParsedCode(code, "") else null
    }

    // ---- 网络（MiniHttp；账本响应为裸 JSON，无 envelope） ----

    private fun postJson(url: String, payload: JSONObject, bearer: String = ""): Pair<Int, String> {
        val headers = if (bearer.isEmpty()) emptyMap() else mapOf("Authorization" to "Bearer ${Prefs.sanitizeToken(bearer)}")
        val r = MiniHttp.post(url, headers, payload.toString(), 10_000)
        return r.code to r.body
    }

    private fun errorOf(code: Int, body: String): ApiException {
        val detail = try {
            val o = JSONObject(body)
            str(o, "detail").ifEmpty { str(o, "msg") }
        } catch (_: Exception) { "" }
        val hint = when (code) {
            404 -> "配对码不存在，请核对短码"
            409 -> "配对码已使用或已撤销（一次性，复用拒绝）"
            410 -> "配对码已过期，请让对端重新生成"
            401 -> "设备凭证校验失败"
            403 -> "权限不足（代发需要已入网设备或管理员凭证）"
            else -> detail.ifEmpty { "HTTP $code" }
        }
        return ApiException(code, if (detail.isEmpty() || detail == hint) hint else "$hint：$detail")
    }

    /** 兑换：POST /api/v1/pairing/redeem（无鉴权，配对码即凭证）。 */
    fun redeem(ledgerBase: String, code: String): RedeemResult {
        val base = ledgerBase.trim().trimEnd('/')
        require(base.startsWith("http")) { "账本地址不合法：$base" }
        val (httpCode, body) = postJson("$base/api/v1/pairing/redeem", JSONObject().put("pairing_code", code))
        if (httpCode !in 200..299) throw errorOf(httpCode, body)
        val o = try { JSONObject(body) } catch (e: Exception) {
            throw ApiException(httpCode, "兑换响应不是有效 JSON：${e.message}")
        }
        val token = str(o, "device_token")
        require(token.isNotEmpty()) { "兑换响应缺少 device_token" }
        val hosts = FederationApi.stringList(o.optJSONArray("visible_hosts"))
        AppLog.log("ENROLL", "兑换成功 session=${str(o, "session_id")} realm=${str(o, "realm_id")} role=${str(o, "target_role")}")
        return RedeemResult(
            sessionId = str(o, "session_id"),
            realmId = str(o, "realm_id"),
            targetRole = str(o, "target_role", "client"),
            deviceToken = token,
            devicePrincipal = str(o, "device_principal"),
            ledgerBaseUrl = str(o, "ledger_base_url").trim().trimEnd('/').ifEmpty { base },
            visibleHosts = hosts
        )
    }

    /** 入网清单：GET /api/v1/pairing/manifest?code=…（Bearer device_token 双重校验）。 */
    fun manifest(ledgerBase: String, code: String, deviceToken: String): Manifest {
        val base = ledgerBase.trim().trimEnd('/')
        val url = "$base/api/v1/pairing/manifest?code=${FederationApi.encode(code)}"
        val r = MiniHttp.get(url, mapOf("Authorization" to "Bearer ${Prefs.sanitizeToken(deviceToken)}"), 10_000)
        if (r.code !in 200..299) throw errorOf(r.code, r.body)
        val o = try { JSONObject(r.body) } catch (e: Exception) {
            throw ApiException(r.code, "清单响应不是有效 JSON：${e.message}")
        }
        val hosts = ArrayList<ManifestHost>()
        val arr = o.optJSONArray("visible_hosts")
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val h = arr.optJSONObject(i) ?: continue
                val parsed = LedgerProxy.parseHostEntry(h, i) ?: continue
                hosts.add(
                    ManifestHost(
                        name = parsed.name,
                        url = parsed.url,
                        token = parsed.token,
                        route = parsed.route,
                        proxy = parsed.proxy
                    )
                )
            }
        }
        return Manifest(
            serverVersion = str(o, "server_version"),
            realmId = str(o, "realm_id"),
            realmDisplay = str(o, "realm_display"),
            targetRole = str(o, "target_role", "client"),
            hosts = hosts,
            ledgerUrl = str(o, "ledger_url").trim().trimEnd('/')
        )
    }

    /** 代发：POST /api/v1/pairing/sessions（admin.ops 或已入网 client 凭证，限自己 realm 的 client 码）。 */
    fun createSession(
        ledgerBase: String,
        bearer: String,
        realmId: String,
        targetRole: String = "client",
        visibleHosts: List<String> = emptyList(),
        ttlSeconds: Int = 300
    ): IssuedSession {
        val base = ledgerBase.trim().trimEnd('/')
        require(base.startsWith("http")) { "账本地址不合法：$base" }
        require(realmId.isNotBlank()) { "realm 不能为空" }
        val payload = JSONObject()
            .put("realm_id", realmId.trim())
            .put("target_role", targetRole)
            .put("visible_hosts", JSONArray(visibleHosts))
            .put("ttl_seconds", ttlSeconds)
        val (httpCode, body) = postJson("$base/api/v1/pairing/sessions", payload, bearer)
        if (httpCode !in 200..299) throw errorOf(httpCode, body)
        val o = try { JSONObject(body) } catch (e: Exception) {
            throw ApiException(httpCode, "配对会话响应不是有效 JSON：${e.message}")
        }
        val code = str(o, "pairing_code")
        require(code.isNotEmpty()) { "配对会话响应缺少 pairing_code" }
        return IssuedSession(
            sessionId = str(o, "session_id"),
            pairingCode = code,
            qrPayload = str(o, "qr_payload"),
            deepLink = str(o, "deep_link").ifEmpty { "$DEEP_LINK_SCHEME://pair?code=${FederationApi.encode(code)}" },
            expiresAt = str(o, "expires_at"),
            ttlSeconds = o.optInt("ttl_seconds", ttlSeconds),
            targetRole = str(o, "target_role", targetRole),
            realmId = str(o, "realm_id", realmId),
            visibleHosts = FederationApi.stringList(o.optJSONArray("visible_hosts"))
        )
    }

    // ---- 自动配置（干净 config 启动 → 粘贴短码 → 全部配置就绪） ----

    /** URL → 规范化 host:port（小写 host、去尾斜杠；默认端口省略，非默认端口保留——
     *  历史 urlHost 剥端口致同 IP 三桥互判同一台，是双胞胎与错配根源；正典化见 Prefs.urlAuthority）。 */
    fun urlAuthority(url: String): String = Prefs.urlAuthority(url)

    /** 配对/manifest 档案收敛报告：跨形态软删除与同名异 identity 提示供 UI 展示。 */
    data class ApplyReport(
        /** direct→proxy 跨形态收敛：被软删除（retired_profiles 备份区，可恢复）的旧 direct 档案名 */
        val retiredDuplicates: List<String>,
        /** 同名不同 identity（两台同名设备真实存在）：不自动清理，提示用户选择保留哪台 */
        val nameConflicts: List<String>
    )

    /** 最近一次 applyEnrollment 的收敛报告（UI 读后即清；进程内瞬态，不落盘）。 */
    @Volatile
    var lastApplyReport: ApplyReport = ApplyReport(emptyList(), emptyList())
        private set

    /** UI 消费收敛报告后清空（一次性提示，不重复打扰）。 */
    fun consumeApplyReport(): ApplyReport {
        val r = lastApplyReport
        lastApplyReport = ApplyReport(emptyList(), emptyList())
        return r
    }

    /** 账本地址推导：显式值优先；否则跟随主机地址同 host 换 :9300（与 Prefs.inboxUrl 同约定）。 */
    fun deriveLedgerBase(explicit: String, hostBase: String): String {
        val e = explicit.trim().trimEnd('/')
        if (e.isNotEmpty()) return e
        return try {
            val u = java.net.URI(hostBase.trim().trimEnd('/'))
            "${u.scheme}://${u.host}:$LEDGER_PORT"
        } catch (_: Exception) { hostBase.trim().trimEnd('/') }
    }

    /** redeem+manifest 结果落盘 config.properties：host_profiles / 账本 / realm。
     *  幂等：主机按正典身份键匹配更新（保留原 id/type/别名/排序/最近使用），账本 token 与设备凭证一致。
     *  跨形态收敛（M4 契约 proxy 优先）：manifest 下发 proxy 档案时——
     *  ① 同身份（同 route / 同 host:port）旧 direct 档案 → 软删除入 retired_profiles（可恢复）；
     *  ② 同名不同 identity（两台同名设备真实存在）→ 不自动清理，报告交 UI 提示用户选择。 */
    fun applyEnrollment(redeem: RedeemResult, manifest: Manifest): ApplySummary {
        // 1) host_profiles：manifest 可见主机逐条 upsert；一条都没有时回退账本同机默认桥（9102）
        var written = 0
        var firstProfileId = ""
        val retired = ArrayList<String>()
        val conflicts = LinkedHashSet<String>()
        if (manifest.hosts.isNotEmpty()) {
            // 整个「逐条 upsert + 收敛」段一个写事务：并发双配对的读-改-写串行化，不产双胞胎
            Prefs.withProfilesLock {
            for (h in manifest.hosts) {
                // 正典身份键 upsert：proxy=route / direct=host:port（含非默认端口，不再剥端口误判）
                val incomingKey = if (h.proxy) "route:${h.route}" else "url:${Prefs.urlAuthority(h.url)}"
                val existing = Prefs.findByIdentityKey(Prefs.profiles(), incomingKey)
                // 同身份档案在 retired 备份区（曾被顶替/软删）→ 复活原档案（同 id，别名/排序延续），
                // 不新建——软删除不等于身份释放，否则恢复配对即产新双胞胎
                if (existing == null) {
                    Prefs.retiredProfiles().firstOrNull { Prefs.identityKeyOf(it.profile) == incomingKey }
                        ?.let { Prefs.restoreRetiredProfile(it.profile.id) }
                }
                val revived = if (existing == null) Prefs.findByIdentityKey(Prefs.profiles(), incomingKey) else null
                val match = existing ?: revived
                val profile = LedgerProxy.toHostProfile(
                    LedgerProxy.ManifestHost(h.name, h.url, h.token, h.route, h.proxy),
                    match?.id ?: UUID.randomUUID().toString(),
                    match
                )
                Prefs.upsertProfile(profile)
                if (firstProfileId.isEmpty()) firstProfileId = profile.id
                written++
                if (h.proxy) {
                    // 同 identity 判定：账本 visible_hosts 清单为 "host:backend"（与 manifest 主机项
                    // 按清单名/顺序对齐，见 ADR-DEVICE-ENROLLMENT-001）；对得上即同一台桥
                    val (r, c) = convergeDirectTwins(
                        profile, manifestIdentityFor(manifest, redeem, profile.name, h.url), Prefs.profiles()
                    )
                    retired.addAll(r)
                    conflicts.addAll(c)
                }
            }
            }
        } else if (Prefs.profiles().none { Prefs.urlAuthority(it.url) != Prefs.urlAuthority(Prefs.DEFAULT_SERVER) }) {
            val ledgerHost = ledgerHostOf(redeem.ledgerBaseUrl)
            if (ledgerHost.isNotEmpty()) {
                val profile = HostProfile(
                    id = UUID.randomUUID().toString(),
                    name = manifest.realmDisplay.ifEmpty { redeem.realmId }.ifEmpty { "已配对主机" },
                    url = "http://$ledgerHost:9102",
                    token = "",
                    type = "kimi"
                )
                Prefs.upsertProfile(profile)
                firstProfileId = profile.id
                written = 1
            }
        }
        if (firstProfileId.isEmpty()) firstProfileId = Prefs.activeProfile()?.id ?: ""
        if (firstProfileId.isNotEmpty()) Prefs.setActiveProfile(firstProfileId)

        // 2) realm：registry URL 跟随账本 host（registry 与账本同机 :9400 约定）；
        //    registry token 不覆盖既有值（设备凭证非 registry owner token）
        val ledgerHost = ledgerHostOf(redeem.ledgerBaseUrl)
        val registryUrl = if (ledgerHost.isNotEmpty()) "http://$ledgerHost:9400" else Prefs.registryUrl()
        Prefs.setRealmConfig(registryUrl, redeem.realmId.ifEmpty { "default" })

        // 3) 账本：inbox URL 优先 manifest 下发的 ledger_url（新契约唯一通道），
        //    缺省回退兑换响应的 ledger_base_url / 推导，写 token = 设备凭证
        // 活动档案基址：档案可解析时取真实基址；不可解析（direct 缺 url fail-fast /
        // proxy 档案账本地址未配置）时以空基址继续——inbox 仍由 manifest/redeem 下发的
        // ledger_url 正典化（新契约唯一通道），绝不因基址缺失中断配对落盘，
        // 也绝不回落 127.0.0.1（缺陷 1：回落曾致门控卡死）
        val activeBase = runCatching { Prefs.serverUrl() }.getOrElse { "" }
        val inboxBase = deriveLedgerBase(
            manifest.ledgerUrl.ifEmpty { redeem.ledgerBaseUrl },
            activeBase
        )
        Prefs.setLedgerConfig(inboxBase, redeem.deviceToken)

        // 4) 设备身份落盘（代发入口与设备清单鉴权用）；桥地址记账本地址
        Prefs.setDeviceInfo(
            id = redeem.sessionId,
            token = redeem.deviceToken,
            pub = Prefs.devicePub(),
            priv = Prefs.devicePriv(),
            bridgeUrl = redeem.ledgerBaseUrl,
            role = redeem.targetRole
        )
        AppLog.log("ENROLL", "配置落盘 realm=${redeem.realmId} ledger=$inboxBase hosts=$written active=$activeBase")
        lastApplyReport = ApplyReport(retired.toList(), conflicts.toList())
        return ApplySummary(redeem.realmId, inboxBase, written, activeBase)
    }

    /** 账本基址的 host 段（不含端口）：registry/默认桥同机推导用（与端口正典化无关，此处只需 host）。 */
    private fun ledgerHostOf(ledgerBaseUrl: String): String = try {
        java.net.URI(ledgerBaseUrl.trim().trimEnd('/')).host?.lowercase() ?: ""
    } catch (_: Exception) { "" }

    /** manifest 主机名 → 清单 identity（"host:backend"）：按 visible_hosts 清单对齐
     *  （清单项 host 段命中主机名/URL host，或按下标对齐）；对不上返回 null
     *  （不参与同 identity 判定，宁可漏收敛也不错杀）。 */
    private fun manifestIdentityFor(manifest: Manifest, redeem: RedeemResult, hostName: String, hostUrl: String): String? {
        val idx = manifest.hosts.indexOfFirst { it.name == hostName }
        val urlHost = Prefs.urlAuthority(hostUrl).substringBefore(':')
        val entry = redeem.visibleHosts.firstOrNull {
            val h = it.substringBefore(':').trim().lowercase()
            h.isNotEmpty() && (h == hostName.trim().lowercase() || (urlHost.isNotEmpty() && h == urlHost))
        } ?: redeem.visibleHosts.getOrNull(idx) ?: return null
        val parts = entry.trim().lowercase().split(':')
        if (parts.size != 2 || parts[0].isEmpty() || parts[1].isEmpty()) return null
        return "${parts[0]}:${parts[1]}"
    }

    /** 跨形态收敛（纯函数，可测）：proxy 档案落盘后扫描 direct 旧档案——
     *  ① 同 identity（清单 "host:backend" 与档案 host/type 一致）→ 软删除（proxy 优先，M4 契约），
     *     返回被退役档案名；
     *  ② 同名不同 identity（两台同名设备真实存在）→ 不动，返回冲突名供 UI 提示用户选择。 */
    fun convergeDirectTwins(
        proxyProfile: HostProfile,
        manifestIdentity: String?,
        current: List<HostProfile>
    ): Pair<List<String>, List<String>> {
        val retired = ArrayList<String>()
        val conflicts = ArrayList<String>()
        for (other in current) {
            if (other.id == proxyProfile.id || other.route.isNotEmpty()) continue
            val sameIdentity = manifestIdentity != null && run {
                val authority = Prefs.urlAuthority(other.url)
                val host = authority.substringBefore(':')
                authority.isNotEmpty() && "$host:${other.type.lowercase()}" == manifestIdentity
            }
            val sameName = other.name.trim().equals(proxyProfile.name.trim(), ignoreCase = true)
            when {
                sameIdentity -> {
                    if (Prefs.retireProfile(other.id, "superseded-by-proxy:${proxyProfile.route}")) {
                        retired.add(other.name)
                    }
                }
                sameName -> conflicts.add(proxyProfile.name)
            }
        }
        return retired.toList() to conflicts.toList()
    }

    /** 完整入网流程：redeem → manifest → 落盘。返回摘要供 UI 展示。 */
    fun enroll(ledgerBase: String, code: String): ApplySummary {
        val r = redeem(ledgerBase, code)
        val m = manifest(r.ledgerBaseUrl, code, r.deviceToken)
        return applyEnrollment(r, m)
    }

    /** 代发凭证：已配对设备凭证优先；否则回退账本写 token（admin.ops）。 */
    fun delegateBearer(): String {
        if (Prefs.devicePaired()) return Prefs.deviceToken()
        return Prefs.ledgerToken()
    }

    fun delegateRealmId(): String {
        // 已入网 client 代发限自己 realm：优先配对时落盘的 realm（prefs_registry_realm），
        // 服务端最终裁决（跨 realm 代发 403）
        return Prefs.registryRealm()
    }

    fun delegateLedgerBase(): String = Prefs.inboxUrl()
}
