package com.kimi.desktop

import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

val MODEL_OPTIONS = listOf(
    "kimi-code/k3",
    "kimi-code/kimi-for-coding",
    "kimi-code/kimi-for-coding-highspeed",
    "kimi-code/k3-256k"
)

val PERMISSION_OPTIONS = listOf("manual", "auto", "yolo")

private fun modelLabel(m: String) = m.removePrefix("kimi-code/")

/** 模型 id 的展示名：服务端列表里有的用 display_name，否则退化为去前缀短名 */
fun modelDisplayName(state: AppState, modelId: String): String =
    state.modelItems.firstOrNull { it.model == modelId }?.displayName ?: modelLabel(modelId)

/** 模型列表缓存有效期：10 分钟（模型列表低频变化，无需每次进会话重复往返） */
private const val MODEL_LIST_TTL_MS = 10 * 60 * 1000L

/** 模型选择器三态（与安卓同语义，由账本 model-pool 的 policy_mode/grants 驱动）：
 *  OPEN=open/未配置（旧账本无 policy 字段）：池清单 + 「跟随 CLI 默认」首项；池空回落旧桥
 *    /models，两路皆空维持 CLI 默认可用态（不锁定）；
 *  ALLOWLIST=allowlist 且有 enabled 授权：白名单（池 models 即服务端 allow 视图）+
 *    「跟随 CLI 默认」（CLI 默认可解析——池/default_model 在池内时）；
 *  LOCKED=allowlist 零 enabled 授权：选择器禁用 + 「模型池已锁定（白名单为空）」。
 *  显式 Deny（grants decision=deny）的模型任何态都不显示。 */
internal enum class ModelSelectorState { OPEN, ALLOWLIST, LOCKED }

/** 选择器三态判定（纯函数，可测）：grants 只用于锁定判定与 Deny 过滤，清单本体信任服务端 models 视图；
 *  白名单语义 = 存在 enabled 的 allow 授权行（enabled 的 deny 行不构成白名单授权） */
internal fun modelSelectorState(pool: Api.ModelPool): ModelSelectorState =
    if (pool.policyMode == "allowlist" && pool.grants.none { it.enabled && it.decision == "allow" }) ModelSelectorState.LOCKED
    else if (pool.policyMode == "allowlist") ModelSelectorState.ALLOWLIST
    else ModelSelectorState.OPEN

/** grants 中显式 Deny 的 model_id 集合（model_key = backend:model_id，去后端前缀对齐池 models） */
internal fun deniedModelIds(grants: List<Api.ModelGrant>): Set<String> =
    grants.filter { it.decision == "deny" }.mapTo(HashSet()) { it.modelKey.substringAfter(':') }

/** 当前对话 profile 的后端（选择器过滤口径，与 cli-config-ux 一致：FederationApi.resolveBackend——
 *  route/name 取 `:` 后段，无 `:` 按档案 type 兜底）；解析不到（空=旧档案未知）返回 "" 表示不过滤 */
internal fun profileBackendOf(profile: HostProfile?): String =
    if (profile == null) "" else FederationApi.resolveBackend(profile)

/** 选择器按后端过滤（2026-12-02 立项：mac:kimi 下拉显示 claude:auto:cc-main 选中 502 根治）：
 *  只显示 provider(=后端) 为空（旧账本/旧桥无归属信息，不误伤）或与当前对话后端一致的条目 */
internal fun filterModelsForBackend(items: List<Api.ModelItem>, backend: String): List<Api.ModelItem> =
    items.filter { it.provider.isEmpty() || it.provider == backend }

/** 会话已选模型不在过滤后清单内的兜底（历史对话选了别的后端的模型）：
 *  选择器以「自定义（当前值）」展示并附警示，不静默切换 */
internal data class CustomModelFallback(val model: String, val warning: String)

internal fun customModelFallback(
    currentModel: String,
    filtered: List<Api.ModelItem>,
    backend: String,
    scopeNote: String = ""
): CustomModelFallback? =
    if (currentModel.isNotEmpty() && filtered.none { it.model == currentModel })
        CustomModelFallback(
            currentModel,
            "当前模型不在 $backend 后端可用清单，发送可能被拒（502），建议改选清单内模型" + scopeNote
        )
    else null

