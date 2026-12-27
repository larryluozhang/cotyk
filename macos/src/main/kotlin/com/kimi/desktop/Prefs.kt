package com.kimi.desktop

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.nio.file.attribute.PosixFilePermissions
import java.util.Properties
import java.util.UUID

data class HostProfile(
    val id: String,
    val name: String,
    val url: String,
    val token: String,
    // B3 配置中心扩展字段：旧配置 JSON 无这些 key，读旧兼容（默认值），写新时一并落盘
    val type: String = "kimi", // claude / codex / kimi / official
    val defaultModel: String = "", // 空 = 跟随 CLI 默认
    val defaultPermission: String = "", // manual / yolo / auto；空 = 未设置
    /** P1c manifest 新契约：非空 = 经账本 bridge-proxy/{route} 访问的代理档案
     *  （服务端不再下发桥 token，桥凭证由服务端持有转发）；空 = 直连档案（旧契约） */
    val route: String = ""
)

/** 软删除档案（配对档案双胞胎治理）：被同身份新档案顶替的旧档案移入 retired_profiles
 *  备份区——UI 不显示、可恢复（restoreRetiredProfile）、仅显式 purge 才真删。 */
data class RetiredProfile(val profile: HostProfile, val retiredAtMs: Long)

/** 配置持久化：java.util.Properties -> ~/.cotyk/config.properties（旧目录 ~/.kimi-mobile 首次启动迁移） */
object Prefs {
    private const val KEY_PROFILES = "host_profiles"
    private const val KEY_RETIRED = "retired_profiles"
    private const val KEY_ACTIVE = "active_profile_id"
    private const val KEY_MODEL = "model"

    /** 仅作全新安装初始默认档案的写入值（见 ensureSeeded）；运行时不再作空 url 兜底——
     *  空 url 语义由 serverUrl() 按档案模式裁决（proxy 构造 / direct fail-fast）。 */
    const val DEFAULT_SERVER = "http://127.0.0.1:58627"
    const val DEFAULT_HOST_NAME = "我的服务器"
    const val DEFAULT_MODEL = "kimi-code/k3"
    const val DEFAULT_WORKSPACE_ROOT = "/tmp/kimi-workspace"

    // 1.0.0 COTYK：数据目录更名，旧目录 ~/.kimi-mobile 首次启动自动迁移
    private val dir = File(System.getProperty("user.home"), ".cotyk").apply {
        if (!exists()) {
            val old = File(System.getProperty("user.home"), ".kimi-mobile")
            if (old.exists()) old.renameTo(this)
        }
    }
    private val file = File(dir, "config.properties")

    // 进程内写锁（配对/设置/manifest 三路共用）：所有 config.properties 读写经此互斥；
    // 档案写操作（upsert/save/retire/restore）持锁包住「读-改-写」全过程，
    // 并发双配对串行化——双胞胎档案无产生窗口。
    private val ioLock = Any()

    /** 多步档案写事务（配对/manifest 批量落盘）：整个块持写锁——块内 upsert/retire/restore
     *  的「读-改-写」与其他写线程互斥，并发双配对不产双胞胎（锁可重入，块内调 Prefs 写安全）。 */
    fun <T> withProfilesLock(block: () -> T): T = synchronized(ioLock) { block() }

    private fun load(): Properties {
        synchronized(ioLock) {
            val p = Properties()
            if (file.isFile) file.inputStream().use { p.load(it) }
            return p
        }
    }

