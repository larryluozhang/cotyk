package com.kimi.desktop

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

@Composable
private fun FederationHeading(text: String, trailing: @Composable RowScope.() -> Unit = {}) {
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Text(text, style = CotykTypography.panelTitle, color = TextPrimary, modifier = Modifier.weight(1f))
        trailing()
    }
}

@Composable
private fun FieldLabel(text: String) {
    Text(text, style = CotykTypography.label, color = TextSecondary)
}

@Composable
private fun FederationStatus(message: String?, error: Boolean = false) {
    if (message != null) {
        Text(message, style = CotykTypography.metadata, color = if (error) StatusDanger else TextSecondary)
    }
}

@Composable
private fun FederationTextField(
    value: String,
    onValueChange: (String) -> Unit,
    label: String,
    modifier: Modifier = Modifier,
    secret: Boolean = false,
    placeholder: String? = null
) {
    OutlinedTextField(
        value = value,
        onValueChange = onValueChange,
        label = { Text(label) },
        placeholder = placeholder?.let { { Text(it) } },
        singleLine = true,
        visualTransformation = if (secret) PasswordVisualTransformation() else androidx.compose.ui.text.input.VisualTransformation.None,
        colors = glassTextFieldColors(),
        textStyle = if (secret) CotykTypography.body else CotykTypography.body.copy(color = TextPrimary),
        modifier = modifier.fillMaxWidth()
    )
}

@Composable
private fun ChoiceField(label: String, value: String, options: List<String>, onChange: (String) -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    Column(Modifier.fillMaxWidth()) {
        FieldLabel(label)
        Box {
            QuietButton(onClick = { expanded = true }, modifier = Modifier.fillMaxWidth()) {
                Text(value.ifEmpty { "未设置" }, modifier = Modifier.weight(1f))
                Text("▾")
            }
            QuietMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
                options.forEach { option ->
                    DropdownMenuItem(text = { Text(option) }, onClick = { expanded = false; onChange(option) })
                }
            }
        }
    }
}

/** 字段标签表按后端分组：codex 含沙箱/审批/上下文窗口专有键；
 *  kimi/claude 只渲染 model 与 model_provider，不再硬套 codex 通用表。 */
private fun configLabels(backend: String): Map<String, String> = when (backend) {
    "kimi" -> mapOf(
        "model" to "模型 model",
        "model_provider" to "模型提供方 model_provider"
    )
    "claude" -> mapOf(
        "model" to "模型 model",
        "model_provider" to "模型提供方 model_provider（只读）"
    )
    else -> mapOf(
        "model" to "模型 model",
        "model_provider" to "模型提供方 model_provider",
        "sandbox_mode" to "沙箱模式 sandbox_mode",
        "approval_policy" to "审批策略 approval_policy",
        "model_context_window" to "上下文窗口 model_context_window"
    )
}

