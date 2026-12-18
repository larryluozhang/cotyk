package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/** 联邦 P1/P2 客户端：只调桥已有接口，配置、密钥、设备与目录均不在本机另造副本。 */
object FederationApi {
    data class CliConfig(
        val backend: String,
        val values: Map<String, String>,
        val nested: Map<String, String>,
        val restartPending: Boolean
    )

    data class Device(
        val id: String,
        val name: String,
        val role: String,
        val status: String,
        val lastSeenAt: String
    )

    data class Pairing(
        val id: String,
        val secret: String,
        val qrPayload: String,
        val fingerprint: String,
        val expiresInSeconds: Int
    )

    data class Bridge(
        val id: String,
        val hostName: String,
        val endpoint: String,
        val publicKey: String,
        val capabilities: Map<String, String>,
        val online: Boolean,
        val lastSeen: Long
    ) {
        val fingerprint: String get() = publicKeyFingerprint(publicKey)
    }

    data class Directory(val bridges: List<Bridge>)

    private const val PATCH_MODEL = "model"
    /** codex 全量可编辑字段（现状不变，防回归）。 */
    private val FIELDS_CODEX = listOf(PATCH_MODEL, "model_provider", "sandbox_mode", "approval_policy", "model_context_window")
    /** kimi / claude 不展示 codex 专有键（sandbox_mode/approval_policy/model_context_window）。 */
    private val FIELDS_KIMI = listOf(PATCH_MODEL, "model_provider")
    private val FIELDS_CLAUDE = listOf(PATCH_MODEL, "model_provider")

    /** 某后端的可编辑字段（保存白名单）。kimi/claude 只保留 model 与 provider；
     *  claude 的 provider 仅只读展示，不在可编辑集。未知后端回落 codex 全量。 */
    fun editableFieldsFor(backend: String): List<String> = when (backend) {
        "kimi" -> FIELDS_KIMI
        "claude" -> FIELDS_CLAUDE
        else -> FIELDS_CODEX
    }

    /** 某后端需渲染但不允许编辑的字段（如 claude 的 model_provider 只读）。 */
    fun readOnlyFieldsFor(backend: String): List<String> = when (backend) {
        "claude" -> listOf("model_provider")
        else -> emptyList()
    }

    /** 某后端字段表中实际展示（可编辑 + 只读）的键，供 loadCliConfig 从平铺配置取现值。去重防 claude 的
     *  model_provider 既可编辑又只读时重复渲染。 */
    fun visibleFieldsFor(backend: String): List<String> =
        (editableFieldsFor(backend) + readOnlyFieldsFor(backend)).distinct()

    /** codex 可编辑字段全量集合（防回归锚点：B3 不得改动 codex 的写路径）。 */
    fun codexEditableFields(): List<String> = FIELDS_CODEX

    /** 桥 GET /api/v1/models 无鉴权上下文时仍可读的已知 CLI backend 集合 */
    private val knownBackends = setOf("codex", "claude", "kimi")

    /** CLI 已知 provider（各后端官方文档常见项）；与 /models 实际清单取并集，避免桥清单缺项时无项可选。 */
    private val knownProvidersByBackend = mapOf(
        "codex" to listOf("openai"),
        "claude" to listOf("anthropic"),
        "kimi" to listOf("kimi")
    )

    /** 从主机档案解析 CLI backend：命名/route 约定为「host:backend」（mac:codex、x1:claude、x1:kimi）。
     *  取 route 优先（proxy 档案身份键），无 route 用 name；含 `:` 取最后一段，
     *  无 `:` 按档案 type 字段兜底；均不在已知后端内时按 type 兜底再回落 codex。 */
    fun resolveBackend(profile: HostProfile?): String {
        if (profile == null) return "codex"
        val source = profile.route.ifEmpty { profile.name }
        val segment = source.substringAfterLast(':', source)
            .trim()
            .lowercase()
        if (segment in knownBackends) return segment
        return profile.type.takeIf { it in knownBackends } ?: "codex"
    }