/** 选择器路由目标口径（routable_scope 过滤依据）：native=原生 CLI 会话（不经网关，
 *  池里 gateway-only 别名不生效）；bridge=经网关/SDK 受理的会话（gateway 与 native 皆可路由）。
 *  origin 空串=未知（旧桥/官方 kimi 服务端不下发该字段）→ 返回 "" 表示不过滤。 */
internal fun routableScopeFilterForOrigin(origin: String): String = when (origin.trim().lowercase()) {
    "native" -> "native"
    "bridge" -> "bridge"
    else -> ""
}

/** 适用范围过滤生效时给「自定义（当前值）」警示追加的原因说明（原生会话选中 gateway 别名不生效） */
internal fun scopeNote(scopeFilter: String): String = when (scopeFilter) {
    "native" -> "；当前为原生 CLI 会话，网关路由别名（gateway 专属）在此会话不生效"
    "bridge" -> "；当前会话不经原生 CLI 运行，原生专属模型在此会话不可选"
    else -> ""
}

/** 选择器按会话来源过滤（model-pool-routable-scope-01，2026-12-07 auto:* 实测事故衍生）：
 *  native 会话不显示 gateway-only 池别名（auto:* 等网关路由别名，原生 CLI 不认真名，
 *  选了也不会生效）；bridge 会话不显示 native-only 条目；both 与无归属条目（旧服务端
 *  不发 routable_scope，归一为 both）两态都保留。origin 未知（""）不过滤。 */
internal fun filterModelsForRoutableScope(
    items: List<Api.ModelItem>,
    scopeFilter: String
): List<Api.ModelItem> {
    if (scopeFilter.isEmpty()) return items
    return items.filter { item ->
        when (scopeFilter) {
            "native" -> item.routableScope != ROUTABLE_SCOPE_GATEWAY
            "bridge" -> item.routableScope != ROUTABLE_SCOPE_NATIVE
            else -> true
        }
    }
}

/** 拉取模型列表进 state.modelItems：数据源=账本 model-pool（模型选择权收归 task-ledger），
 *  revision+policy_version 与本地缓存一致时直接复用（免重建；策略版本独立自增必须参与比对）；
 *  账本不可用/旧版无端点回落旧桥 GET /api/v1/models（TTL 缓存，失败或为空保持空/沿用缓存）。
 *  OPEN 态池空回落旧桥，两路皆空 CLI 默认可用态；ALLOWLIST 态池空即锁定，不回落。
 *  force=true 跳过 TTL 与 revision 比对，强制刷新（MODEL_NOT_ALLOWED 后刷池用）。 */