@Composable
fun CliConfigPanel(state: AppState) {
    var profileId by remember(state.activeProfileId) { mutableStateOf(state.activeProfileId) }
    val profile = state.profiles.firstOrNull { it.id == profileId } ?: state.activeProfile()
    // backend 只读自动跟随：从选中主机档案的 route/name 解析（host:backend），切主机自动重解析
    val backend = remember(profile?.id, profile?.route, profile?.name, profile?.type) {
        FederationApi.resolveBackend(profile)
    }
    var config by remember { mutableStateOf<FederationApi.CliConfig?>(null) }
    var availableModels by remember { mutableStateOf<List<Api.ModelItem>>(emptyList()) }
    var modelsError by remember { mutableStateOf<String?>(null) }
    var loading by remember { mutableStateOf(false) }
    var saving by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var savedMessage by remember { mutableStateOf<String?>(null) }
    var showReadOnly by remember { mutableStateOf(false) }
    val drafts = remember { mutableStateMapOf<String, String>() }
    var secretKey by remember { mutableStateOf("OPENAI_API_KEY") }
    var secretValue by remember { mutableStateOf("") }
    var secretSaving by remember { mutableStateOf(false) }
    var secretMessage by remember { mutableStateOf<String?>(null) }
    var configuredSecrets by remember { mutableStateOf<Map<String, Boolean>>(emptyMap()) }
    val configScope = "${profile?.id.orEmpty()}:$backend"
    val scope = rememberCoroutineScope()

    suspend fun load() {
        if (profile == null) return
        loading = true
        error = null
        savedMessage = null
        modelsError = null
        try {
            // IO 只负责网络/磁盘；失败文案等 Compose 状态回到 UI 线程再写
            var modelsFailure: String? = null
            val (loaded, models) = withContext(Dispatchers.IO) {
                val cfg = FederationApi.loadCliConfig(profile, backend)
                val m = try {
                    Api.listModelsForProfile(profile)
                } catch (e: Exception) {
                    AppLog.error("FEDERATION", "读取模型清单失败", e)
                    modelsFailure = e.message ?: "读取模型清单失败"
                    emptyList()
                }
                cfg to m
            }
            modelsFailure?.let { modelsError = it }
            config = loaded
            availableModels = models
            drafts.clear()
            loaded.values.forEach { (key, value) -> drafts[key] = value }
        } catch (e: Exception) {
            config = null
            availableModels = emptyList()
            error = e.message ?: "读取配置失败"
        } finally {
            loading = false
        }
    }

    // 切主机即按新解析的 backend 重载该后端的 cli-config 与模型清单
    LaunchedEffect(profile?.id) {
        configuredSecrets = emptyMap()
        secretValue = ""
        secretMessage = null
        load()
    }

    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FederationHeading("配置中心") {
            QuietButton(onClick = { scope.launch { load() } }, enabled = !loading && profile != null) {
                Text(if (loading) "读取中…" else "刷新")
            }
        }
        Text("修改所选主机的 CLI 配置；服务端仅接受白名单字段，其他内容保持脱敏只读。", style = CotykTypography.metadata, color = TextTertiary)
        if (state.profiles.size > 1) {
            var profileMenu by remember { mutableStateOf(false) }
            Box {
                QuietButton(onClick = { profileMenu = true }) {
                    Text("主机：${profile?.name ?: "未配置"}"); Text(" ▾")
                }
                QuietMenu(profileMenu, { profileMenu = false }) {
                    state.profiles.forEach { item ->
                        DropdownMenuItem(text = { Text(item.name) }, onClick = { profileMenu = false; profileId = item.id })
                    }
                }
            }
        }
        // backend 由主机档案自动解析，只读展示（命名即后端：mac:codex / x1:claude / x1:kimi）
        Column(Modifier.fillMaxWidth()) {
            FieldLabel("CLI backend（随主机档案自动识别）")
            Text(backend, style = CotykTypography.body, color = TextPrimary)
            Text("由主机档案名决定（host:backend），不可单独修改", style = CotykTypography.metadata, color = TextTertiary)
        }
        FederationStatus(error, true)
        modelsError?.let { Text("模型清单不可用：$it（下拉仅显示当前值）", style = CotykTypography.metadata, color = StatusWarning) }
        if (config == null && !loading && error == null) Text("暂无配置", style = CotykTypography.body, color = TextSecondary)

        config?.let { loaded ->
            val labels = configLabels(backend)
            val visible = FederationApi.visibleFieldsFor(backend)
            // 模型清单空（拉取失败/后端无清单）时中性提示，不把当前值当「不在可用清单」假警告
            val modelListUnavailable = availableModels.isEmpty() && modelsError == null
            if (modelListUnavailable) {
                Text("该主机的模型清单暂不可用（模型下拉仅显示当前值）", style = CotykTypography.metadata, color = StatusInfo)
            }
            visible.forEach { key ->
                val current = drafts[key] ?: loaded.values[key].orEmpty()
                val readOnly = key in FederationApi.readOnlyFieldsFor(backend)
                val label = labels[key] ?: key
                when (key) {
                    "model" -> {
                        val (options, _) = FederationApi.modelOptions(availableModels, current)
                        if (readOnly) {
                            Text(label, style = CotykTypography.label, color = TextSecondary)
                            Text(current.ifEmpty { "未设置" }, style = CotykTypography.body, color = TextPrimary)
                        } else {
                            ChoiceField(label, current, options) { drafts[key] = it }
                        }
                        // 清单为空时 modelWarning 已返回 null（不误报）；仅真越界才警告
                        FederationApi.modelWarning(availableModels, current)?.let {
                            Text(it, style = CotykTypography.metadata, color = StatusWarning)
                        }
                        val currentProvider = drafts["model_provider"] ?: loaded.values["model_provider"].orEmpty()
                        FederationApi.providerMismatchWarning(availableModels, current, currentProvider)?.let {
                            Text(it, style = CotykTypography.metadata, color = StatusWarning)
                        }
                    }
                    "model_provider" -> {
                        if (readOnly) {
                            Text(label, style = CotykTypography.label, color = TextSecondary)
                            Text(current.ifEmpty { "未设置" }, style = CotykTypography.body, color = TextPrimary)
                        } else {
                            ChoiceField(label, current,
                                FederationApi.providerOptions(backend, availableModels, current)) { drafts[key] = it }
                        }
                    }
                    "sandbox_mode" -> ChoiceField(label, current,
                        (listOf(current, "read-only", "workspace-write", "danger-full-access")).distinct()) { drafts[key] = it }
                    "approval_policy" -> ChoiceField(label, current,
                        (listOf(current, "untrusted", "on-failure", "on-request", "never")).distinct()) { drafts[key] = it }
                    else -> FederationTextField(current, { drafts[key] = it }, label)
                }
            }
            val changed = loaded.values.any { (key, value) -> drafts[key] != value } ||
                drafts.keys.any { it !in loaded.values }
            Row(verticalAlignment = Alignment.CenterVertically) {
                PrimaryButton(
                    enabled = changed && !saving,
                    onClick = {
                        if (profile == null) return@PrimaryButton
                        saving = true
                        error = null
                        savedMessage = null
                        scope.launch {
                            try {
                                val updates = drafts.filter { (key, value) -> loaded.values[key] != value }
                                config = withContext(Dispatchers.IO) { FederationApi.saveCliConfig(profile, backend, updates) }
                                savedMessage = "已保存并重新读取服务端配置"
                            } catch (e: Exception) {
                                error = e.message ?: "保存失败"
                            } finally {
                                saving = false
                            }
                        }
                    }
                ) { Text(if (saving) "保存中…" else "保存更改") }
                Spacer(Modifier.width(8.dp))
                QuietButton(enabled = !saving, onClick = { drafts.clear(); loaded.values.forEach { (k, v) -> drafts[k] = v } }) { Text("还原") }
                savedMessage?.let { Text("✓ $it", style = CotykTypography.metadata, color = StatusSuccess) }
            }
            if (loaded.restartPending || savedMessage != null) {
                Text(
                    if (loaded.restartPending) "● 重启待生效：配置已写入；运行中的会话不会中断，将在空闲重启后使用新配置。"
                    else "● 配置已写入；当前无需等待空闲重启。新配置是否被现有进程采用取决于 CLI。",
                    style = CotykTypography.body,
                    color = if (loaded.restartPending) StatusWarning else StatusInfo
                )
            }
            QuietButton(onClick = { showReadOnly = !showReadOnly }) { Text(if (showReadOnly) "收起脱敏配置" else "查看其他脱敏配置（只读）") }
            if (showReadOnly) {
                Column(Modifier.fillMaxWidth().heightIn(max = 200.dp).verticalScroll(rememberScrollState())) {
                    if (loaded.nested.isEmpty()) Text("无其他字段", style = CotykTypography.metadata, color = TextTertiary)
                    loaded.nested.forEach { (key, value) ->
                        Text("$key = $value", style = CotykTypography.code, color = TextTertiary, modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp))
                        HorizontalDivider(color = BorderSubtle)
                    }
                }
            }
        }

        HorizontalDivider(color = BorderSubtle)
        Text("密钥", style = CotykTypography.label, color = TextPrimary)
        Text("写入后不保存、不回显明文；服务端只返回 configured 状态。", style = CotykTypography.metadata, color = TextTertiary)
        Row(verticalAlignment = Alignment.Top) {
            FederationTextField(secretKey, { secretKey = it.uppercase() }, "密钥名称（如 OPENAI_API_KEY）", Modifier.weight(1f))
            Spacer(Modifier.width(8.dp))
            FederationTextField(secretValue, { secretValue = it }, "新密钥", Modifier.weight(1f), secret = true)
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            PrimaryButton(
                enabled = secretKey.matches(Regex("[A-Z][A-Z0-9_]*")) && secretValue.isNotEmpty() && !secretSaving && profile != null,
                onClick = {
                    if (profile == null) return@PrimaryButton
                    secretSaving = true
                    error = null
                    secretMessage = null
                    val key = secretKey
                    scope.launch {
                        try {
                            val configured = withContext(Dispatchers.IO) { FederationApi.putSecret(profile, backend, key, secretValue) }
                            if (!configured) throw IllegalStateException("服务端未确认 configured")
                            secretValue = ""
                            configuredSecrets = configuredSecrets + (key to true)
                            secretMessage = "密钥已配置"
                        } catch (e: Exception) {
                            error = e.message ?: "密钥写入失败"
                        } finally {
                            secretSaving = false
                        }
                    }
                }
            ) { Text(if (secretSaving) "写入中…" else "写入密钥") }
            configuredSecrets[secretKey]?.let { Text("✓ 已配置（明文不可读取）", style = CotykTypography.label, color = StatusSuccess) }
            secretMessage?.let { Text("✓ $it；等待新进程使用", style = CotykTypography.metadata, color = TextSecondary) }
        }
    }
}