    /** model 下拉选项：清单模型原值；当前值不在清单时追加「自定义（当前值）」项，
     *  让既有自定义值可见可保留，不静默吞掉也不冒充合法清单项。
     *  清单为空（拉取失败/后端无清单）时不标 custom，避免把 codex 的当前值当自定义项塞给 kimi。 */
    fun modelOptions(available: List<Api.ModelItem>, current: String): Pair<List<String>, String?> {
        if (available.isEmpty()) return (listOf(current).filter { it.isNotEmpty() }) to null
        val listed = available.map { it.model }.distinct()
        return if (current.isNotEmpty() && current !in listed) {
            (listOf(current) + listed) to current
        } else {
            listed to null
        }
    }

    /** provider 下拉选项：/models 的 provider 字段去重 ∪ 该后端已知 provider；
     *  当前值不在其中时前置保留（与 model 同口径，不静默吞值）。 */
    fun providerOptions(backend: String, available: List<Api.ModelItem>, current: String): List<String> {
        val base = (available.map { it.provider }.filter { it.isNotEmpty() } +
            (knownProvidersByBackend[backend] ?: emptyList())).distinct()
        return if (current.isNotEmpty() && current !in base) listOf(current) + base else base
    }

    /** model 不在可用清单的警告文案。清单为空（拉取失败/后端无清单）时返回 null——
     *  无法证明值越界，不显示「不在可用清单」假警告（由 UI 提示「清单暂不可用」）。 */
    fun modelWarning(available: List<Api.ModelItem>, current: String): String? =
        if (current.isNotEmpty() && available.isNotEmpty() && available.none { it.model == current })
            "该值不在可用清单，保存后 CLI 可能无法识别"
        else null

    /** model 与所选 provider 不匹配的警告；清单无该模型/provider 归属信息时返回 null（不误报）。 */
    fun providerMismatchWarning(available: List<Api.ModelItem>, model: String, provider: String): String? {
        if (model.isEmpty() || provider.isEmpty()) return null
        val owners = available.filter { it.model == model }.map { it.provider }.filter { it.isNotEmpty() }.distinct()
        return if (owners.isNotEmpty() && provider !in owners)
            "模型 $model 不属于 provider $provider（可用：${owners.joinToString("、")}）"
        else null
    }

    internal fun errorMessage(body: String, code: Int): String {
        val msg = try {
            val obj = JSONObject(body)
            obj.optString("msg").ifEmpty { obj.optString("detail") }
        } catch (_: Exception) { "" }
        return if (msg.isEmpty()) "HTTP $code: ${body.take(200)}" else "$msg（HTTP $code）"
    }


    /** CP-SLIM-V2-D：解析 envelope 响应体为 data 对象（成功前提由调用方校验） */
    internal fun envelopeData(body: String): JSONObject {
        val response = try { JSONObject(body) } catch (e: Exception) { return JSONObject() }
        return response.optJSONObject("data") ?: response
    }