    private fun save(p: Properties) {
        synchronized(ioLock) {
            dir.mkdirs()
            // 原子写：先写同目录临时文件再 rename——崩溃/并发不产生半写文件
            val tmp = File(dir, "config.properties.tmp")
            tmp.outputStream().use { p.store(it, "COTYK desktop") }
            restrictToOwner(tmp)
            try {
                Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            } catch (_: Exception) {
                Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.REPLACE_EXISTING)
            }
            restrictToOwner(file)
        }
    }

    /** 含凭据兜底的落盘文件权限 0600（非 POSIX 文件系统如 Windows 静默跳过） */
    private fun restrictToOwner(f: File) {
        try {
            Files.setPosixFilePermissions(f.toPath(), PosixFilePermissions.fromString("rw-------"))
        } catch (_: Exception) { }
    }

    // ---- 凭据写入不变量（2026-11-30 设计评审收口） ----
    //
    // 所有凭据字段（device_token / inbox token / 桥 token / registry token / 未来新增）
    // 写入必须走 [putCredential] 守卫：
    // - value 空白且现值非空 → 拒绝写入（保留现值）+ AppLog 告警 + [onCredentialGuardReject]
    //   事件（AppState 挂一次性设置页横幅）；空→空视为无操作（不算拒绝）。
    // - 刷新/配对/manifest 等批量路径 merge-not-replace：local-owned 字段（device_token、
    //   inbox/bridge token、档案别名、UI 偏好）只增不删——对端没下发≠要清空本地。
    // 显式清除（用户解绑/吊销）走各自专用路径（clearDevice/setProfileToken 空值分支），
    // 不经过守卫，语义清晰可审计。

    /** 凭据守卫拒绝事件（account, 来源说明）；AppState 订阅出一次性设置页横幅。 */
    @Volatile
    var onCredentialGuardReject: ((account: String, source: String) -> Unit)? = null

    /** Keychain 迁移失败告警事件（account, 来源说明）：迁移失败绝不静默当成功——
     *  AppState 订阅出设置页横幅（UI 可见）；同时保留 Properties 兜底并留 .bak 副本。 */
    @Volatile
    var onKeychainMigrationFailure: ((account: String, source: String) -> Unit)? = null

    /** 凭据写入守卫。value 先经 [sanitizeToken] 清洗；返回 true = 允许写入，false = 拒绝（现值保留）。 */
    fun putCredential(account: String, value: String, currentValue: () -> String, source: String): Boolean {
        val clean = sanitizeToken(value)
        if (clean.isNotEmpty()) return true
        if (sanitizeToken(currentValue()).isEmpty()) return true // 空→空：无操作，放行
        AppLog.log("CRED_GUARD", "拒绝空值覆盖凭据 account=$account source=$source（现值保留）")
        runCatching { onCredentialGuardReject?.invoke(account, source) }
        return false
    }

    /** 当前生效的账本写 token（Keychain 优先，回退 Properties 兜底）——守卫比较基准 */
    private fun currentLedgerToken(): String {
        Keychain.get(Keychain.ACCOUNT_LEDGER_TOKEN)?.let { return sanitizeToken(it) }
        return sanitizeToken(load().getProperty("prefs_inbox_token", ""))
    }

    /** 当前生效的 registry token——守卫比较基准 */
    private fun currentRegistryToken(): String {
        Keychain.get(Keychain.ACCOUNT_REGISTRY_TOKEN)?.let { return sanitizeToken(it) }
        return sanitizeToken(load().getProperty(PREFS_REGISTRY_TOKEN, ""))
    }

    /** 当前生效的设备 token——守卫比较基准 */
    private fun currentDeviceToken(): String {
        Keychain.get(Keychain.ACCOUNT_DEVICE_TOKEN)?.let { return sanitizeToken(it) }
        return sanitizeToken(load().getProperty(PREFS_DEVICE_TOKEN, ""))
    }

    /**
     * 凭据落 Keychain 并清 Properties 兜底（读路径迁移与写路径共用）。
     * 事务化：Keychain.setVerified（写入+读回比对一致）才删 Properties 明文；
     * 任一步失败（锁屏/无头 Keychain 不可写、写假成功读回不符）→ 旧值原样保留，
     * 功能不中断（调用方继续用旧值），AppLog 告警。
     */
    private fun migrateToKeychain(p: Properties, key: String, account: String, value: String): Boolean {
        if (Keychain.setVerified(account, value)) {
            p.remove(key)
            return true
        }
        // 迁移失败绝不静默当成功：告警（UI 可见）+ 原文件 .bak 副本留底
        AppLog.log("CRED_GUARD", "Keychain 迁移失败（写入或读回校验未过）account=$account，保留 Properties 兜底并留 .bak 副本")
        backupCredentialFile(key)
        runCatching { onKeychainMigrationFailure?.invoke(account, "Keychain 迁移") }
        return false
    }

    /** 迁移失败留底：config.properties 当前内容整份复制为 config.properties.bak（0600）。
     *  留底失败仅日志，不影响主流程（兜底值仍保留在原文件中，功能不中断）。 */
    private fun backupCredentialFile(key: String) {
        try {
            val bak = File(dir, "config.properties.bak")
            if (file.isFile) {
                Files.copy(file.toPath(), bak.toPath(), StandardCopyOption.REPLACE_EXISTING)
                restrictToOwner(bak)
            } else {
                bak.writeText("# 迁移失败留底（$key，无原文件可复制）\n", StandardCharsets.UTF_8)
                restrictToOwner(bak)
            }
        } catch (e: Exception) {
            AppLog.log("CRED_GUARD", "Keychain 迁移留底 .bak 写入失败（不影响兜底值保留）：${e.message}")
        }
    }

    private fun ensureSeeded() {
        val p = load()
        if (p.containsKey(KEY_PROFILES)) return
        val arr = JSONArray()
        arr.put(
            JSONObject()
                .put("id", UUID.randomUUID().toString())
                .put("name", DEFAULT_HOST_NAME)
                .put("url", DEFAULT_SERVER)
                .put("token", "")
        )
        p.setProperty(KEY_PROFILES, arr.toString())
        save(p)
    }

    /** 迁移提示探测：配置里仍存在 "Native kimi-code" 档案（清理前调用，见 removeLegacyNativeProfiles） */
    fun hasLegacyNativeProfile(): Boolean = rawProfiles().any { isNativeLegacyProfile(it) }

    private fun isNativeLegacyProfile(p: HostProfile): Boolean =
        (p.type == "native" || p.name.trim().equals("Native kimi-code", ignoreCase = true)) &&
            p.url.trim().trimEnd('/').endsWith(":58627")

    /** 升级自动清理（每进程一次）：老版本可能种过指向本机 :58627 的 "Native kimi-code"
     *  档案；桥归一后本机会话统一走 9102 桥档案出，该档案删除并把当前主机归一。
     *  返回 true 表示本轮发生过清理（用于一次性迁移提示）。 */
    fun removeLegacyNativeProfiles(): Boolean {
        synchronized(ioLock) {
            val list = rawProfiles()
            val legacy = list.filter { isNativeLegacyProfile(it) }
            if (legacy.isEmpty()) return false
            saveProfilesLocked(list - legacy.toSet())
            val p = load()
            if (legacy.any { it.id == p.getProperty(KEY_ACTIVE) }) {
                p.remove(KEY_ACTIVE)
                save(p)
            }
            return true
        }
    }

    fun profiles(): List<HostProfile> {
        ensureSeeded()
        return rawProfiles().filterNot { isNativeLegacyProfile(it) }
    }

    private fun rawProfiles(): List<HostProfile> {
        val raw = load().getProperty(KEY_PROFILES, "[]")
        val arr = try { JSONArray(raw) } catch (e: Exception) { JSONArray() }
        val out = ArrayList<HostProfile>()
        val migratedIds = HashSet<String>()
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            val id = o.optString("id")
            // P1c：档案 token 不再落 config.properties——读出旧明文即迁移 Keychain 并从 JSON 抹除
            // （读回校验通过才抹除：Keychain 写假成功时保留明文兜底，避免全主机 401）
            var token = o.optString("token")
            if (token.isNotEmpty() && Keychain.setVerified(Keychain.accountForProfile(id), token)) {
                o.remove("token")
                migratedIds.add(id)
            } else if (token.isEmpty()) {
                token = Keychain.get(Keychain.accountForProfile(id)) ?: ""
            }
            out.add(
                HostProfile(
                    id = id,
                    name = o.optString("name"),
                    url = o.optString("url"),
                    token = token,
                    type = o.optString("type").ifEmpty { "kimi" },
                    defaultModel = o.optString("default_model"),
                    defaultPermission = o.optString("default_permission"),
                    route = o.optString("route")
                )
            )
        }
        if (migratedIds.isNotEmpty()) {
            synchronized(ioLock) {
                // merge-on-write：迁移落盘前重读最新列表，只抹除本次迁走的 token 字段——
                // 读-改-写跨越整个解析过程，若直接回写旧快照会覆盖并发配对刚写入的档案
                val p = load()
                val latest = try { JSONArray(p.getProperty(KEY_PROFILES, "[]")) } catch (_: Exception) { JSONArray() }
                var changed = false
                for (i in 0 until latest.length()) {
                    val o = latest.optJSONObject(i) ?: continue
                    val id = o.optString("id")
                    if (o.has("token") && migratedIds.contains(id)) {
                        o.remove("token")
                        changed = true
                    }
                }
                if (changed) {
                    p.setProperty(KEY_PROFILES, latest.toString())
                    save(p)
                }
            }
        }
        return out
    }

    fun activeProfile(): HostProfile? {
        val list = profiles()
        if (list.isEmpty()) return null
        val activeId = load().getProperty(KEY_ACTIVE)
        return list.firstOrNull { it.id == activeId } ?: list.first()
    }

    fun setActiveProfile(id: String) {
        val p = load()
        p.setProperty(KEY_ACTIVE, id)
        save(p)
    }

    /** 配对落盘（PairingEnrollment）与新会话默认值编辑（设置页）共用：按 id 有则更新无则追加 */
    fun upsertProfile(profile: HostProfile) {
        synchronized(ioLock) {
            val list = profiles().toMutableList()
            val idx = list.indexOfFirst { it.id == profile.id }
            if (idx >= 0) list[idx] = profile else list.add(profile)
            saveProfilesLocked(list)
        }
        if (activeProfile()?.id == null) setActiveProfile(profile.id)
    }

    fun saveProfiles(list: List<HostProfile>) {
        synchronized(ioLock) {
            saveProfilesLocked(list)
        }
    }

    private fun saveProfilesLocked(list: List<HostProfile>) {
        val arr = JSONArray()
        for (pr in list) {
            val o = JSONObject()
                .put("id", pr.id)
                .put("name", pr.name)
                .put("url", pr.url)
                .put("type", pr.type)
                .put("default_model", pr.defaultModel)
                .put("default_permission", pr.defaultPermission)
            if (pr.route.isNotEmpty()) o.put("route", pr.route)
            // P1c：token 只进 Keychain，不落 config.properties；Keychain 不可用（非 mac）
            // 时保留旧明文行为，保证 Windows 端不丢 token
            // merge-not-replace：token 为空的档案重写（配对/manifest 刷新批量 upsert 是常态）
            // 绝不清除既有桥 token——空≠吊销，显式清除走 setProfileToken(id, "")。
            val existingToken = Keychain.get(Keychain.accountForProfile(pr.id)) ?: ""
            if (pr.token.isNotEmpty()) {
                if (Keychain.setVerified(Keychain.accountForProfile(pr.id), sanitizeToken(pr.token))) {
                    // 已入 Keychain，JSON 不写 token
                } else {
                    // Keychain 写假成功/不可用：读回校验未过 → 明文兜底保留，功能不中断
                    AppLog.log("CRED_GUARD", "桥 token 落 Keychain 失败 profile=${pr.id}，JSON 明文兜底")
                    o.put("token", sanitizeToken(pr.token))
                }
            } else if (existingToken.isNotEmpty()) {
                // 重写未携带 token：沿用 Keychain 既有值（上方已判定非空，读回即生效），JSON 不落明文
            } else {
                // 从未有 token：维持空（不写空串进 Keychain）
            }
            arr.put(o)
        }
        // 单事务读-改-写（调用方持 ioLock）：并发配对/设置/manifest 写入串行化
        val p = load()
        p.setProperty(KEY_PROFILES, arr.toString())
        save(p)
    }

    /** 档案 token 更新（设置页/配对外的少量写路径）：只动 Keychain，不重写档案 JSON。 */
    fun setProfileToken(profileId: String, token: String) {
        if (token.isEmpty()) {
            // 显式清除（用户吊销/重置）：唯一允许删桥 token 的路径
            Keychain.delete(Keychain.accountForProfile(profileId))
            return
        }
        if (!Keychain.setVerified(Keychain.accountForProfile(profileId), sanitizeToken(token))) {
            // 非 mac 回退：写回档案 JSON 明文（旧行为）
            AppLog.log("CRED_GUARD", "桥 token 落 Keychain 失败 profile=$profileId，JSON 明文兜底")
            synchronized(ioLock) {
                val list = profiles().map {
                    if (it.id == profileId) it.copy(token = sanitizeToken(token)) else it
                }
                saveProfilesLocked(list)
            }
        }
    }

    // ---- 配对档案身份键正典化（②双胞胎治理，2026-11-30 设计评审） ----
    //
    // 历史 urlHost 只取 host 剥离端口——同 IP 的 9100/9101/9102 三桥在 upsert 匹配时
    // 互相误判同一台（双胞胎与错配根源）。正典身份键：
    // - direct 档案 = 规范化 host:port（host 小写、去尾斜杠；默认端口 http:80/https:443
    //   省略，非默认端口必须保留——端口是桥身份的一部分）
    // - proxy 档案 = route（M4 契约）
    // upsert/收敛匹配一律走 identityKeyOf，不再各自解析 URL。

    /** URL → 规范化 host:port（端口规则见上）；无法解析或无 host 返回 ""（空键不参与匹配）。 */
    fun urlAuthority(url: String): String {
        val u = try { java.net.URI(url.trim().trimEnd('/')) } catch (_: Exception) { return "" }
        val host = u.host?.lowercase() ?: return ""
        val port = u.port
        val scheme = u.scheme?.lowercase() ?: ""
        return if (port == -1 || (port == 80 && scheme == "http") || (port == 443 && scheme == "https")) {
            host
        } else {
            "$host:$port"
        }
    }

    /** 档案身份键：proxy 档案 = "route:<route>"；direct 档案 = "url:<host:port>"；
     *  无任何身份成分（无 route 且无 url）返回 null（不参与 upsert/收敛匹配）。 */
    fun identityKeyOf(p: HostProfile): String? {
        if (p.route.isNotEmpty()) return "route:${p.route}"
        val a = urlAuthority(p.url)
        return if (a.isEmpty()) null else "url:$a"
    }

    /** 在档案列表中按正典身份键查找；identityKey 为 null 恒不命中。 */
    fun findByIdentityKey(profiles: List<HostProfile>, identityKey: String?): HostProfile? =
        if (identityKey == null) null else profiles.firstOrNull { identityKeyOf(it) == identityKey }

    // ---- retired_profiles 软删除备份区（可撤销；UI 不显示） ----

    /** 同主机桥身份：URL 的 host:port + 类型（同名不同 identity 判定用——
     *  两台同名设备 URL/类型不同即不同 identity，不自动清理）。 */
    fun hostIdentityOf(p: HostProfile): String {
        val a = urlAuthority(p.url)
        return if (a.isEmpty()) "" else "$a:${p.type.lowercase()}"
    }

    /** 软删除：档案移入 retired_profiles 备份区（从 host_profiles 移除，可恢复）。
     *  档案 id 的 Keychain token 不动——恢复即完整复原。返回 false = 档案不存在。 */
    fun retireProfile(profileId: String, reason: String): Boolean {
        synchronized(ioLock) {
            val list = profiles()
            val target = list.firstOrNull { it.id == profileId } ?: return false
            saveProfilesLocked(list.filterNot { it.id == profileId })
            val p = load()
            val arr = try { JSONArray(p.getProperty(KEY_RETIRED, "[]")) } catch (_: Exception) { JSONArray() }
            arr.put(
                JSONObject()
                    .put("id", target.id)
                    .put("name", target.name)
                    .put("url", target.url)
                    .put("type", target.type)
                    .put("default_model", target.defaultModel)
                    .put("default_permission", target.defaultPermission)
                    .put("route", target.route)
                    .put("retired_at", System.currentTimeMillis())
                    .put("retired_reason", reason)
            )
            p.setProperty(KEY_RETIRED, arr.toString())
            if (p.getProperty(KEY_ACTIVE) == profileId) p.remove(KEY_ACTIVE)
            save(p)
            AppLog.log("PROFILE", "档案软删除 id=${target.id} name=${target.name} reason=$reason（已入 retired_profiles 备份区）")
            return true
        }
    }

    /** retired 备份区快照（含已软删除档案与软删除时间；UI 不显示，恢复/排查入口用）。 */
    fun retiredProfiles(): List<RetiredProfile> {
        val arr = try { JSONArray(load().getProperty(KEY_RETIRED, "[]")) } catch (_: Exception) { JSONArray() }
        val out = ArrayList<RetiredProfile>()
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            out.add(
                RetiredProfile(
                    profile = HostProfile(
                        id = o.optString("id"),
                        name = o.optString("name"),
                        url = o.optString("url"),
                        token = "",
                        type = o.optString("type").ifEmpty { "kimi" },
                        defaultModel = o.optString("default_model"),
                        defaultPermission = o.optString("default_permission"),
                        route = o.optString("route")
                    ),
                    retiredAtMs = o.optLong("retired_at", 0L)
                )
            )
        }
        return out
    }

    /** 撤销软删除：档案从 retired_profiles 移回 host_profiles（同 id 已在活动列表则只清备份区）。
     *  恢复 direct 档案时顶替它的同 identity proxy 档案再退役——收敛是软删除对（可整对撤销），
     *  不允许恢复后直连/代理双胞胎并存。 */
    fun restoreRetiredProfile(profileId: String): Boolean {
        synchronized(ioLock) {
            val p = load()
            val arr = try { JSONArray(p.getProperty(KEY_RETIRED, "[]")) } catch (_: Exception) { JSONArray() }
            var found: HostProfile? = null
            val kept = JSONArray()
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                if (o.optString("id") == profileId && found == null) {
                    found = HostProfile(
                        id = o.optString("id"),
                        name = o.optString("name"),
                        url = o.optString("url"),
                        token = "",
                        type = o.optString("type").ifEmpty { "kimi" },
                        defaultModel = o.optString("default_model"),
                        defaultPermission = o.optString("default_permission"),
                        route = o.optString("route")
                    )
                } else {
                    kept.put(o)
                }
            }
            val target = found ?: return false
            p.setProperty(KEY_RETIRED, kept.toString())
            save(p)
            if (profiles().none { it.id == profileId }) {
                upsertProfile(target)
                // 恢复 direct 时，同 identity 的 proxy 顶替者再退役（恢复 = 撤销那次收敛）
                if (target.route.isEmpty()) {
                    val host = urlAuthority(target.url).substringBefore(':')
                    val identity = "$host:${target.type.lowercase()}"
                    for (p in profiles()) {
                        if (p.route.isNotEmpty() && proxyIdentityOf(p) == identity) {
                            retireProfile(p.id, "superseded-by-restore:${target.id}")
                        }
                    }
                }
            }
            AppLog.log("PROFILE", "档案恢复 id=${target.id} name=${target.name}（retired_profiles → host_profiles）")
            return true
        }
    }

    /** proxy 档案 route（host-backend 约定）→ "host:backend" identity；无法解析返回 null。 */
    private fun proxyIdentityOf(p: HostProfile): String? {
        if (p.route.isEmpty() || !p.route.contains('-')) return null
        return "${p.route.substringBefore('-').lowercase()}:${p.route.substringAfter('-').lowercase()}"
    }

    /** 清空 retired 备份区（显式 purge；仅设置页确认后调用，正常收敛永不真删）。 */
    fun purgeRetiredProfiles() {
        synchronized(ioLock) {
            val p = load()
            p.remove(KEY_RETIRED)
            save(p)
        }
    }

    /**
     * 档案基址（模式感知，不再静默回落 127.0.0.1）：
     * - proxy 档案（route 非空，M4 契约 url 为空是设计常态）→ 账本 bridge-proxy 基址，
     *   经唯一规范构造函数 LedgerProxy.bridgeProxyUrl 生成；账本基址取 inboxUrl（设置值/主机推导）；
     * - direct 档案空 url → fail-fast 抛带档案名的诊断异常（配置缺失与显式本地默认必须可分：
     *   静默回落 127.0.0.1 曾致全主机 Connection refused 六连、门控永卡无诊断）。
     *   消费方（E2e/Main/Gate/各调用点）捕获后给可读提示。
     * DEFAULT_SERVER 仅用于全新安装初始默认档案（ensureSeeded 写入点），不再作运行时兜底。
     */
    fun serverUrl(profile: HostProfile): String {
        val url = profile.url.trim().trimEnd('/')
        if (url.isNotEmpty()) return url
        if (LedgerProxy.isProxyProfile(profile)) {
            val base = inboxUrl()
            if (base.isEmpty()) {
                // 代理基址不可推导（账本地址未配置且无法从档案推导）：fail-fast 可读诊断，
                // 绝不回落 127.0.0.1 直连本机原生服务（曾致门控卡死）
                throw IllegalStateException("档案 '${profile.name}' 为代理档案但账本地址未配置，无法构造 bridge-proxy 基址")
            }
            return LedgerProxy.bridgeProxyUrl(base, profile.route)
        }
        throw IllegalStateException("档案 '${profile.name}' 缺少 url（direct 模式）")
    }

    /** Token 清洗：去掉所有空白字符（含 \n \r \t 空格）。
     *  trim() 只去首尾，从卡片/终端复制常把换行带进 token 中段，
     *  会导致请求头非法（Unexpected char 0x0a in Authorization value）。 */
    fun sanitizeToken(s: String): String = s.filter { !it.isWhitespace() }

    fun token(profile: HostProfile): String = sanitizeToken(profile.token)

    /** 活动档案基址；无档案（理论不可达，ensureSeeded 必留一条）按 direct 空 url 同口径 fail-fast。 */
    fun serverUrl(): String =
        activeProfile()?.let(::serverUrl)
            ?: throw IllegalStateException("档案 '' 缺少 url（direct 模式）")

    fun token(): String = activeProfile()?.let(::token) ?: ""

    fun model(): String {
        val m = load().getProperty(KEY_MODEL, DEFAULT_MODEL)?.trim()
        return if (m.isNullOrEmpty()) DEFAULT_MODEL else m
    }

    fun setModel(model: String) {
        val p = load()
        p.setProperty(KEY_MODEL, model.trim())
        save(p)
    }

    // ---- 新会话目标（显式选择的主机/工作区；空=从未选择，回退当前主机 + 其首个工作区） ----
    private const val KEY_NEW_TARGET_PROFILE = "new_target_profile_id"
    private const val KEY_NEW_TARGET_WORKSPACE = "new_target_workspace_id"

    fun newTargetProfileId(): String? = load().getProperty(KEY_NEW_TARGET_PROFILE)

    fun newTargetWorkspaceId(): String? = load().getProperty(KEY_NEW_TARGET_WORKSPACE)

    fun setNewTarget(profileId: String, workspaceId: String) {
        val p = load()
        p.setProperty(KEY_NEW_TARGET_PROFILE, profileId)
        p.setProperty(KEY_NEW_TARGET_WORKSPACE, workspaceId)
        save(p)
    }

    // ---- 联邦桥目录（P2 纯目录服务；目录 token 不写入主机档案） ----
    private const val PREFS_REGISTRY_URL = "prefs_registry_url"
    private const val PREFS_REGISTRY_REALM = "prefs_registry_realm"
    private const val PREFS_REGISTRY_TOKEN = "prefs_registry_token"

    fun registryUrl(): String = load().getProperty(PREFS_REGISTRY_URL, Api.DEFAULT_REGISTRY_URL)
        ?.trim().takeUnless { it.isNullOrEmpty() } ?: Api.DEFAULT_REGISTRY_URL

    fun registryRealm(): String = load().getProperty(PREFS_REGISTRY_REALM, "default")?.trim()
        .takeUnless { it.isNullOrEmpty() } ?: "default"

    fun registryToken(): String {
        // Properties 兜底值优先于 Keychain：写路径在 Keychain 不可写时把最新值落 Properties
        // （见 setRegistryConfig），若读路径 Keychain 优先会用旧值盖掉新值（回归实测）。
        // 读到兜底值即尝试回迁 Keychain（读回校验通过才抹除明文）。
        val fallback = sanitizeToken(load().getProperty(PREFS_REGISTRY_TOKEN, ""))
        if (fallback.isNotEmpty()) {
            val p = load()
            if (migrateToKeychain(p, PREFS_REGISTRY_TOKEN, Keychain.ACCOUNT_REGISTRY_TOKEN, fallback)) {
                save(p)
            }
            return fallback
        }
        return sanitizeToken(Keychain.get(Keychain.ACCOUNT_REGISTRY_TOKEN) ?: "")
    }

    /** FIX-AUTH-2：账本写操作令牌（用户设置页或手工配置填 prefs_inbox_token；缺省空串由调用方回退） */
    fun ledgerToken(): String {
        val fallback = sanitizeToken(load().getProperty("prefs_inbox_token", ""))
        if (fallback.isNotEmpty()) {
            val p = load()
            if (migrateToKeychain(p, "prefs_inbox_token", Keychain.ACCOUNT_LEDGER_TOKEN, fallback)) {
                save(p)
            }
            return fallback
        }
        return sanitizeToken(Keychain.get(Keychain.ACCOUNT_LEDGER_TOKEN) ?: "")
    }

    fun setRegistryConfig(url: String, realm: String, token: String) {
        val p = load()
        p.setProperty(PREFS_REGISTRY_URL, url.trim().trimEnd('/'))
        p.setProperty(PREFS_REGISTRY_REALM, realm.trim())
        // 凭据守卫：空 token 不覆盖既有值（桥目录刷新传空是常态——服务端未启用鉴权时留空）
        if (putCredential(Keychain.ACCOUNT_REGISTRY_TOKEN, token, ::currentRegistryToken, "setRegistryConfig")) {
            val clean = sanitizeToken(token)
            if (clean.isNotEmpty()) {
                if (Keychain.setVerified(Keychain.ACCOUNT_REGISTRY_TOKEN, clean)) {
                    p.remove(PREFS_REGISTRY_TOKEN)
                } else {
                    p.setProperty(PREFS_REGISTRY_TOKEN, clean)
                }
            }
        }
        save(p)
    }

    /** 设置页「账本写操作 Token」保存路径（对齐安卓）：只写凭据、不动 URL/realm。
     *  复用凭据守卫：空白不覆盖既有值；Keychain.setVerified 读回校验通过才删 Properties 明文，
     *  失败保留 Properties 兜底，功能不中断。写操作每次请求现读 registryToken()，保存即时生效。 */
    fun setRegistryToken(token: String) {
        val p = load()
        if (putCredential(Keychain.ACCOUNT_REGISTRY_TOKEN, token, ::currentRegistryToken, "setRegistryToken")) {
            val clean = sanitizeToken(token)
            if (clean.isNotEmpty()) {
                if (Keychain.setVerified(Keychain.ACCOUNT_REGISTRY_TOKEN, clean)) {
                    p.remove(PREFS_REGISTRY_TOKEN)
                } else {
                    p.setProperty(PREFS_REGISTRY_TOKEN, clean)
                }
                save(p)
            }
        }
    }

    /** ADR-DEVICE-ENROLLMENT-001：配对落盘 realm——URL/realm 覆盖，registry token 保留既有值
     *  （设备凭证非 registry owner token，不污染桥目录鉴权）。 */
    fun setRealmConfig(url: String, realm: String) {
        val p = load()
        if (url.isNotBlank()) p.setProperty(PREFS_REGISTRY_URL, url.trim().trimEnd('/'))
        if (realm.isNotBlank()) p.setProperty(PREFS_REGISTRY_REALM, realm.trim())
        save(p)
    }

    // ---- CP-SLIM-V2-D：设备配对身份（配对后由服务端按设备授权下发可见主机清单） ----
    // P1c：设备 token 升级 macOS Keychain（config.properties 不再明文）；非 mac 回退 Properties。
    private const val PREFS_DEVICE_ID = "prefs_device_id"
    private const val PREFS_DEVICE_TOKEN = "prefs_device_token"
    private const val PREFS_DEVICE_PUB = "prefs_device_pub"
    private const val PREFS_DEVICE_PRIV = "prefs_device_priv"
    private const val PREFS_DEVICE_BRIDGE_URL = "prefs_device_bridge_url"
    private const val PREFS_DEVICE_ROLE = "prefs_device_role"

    fun deviceId(): String = load().getProperty(PREFS_DEVICE_ID, "") ?: ""

    /** 读：Properties 兜底值优先（Keychain 写失败时最新值落此处）；否则 Keychain。 */
    fun deviceToken(): String {
        // Properties 兜底值优先（最近一次写入在 Keychain 不可写时落此处，见 setDeviceInfo）；
        // 读到即尝试回迁 Keychain（读回校验通过才抹除明文），失败则继续从文件读，功能不中断。
        val fallback = sanitizeToken(load().getProperty(PREFS_DEVICE_TOKEN, ""))
        if (fallback.isNotEmpty()) {
            val p = load()
            if (migrateToKeychain(p, PREFS_DEVICE_TOKEN, Keychain.ACCOUNT_DEVICE_TOKEN, fallback)) {
                save(p)
            }
            return fallback
        }
        return sanitizeToken(Keychain.get(Keychain.ACCOUNT_DEVICE_TOKEN) ?: "")
    }

    fun devicePub(): String = load().getProperty(PREFS_DEVICE_PUB, "") ?: ""

    fun devicePriv(): String = load().getProperty(PREFS_DEVICE_PRIV, "") ?: ""

    fun deviceBridgeUrl(): String = load().getProperty(PREFS_DEVICE_BRIDGE_URL, "")?.trim().orEmpty()

    fun deviceRole(): String = load().getProperty(PREFS_DEVICE_ROLE, "") ?: ""

    fun devicePaired(): Boolean = deviceId().isNotEmpty() && deviceToken().isNotEmpty()

    fun setDeviceInfo(id: String, token: String, pub: String, priv: String, bridgeUrl: String, role: String) {
        val p = load()
        // merge-not-replace：配对重写只增不删 local-owned 字段——对端空值不覆盖既有非空值
        // （device_token 守卫拒绝即整段身份保留旧值，防「配对响应缺字段 → 全量 401」）
        if (id.isNotBlank() || p.getProperty(PREFS_DEVICE_ID, "").isNullOrEmpty()) {
            p.setProperty(PREFS_DEVICE_ID, id)
        }
        // P1c：token 入 Keychain；Keychain 不可用（非 mac）才落 Properties 明文
        if (putCredential(Keychain.ACCOUNT_DEVICE_TOKEN, token, ::currentDeviceToken, "setDeviceInfo")) {
            val clean = sanitizeToken(token)
            if (clean.isNotEmpty()) {
                if (Keychain.setVerified(Keychain.ACCOUNT_DEVICE_TOKEN, clean)) {
                    p.remove(PREFS_DEVICE_TOKEN)
                } else {
                    p.setProperty(PREFS_DEVICE_TOKEN, clean)
                }
            }
        }
        if (pub.isNotBlank() || p.getProperty(PREFS_DEVICE_PUB, "").isNullOrEmpty()) {
            p.setProperty(PREFS_DEVICE_PUB, pub)
        }
        if (priv.isNotBlank() || p.getProperty(PREFS_DEVICE_PRIV, "").isNullOrEmpty()) {
            p.setProperty(PREFS_DEVICE_PRIV, priv)
        }
        if (bridgeUrl.isNotBlank() || p.getProperty(PREFS_DEVICE_BRIDGE_URL, "").isNullOrEmpty()) {
            p.setProperty(PREFS_DEVICE_BRIDGE_URL, bridgeUrl.trim().trimEnd('/'))
        }
        if (role.isNotBlank() || p.getProperty(PREFS_DEVICE_ROLE, "").isNullOrEmpty()) {
            p.setProperty(PREFS_DEVICE_ROLE, role)
        }
        save(p)
    }

    fun clearDevice() {
        val p = load()
        for (k in arrayOf(PREFS_DEVICE_ID, PREFS_DEVICE_TOKEN, PREFS_DEVICE_PUB, PREFS_DEVICE_PRIV, PREFS_DEVICE_BRIDGE_URL, PREFS_DEVICE_ROLE)) {
            p.remove(k)
        }
        Keychain.delete(Keychain.ACCOUNT_DEVICE_TOKEN)
        save(p)
    }

    // ---- 应用自更新：上次检查时间（24h 一次自动检查，见 AppUpdater.autoCheckOnLaunch） ----
    private const val KEY_LAST_UPDATE_CHECK = "last_update_check_ms"

    fun lastUpdateCheckMs(): Long = load().getProperty(KEY_LAST_UPDATE_CHECK)?.toLongOrNull() ?: 0L

    fun setLastUpdateCheckMs(ms: Long) {
        val p = load()
        p.setProperty(KEY_LAST_UPDATE_CHECK, ms.toString())
        save(p)
    }

    // ---- 空闲自动刷新间隔（秒）：0=关闭，30，60（默认），300；作用于空闲历史轮询与侧边栏会话列表刷新，工作中轮询固定 15s 不受此设置影响 ----
    private const val KEY_REFRESH_INTERVAL = "refresh_interval_sec"

    const val DEFAULT_REFRESH_INTERVAL_SEC = 60

    /** 侧边栏功能区（落点指示/状态筛选/主机·工作区筛选）折叠状态 */
    private const val KEY_FILTERS_COLLAPSED = "filters_collapsed"

    fun filtersCollapsed(): Boolean = load().getProperty(KEY_FILTERS_COLLAPSED) == "1"

    fun setFiltersCollapsed(collapsed: Boolean) {
        val p = load()
        p.setProperty(KEY_FILTERS_COLLAPSED, if (collapsed) "1" else "0")
        save(p)
    }

    /** 设置页「高级设置」折叠组展开状态（默认收起，持久化） */
    private const val KEY_SETTINGS_ADVANCED_EXPANDED = "settings_advanced_expanded"

    fun settingsAdvancedExpanded(): Boolean = load().getProperty(KEY_SETTINGS_ADVANCED_EXPANDED) == "1"

    fun setSettingsAdvancedExpanded(expanded: Boolean) {
        val p = load()
        p.setProperty(KEY_SETTINGS_ADVANCED_EXPANDED, if (expanded) "1" else "0")
        save(p)
    }

    /** 侧边栏「已归档」折叠区展开状态（默认收起） */
    private const val KEY_ARCHIVED_EXPANDED = "archived_expanded"

    fun archivedExpanded(): Boolean = load().getProperty(KEY_ARCHIVED_EXPANDED) == "1"

    fun setArchivedExpanded(expanded: Boolean) {
        val p = load()
        p.setProperty(KEY_ARCHIVED_EXPANDED, if (expanded) "1" else "0")
        save(p)
    }

    fun refreshIntervalSec(): Int {
        val v = load().getProperty(KEY_REFRESH_INTERVAL)?.toIntOrNull() ?: return DEFAULT_REFRESH_INTERVAL_SEC
        return if (v == 0 || v == 30 || v == 60 || v == 300) v else DEFAULT_REFRESH_INTERVAL_SEC
    }

    fun setRefreshIntervalSec(sec: Int) {
        val p = load()
        p.setProperty(KEY_REFRESH_INTERVAL, sec.toString())
        save(p)
    }

    // ---- 搜索范围：false=仅标题（默认，快），true=标题+消息内容（慢，逐会话拉消息） ----
    private const val KEY_SEARCH_CONTENT = "search_content"

    fun searchContent(): Boolean = load().getProperty(KEY_SEARCH_CONTENT, "false").toBoolean()

    fun setSearchContent(v: Boolean) {
        val p = load()
        p.setProperty(KEY_SEARCH_CONTENT, v.toString())
        save(p)
    }

    // ---- 计划区演示模式（默认关；开启后 404/无 API 时仍可预览本地演示数据） ----
    private const val KEY_PLANS_DEMO_MODE = "plans_demo_mode"

    fun plansDemoMode(): Boolean = load().getProperty(KEY_PLANS_DEMO_MODE, "false").toBoolean()

    fun setPlansDemoMode(v: Boolean) {
        val p = load()
        p.setProperty(KEY_PLANS_DEMO_MODE, v.toString())
        save(p)
    }

    // ---- 会话模式（每会话本地持久化；服务端 v0.35.0 的 GET /profile 不回显，官方 Web UI 同样用本地状态） ----
    private const val KEY_SESSION_MODES = "session_modes"

    fun sessionMode(sessionId: String): Api.SessionProfile? {
        val raw = load().getProperty(KEY_SESSION_MODES, "{}") ?: "{}"
        val all = try { JSONObject(raw) } catch (e: Exception) { return null }
        val o = all.optJSONObject(sessionId) ?: return null
        return Api.SessionProfile(
            model = o.optString("model", ""),
            thinking = o.optString("thinking", ""),
            permissionMode = o.optString("permission_mode", "manual"),
            planMode = o.optBoolean("plan_mode", false),
            swarmMode = o.optBoolean("swarm_mode", false),
            goalObjective = o.optString("goal_objective", ""),
            goalControl = ""
        )
    }

    // ---- B3 配置中心：调度分组（账本 inbox 地址；key 命名规范 prefs_*） ----
    private const val PREFS_INBOX_URL = "prefs_inbox_url"

    /** 账本 inbox 地址：设置值优先；未设置时跟随当前主机（同 host 换
     *  :9300，服务端与控制面同机部署）——产品化不留私有 IP，客户装服务端
     *  后零配置可用。
     *  防循环：proxy 档案的 serverUrl 由本函数推导（bridgeProxyUrl(inboxUrl(), …)），
     *  活动档案为 proxy 且未设 inbox URL 时不得再经 serverUrl() 回推（无限递归），
     *  此时直接用档案自身 url（空）推导出空基址，由 serverUrl 的 fail-fast/构造兜底。 */
    fun inboxUrl(): String = inboxUrlOverride?.invoke() ?: resolveInboxUrl()

    /** 测试注入点（与 LedgerAuth.ledgerBaseProvider 同模式）：非 null 时替代真实解析，
     *  避免 loadModelList 等路径读写开发者真实配置；生产恒为 null。 */
    @Volatile
    var inboxUrlOverride: (() -> String)? = null

    private fun resolveInboxUrl(): String {
        load().getProperty(PREFS_INBOX_URL)?.trim()?.takeUnless { it.isEmpty() }
            ?.let { return it.trimEnd('/') }
        val active = activeProfile()
        val base = if (active != null && LedgerProxy.isProxyProfile(active)) {
            active.url.trim().trimEnd('/')
        } else {
            runCatching { serverUrl() }.getOrElse { "" }
        }
        if (base.isEmpty()) return ""
        return try {
            val u = java.net.URI(base)
            "${u.scheme}://${u.host}:9300"
        } catch (e: Exception) {
            base
        }
    }

    /** ADR-DEVICE-ENROLLMENT-001：配对落盘账本——inbox URL + 写 token（设备凭证即账本写凭证）。 */
    fun setLedgerConfig(url: String, token: String) {
        val p = load()
        if (url.isNotBlank()) p.setProperty(PREFS_INBOX_URL, url.trim().trimEnd('/'))
        // 凭据守卫（原回归点：token 无空白守卫，任何传空调用方都会清掉账本 token → 全主机 401）
        if (putCredential(Keychain.ACCOUNT_LEDGER_TOKEN, token, ::currentLedgerToken, "setLedgerConfig")) {
            val clean = sanitizeToken(token)
            if (clean.isNotEmpty()) {
                if (Keychain.setVerified(Keychain.ACCOUNT_LEDGER_TOKEN, clean)) {
                    p.remove("prefs_inbox_token")
                } else {
                    p.setProperty("prefs_inbox_token", clean)
                }
            }
        }
        save(p)
    }

    private const val KEY_INBOX_READ = "owner_inbox_read_keys"
    private const val KEY_INBOX_NOTIFIED = "owner_inbox_notified_keys"

    private fun inboxAttentionKeys(name: String): Set<String> {
        val entries = runCatching { JSONArray(load().getProperty(name, "[]")) }.getOrElse { JSONArray() }
        return (0 until entries.length()).mapNotNull { index ->
            entries.optString(index).takeIf { it.isNotEmpty() }
        }.toSet()
    }

    fun inboxReadKeys(): Set<String> = inboxAttentionKeys(KEY_INBOX_READ)

    fun inboxNotifiedKeys(): Set<String> = inboxAttentionKeys(KEY_INBOX_NOTIFIED)

    fun saveInboxAttention(read: Set<String>, notified: Set<String>) {
        val properties = load()
        properties.setProperty(KEY_INBOX_READ, JSONArray(read.toList()).toString())
        properties.setProperty(KEY_INBOX_NOTIFIED, JSONArray(notified.toList()).toString())
        save(properties)
    }

    fun saveSessionMode(sessionId: String, p: Api.SessionProfile) {
        val props = load()
        val all = try { JSONObject(props.getProperty(KEY_SESSION_MODES, "{}") ?: "{}") } catch (e: Exception) { JSONObject() }
        all.put(
            sessionId,
            JSONObject()
                .put("model", p.model)
                .put("thinking", p.thinking)
                .put("permission_mode", p.permissionMode)
                .put("plan_mode", p.planMode)
                .put("swarm_mode", p.swarmMode)
                .put("goal_objective", p.goalObjective)
        )
        props.setProperty(KEY_SESSION_MODES, all.toString())
        save(props)
    }
}