@Composable
fun DevicePanel(state: AppState) {
    val profile = state.activeProfile()
    var devices by remember { mutableStateOf<List<FederationApi.Device>>(emptyList()) }
    var loading by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var pairing by remember { mutableStateOf<FederationApi.Pairing?>(null) }
    var pairingStarting by remember { mutableStateOf(false) }
    var remaining by remember { mutableStateOf(0) }
    var revokeTarget by remember { mutableStateOf<FederationApi.Device?>(null) }
    var revoking by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    suspend fun load() {
        if (profile == null) return
        loading = true
        error = null
        try {
            devices = withContext(Dispatchers.IO) { FederationApi.listDevices(profile) }
        } catch (e: Exception) {
            error = e.message ?: "读取设备失败"
        } finally { loading = false }
    }

    LaunchedEffect(profile?.id) { load() }
    LaunchedEffect(pairing?.id) {
        val current = pairing ?: return@LaunchedEffect
        remaining = current.expiresInSeconds
        while (isActive && remaining > 0) {
            delay(1_000)
            remaining--
        }
    }

    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FederationHeading("设备管理") {
            QuietButton(enabled = !loading && profile != null, onClick = { scope.launch { load() } }) { Text("刷新") }
            PrimaryButton(enabled = !pairingStarting && profile != null, onClick = {
                if (profile == null) return@PrimaryButton
                pairingStarting = true
                error = null
                scope.launch {
                    try {
                        pairing = withContext(Dispatchers.IO) { FederationApi.startPairing(profile) }
                    } catch (e: Exception) { error = e.message ?: "创建配对失败" }
                    finally { pairingStarting = false }
                }
            }) { Text(if (pairingStarting) "生成中…" else "配对新设备") }
        }
        Text("当前主机：${profile?.name ?: "未配置"}。设备使用独立身份；吊销后该设备 token 立即失效。", style = CotykTypography.metadata, color = TextTertiary)
        FederationStatus(error, true)
        if (!loading && devices.isEmpty() && error == null) Text("暂无已配对设备", style = CotykTypography.body, color = TextSecondary)
        devices.forEach { device ->
            Row(Modifier.fillMaxWidth().heightIn(min = 56.dp).padding(vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text(device.name, style = CotykTypography.body, color = TextPrimary)
                    Text("角色 ${device.role} · 最近活跃 ${FederationApi.displayTimestamp(device.lastSeenAt)}（北京时间）", style = CotykTypography.metadata, color = TextTertiary)
                }
                Text(if (device.status == "active") "● 活跃" else "■ 已吊销", style = CotykTypography.label,
                    color = if (device.status == "active") StatusSuccess else TextTertiary)
                QuietButton(enabled = device.status == "active" && !revoking, onClick = { revokeTarget = device }) { Text("吊销", color = StatusDanger) }
            }
            HorizontalDivider(color = BorderSubtle)
        }
    }

    pairing?.let { current ->
        AlertDialog(
            onDismissRequest = { pairing = null },
            title = { Text("配对新设备", style = CotykTypography.panelTitle) },
            text = {
                Row {
                    if (remaining > 0) QrCodeImage(current.qrPayload, size = 220.dp)
                    else Text("二维码已过期，请重新生成", style = CotykTypography.body, color = StatusWarning, modifier = Modifier.width(220.dp))
                    Spacer(Modifier.width(16.dp))
                    Column(Modifier.weight(1f).heightIn(max = 400.dp).verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        Text(if (remaining > 0) "有效期 %d:%02d".format(remaining / 60, remaining % 60) else "已过期",
                            style = CotykTypography.panelTitle, color = if (remaining > 0) StatusWarning else StatusDanger)
                        Text("用已支持 COTYK 配对的移动设备扫码。请勿转发二维码或 secret；secret 仅可使用一次。", style = CotykTypography.body, color = TextSecondary)
                        Text("配对 ID：${current.id}", style = CotykTypography.code, color = TextTertiary)
                        Text("Secret：${current.secret}", style = CotykTypography.code, color = TextPrimary)
                        Text("人工核对桥公钥指纹：", style = CotykTypography.label, color = TextSecondary)
                        Text(current.fingerprint, style = CotykTypography.code, color = TextPrimary)
                        Text("移动设备扫码后会调用配对完成接口；本窗口不代替移动设备生成设备私钥。完成后刷新设备表确认。", style = CotykTypography.metadata, color = TextTertiary)
                    }
                }
            },
            confirmButton = {
                PrimaryButton(enabled = !pairingStarting, onClick = {
                    if (profile == null) return@PrimaryButton
                    pairingStarting = true
                    error = null
                    scope.launch {
                        try { pairing = withContext(Dispatchers.IO) { FederationApi.startPairing(profile) } }
                        catch (e: Exception) { error = e.message ?: "创建配对失败" }
                        finally { pairingStarting = false }
                    }
                }) { Text(if (remaining > 0) "重新生成" else "重新生成二维码") }
            },
            dismissButton = {
                QuietButton(onClick = { pairing = null; scope.launch { load() } }) { Text("完成") }
            }
        )
    }

    revokeTarget?.let { device ->
        AlertDialog(
            onDismissRequest = { if (!revoking) revokeTarget = null },
            title = { Text("吊销「${device.name}」？") },
            text = { Text("该设备的 token 会立即失效（后续请求返回 401）。此操作无法撤销；需要重新配对。", style = CotykTypography.body) },
            confirmButton = {
                PrimaryButton(enabled = !revoking, onClick = {
                    if (profile == null) return@PrimaryButton
                    revoking = true
                    scope.launch {
                        try {
                            devices = withContext(Dispatchers.IO) { FederationApi.revokeDevice(profile, device.id) }
                            revokeTarget = null
                        } catch (e: Exception) { error = e.message ?: "吊销失败"; revokeTarget = null }
                        finally { revoking = false }
                    }
                }) { Text(if (revoking) "吊销中…" else "确认吊销") }
            },
            dismissButton = { QuietButton(enabled = !revoking, onClick = { revokeTarget = null }) { Text("取消") } }
        )
    }
}

