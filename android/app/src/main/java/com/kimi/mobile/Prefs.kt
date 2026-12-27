package com.kimi.mobile

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

data class HostProfile(
    val id: String,
    val name: String,
    val url: String,
    val token: String,
    /** ADR-REALM-v1 M4：桥路由（host:backend，代理档案必填；直连档案可空） */
    val route: String = "",
    /** true = 经账本 bridge-proxy 访问（桥地址/token 不出服务端）；
     *  false = 直连（旧服务端 manifest 仍下发 url/token 的兼容形态） */
    val proxy: Boolean = false
)

object Prefs {
    private const val NAME = "kimi_mobile_prefs"
    private const val KEY_PROFILES = "host_profiles"
    private const val KEY_ACTIVE = "active_profile_id"
    private const val KEY_MODEL = "model"
    private const val KEY_WORKSPACE = "last_workspace_id"
    private const val KEY_LAST_UPDATE_CHECK = "last_update_check"
    private const val KEY_REFRESH_INTERVAL = "refresh_interval_sec"
    private const val KEY_FILTERS_COLLAPSED = "filters_collapsed"
    private const val KEY_INBOX_URL = "inbox_url"
    private const val KEY_LEDGER_TOKEN = "ledger_token"
    // FIX-AUTH-2A：账本写 token 统一读取链（prefs_inbox_token 优先，缺省回退 prefs_registry_token）
    private const val KEY_INBOX_TOKEN = "prefs_inbox_token"
    private const val KEY_REGISTRY_TOKEN = "prefs_registry_token"
    // 旧版单主机字段（用于迁移）
    private const val KEY_SERVER = "server_url"
    private const val KEY_TOKEN = "token"

    const val DEFAULT_SERVER = "http://127.0.0.1:58627"
    const val DEFAULT_HOST_NAME = "我的服务器"
    /** 官方 kimi 主机的全局模型兜底（serverType=kimi 才会用到，见 [model]）；
     *  桥主机请求路径不使用本值（其模型只来自主机 /models 清单或发空串跟随 CLI 默认） */
    const val DEFAULT_MODEL = "kimi-code/k3"
    const val DEFAULT_WORKSPACE_ROOT = "/tmp/kimi-workspace"
    const val DEFAULT_REFRESH_INTERVAL_SEC = 60

    private fun sp(ctx: Context): SharedPreferences =
        ctx.getSharedPreferences(NAME, Context.MODE_PRIVATE)

    /** Token 清洗：去掉所有空白字符（含 \n \r \t 空格）。
     *  trim() 只去首尾，从卡片/终端复制常把换行带进 token 中段，
     *  导致 OkHttp 报 "Unexpected char 0x0a in Authorization value"。 */
    fun sanitizeToken(s: String): String = s.filter { !it.isWhitespace() }

    /** 首次运行播种预置档案；旧版字段迁移为档案 */
    private fun ensureSeeded(ctx: Context) {
        val sp = sp(ctx)
        if (sp.contains(KEY_PROFILES)) return
        val arr = JSONArray()
        val legacyServer = sp.getString(KEY_SERVER, "")?.trim().orEmpty()
        val legacyToken = sanitizeToken(sp.getString(KEY_TOKEN, "") ?: "")
        arr.put(
            JSONObject()
                .put("id", UUID.randomUUID().toString())
                .put("name", DEFAULT_HOST_NAME)
                .put("url", legacyServer.ifEmpty { DEFAULT_SERVER })
                .put("token", legacyToken)
        )
        sp.edit()
            .putString(KEY_PROFILES, arr.toString())
            .remove(KEY_SERVER)
            .remove(KEY_TOKEN)
            .apply()
    }