suspend fun loadModelList(state: AppState, force: Boolean = false) {
    val pid = state.activeProfileId
    val cached = state.modelItemsCache[pid]
    if (!force && cached != null && System.currentTimeMillis() - cached.second < MODEL_LIST_TTL_MS) {
        state.modelItems.clear()
        state.modelItems.addAll(cached.first)
        return
    }
    // 主源：账本模型池
    try {
        val pool = withContext(Dispatchers.IO) { Api.fetchModelPool(Prefs.inboxUrl()) }
        val selectorState = modelSelectorState(pool)
        state.modelPoolPolicyMode = pool.policyMode
        state.modelPoolPolicyVersion = pool.policyVersion
        state.modelPoolDenied = deniedModelIds(pool.grants)
        state.modelPoolLocked = selectorState == ModelSelectorState.LOCKED
        state.modelPoolDefaultModel = pool.defaultModel
        // 池清单即服务端允许视图（OPEN=目录减 Deny / ALLOWLIST=白名单），再按 Deny 集过滤兜底
        val items = pool.models.filter { it.model !in state.modelPoolDenied }
        state.modelPoolEmpty = items.isEmpty()
        if (!force && pool.revision != 0L &&
            state.modelPoolRevision[pid] == pool.revision to pool.policyVersion && cached != null
        ) {
            state.modelItems.clear()
            state.modelItems.addAll(cached.first)
            return
        }
        state.modelPoolRevision[pid] = pool.revision to pool.policyVersion
        if (selectorState == ModelSelectorState.LOCKED) {
            // 显式锁定：白名单零 enabled——不回退桥/预设（那都是未授权模型），清空列表由 UI 禁用
            state.modelItemsCache.remove(pid)
            state.modelItems.clear()
            AppLog.log("MODELS", "模型池已锁定（allowlist 白名单为空，policy_version=${pool.policyVersion}）")
            return
        }
        if (items.isNotEmpty()) {
            state.modelItemsCache[pid] = items.toList() to System.currentTimeMillis()
            state.modelItems.clear()
            state.modelItems.addAll(items)
            AppLog.log("MODELS", "模型池已加载 ${items.size} 个（revision=${pool.revision}, policy=${pool.policyMode.ifEmpty { "open" }}/${pool.policyVersion}）")
            return
        }
        // OPEN 态池空：回落旧桥 /models（未配置宽限）；ALLOWLIST 空池已被 LOCKED 拦截到不了这里
        AppLog.log("MODELS", "模型池为空（policy=${pool.policyMode.ifEmpty { "open" }}），回落旧桥模型列表")
    } catch (e: Throwable) {
        AppLog.error("MODELS", "账本模型池拉取失败，回落旧桥模型列表", e)
    }
    // 回落：旧桥 /api/v1/models（TTL 缓存）；两路皆空维持 CLI 默认可用态（OPEN/未配置不锁定）
    try {
        val server = state.server()
        val token = state.token()
        val list = withContext(Dispatchers.IO) { Api.listModels(server, token) }
            .filter { it.model !in state.modelPoolDenied }
        if (list.isNotEmpty()) {
            state.modelItemsCache[pid] = list.toList() to System.currentTimeMillis()
            state.modelItems.clear()
            state.modelItems.addAll(list)
            AppLog.log("MODELS", "模型列表已加载 ${list.size} 个")
        }
    } catch (e: Throwable) {
        AppLog.error("MODELS", "模型列表拉取失败，回退内置预设", e)
    }
}

/** 权限档展示名（ModeBar 与漂移确认弹窗共用，保证双端文案一致） */
internal fun permissionLabel(p: String, serverType: String = "kimi") = when (p) {
    "" -> "未知（随服务端）"
    "manual" -> "每步确认"
    "auto" -> "完全放权（危险）"
    "yolo" -> when (serverType) {
        "claude" -> "常规自动（只自动接受编辑）"
        "codex" -> "常规自动（失败才询问）"
        else -> "常规自动（敏感仍询问）"
    }
    else -> p
}

/**
 * bridge-mode-truth：合并服务端上次运行档后的选择器展示值与「默认」标注。
 * 服务端值（serverPermissionMode/serverModel）为选择器基线；空=未知（旧桥/未经桥受理），
 * 回落本机档案默认并标注「默认」。kimi 官方主机模型沿用全局偏好（非档案默认），不标注。
 */
internal data class SelectorValues(
    val permission: String,
    val permissionIsDefault: Boolean,
    val model: String,
    val modelIsDefault: Boolean
)

internal fun selectorValues(profile: Api.SessionProfile, serverType: String, profileDefaultModel: String): SelectorValues {
    val permDefault = profile.permissionMode.isEmpty()
    val modelDefault = profile.serverModel.isEmpty() && profile.model.isEmpty() && serverType != "kimi"
    return SelectorValues(
        permission = if (permDefault) "manual" else profile.permissionMode,
        permissionIsDefault = permDefault,
        model = if (modelDefault) profileDefaultModel else profile.model,
        modelIsDefault = modelDefault
    )
}

/**
 * 进会话时把服务端上次运行档合入本地模式档：
 * 服务端非空字段覆盖本地旧值（服务端为真源）；空字段保留本地会话级选择，
 * 本地也没有时按本机档案默认落地（仅桥主机；kimi 主机模型走全局偏好，传空直通）。
 */