@Composable
fun BridgeDirectoryPanel(state: AppState) {
    var registryUrl by remember { mutableStateOf(Prefs.registryUrl()) }
    var realm by remember { mutableStateOf(Prefs.registryRealm()) }
    var token by remember { mutableStateOf(Prefs.registryToken()) }
    var bridges by remember { mutableStateOf<List<FederationApi.Bridge>>(emptyList()) }
    var loading by remember { mutableStateOf(false) }
    var loaded by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    suspend fun load() {
        loading = true
        error = null
        try {
            Prefs.setRegistryConfig(registryUrl, realm, token)
            bridges = withContext(Dispatchers.IO) { FederationApi.listBridges(registryUrl, realm, token) }.bridges
            loaded = true
        } catch (e: Exception) {
            error = e.message ?: "读取桥目录失败"
            bridges = emptyList()
            loaded = false
        } finally { loading = false }
    }

    LaunchedEffect(Unit) { load() }

    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FederationHeading("桥目录") {
            QuietButton(enabled = !loading && registryUrl.isNotBlank() && realm.isNotBlank(), onClick = { scope.launch { load() } }) {
                Text(if (loading) "查询中…" else "刷新目录")
            }
        }
        Text("从注册表只读读取桥身份、能力和心跳状态。主机登记与 Token 签发属服务端管理台（CP-WEB-01）职责，请前往管理台完成；本页不再本地建档。", style = CotykTypography.metadata, color = TextTertiary)
        Row(verticalAlignment = Alignment.Top) {
            FederationTextField(registryUrl, { registryUrl = it }, "注册表地址", Modifier.weight(1.5f))
            Spacer(Modifier.width(8.dp))
            FederationTextField(realm, { realm = it }, "Realm", Modifier.weight(1f))
        }
        FederationTextField(token, { token = it }, "目录 Token（服务端未启用鉴权时留空）", secret = true)
        FederationStatus(error, true)
        if (loaded && bridges.isEmpty()) {
            Text("该 Realm 当前没有注册桥；请核对 Realm，或等待桥向注册表注册与发送心跳。", style = CotykTypography.body, color = TextSecondary)
        }
        bridges.forEach { bridge ->
            val existing = FederationApi.findConfiguredProfile(bridge, state.profiles)
            Column(Modifier.fillMaxWidth().padding(vertical = 6.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text(bridge.hostName, style = CotykTypography.body, color = TextPrimary)
                        Text(bridge.endpoint, style = CotykTypography.code, color = TextTertiary)
                    }
                    Text(if (bridge.online) "● 在线" else "■ 离线", style = CotykTypography.label, color = if (bridge.online) StatusSuccess else StatusWarning)
                    if (existing != null) {
                        Text("✓ 已配置：${existing.name}", style = CotykTypography.label, color = StatusSuccess, modifier = Modifier.padding(horizontal = 12.dp))
                    }
                }
                Text("桥 ID ${bridge.id} · 最近心跳 ${FederationApi.displayEpoch(bridge.lastSeen)}（北京时间）", style = CotykTypography.metadata, color = TextTertiary)
                Text("公钥指纹 ${bridge.fingerprint}", style = CotykTypography.code, color = TextTertiary)
                Text(if (bridge.capabilities.isEmpty()) "能力：未声明" else "能力：" + bridge.capabilities.entries.joinToString(" · ") { "${it.key}=${it.value}" },
                    style = CotykTypography.metadata, color = TextSecondary)
            }
            HorizontalDivider(color = BorderSubtle)
        }
    }
}