    /** JSONArray → List<String>（null/空元素过滤） */
    internal fun stringList(arr: org.json.JSONArray?): List<String> {
        if (arr == null) return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            arr.optString(i).takeIf { it.isNotEmpty() }
        }
    }

    private fun data(code: Int, body: String): JSONObject {
        if (code !in 200..299) throw ApiException(code, errorMessage(body, code))
        val response = try { JSONObject(body) } catch (e: Exception) {
            throw ApiException(code, "服务端返回的不是有效 JSON：${e.message}")
        }
        val businessCode = response.optInt("code", 0)
        if (businessCode != 0) throw ApiException(code, response.optString("msg", "服务端错误 code=$businessCode"))
        return response.optJSONObject("data") ?: JSONObject()
    }

    private fun auth(token: String) = mapOf("Authorization" to "Bearer ${Prefs.sanitizeToken(token)}")

    private fun request(profile: HostProfile, method: String, path: String, payload: JSONObject? = null): JSONObject {
        // direct 档案缺 url 的 fail-fast 转 ApiException：联邦面板按既有错误通道可读展示，不崩
        val base = try {
            Prefs.serverUrl(profile)
        } catch (e: IllegalStateException) {
            throw ApiException(-1, e.message ?: "档案 url 配置缺失")
        }
        val url = base + path
        val response = if (payload == null) {
            MiniHttp.request(method, url, auth(profile.token), null, 10_000)
        } else {
            MiniHttp.request(method, url, auth(profile.token), payload.toString(), 10_000)
        }
        return data(response.code, response.body)
    }

    private fun flatten(obj: JSONObject, prefix: String = "", out: LinkedHashMap<String, String>) {
        for (key in obj.keys()) {
            val value = obj.get(key)
            val path = if (prefix.isEmpty()) key else "$prefix.$key"
            when (value) {
                is JSONObject -> flatten(value, path, out)
                is JSONArray -> out[path] = value.toString()
                else -> out[path] = value.toString()
            }
        }
    }

    private fun readRestartPending(profile: HostProfile): Boolean {
        return try {
            request(profile, "GET", "/api/v1/config").optBoolean("restart_pending", false)
        } catch (e: Exception) {
            // restart_pending 是辅助状态，不应挡住已成功读取的配置。
            AppLog.error("FEDERATION", "读取 restart_pending 失败", e)
            false
        }
    }

    fun loadCliConfig(profile: HostProfile, backend: String): CliConfig {
        val data = request(profile, "GET", "/api/v1/cli-config?backend=${encode(backend)}")
        val config = data.optJSONObject("config") ?: JSONObject()
        val flat = LinkedHashMap<String, String>()
        flatten(config, out = flat)
        val visible = visibleFieldsFor(backend)
        val editable = visible.associateWith { key -> flat[key].orEmpty() }
        return CliConfig(
            backend = data.optString("backend", backend),
            values = editable,
            nested = flat.filterKeys { it !in visible },
            restartPending = readRestartPending(profile)
        )
    }

    /** 白名单 PATCH 后重新 GET，展示服务端的脱敏配置，不用本地输入冒充回显。
     *  白名单按后端分派：codex 全量；kimi/claude 越界（沙箱/审批/上下文窗口）本地直接拒绝、不发请求。 */
    fun saveCliConfig(profile: HostProfile, backend: String, updates: Map<String, String>): CliConfig {
        require(updates.isNotEmpty()) { "没有要保存的更改" }
        val editable = editableFieldsFor(backend)
        require(updates.keys.all { it in editable }) { "存在非白名单配置字段（该后端不支持：${updates.keys.filter { it !in editable }.joinToString("、")}）" }
        val payload = JSONObject()
        for ((key, value) in updates) {
            payload.put(key, if (key == "model_context_window") value.toIntOrNull()
                ?: throw IllegalArgumentException("上下文窗口必须是整数") else value)
        }
        request(profile, "PATCH", "/api/v1/cli-config?backend=${encode(backend)}", payload)
        return loadCliConfig(profile, backend)
    }

    /** 密钥只写入；返回值只有 configured，绝不将明文放进界面状态或日志。 */
    fun putSecret(profile: HostProfile, backend: String, key: String, value: String): Boolean {
        val response = request(
            profile, "PUT", "/api/v1/cli-config/secrets/${encode(key)}", JSONObject().put("value", value)
        )
        return response.optBoolean("configured", false)
    }

    fun listDevices(profile: HostProfile): List<Device> {
        val items = request(profile, "GET", "/api/v1/devices").optJSONArray("items") ?: JSONArray()
        return (0 until items.length()).mapNotNull { i ->
            val item = items.optJSONObject(i) ?: return@mapNotNull null
            Device(
                id = item.optString("device_id", item.optString("id")),
                name = item.optString("name", "未命名设备"),
                role = item.optString("role", "viewer"),
                status = item.optString("status", "unknown"),
                lastSeenAt = item.optString("last_seen_at")
            )
        }.filter { it.id.isNotEmpty() }
    }

    fun startPairing(profile: HostProfile): Pairing {
        val data = request(profile, "POST", "/api/v1/pairing/start", JSONObject())
        val pairing = Pairing(
            id = data.optString("pairing_id"),
            secret = data.optString("secret"),
            fingerprint = data.optString("bridge_pubkey_fingerprint"),
            qrPayload = data.optString("qr_payload"),
            expiresInSeconds = data.optInt("expires_in", 300)
        )
        require(pairing.id.isNotEmpty() && pairing.secret.isNotEmpty() && pairing.qrPayload.isNotEmpty()) {
            "配对响应缺少 pairing_id、secret 或 qr_payload"
        }
        return pairing
    }

    fun revokeDevice(profile: HostProfile, deviceId: String): List<Device> {
        request(profile, "POST", "/api/v1/devices/${encode(deviceId)}/revoke", JSONObject())
        return listDevices(profile)
    }

    fun listBridges(registryUrl: String, realm: String, token: String = ""): Directory {
        require(realm.isNotBlank()) { "Realm 不能为空" }
        val url = "${registryUrl.trim().trimEnd('/')}/api/v1/realms/${encode(realm)}/bridges"
        val headers = if (token.isBlank()) emptyMap() else auth(token)
        val response = MiniHttp.get(url, headers, 10_000)
        if (response.code !in 200..299) throw ApiException(response.code, errorMessage(response.body, response.code))
        val root = try { JSONObject(response.body) } catch (e: Exception) {
            throw ApiException(response.code, "目录返回的不是有效 JSON：${e.message}")
        }
        val items = root.optJSONArray("bridges") ?: JSONArray()
        return Directory((0 until items.length()).mapNotNull { i ->
            val item = items.optJSONObject(i) ?: return@mapNotNull null
            val endpoint = item.optString("endpoint").trim().trimEnd('/')
            if (endpoint.isEmpty()) return@mapNotNull null
            val capabilities = LinkedHashMap<String, String>()
            item.optJSONObject("capabilities")?.let { flatten(it, out = capabilities) }
            Bridge(
                id = item.optString("bridge_id"),
                hostName = item.optString("host_name").ifEmpty { endpoint },
                endpoint = endpoint,
                publicKey = item.optString("public_key"),
                capabilities = capabilities,
                online = item.optString("status").equals("online", ignoreCase = true),
                lastSeen = item.optLong("last_seen", 0)
            )
        })
    }

    /** 注册表 public_key 为 hex；配对接口为 base64，二者统一以 SHA-256 原始公钥指纹比对。 */
    fun publicKeyFingerprint(publicKey: String): String {
        val key = publicKey.trim()
        if (key.isEmpty()) return "注册表未提供公钥"
        val bytes = try {
            when {
                key.matches(Regex("[0-9a-fA-F]{64,66}")) && key.length % 2 == 0 ->
                    key.chunked(2).map { it.toInt(16).toByte() }.toByteArray()
                else -> java.util.Base64.getDecoder().decode(key)
            }
        } catch (_: IllegalArgumentException) {
            return key
        }
        val hash = MessageDigest.getInstance("SHA-256").digest(bytes)
        return "sha256:" + hash.joinToString("") { "%02x".format(it) }
    }

    fun findConfiguredProfile(bridge: Bridge, profiles: List<HostProfile>): HostProfile? {
        val uri = try { URI(bridge.endpoint) } catch (_: Exception) { null }
        return profiles.firstOrNull { it.url.trim().trimEnd('/') == bridge.endpoint }
            ?: profiles.firstOrNull {
                // direct 缺 url 的 fail-fast 与非法 URL 同口径：视为不匹配
                val profileUri = try { URI(Prefs.serverUrl(it)) } catch (_: Exception) { null }
                uri != null && profileUri != null && uri.scheme == profileUri.scheme &&
                    uri.host == profileUri.host && uri.port == profileUri.port
            }
    }

    private val displayTime = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss").withZone(ZoneId.of("Asia/Shanghai"))

    /** 服务端的 Z 时间戳先转 Instant，再以北京时间显示。 */
    fun displayTimestamp(value: String): String {
        if (value.isBlank()) return "暂无记录"
        return try {
            displayTime.format(Instant.parse(value))
        } catch (_: Exception) {
            try {
                displayTime.format(java.time.OffsetDateTime.parse(value).toInstant())
            } catch (_: Exception) { value }
        }
    }

    fun displayEpoch(seconds: Long): String =
        if (seconds <= 0) "暂无记录" else displayTime.format(Instant.ofEpochSecond(seconds))

    internal fun encode(value: String): String = URLEncoder.encode(value, StandardCharsets.UTF_8).replace("+", "%20")
}