internal fun applyServerLastRun(
    local: Api.SessionProfile,
    serverPerm: String,
    serverModel: String,
    profileDefaultModel: String
): Api.SessionProfile {
    val merged = local.withServerLast(serverPerm, serverModel)
    return merged.copy(
        permissionMode = serverPerm.ifEmpty { merged.permissionMode },
        model = serverModel.ifEmpty { merged.model.ifEmpty { profileDefaultModel } }
    )
}

/**
 * 发送前漂移计算：选择器值（selectorPerm/selectorModel）与服务端上次运行档（非空）不一致时给出确认文案；
 * 服务端字段为空（旧桥无字段/未知）→ 对应维度不弹。权限与模型漂移合并返回，供同一弹窗展示。
 */
internal fun runModeDrifts(
    profile: Api.SessionProfile,
    selectorPerm: String,
    selectorModel: String,
    serverType: String,
    modelLabel: (String) -> String
): List<String> {
    val out = ArrayList<String>(2)
    if (profile.serverPermissionMode.isNotEmpty() && selectorPerm != profile.serverPermissionMode) {
        out.add("此对话上次以 ${permissionLabel(profile.serverPermissionMode, serverType)} 运行，本次将以 ${permissionLabel(selectorPerm, serverType)} 发送")
    }
    if (profile.serverModel.isNotEmpty() && selectorModel != profile.serverModel) {
        out.add("此对话上次以 ${modelLabel(profile.serverModel)} 运行，本次将以 ${modelLabel(selectorModel)} 发送")
    }
    return out
}

/** 修改即 POST；成功后以预期值更新本地状态并持久化（服务端 v0.35.0 不回显 agent_config）；
 *  internal：发送路径 MODEL_NOT_ALLOWED 处理（MainScreen）回默认模型也走此函数 */
internal fun patchProfile(state: AppState, scope: CoroutineScope, sessionId: String, patch: JSONObject, updated: Api.SessionProfile) {
    scope.launch {
        try {
            val server = state.server()
            val token = state.token()
            withContext(Dispatchers.IO) {
                Api.updateProfile(server, token, sessionId, patch)
            }
            AppLog.log("PROFILE", "更新已接受: $patch")
            state.sessionProfile = updated
            Prefs.saveSessionMode(sessionId, updated)
        } catch (e: ApiException) {
            AppLog.error("PROFILE", "更新失败", e)
            if (e.httpCode == 401 || e.httpCode == 403) state.onAuthFailure(e.message ?: "认证失败")
            else {
                state.chatError = e.message
                state.messages.add(ChatMessage("err-" + System.currentTimeMillis(), "error", "模式设置失败：${e.message}"))
            }
        } catch (e: Throwable) {
            AppLog.error("PROFILE", "更新异常", e)
            state.chatError = e.message
            state.messages.add(ChatMessage("err-" + System.currentTimeMillis(), "error", "模式设置失败：${e.message}"))
        }
    }
}

