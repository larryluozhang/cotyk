package com.kimi.desktop

import org.json.JSONObject
import java.net.URI
import java.security.KeyPairGenerator
import java.util.Base64

/**
 * CP-SLIM-V2-D：桌面端设备配对 + 可见主机清单消费。
 *
 * 主机档案（手填 token/地址）是安全盲区：终局为服务端按设备授权下发可见主机清单
 * （CP-AUTHZ-SRV 的 GET /admin/devices/{id}/visible-hosts）。本对象即桌面端入口：
 * - 配对：解析配对码 → Ed25519 设备密钥（JDK 内置，无需第三方库）→
 *   POST /api/v1/pairing/complete（服务端强制采用配对意图的 role/hosts）→ 落盘设备身份
 * - 清单：优先 GET /admin/devices/{id}/visible-hosts（服务端尚未上线，404 时静默降级），
 *   回退 REALM-P2 已有的 GET /api/v1/server-info 的 data.visible_hosts（X-Device-Key 鉴权）
 * - 门禁：selectorProfiles 只保留清单内主机；清单无法与本地档案匹配时整组回退，
 *   避免老用户升级后被锁空（验收：存量 host_profiles 只读降级不崩）
 */
object DevicePairing {

    data class PairingInput(val pairingId: String, val secret: String, val bridgeUrl: String?)

    data class PairResult(
        val deviceId: String,
        val role: String,
        val deviceToken: String,
        val allowedHosts: List<String>,
        val bridgeUrl: String
    )

    data class VisibleHosts(
        val bridgeUrl: String,
        val bridgeId: String,
        /** "host:backend" 清单，如 "mac:kimi"；空 = 未下发 */
        val hostBackends: List<String>,
        /** 本桥标识（server-info 附带，便于核对清单来源） */
        val thisHostBackend: String,
        /** 清单来源：admin（CP-AUTHZ-SRV 端点）/ server-info（REALM-P2 回退） */
        val source: String,
        /** 清单 manifest 下发的账本地址（ledger_url）；空 = 未下发（管理台入口隐藏） */
        val ledgerUrl: String = ""
    )

    data class SelectorResult(
        val profiles: List<HostProfile>,
        /** true = 已按清单收敛（清单外主机不再可选） */
        val constrained: Boolean,
        /** true = 清单与本地档案完全对不上，整组回退兜底（老用户降级路径） */
        val fellBack: Boolean
    )

    private const val ADMIN_VISIBLE_HOSTS = "/admin/devices/%s/visible-hosts"

    /** 配对码解析：兼容三种来源——qr_payload JSON（含 pairing_id 时）、"id:secret"、纯 secret。
     *  服务端 pairing/complete 要求 pairing_id + secret 双值；只拿到 qr_payload 的 secret 时
     *  无法完成（管理台复制完整配对码），返回 null 由 UI 引导。 */
    fun parsePairingInput(text: String, fallbackBridgeUrl: String?): PairingInput? {
        val s = text.trim()
        if (s.isEmpty()) return null
        try {
            val o = JSONObject(s)
            val secret = o.optString("secret")
            if (secret.isNotEmpty()) {
                val id = o.optString("pairing_id")
                val url = o.optString("bridge_url").takeIf { it.isNotEmpty() } ?: fallbackBridgeUrl
                if (id.isEmpty()) return null
                return PairingInput(id, secret, url)
            }
        } catch (_: Exception) {
            // 非 JSON，继续文本格式
        }
        val urlPart = Regex("https?://\\S+").find(s)?.value
        val body = urlPart?.let { s.replace(it, " ") } ?: s
        val sep = body.trim().split(Regex("[\\s:|]+"))
        if (sep.size >= 2 && sep[0].isNotEmpty() && sep[1].isNotEmpty()) {
            return PairingInput(sep[0], sep[1], urlPart ?: fallbackBridgeUrl)
        }
        return null
    }

    /** 设备 Ed25519 密钥：首次生成并落盘；重新配对复用同一身份（TOFU 公钥稳定）。
     *  @return (pubB64, privB64) */
    fun ensureDeviceKeypair(): Pair<String, String> {
        val existingPub = Prefs.devicePub()
        val existingPriv = Prefs.devicePriv()
        if (existingPub.isNotEmpty() && existingPriv.isNotEmpty()) return Pair(existingPub, existingPriv)
        val kp = KeyPairGenerator.getInstance("Ed25519").genKeyPair()
        val pub = Base64.getEncoder().encodeToString(kp.public.encoded)
        val priv = Base64.getEncoder().encodeToString(kp.private.encoded)
        return Pair(pub, priv)
    }