    fun profiles(ctx: Context): List<HostProfile> {
        ensureSeeded(ctx)
        val raw = sp(ctx).getString(KEY_PROFILES, "[]") ?: "[]"
        val arr = try { JSONArray(raw) } catch (e: Exception) { JSONArray() }
        val out = ArrayList<HostProfile>()
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            out.add(
                HostProfile(
                    id = o.optString("id"),
                    name = o.optString("name"),
                    url = o.optString("url"),
                    token = o.optString("token"),
                    route = o.optString("route", ""),
                    proxy = o.optBoolean("proxy", false)
                )
            )
        }
        return out
    }

    fun activeProfile(ctx: Context): HostProfile? {
        val list = profiles(ctx)
        if (list.isEmpty()) return null
        val activeId = sp(ctx).getString(KEY_ACTIVE, null)
        return list.firstOrNull { it.id == activeId } ?: list.first()
    }

    fun setActiveProfile(ctx: Context, id: String) {
        sp(ctx).edit().putString(KEY_ACTIVE, id).apply()
    }

    fun upsertProfile(ctx: Context, profile: HostProfile) {
        val list = profiles(ctx).toMutableList()
        val idx = list.indexOfFirst { it.id == profile.id }
        if (idx >= 0) list[idx] = profile else list.add(profile)
        saveProfiles(ctx, list)
        if (activeProfile(ctx)?.id == null) setActiveProfile(ctx, profile.id)
    }

    /** 整体替换主机档案（配对 manifest 下发为权威清单：替换而非合并，
     *  避免 upsert 先触发 ensureSeeded 把种子默认档混进来） */
    fun replaceProfiles(ctx: Context, list: List<HostProfile>) {
        saveProfiles(ctx, list)
        val active = sp(ctx).getString(KEY_ACTIVE, null)
        if (list.none { it.id == active }) {
            if (list.isEmpty()) sp(ctx).edit().remove(KEY_ACTIVE).apply()
            else setActiveProfile(ctx, list.first().id)
        }
    }

    fun deleteProfile(ctx: Context, id: String) {
        val list = profiles(ctx).filterNot { it.id == id }
        saveProfiles(ctx, list)
        if (sp(ctx).getString(KEY_ACTIVE, null) == id) {
            sp(ctx).edit().remove(KEY_ACTIVE).apply()
        }
    }

    private fun saveProfiles(ctx: Context, list: List<HostProfile>) {
        val arr = JSONArray()
        for (p in list) {
            arr.put(
                JSONObject()
                    .put("id", p.id)
                    .put("name", p.name)
                    .put("url", p.url)
                    .put("token", p.token)
                    .put("route", p.route)
                    .put("proxy", p.proxy)
            )
        }
        sp(ctx).edit().putString(KEY_PROFILES, arr.toString()).apply()
    }

    /** 档案的桥访问目标：代理档案 → proxy://{route}（经账本 bridge-proxy，
     *  LedgerProxy.targetFor 再配 client token）；直连档案 → url（旧契约兼容）。 */
    fun targetOf(profile: HostProfile?): String {
        if (profile == null) return DEFAULT_SERVER
        if (profile.proxy && profile.route.isNotEmpty()) return LedgerProxy.proxyTarget(profile.route)
        return profile.url.trim().trimEnd('/').ifEmpty { DEFAULT_SERVER }
    }

    fun serverUrl(ctx: Context): String = targetOf(activeProfile(ctx))

    /** 用户覆盖值（原始设置），空串 = 未设置（自动跟随主机） */
    fun inboxUrlOverride(ctx: Context): String =
        sp(ctx).getString(KEY_INBOX_URL, "")?.trim().orEmpty()

    /** 账本（inbox）地址：ADR-REALM-v1 D1——账本地址服务端化，来自验证后的
     *  Realm Manifest（RealmStore.ledgerUrl），不再静默推导 same-host:9300。
     *  CP-SLIM-V2-AND：地址不再手填，跟随配对 Manifest 发现（桌面 P1-5 同款）；
     *  历史用户覆盖值保留为唯一显式逃生舱；既无覆盖也无服务端下发时回落到
     *  [Api.DEFAULT_INBOX_URL] 显式缺省。 */
    fun inboxUrl(ctx: Context): String {
        val override = inboxUrlOverride(ctx)
        if (override.isNotEmpty()) return override.trimEnd('/')
        val realmId = RealmStore.profile(ctx)?.realmId ?: "default"
        val ledger = RealmStore.ledgerUrl(ctx, realmId)
        if (ledger.isNotEmpty()) return ledger
        return Api.DEFAULT_INBOX_URL
    }

    fun setInboxUrl(ctx: Context, url: String) {
        sp(ctx).edit().putString(KEY_INBOX_URL, url.trim().trimEnd('/')).apply()
    }

    /** 账本写操作鉴权 token（可选，owner 端 data/dispatcher.token）：
     *  FIX-AUTH-2A 统一读取链：prefs_inbox_token → prefs_registry_token → ledger_token（旧键兼容）。
     *  未设置为空串 → 账本写请求不带 Authorization（旧部署无鉴权）。 */
    fun ledgerToken(ctx: Context): String {
        val sp = sp(ctx)
        return sanitizeToken(
            sp.getString(KEY_INBOX_TOKEN, "")?.takeIf { it.isNotBlank() }
                ?: sp.getString(KEY_REGISTRY_TOKEN, "")?.takeIf { it.isNotBlank() }
                ?: sp.getString(KEY_LEDGER_TOKEN, "")
                ?: ""
        )
    }

    fun setLedgerToken(ctx: Context, token: String) {
        sp(ctx).edit().putString(KEY_LEDGER_TOKEN, sanitizeToken(token)).apply()
    }

    /** 当前档案的桥调用凭证：直连档案 → 桥 token；代理档案 → client token
     *  （LedgerProxy.clientToken，配对设备凭证经 Keystore 加密存储）。 */
    fun token(ctx: Context): String {
        val p = activeProfile(ctx) ?: return ""
        if (p.proxy && p.route.isNotEmpty()) return LedgerProxy.clientToken(ctx)
        return sanitizeToken(p.token)
    }

    /** ADR-REALM-v1 M4：档案切代理形态后，清除本地桥 token 落盘。
     *  只清"直连桥凭证"（host_profiles[].token 与 legacy 单主机 token 键），
     *  不动账本写 token（ledger_token/prefs_inbox_token 链）与配对设备凭证——
     *  它们是 client token，走 Keystore 加密存储（SecureTokenStore）。 */
    fun purgeLegacyBridgeTokens(ctx: Context) {
        val list = profiles(ctx)
        if (list.none { it.token.isNotEmpty() }) return
        saveProfiles(ctx, list.map { if (it.proxy) it.copy(token = "") else it })
        sp(ctx).edit().remove(KEY_TOKEN).apply()
    }

    /** 官方 kimi 主机（serverType=kimi）的全局模型兜底：该类主机模型必填且无 CLI 默认
     *  路由可落，兜底到 [DEFAULT_MODEL]。桥主机（claude/codex/代理）不得用此值——
     *  发送路径取 [defaultModel]（空串=跟随 CLI 默认，见 ChatActivity.dispatchPrompt），
     *  写死的前缀 id 不在桥 ALLOWLIST 内会被 400 MODEL_NOT_ALLOWED 拒。 */
    fun model(ctx: Context): String =
        sp(ctx).getString(KEY_MODEL, DEFAULT_MODEL)?.trim()
            ?.ifEmpty { DEFAULT_MODEL } ?: DEFAULT_MODEL

    fun setModel(ctx: Context, model: String) {
        sp(ctx).edit().putString(KEY_MODEL, model.trim()).apply()
    }

    fun lastWorkspaceId(ctx: Context): String? = sp(ctx).getString(KEY_WORKSPACE, null)

    fun setLastWorkspaceId(ctx: Context, id: String) {
        sp(ctx).edit().putString(KEY_WORKSPACE, id).apply()
    }

    // ---- 新建会话显式目标（SessionsActivity 顶栏选择后记忆；空=未显式选择）----
    private const val KEY_TARGET_HOST = "new_target_host_id"
    private const val KEY_TARGET_WORKSPACE = "new_target_workspace_id"

    fun targetHostId(ctx: Context): String? = sp(ctx).getString(KEY_TARGET_HOST, null)

    fun setTargetHostId(ctx: Context, id: String) {
        sp(ctx).edit().putString(KEY_TARGET_HOST, id).apply()
    }

    fun targetWorkspaceId(ctx: Context): String? = sp(ctx).getString(KEY_TARGET_WORKSPACE, null)

    fun setTargetWorkspaceId(ctx: Context, id: String) {
        sp(ctx).edit().putString(KEY_TARGET_WORKSPACE, id).apply()
    }

    /** 上次自动检查更新的时间戳（毫秒）；0 表示从未检查 */
    fun lastUpdateCheck(ctx: Context): Long = sp(ctx).getLong(KEY_LAST_UPDATE_CHECK, 0)

    fun setLastUpdateCheck(ctx: Context, ts: Long) {
        sp(ctx).edit().putLong(KEY_LAST_UPDATE_CHECK, ts).apply()
    }

    /** 空闲自动刷新间隔（秒）：0=关闭（仅 WS 推送与手动进入时更新），30/60/300；
     *  对话进行中（busy）固定 15s，不受此设置影响 */
    fun refreshIntervalSec(ctx: Context): Int =
        sp(ctx).getInt(KEY_REFRESH_INTERVAL, DEFAULT_REFRESH_INTERVAL_SEC)

    fun setRefreshIntervalSec(ctx: Context, sec: Int) {
        sp(ctx).edit().putInt(KEY_REFRESH_INTERVAL, sec).apply()
    }

    /** 会话列表「功能区」（筛选+落点区块）折叠状态，持久化 */
    fun filtersCollapsed(ctx: Context): Boolean = sp(ctx).getBoolean(KEY_FILTERS_COLLAPSED, false)

    fun setFiltersCollapsed(ctx: Context, collapsed: Boolean) {
        sp(ctx).edit().putBoolean(KEY_FILTERS_COLLAPSED, collapsed).apply()
    }

    /** 设置页「高级设置」折叠组展开状态，持久记忆（owner 拍板：平时不调，默认收起） */
    private const val KEY_ADVANCED_EXPANDED = "settings_advanced_expanded"

    fun advancedSettingsExpanded(ctx: Context): Boolean = sp(ctx).getBoolean(KEY_ADVANCED_EXPANDED, false)

    fun setAdvancedSettingsExpanded(ctx: Context, expanded: Boolean) {
        sp(ctx).edit().putBoolean(KEY_ADVANCED_EXPANDED, expanded).apply()
    }

    /** 搜索范围：false=仅标题（默认，快），true=标题+消息内容（慢，逐会话拉消息） */
    private const val KEY_SEARCH_CONTENT = "search_content"

    fun searchContent(ctx: Context): Boolean = sp(ctx).getBoolean(KEY_SEARCH_CONTENT, false)

    fun setSearchContent(ctx: Context, v: Boolean) {
        sp(ctx).edit().putBoolean(KEY_SEARCH_CONTENT, v).apply()
    }

    /** 会话列表当前选中项（profileId:id），列表页选中高亮态持久化 */
    private const val KEY_LAST_SESSION = "last_session_key"

    fun lastSessionKey(ctx: Context): String? = sp(ctx).getString(KEY_LAST_SESSION, null)

    fun setLastSessionKey(ctx: Context, key: String) {
        sp(ctx).edit().putString(KEY_LAST_SESSION, key).apply()
    }

    // ---- 会话模式（每会话本地持久化 JSON：sessionId -> 模式集合）----
    // bridge-mode-truth 起 permission_mode/model 以服务端会话值为准（GET /sessions
    // 列表/详情下发），本档案字段降级为「新建会话默认值」（设置页文案同步标注）；
    // plan/swarm/thinking/goal 服务端仍不回显，维持本地为准。
    private const val KEY_SESSION_MODES = "session_modes"

    // ---- 新建会话默认值（本机档案；bridge-mode-truth 后权限/模型的唯一本机语义）----
    private const val KEY_DEFAULT_PERMISSION_MODE = "default_permission_mode"

    /** 新建会话的默认权限模式（manual/auto/yolo；未显式设置时 manual） */
    fun defaultPermissionMode(ctx: Context): String =
        sp(ctx).getString(KEY_DEFAULT_PERMISSION_MODE, "manual")?.ifEmpty { "manual" } ?: "manual"

    fun setDefaultPermissionMode(ctx: Context, mode: String) {
        sp(ctx).edit().putString(KEY_DEFAULT_PERMISSION_MODE, mode.trim()).apply()
    }

    /** 新建会话的默认模型：复用旧全局 model 键；未显式设置时返回空串（语义=跟随 CLI
     *  默认路由，桥主机不下发 --model）。DEFAULT_MODEL 不作本函数回落——带前缀的写死值
     *  不在桥 ALLOWLIST 内，是否可用由调用方经 [Api.resolveRequestedModel] 对照主机清单判定。 */
    fun defaultModel(ctx: Context): String =
        sp(ctx).getString(KEY_MODEL, "")?.trim().orEmpty()

    fun setDefaultModel(ctx: Context, model: String) {
        setModel(ctx, model)
    }

    fun sessionMode(ctx: Context, sessionId: String): SessionProfile? {
        val raw = sp(ctx).getString(KEY_SESSION_MODES, "{}") ?: "{}"
        val all = try { JSONObject(raw) } catch (e: Exception) { return null }
        val o = all.optJSONObject(sessionId) ?: return null
        return SessionProfile(
            planMode = o.optBoolean("plan_mode", false),
            swarmMode = o.optBoolean("swarm_mode", false),
            permissionMode = o.optString("permission_mode", "manual"),
            model = o.optString("model", ""),
            thinking = o.optString("thinking", ""),
            goalObjective = o.optString("goal_objective", "")
        )
    }

    fun saveSessionMode(ctx: Context, sessionId: String, p: SessionProfile) {
        val raw = sp(ctx).getString(KEY_SESSION_MODES, "{}") ?: "{}"
        val all = try { JSONObject(raw) } catch (e: Exception) { JSONObject() }
        all.put(
            sessionId,
            JSONObject()
                .put("plan_mode", p.planMode)
                .put("swarm_mode", p.swarmMode)
                .put("permission_mode", p.permissionMode)
                .put("model", p.model)
                .put("thinking", p.thinking)
                .put("goal_objective", p.goalObjective)
        )
        sp(ctx).edit().putString(KEY_SESSION_MODES, all.toString()).apply()
    }

    // ---- 会话输入草稿（每会话本地持久化 JSON：sessionId -> 草稿文本）----
    // ChatActivity 离开即销毁，输入框内容随 onPause 存入，回到会话时恢复；空草稿不存。
    private const val KEY_SESSION_DRAFTS = "session_drafts"

    fun draft(ctx: Context, sessionId: String): String {
        val raw = sp(ctx).getString(KEY_SESSION_DRAFTS, "{}") ?: "{}"
        val all = try { JSONObject(raw) } catch (e: Exception) { return "" }
        return all.optString(sessionId, "")
    }

    fun saveDraft(ctx: Context, sessionId: String, text: String) {
        val raw = sp(ctx).getString(KEY_SESSION_DRAFTS, "{}") ?: "{}"
        val all = try { JSONObject(raw) } catch (e: Exception) { JSONObject() }
        if (text.isEmpty()) all.remove(sessionId) else all.put(sessionId, text)
        sp(ctx).edit().putString(KEY_SESSION_DRAFTS, all.toString()).apply()
    }
}