@Composable
fun ModeBar(state: AppState, scope: CoroutineScope, sessionId: String) {
    val profile = state.sessionProfile
    var permMenu by remember { mutableStateOf(false) }
    var modelMenu by remember { mutableStateOf(false) }
    var goalDialog by remember { mutableStateOf(false) }
    var autoWarn by remember { mutableStateOf(false) }
    var planAutoDialog by remember { mutableStateOf(false) }
    // 选择器按当前对话 profile 后端过滤（mac:kimi 只见 kimi+无 backend 条目；claude/codex 不显示）
    val profileBackend = profileBackendOf(state.activeProfile())
    // 再按当前会话来源过滤（model-pool-routable-scope-01）：native 会话不见 gateway-only 池别名
    // （auto:* 选了不生效）；origin 未知（旧桥/官方 kimi 服务端）不过滤
    val scopeFilter = routableScopeFilterForOrigin(state.activeSession()?.origin.orEmpty())
    val scopedModelItems = filterModelsForRoutableScope(state.modelItems, scopeFilter)
    val visibleModelItems = filterModelsForBackend(scopedModelItems, profileBackend)

    Surface(color = CanvasBg) {
        Row(
            modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 32.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            if (profile == null) {
                Text(
                    if (state.profileLoading) "模式加载中…" else "模式不可用",
                    style = MetadataTextStyle
                )
                return@Row
            }

            // 计划模式
            Row(verticalAlignment = Alignment.CenterVertically) {
                Switch(
                    checked = profile.planMode,
                    onCheckedChange = { patchProfile(state, scope, sessionId, JSONObject().put("plan_mode", it), profile.copy(planMode = it)) },
                    modifier = Modifier.height(28.dp),
                    colors = glassSwitchColors()
                )
                Spacer(Modifier.width(4.dp))
                Text("计划", style = MaterialTheme.typography.labelLarge, color = TextSecondary)
            }

            // Swarm
            Row(verticalAlignment = Alignment.CenterVertically) {
                Switch(
                    checked = profile.swarmMode,
                    onCheckedChange = { patchProfile(state, scope, sessionId, JSONObject().put("swarm_mode", it), profile.copy(swarmMode = it)) },
                    modifier = Modifier.height(28.dp),
                    colors = glassSwitchColors()
                )
                Spacer(Modifier.width(4.dp))
                Text("Swarm", style = MaterialTheme.typography.labelLarge, color = TextSecondary)
            }

            // 权限模式
            Box {
                // 计划模式会接管权限档（bridge 直接映射 plan，权限选择不生效）——标注避免误以为映射错误
                QuietButton(onClick = { permMenu = true }) {
                    // bridge-mode-truth：选择器值=服务端上次运行档；空=未知时回落默认档并标注「默认」
                    val sel = selectorValues(profile, state.serverType, state.activeProfile()?.defaultModel.orEmpty())
                    Text(
                        "权限:" + permissionLabel(sel.permission, state.serverType) +
                            (if (sel.permissionIsDefault) "（默认）" else "") +
                            if (profile.planMode) "（计划接管）" else "",
                        style = MaterialTheme.typography.labelLarge
                    )
                }
                QuietMenu(expanded = permMenu, onDismissRequest = { permMenu = false }) {
                    for (p in PERMISSION_OPTIONS) {
                        QuietMenuItem(
                            text = { Text("${permissionLabel(p, state.serverType)}（$p）") },
                            onClick = {
                                permMenu = false
                                if (p != profile.permissionMode) {
                                    // 计划模式下先确认模式联动；其他情况沿用完全放权危险确认
                                    if (p == "auto") {
                                        if (profile.planMode) planAutoDialog = true else autoWarn = true
                                    } else {
                                        patchProfile(state, scope, sessionId, JSONObject().put("permission_mode", p), profile.copy(permissionMode = p))
                                    }
                                }
                            }
                        )
                    }
                }
            }

            // 模型（账本池三态：OPEN 池清单+「跟随 CLI 默认」首项；ALLOWLIST 白名单+CLI Default；
            // LOCKED 禁用。OPEN 态池空回落桥 /models，两路皆空维持 CLI 默认可用态）
            Box {
                // 显式锁定（ALLOWLIST 零 enabled 授权）：禁用选择器，只展示锁定提示
                if (state.modelPoolLocked) {
                    QuietButton(onClick = {}) {
                        Text("模型池已锁定（白名单为空）", style = MetadataTextStyle)
                    }
                } else {
                QuietButton(onClick = { modelMenu = true }) {
                    // bridge-mode-truth：选择器值=服务端上次运行档；空=未知时回落本机档案默认并标注「默认」，
                    // 档案默认也为空则维持「跟随 CLI 默认」如实标注（全局默认 k3 只对官方 kimi 主机生效）
                    val sel = selectorValues(profile, state.serverType, state.activeProfile()?.defaultModel.orEmpty())
                    // 当前已选模型不在过滤后清单（历史对话选了别的后端的模型）→ 如实展示「自定义（当前值）」，不静默切换
                    val currentId = sel.model.ifEmpty { state.model }
                    val custom = if (sel.modelIsDefault || currentId.isEmpty()) null
                        else customModelFallback(currentId, visibleModelItems, profileBackend, scopeNote(scopeFilter))
                    Text(
                        when {
                            sel.model.isEmpty() && state.serverType != "kimi" -> "跟随 CLI 默认"
                            sel.modelIsDefault -> modelDisplayName(state, sel.model) + "（默认）"
                            custom != null -> "⚠ " + custom.model + "（自定义）"
                            else -> modelDisplayName(state, currentId)
                        },
                        style = MetadataTextStyle
                    )
                }
                QuietMenu(expanded = modelMenu, onDismissRequest = { modelMenu = false }) {
                    // 桥主机首位固定「跟随 CLI 默认」（model=""→bridge 不下发 --model）；官方 kimi 主机维持全局偏好，不提供该选项
                    // ALLOWLIST 下仅在 CLI 默认解析在池内（default_model 可解析且在白名单）时提供
                    val cliDefaultOffered = state.serverType != "kimi" &&
                        (state.modelPoolPolicyMode != "allowlist" ||
                            (state.modelPoolDefaultModel.isNotEmpty() &&
                                visibleModelItems.any { it.model == state.modelPoolDefaultModel }))
                    if (cliDefaultOffered) {
                        QuietMenuItem(
                            text = { Text("跟随 CLI 默认", fontSize = 13.sp) },
                            onClick = {
                                modelMenu = false
                                if (profile.model.isNotEmpty()) {
                                    patchProfile(state, scope, sessionId, JSONObject().put("model", ""), profile.copy(model = ""))
                                }
                            }
                        )
                    }
                    // 兜底：当前已选模型被后端过滤掉（历史对话选了别的后端的模型）→ 置顶「自定义（当前值）」
                    // 附警示，可保留可改选，不静默切换
                    val currentModel = profile.model.ifEmpty { state.model.takeIf { state.serverType == "kimi" }.orEmpty() }
                    val custom = customModelFallback(currentModel, visibleModelItems, profileBackend, scopeNote(scopeFilter))
                    if (custom != null) {
                        QuietMenuItem(
                            text = {
                                Column {
                                    Text("${custom.model}（自定义，当前值）", fontSize = 13.sp)
                                    Text(custom.warning, fontSize = 11.sp, color = StatusWarning)
                                }
                            },
                            onClick = { modelMenu = false }
                        )
                    }
                    if (visibleModelItems.isNotEmpty()) {
                        for (item in visibleModelItems) {
                            QuietMenuItem(
                                text = { Text(item.displayName, fontSize = 13.sp) },
                                onClick = {
                                    modelMenu = false
                                    if (item.model != profile.model) {
                                        patchProfile(state, scope, sessionId, JSONObject().put("model", item.model), profile.copy(model = item.model))
                                    }
                                }
                            )
                        }
                    } else if (state.modelPoolEmpty || state.modelItems.isNotEmpty()) {
                        // 空池降级（OPEN/未配置且桥 /models 也空）：两路皆空 CLI 默认可用态——
                        // 不回退内置预设（预设可能是未授权模型），只提示并以「跟随 CLI 默认」运行
                        // （池/桥条目全被后端过滤时同样不回落内置预设——预设属于 kimi 后端，显示即误导）
                        QuietMenuItem(
                            text = { Text("模型池为空（以 CLI 默认运行）", fontSize = 13.sp) },
                            onClick = {}
                        )
                    } else {
                        for (m in MODEL_OPTIONS) {
                            QuietMenuItem(
                                text = { Text(m, fontSize = 13.sp) },
                                onClick = {
                                    modelMenu = false
                                    if (m != profile.model) {
                                        patchProfile(state, scope, sessionId, JSONObject().put("model", m), profile.copy(model = m))
                                    }
                                }
                            )
                        }
                    }
                }
                }
            }

            // 目标模式
            if (profile.goalObjective.isEmpty()) {
                QuietButton(onClick = { goalDialog = true }) { Text("＋目标") }
            } else {
                Text(
                    "目标:${profile.goalObjective.take(12)}${if (profile.goalObjective.length > 12) "…" else ""}",
                    style = MetadataTextStyle
                )
                QuietButton(onClick = { patchProfile(state, scope, sessionId, JSONObject().put("goal_control", "pause"), profile) }) { Text("暂停") }
                QuietButton(onClick = { patchProfile(state, scope, sessionId, JSONObject().put("goal_control", "resume"), profile) }) { Text("恢复") }
                QuietButton(onClick = { patchProfile(state, scope, sessionId, JSONObject().put("goal_control", "cancel"), profile.copy(goalObjective = "")) }) {
                    Text("取消")
                }
            }
        }
    }

    if (planAutoDialog) {
        AlertDialog(
            modifier = Modifier.dialogShadow(),
            shape = ShapeXl,
            containerColor = SurfaceOverlay,
            tonalElevation = 0.dp,
            onDismissRequest = { planAutoDialog = false },
            title = { Text("计划模式与完全放权") },
            text = { Text("计划模式会盖住完全放权：Claude 每步仍需审批。是否同时关闭计划模式？") },
            confirmButton = {
                PrimaryButton(
                    onClick = {
                        planAutoDialog = false
                        val profile = state.sessionProfile ?: return@PrimaryButton
                        patchProfile(
                            state, scope, sessionId,
                            JSONObject().put("plan_mode", false).put("permission_mode", "auto"),
                            profile.copy(planMode = false, permissionMode = "auto")
                        )
                    }
                ) { Text("同时关闭并放权") }
            },
            dismissButton = {
                Row {
                    QuietButton(onClick = { planAutoDialog = false; autoWarn = true }) {
                        Text("仅开启放权（保持计划模式）")
                    }
                    QuietButton(onClick = { planAutoDialog = false }) { Text("取消") }
                }
            }
        )
    }

    if (autoWarn) {
        AlertDialog(
            modifier = Modifier.dialogShadow(),
            shape = ShapeXl,
            containerColor = SurfaceOverlay,
            tonalElevation = 0.dp,
            onDismissRequest = { autoWarn = false },
            title = { Text("完全放权") },
            text = { Text("agent 可直接修改、删除文件并执行任意命令，不再逐条征求你的同意。确定开启？") },
            confirmButton = {
                PrimaryButton(
                    onClick = {
                        autoWarn = false
                        val profile = state.sessionProfile ?: return@PrimaryButton
                        patchProfile(state, scope, sessionId, JSONObject().put("permission_mode", "auto"), profile.copy(permissionMode = "auto"))
                    }
                ) { Text("确定开启") }
            },
            dismissButton = { QuietButton(onClick = { autoWarn = false }) { Text("取消") } }
        )
    }

    if (goalDialog) {
        var goalText by remember { mutableStateOf("") }
        AlertDialog(
            modifier = Modifier.dialogShadow(),
            shape = ShapeXl,
            containerColor = SurfaceOverlay,
            tonalElevation = 0.dp,
            onDismissRequest = { goalDialog = false },
            title = { Text("设定目标") },
            text = {
                OutlinedTextField(
                    value = goalText,
                    onValueChange = { goalText = it },
                    placeholder = { Text("描述这个会话要完成的目标…", color = TextTertiary) },
                    textStyle = MaterialTheme.typography.bodyMedium,
                    shape = ShapeMd,
                    colors = glassTextFieldColors(),
                    maxLines = 4
                )
            },
            confirmButton = {
                PrimaryButton(
                    onClick = {
                        goalDialog = false
                        val text = goalText.trim()
                        val profile = state.sessionProfile ?: return@PrimaryButton
                        patchProfile(state, scope, sessionId, JSONObject().put("goal_objective", text), profile.copy(goalObjective = text))
                    },
                    enabled = goalText.isNotBlank()
                ) { Text("创建") }
            },
            dismissButton = { QuietButton(onClick = { goalDialog = false }) { Text("取消") } }
        )
    }
}