    fun completePairing(bridgeUrl: String, input: PairingInput, deviceName: String): PairResult {
        val base = bridgeUrl.trim().trimEnd('/')
        require(base.startsWith("http")) { "桥地址不合法：$base" }
        val (pub, priv) = ensureDeviceKeypair()
        val payload = JSONObject()
            .put("pairing_id", input.pairingId)
            .put("secret", input.secret)
            .put("device_name", deviceName)
            .put("device_pubkey", pub)
        val response = MiniHttp.post("$base/api/v1/pairing/complete", emptyMap(), payload.toString(), 10_000)
        if (response.code !in 200..299) throw ApiException(response.code, FederationApi.errorMessage(response.body, response.code))
        val data = FederationApi.envelopeData(response.body)
        val token = data.optString("device_token")
        require(token.isNotEmpty()) { "配对响应缺少 device_token" }
        val id = data.optString("device_id")
        val role = data.optString("role", "viewer")
        val hosts = FederationApi.stringList(data.optJSONArray("allowed_hosts"))
        Prefs.setDeviceInfo(id, token, pub, priv, base, role)
        AppLog.log("PAIRING", "配对完成 device=$id role=$role bridge=$base allowedHosts=${hosts.joinToString(",")}")
        return PairResult(id, role, token, hosts, base)
    }

    /** 拉取本设备可见主机清单：未配对返回 null。
     *  优先 CP-AUTHZ-SRV 端点（未上线时 404 静默降级），回退 server-info 的 visible_hosts。 */
    fun fetchVisibleHosts(): VisibleHosts? {
        if (!Prefs.devicePaired()) return null
        // 未配对/桥地址为空时跟随活动档案；direct 档案缺 url 的 fail-fast 转为拉取失败可读提示
        val base = Prefs.deviceBridgeUrl().ifEmpty {
            try {
                Prefs.serverUrl()
            } catch (e: IllegalStateException) {
                throw IllegalStateException("无法确定桥地址：${e.message}", e)
            }
        }
        val deviceId = Prefs.deviceId()
        val deviceAuth = mapOf("X-Device-Key" to Prefs.deviceToken())
        // 1) CP-AUTHZ-SRV 目标端点
        runCatching {
            val r = MiniHttp.get(base + ADMIN_VISIBLE_HOSTS.format(FederationApi.encode(deviceId)), deviceAuth, 10_000)
            if (r.code in 200..299) {
                val data = FederationApi.envelopeData(r.body)
                val hosts = FederationApi.stringList(data.optJSONArray("hosts")
                    ?: data.optJSONArray("visible_hosts")
                    ?: data.optJSONArray("items"))
                AppLog.log("PAIRING", "visible-hosts(admin) 拉取成功 device=$deviceId count=${hosts.size}")
                return VisibleHosts(
                    base, data.optString("bridge_id"), hosts, data.optString("host_backend"), "admin",
                    ledgerUrl = data.optString("ledger_url").trim()
                )
            }
        }
        // 2) REALM-P2：server-info 对设备请求回带 visible_hosts
        return runCatching {
            val r = MiniHttp.get("$base/api/v1/server-info", deviceAuth, 10_000)
            if (r.code !in 200..299) return null
            val data = FederationApi.envelopeData(r.body)
            val hosts = FederationApi.stringList(data.optJSONArray("visible_hosts"))
            AppLog.log("PAIRING", "visible-hosts(server-info) 拉取成功 count=${hosts.size} bearer=${deviceAuth.isNotEmpty()}")
            VisibleHosts(
                base, data.optString("bridge_id"), hosts, data.optString("host_backend"), "server-info",
                ledgerUrl = data.optString("ledger_url").trim()
            )
        }.getOrNull()
    }

    /** 主机选择器门禁：清单内主机才可配。匹配规则（host 大小写不敏感）：
     *  本地档案 URL 的 host + 档案 type 组成 "host:backend" 与清单比对；
     *  清单非空但一个都匹配不上 → 整组回退（老用户降级，不锁空）。 */
    fun selectorProfiles(profiles: List<HostProfile>, visible: VisibleHosts?): SelectorResult {
        if (visible == null || visible.hostBackends.isEmpty()) {
            return SelectorResult(profiles, constrained = false, fellBack = false)
        }
        val allowed = visible.hostBackends.map { it.trim().lowercase() }.toSet()
        fun profileKey(p: HostProfile): String? {
            val host = try { URI(Prefs.serverUrl(p)).host?.lowercase() } catch (_: Exception) { null } ?: return null
            return "$host:${p.type.lowercase()}"
        }
        val filtered = profiles.filter { profileKey(it)?.let { k -> k in allowed } == true }
        if (filtered.isEmpty()) return SelectorResult(profiles, constrained = false, fellBack = true)
        return SelectorResult(filtered, constrained = true, fellBack = false)
    }
}
