package com.kimi.desktop

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.foundation.layout.width
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch
import java.awt.Desktop
import java.net.URI
import java.io.File

/** 主机类型标签（claude·codex·kimi·官方） */
private fun hostTypeLabel(t: String) = when (t) {
    "claude" -> "claude"
    "codex" -> "codex"
    "kimi" -> "kimi"
    "official" -> "官方"
    else -> t
}

/** 空闲自动刷新档位（秒 → 展示文案）；与 MainScreen 空闲轮询消费同一 Prefs 键 */
private val REFRESH_INTERVAL_OPTIONS = listOf(
    0 to "关闭",
    30 to "30 秒",
    60 to "60 秒",
    300 to "5 分钟"
)

private fun refreshIntervalLabel(sec: Int) =
    REFRESH_INTERVAL_OPTIONS.firstOrNull { it.first == sec }?.second ?: "${sec} 秒"

/** 分组卡片：白 10% 玻璃底 + 白 18% 描边 + 柔和投影，与页面渐变底形成明度差；分组标题 14sp 半粗、次级色 */
@Composable
private fun GroupCard(title: String, icon: String, content: @Composable ColumnScope.() -> Unit) {
    Column(modifier = Modifier.fillMaxWidth().glassCard().padding(20.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(icon, fontSize = 16.sp, color = TextPrimary)
            Spacer(Modifier.width(6.dp))
            Text(title, fontWeight = FontWeight.SemiBold, fontSize = 14.sp, color = TextPrimary)
        }
        Spacer(Modifier.height(12.dp))
        Column(content = content)
    }
}

/** 可折叠分组卡片：标题行可点，右侧 CollapseChevron 指示展开态（沿用主界面折叠体系） */
@Composable
private fun CollapsibleGroupCard(
    title: String,
    icon: String,
    expanded: Boolean,
    onToggle: (Boolean) -> Unit,
    content: @Composable ColumnScope.() -> Unit
) {
    Column(modifier = Modifier.fillMaxWidth().glassCard().padding(20.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth().clickable { onToggle(!expanded) },
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(icon, fontSize = 16.sp, color = TextPrimary)
            Spacer(Modifier.width(6.dp))
            Text(title, fontWeight = FontWeight.SemiBold, fontSize = 14.sp, color = TextPrimary, modifier = Modifier.weight(1f))
            CollapseChevron(expanded = expanded)
        }
        if (expanded) {
            Spacer(Modifier.height(12.dp))
            Column(content = content)
        }
    }
}

/** 折叠行（高级设置组内嵌子区块，如配对设备/桥目录）：行头可点 + CollapseChevron */
@Composable
private fun CollapsibleRow(
    title: String,
    expanded: Boolean,
    onToggle: (Boolean) -> Unit,
    content: @Composable ColumnScope.() -> Unit
) {
    Column(modifier = Modifier.fillMaxWidth()) {
        Row(
            modifier = Modifier.fillMaxWidth().clickable { onToggle(!expanded) }.padding(vertical = 6.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(title, fontWeight = FontWeight.SemiBold, fontSize = 13.sp, color = TextPrimary, modifier = Modifier.weight(1f))
            CollapseChevron(expanded = expanded)
        }
        if (expanded) {
            Spacer(Modifier.height(4.dp))
            Column(content = content)
        }
    }
}

/** 管理台地址：取配对/探测到的账本 manifest 的 ledger_url + /admin；无则 null（按钮隐藏） */
private fun ledgerAdminUrl(visibleHosts: DevicePairing.VisibleHosts?): String? =
    visibleHosts?.ledgerUrl?.trim()?.trimEnd('/')?.takeIf { it.isNotEmpty() }?.plus("/admin")

/** CP-SLIM-1D2：服务端管理台跳转——主机/模型/权限/Token 属服务端职责（CP-WEB-01），本地只读 */
private fun openManagementConsole(url: String) {
    try {
        Desktop.getDesktop().browse(URI(url))
    } catch (e: Exception) {
        AppLog.error("SETTINGS", "打开管理台失败", e)
    }
}

/** 服务端职责项统一提示：职责下沉说明 + 管理台跳转按钮 */
@Composable
private fun ServerManagedHint(text: String, adminUrl: String?) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text(text, fontSize = 11.sp, color = TextTertiary, modifier = Modifier.weight(1f))
        if (adminUrl != null) {
            Spacer(Modifier.width(8.dp))
            QuietButton(onClick = { openManagementConsole(adminUrl) }) { Text("打开管理台", fontSize = 12.sp) }
        }
    }
}

@Composable
fun SettingsScreen(state: AppState) {
    var checkingUpdate by remember { mutableStateOf(false) }
    var updateMsg by remember { mutableStateOf<String?>(null) }
    var updateInfo by remember { mutableStateOf<AppUpdater.UpdateInfo?>(null) }

    var pairingError by remember { mutableStateOf<String?>(null) }
    // 高级设置折叠组：展开状态持久化到 Prefs（重启保留）
    var advancedExpanded by remember { mutableStateOf(Prefs.settingsAdvancedExpanded()) }
    // 空闲自动刷新间隔（秒）：0=关闭，30/60/300；作用于空闲历史轮询与侧边栏会话列表刷新
    var refreshInterval by remember { mutableStateOf(Prefs.refreshIntervalSec()) }
    var refreshMenu by remember { mutableStateOf(false) }
    // 新会话默认值：权限/模型下拉展开态
    var permMenu by remember { mutableStateOf(false) }
    var modelMenu by remember { mutableStateOf(false) }
    // 配置中心 / 设备管理 / 桥目录（高级组内折叠行）
    var cliConfigExpanded by remember { mutableStateOf(false) }
    var devicesExpanded by remember { mutableStateOf(false) }
    var bridgesExpanded by remember { mutableStateOf(false) }
    // 服务端版本联动：设置页打开时探测一次（缓存到本次会话）；两处都无版本字段 → 版本行隐藏、横幅不显示
    var compatBanner by remember { mutableStateOf<ServerVersion.Banner?>(null) }
    var serverVersionInfo by remember { mutableStateOf<ServerVersion.Info?>(ServerVersion.cachedInfo()) }
    // 测试连接：每档案的结果/进行中文案
    val testResults = remember { mutableStateMapOf<String, String>() }
    val testingIds = remember { mutableStateMapOf<String, Boolean>() }
    val scope = rememberCoroutineScope()
    // 本屏可见主机清单快照：管理台地址与刷新清单行共用同一读取，避免重组期间不一致
    val visibleHosts = state.visibleHosts

    androidx.compose.runtime.LaunchedEffect(Unit) {
        ServerVersion.refreshAsync(scope) { banner ->
            compatBanner = banner
            serverVersionInfo = ServerVersion.cachedInfo()
        }
    }

    Surface(modifier = Modifier.fillMaxSize(), color = Canvas, contentColor = TextPrimary) {
        Column(modifier = Modifier.fillMaxSize().padding(16.dp).verticalScroll(rememberScrollState())) {
            Text("设置", style = MaterialTheme.typography.headlineSmall, color = TextPrimary)

            CompatBannerView(compatBanner)

            state.authError?.let {
                Spacer(Modifier.height(8.dp))
                Surface(color = StatusBg, shape = MaterialTheme.shapes.small) {
                    Text(
                        "$it（Token 由服务端管理台维护，请核对或重新签发）",
                        color = StatusText,
                        fontSize = 12.sp,
                        modifier = Modifier.fillMaxWidth().padding(8.dp)
                    )
                }
            }

            // 凭据守卫一次性横幅：拦截到空值覆盖凭据时提示（复用 authError 同款通道，不阻断操作）
            state.credentialGuardNotice?.let { notice ->
                Spacer(Modifier.height(8.dp))
                Surface(color = StatusBg, shape = MaterialTheme.shapes.small) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(notice, color = StatusText, fontSize = 12.sp, modifier = Modifier.weight(1f))
                        QuietButton(onClick = { state.credentialGuardNotice = null }) { Text("知道了") }
                    }
                }
            }

            // Keychain 迁移失败一次性横幅：迁移失败绝不静默当成功（原值保留 + .bak 副本留底）
            state.keychainMigrationNotice?.let { notice ->
                Spacer(Modifier.height(8.dp))
                Surface(color = StatusBg, shape = MaterialTheme.shapes.small) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(notice, color = StatusText, fontSize = 12.sp, modifier = Modifier.weight(1f))
                        QuietButton(onClick = { state.keychainMigrationNotice = null }) { Text("知道了") }
                    }
                }
            }

            // 配对档案收敛一次性横幅：跨形态软删除告知（可恢复）+ 同名异 identity 待用户选择
            state.profileConvergeNotice?.let { notice ->
                Spacer(Modifier.height(8.dp))
                Surface(color = StatusBg, shape = MaterialTheme.shapes.small) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(notice, color = StatusText, fontSize = 12.sp, modifier = Modifier.weight(1f))
                        QuietButton(onClick = { state.profileConvergeNotice = null }) { Text("知道了") }
                    }
                }
            }

            Spacer(Modifier.height(16.dp))

            // ── 1. 主机档案（只读） ─────────────────────────────────────
            // CP-SLIM-1D2：主机与桥 Token 属服务端管理台（CP-WEB-01）职责，
            // 本地删除新增/编辑/删除/导入服务器入口，仅保留只读展示与连接诊断；
            // 当前主机切换是本地运行态选择，不属于档案编辑，保留。
            GroupCard("主机档案", "🖥") {
                ServerManagedHint(
                    "主机与桥 Token 由服务端按设备授权下发（可见主机清单），此处仅存量档案过渡期只读展示；清单外主机不再可配。旧 Native kimi-code 档案已归一移除，本机会话统一走 9102 桥档案。",
                    ledgerAdminUrl(visibleHosts)
                )
                Spacer(Modifier.height(8.dp))
                for (p in state.profiles) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(vertical = 8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        RadioButton(selected = p.id == state.activeProfileId, onClick = {
                            Prefs.setActiveProfile(p.id)
                            state.reloadPrefs()
                        })
                        Column(modifier = Modifier.weight(1f)) {
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                Text(p.name, fontSize = 15.sp, color = TextPrimary)
                                Spacer(Modifier.width(6.dp))
                                Surface(color = SurfaceRaised, contentColor = TextSecondary, shape = MaterialTheme.shapes.small) {
                                    Text(
                                        hostTypeLabel(p.type),
                                        fontSize = 10.sp,
                                        modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp)
                                    )
                                }
                                if (p.id == state.activeProfileId) {
                                    Spacer(Modifier.width(4.dp))
                                    Text("· 当前", fontSize = 11.sp, color = TextPrimary)
                                }
                                if (p.route.isNotEmpty()) {
                                    Spacer(Modifier.width(4.dp))
                                    Surface(color = SurfaceRaised, contentColor = TextSecondary, shape = MaterialTheme.shapes.small) {
                                        Text(
                                            "账本代理",
                                            fontSize = 10.sp,
                                            modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp)
                                        )
                                    }
                                }
                            }
                            Text(
                                if (p.route.isNotEmpty()) "经账本 bridge-proxy/${p.route}" else p.url,
                                fontSize = 12.sp,
                                color = TextSecondary,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                        QuietButton(
                            enabled = testingIds[p.id] != true,
                            onClick = {
                                testingIds[p.id] = true
                                testResults[p.id] = "测试中…"
                                scope.launch {
                                    val r = SettingsConnection.test(p)
                                    testingIds.remove(p.id)
                                    testResults[p.id] = when (r) {
                                        is SettingsConnection.Result.Ok -> "✓ 连接正常（${r.sessionCount} 个会话）"
                                        is SettingsConnection.Result.Fail -> "✗ 连接失败：${r.message}"
                                    }
                                }
                            }
                        ) {
                            Text(if (testingIds[p.id] == true) "…" else "测试")
                        }
                    }
                    testResults[p.id]?.let { msg ->
                        Text(
                            msg,
                            fontSize = 11.sp,
                            color = if (msg.startsWith("✗")) StatusDanger else TextSecondary,
                            modifier = Modifier.padding(start = 40.dp)
                        )
                    }
                    HorizontalDivider(color = MaterialTheme.colorScheme.outline)
                }
            }

            Spacer(Modifier.height(16.dp))

            // ── 2. 配对设备（CP-SLIM-V2-D：输配对码→完成→自动获得可见主机清单） ──
            GroupCard("配对设备", "🔗") { PairingPanel(state, pairingError) { pairingError = it } }

            Spacer(Modifier.height(16.dp))

            // ── 3. 新会话默认值（当前主机；一行两下拉） ─────────────────
            // 权限/模型默认档由服务端 CLI 配置（approval_policy / model）统一定义，
            // 此处为当前主机档案的本地回落默认：仅在该对话服务端尚无运行记录
            //（旧桥或未经桥受理）时生效；对话一旦以某档位运行过，以服务端记录为准。
            run {
                val activeProfile = state.activeProfile()
                GroupCard("新会话默认值", "🧭") {
                    if (activeProfile == null) {
                        Text("暂无主机档案", fontSize = 12.sp, color = TextTertiary)
                        return@GroupCard
                    }
                    Text(
                        "作用于当前主机「${activeProfile.name}」：仅在该对话服务端尚无运行记录时作为回落默认；运行过的对话以服务端记录为准。",
                        fontSize = 11.sp,
                        color = TextTertiary
                    )
                    Spacer(Modifier.height(8.dp))
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("权限", fontSize = 13.sp, color = TextSecondary)
                        Spacer(Modifier.width(8.dp))
                        Box {
                            QuietButton(onClick = { permMenu = true }) {
                                Text(permissionLabel(activeProfile.defaultPermission, state.serverType), fontSize = 13.sp)
                                Text(" ▾", fontSize = 12.sp, color = TextTertiary)
                            }
                            QuietMenu(expanded = permMenu, onDismissRequest = { permMenu = false }) {
                                PERMISSION_OPTIONS.forEach { option ->
                                    QuietMenuItem(
                                        text = { Text(permissionLabel(option, state.serverType)) },
                                        onClick = {
                                            permMenu = false
                                            Prefs.saveProfiles(state.profiles.map {
                                                if (it.id == activeProfile.id) it.copy(defaultPermission = option) else it
                                            })
                                            state.reloadPrefs()
                                        }
                                    )
                                }
                            }
                        }
                        Spacer(Modifier.width(20.dp))
                        Text("模型", fontSize = 13.sp, color = TextSecondary)
                        Spacer(Modifier.width(8.dp))
                        Box {
                            QuietButton(onClick = { modelMenu = true }) {
                                Text(
                                    activeProfile.defaultModel.ifEmpty { "跟随 CLI 默认" },
                                    fontSize = 13.sp,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                                Text(" ▾", fontSize = 12.sp, color = TextTertiary)
                            }
                            QuietMenu(expanded = modelMenu, onDismissRequest = { modelMenu = false }) {
                                val options = listOf("") + (
                                    state.modelItems.map { it.model }.ifEmpty { MODEL_OPTIONS }
                                    )
                                options.forEach { option ->
                                    QuietMenuItem(
                                        text = {
                                            Text(
                                                if (option.isEmpty()) "跟随 CLI 默认" else modelDisplayName(state, option),
                                                maxLines = 1,
                                                overflow = TextOverflow.Ellipsis
                                            )
                                        },
                                        onClick = {
                                            modelMenu = false
                                            Prefs.saveProfiles(state.profiles.map {
                                                if (it.id == activeProfile.id) it.copy(defaultModel = option) else it
                                            })
                                            state.reloadPrefs()
                                        }
                                    )
                                }
                            }
                        }
                    }
                }
            }

            Spacer(Modifier.height(16.dp))

            // ── 4. 高级设置（折叠组，展开状态持久化到 Prefs） ───────────
            CollapsibleGroupCard("高级设置", "🛠", advancedExpanded, {
                advancedExpanded = it
                Prefs.setSettingsAdvancedExpanded(it)
            }) {
                // 空闲自动刷新间隔
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("空闲自动刷新", fontSize = 13.sp, color = TextPrimary)
                        Text(
                            "空闲历史轮询与侧边栏会话列表刷新间隔；工作中轮询固定 15s 不受影响。",
                            fontSize = 11.sp,
                            color = TextTertiary
                        )
                    }
                    Box {
                        QuietButton(onClick = { refreshMenu = true }) {
                            Text(refreshIntervalLabel(refreshInterval), fontSize = 13.sp)
                            Text(" ▾", fontSize = 12.sp, color = TextTertiary)
                        }
                        QuietMenu(expanded = refreshMenu, onDismissRequest = { refreshMenu = false }) {
                            REFRESH_INTERVAL_OPTIONS.forEach { (sec, label) ->
                                QuietMenuItem(
                                    text = { Text(label) },
                                    onClick = {
                                        refreshMenu = false
                                        refreshInterval = sec
                                        Prefs.setRefreshIntervalSec(sec)
                                    }
                                )
                            }
                        }
                    }
                }

                // 打开管理台：指向账本 /admin；manifest 未下发账本地址时隐藏
                ledgerAdminUrl(visibleHosts)?.let { adminUrl ->
                    Spacer(Modifier.height(8.dp))
                    HorizontalDivider(color = BorderSubtle)
                    Spacer(Modifier.height(8.dp))
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(
                            "主机、模型、权限与 Token 由服务端管理台维护。",
                            fontSize = 11.sp,
                            color = TextTertiary,
                            modifier = Modifier.weight(1f)
                        )
                        QuietButton(onClick = { openManagementConsole(adminUrl) }) { Text("打开管理台", fontSize = 12.sp) }
                    }
                }

                // 主机 server-info（本次会话探测缓存；旧服务端无版本字段则隐藏该行）
                serverVersionInfo?.takeIf { it.serverVersion.isNotEmpty() }?.let { info ->
                    Spacer(Modifier.height(8.dp))
                    HorizontalDivider(color = BorderSubtle)
                    Spacer(Modifier.height(8.dp))
                    Text(
                        "主机 server-info：服务端版本 ${info.serverVersion}（${if (info.source == "manifest") "主机 server-info" else "meta"}）",
                        fontSize = 11.sp,
                        color = TextTertiary,
                        modifier = Modifier.testTag("server-version-row")
                    )
                }

                // 刷新清单（可见主机 manifest）
                Spacer(Modifier.height(8.dp))
                HorizontalDivider(color = BorderSubtle)
                Spacer(Modifier.height(8.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        "可见主机清单（配对下发）：${visibleHosts?.hostBackends?.joinToString("、")?.ifEmpty { "未下发" } ?: "尚未拉取"}",
                        fontSize = 11.sp,
                        color = TextTertiary,
                        modifier = Modifier.weight(1f)
                    )
                    QuietButton(onClick = {
                        scope.launch {
                            state.refreshVisibleHosts()
                        }
                    }) { Text("刷新清单", fontSize = 12.sp) }
                }

                // 账本区调试向条目
                Spacer(Modifier.height(8.dp))
                HorizontalDivider(color = BorderSubtle)
                Spacer(Modifier.height(8.dp))
                Text("账本：${state.ledgerUrl}", fontSize = 11.sp, color = TextTertiary)
                Text(
                    "账本地址与令牌经配对自动携带（跟随当前主机 :9300），无需手动配置。",
                    fontSize = 11.sp,
                    color = TextTertiary
                )

                // 账本写操作 Token（对齐安卓设置页）：审批/计划/开启自动合并等写操作使用，
                // 与配对自动携带的读/设备凭证独立；空白不覆盖（凭据守卫），保存即时生效。
                Spacer(Modifier.height(8.dp))
                var ledgerTokenInput by remember { mutableStateOf(Prefs.registryToken()) }
                var ledgerTokenSaved by remember { mutableStateOf(false) }
                Text(
                    "账本写操作 Token（审批/计划/开启自动合并用）",
                    fontSize = 12.sp,
                    color = TextPrimary,
                    modifier = Modifier.testTag("ledger-write-token-label")
                )
                Text(
                    "与配对自动携带的凭证独立；获取路径：服务端 data/dispatcher.token。显示为已存值掩码，空白不会覆盖已存值。",
                    fontSize = 11.sp,
                    color = TextTertiary
                )
                Spacer(Modifier.height(4.dp))
                OutlinedTextField(
                    value = ledgerTokenInput,
                    onValueChange = { ledgerTokenInput = it; ledgerTokenSaved = false },
                    placeholder = { Text("粘贴 dispatcher.token", color = TextTertiary) },
                    singleLine = true,
                    visualTransformation = PasswordVisualTransformation(),
                    modifier = Modifier.fillMaxWidth().testTag("ledger-write-token-input"),
                    colors = glassTextFieldColors()
                )
                Spacer(Modifier.height(4.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    QuietButton(onClick = {
                        // 空白不覆盖：守卫拦截时空白输入静默保留现值，仅非空白且与现值不同才算保存
                        val before = Prefs.registryToken()
                        Prefs.setRegistryToken(ledgerTokenInput)
                        ledgerTokenSaved = Prefs.registryToken() != before
                        ledgerTokenInput = Prefs.registryToken()
                    }) { Text("保存", fontSize = 12.sp) }
                    if (ledgerTokenSaved) {
                        Spacer(Modifier.width(8.dp))
                        Text("已保存，即时生效", fontSize = 11.sp, color = StatusSuccess, modifier = Modifier.testTag("ledger-write-token-saved"))
                    }
                }

                // 配置中心 / 设备管理 / 桥目录：联邦运维面板，折叠收纳
                Spacer(Modifier.height(10.dp))
                HorizontalDivider(color = BorderSubtle)
                Spacer(Modifier.height(4.dp))
                CollapsibleRow("配置中心", cliConfigExpanded, { cliConfigExpanded = it }) {
                    CliConfigPanel(state)
                }
                HorizontalDivider(color = BorderSubtle)
                CollapsibleRow("设备管理", devicesExpanded, { devicesExpanded = it }) {
                    DevicePanel(state)
                }
                HorizontalDivider(color = BorderSubtle)
                CollapsibleRow("桥目录", bridgesExpanded, { bridgesExpanded = it }) {
                    BridgeDirectoryPanel(state)
                }
            }

            Spacer(Modifier.height(16.dp))

            Spacer(Modifier.height(16.dp))

            // ── 5. 关于 ────────────────────────────────────────────────
            GroupCard("关于", "ℹ️") {
                Text(AppVersion.BRAND, fontSize = 18.sp, color = TextPrimary)
                Text(AppVersion.SLOGAN, fontSize = 12.sp, color = TextSecondary)
                Text(AppVersion.SUBTITLE, fontSize = 12.sp, color = TextTertiary)

                Spacer(Modifier.height(8.dp))

                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        "版本 ${AppVersion.CURRENT}",
                        fontSize = 11.sp,
                        color = TextTertiary
                    )
                    QuietButton(
                        onClick = {
                            checkingUpdate = true
                            updateMsg = null
                            AppUpdater.checkLatest { r ->
                                checkingUpdate = false
                                when (r) {
                                    is AppUpdater.CheckResult.Update -> updateInfo = r.info
                                    AppUpdater.CheckResult.None -> updateMsg = "已是最新版本"
                                    is AppUpdater.CheckResult.Error -> updateMsg = r.message
                                }
                            }
                        },
                        enabled = !checkingUpdate
                    ) { Text(if (checkingUpdate) "检查中…" else "检查更新", fontSize = 12.sp) }
                    QuietButton(onClick = {
                        try {
                            Desktop.getDesktop().browse(URI("https://github.com/larryluozhang/cotyk"))
                        } catch (e: Exception) {
                            AppLog.error("ABOUT", "打开 GitHub 仓库失败", e)
                        }
                    }) { Text("GitHub 仓库", fontSize = 12.sp) }
                }
                updateMsg?.let {
                    Text(it, fontSize = 11.sp, color = TextSecondary)
                }
            }
        }
    }

    updateInfo?.let { info ->
        UpdateDialog(info, onDismiss = { updateInfo = null })
    }

    // 桥归一一次性迁移提示（启动检测到旧 Native 配置并自动清理后展示；确认即关闭，不再弹）
    if (state.bridgeUnifiedNotice) {
        AlertDialog(
            onDismissRequest = { state.bridgeUnifiedNotice = false },
            confirmButton = {
                Button(onClick = { state.bridgeUnifiedNotice = false }) { Text("知道了") }
            },
            title = { Text("kimi 桥已归一") },
            text = { Text("kimi 桥已归一，会话已并入 Mac kimi code。本机会话统一从 9102 桥档案加载，旧的 Native kimi-code 档案已自动移除。") }
        )
    }
}

/** CP-SLIM-V2-D：设备配对面板。
 *  未配对：输入管理台下发的配对码（pairing_id+secret，兼容 qr_payload JSON / "id:secret"）→
 *  完成配对 → 自动拉取并应用可见主机清单。
 *  已配对：展示设备身份与可见主机清单，提供「刷新清单」「重新配对」。 */
@Composable
private fun PairingPanel(state: AppState, error: String?, setError: (String?) -> Unit) {
    var code by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    val paired = Prefs.devicePaired()
    val visible = state.visibleHosts

    if (paired) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(
                "设备 ${Prefs.deviceId().take(12)}… · 角色 ${Prefs.deviceRole().ifEmpty { "viewer" }}",
                fontSize = 13.sp, color = TextPrimary, modifier = Modifier.weight(1f)
            )
            QuietButton(enabled = !busy, onClick = {
                busy = true
                scope.launch {
                    state.refreshVisibleHosts()
                    busy = false
                }
            }) { Text(if (busy) "刷新中…" else "刷新清单") }
            Spacer(Modifier.width(8.dp))
            QuietButton(onClick = {
                Prefs.clearDevice()
                state.visibleHosts = null
                setError(null)
                state.reloadPrefs()
            }) { Text("重新配对") }
        }
        Text(
            "已配对桥：${Prefs.deviceBridgeUrl().ifEmpty { runCatching { Prefs.serverUrl() }.getOrElse { "<${it.message}>" } }}",
            fontSize = 11.sp, color = TextTertiary, modifier = Modifier.padding(top = 4.dp)
        )
        when {
            visible != null && visible.hostBackends.isNotEmpty() -> {
                Text(
                    "可见主机（${visible.source}）：${visible.hostBackends.joinToString("、")}",
                    fontSize = 12.sp, color = TextSecondary, modifier = Modifier.padding(top = 4.dp)
                )
            }
            visible != null -> Text(
                "服务端未下发主机清单（按角色默认本桥可用）",
                fontSize = 12.sp, color = TextSecondary, modifier = Modifier.padding(top = 4.dp)
            )
            state.visibleHostsError != null -> Text(
                "清单拉取失败：${state.visibleHostsError}",
                fontSize = 12.sp, color = StatusDanger, modifier = Modifier.padding(top = 4.dp)
            )
            else -> Text(
                "尚未拉取清单，点击「刷新清单」同步服务端授权主机。",
                fontSize = 12.sp, color = TextSecondary, modifier = Modifier.padding(top = 4.dp)
            )
        }
        Spacer(Modifier.height(10.dp))
        HorizontalDivider(color = BorderSubtle)
        Spacer(Modifier.height(8.dp))
        // ADR-DEVICE-ENROLLMENT-001：已入网 client 凭证代发——生成新配对码给下一位设备
        // （限自己 realm 的 client 码，服务端 403 裁决），二维码 + 短码展示，一次性。
        AddDeviceDelegate(state)
        return
    }

    // ADR-DEVICE-ENROLLMENT-001：配对短码（COTYK-PAIR-XXXX-XXXX）一键入网——
    // redeem（短码即凭证）→ 设备凭证 → manifest → 自动写 host_profiles/账本/realm。
    // 深链 cotyk://pair?code=… 由 Main 注入 state.pendingPairingDeepLink，App 级配对确认对话框
    // （MainScreen）统一消费；本面板打开时深链确认后自动填入短码，行为与手动粘贴一致。
    Text(
        "粘贴配对短码（或点 cotyk:// 深链自动填入）完成设备入网：自动写入主机档案、账本与 realm 配置。",
        fontSize = 12.sp, color = TextSecondary
    )
    Spacer(Modifier.height(8.dp))
    OutlinedTextField(
        value = code,
        onValueChange = { code = it },
        placeholder = { Text("COTYK-PAIR-XXXX-XXXX", color = TextTertiary) },
        singleLine = true,
        modifier = Modifier.fillMaxWidth(),
        colors = glassTextFieldColors()
    )
    Spacer(Modifier.height(8.dp))

    fun startEnroll(rawInput: String) {
        setError(null)
        val parsed = PairingEnrollment.parseInput(rawInput)
        if (parsed == null) {
            setError("配对码格式不识别：请输入 COTYK-PAIR-XXXX-XXXX 短码，或粘贴 qr_payload JSON / cotyk:// 深链")
            return
        }
        busy = true
        scope.launch {
            try {
                val ledgerBase = PairingEnrollment.deriveLedgerBase(parsed.serverBaseUrl, Prefs.inboxUrl())
                val summary = kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
                    PairingEnrollment.enroll(ledgerBase, parsed.code)
                }
                AppLog.log("ENROLL", "入网完成 realm=${summary.realmId} hosts=${summary.hostsWritten}")
                code = ""
                state.reloadPrefs()
                state.consumeProfileConvergeReport()
                state.refreshVisibleHosts()
            } catch (e: Exception) {
                AppLog.error("ENROLL", "设备入网失败", e)
                setError(e.message ?: e.javaClass.simpleName)
            } finally {
                busy = false
            }
        }
    }

    Row(verticalAlignment = Alignment.CenterVertically) {
        QuietButton(enabled = !busy && code.isNotBlank(), onClick = { startEnroll(code) }) {
            Text(if (busy) "入网中…" else "完成配对")
        }
    }
    error?.let {
        Text(it, fontSize = 12.sp, color = StatusDanger, modifier = Modifier.padding(top = 4.dp))
    }
}

/** 更新对话框：设置页手动检查与启动自动检查共用；下载校验后 installAndRelaunch——macOS 退出脚本重装 DMG，Windows 退出由接力 bat 跑 msiexec /passive 并重开 */
@Composable
fun UpdateDialog(info: AppUpdater.UpdateInfo, onDismiss: () -> Unit) {
    var downloading by remember { mutableStateOf(false) }
    var progressText by remember { mutableStateOf("") }
    var downloadedFile by remember { mutableStateOf<File?>(null) }
    var error by remember { mutableStateOf<String?>(null) }

    when {
        error != null -> AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text("更新失败") },
            text = { Text(error!!, fontSize = 13.sp) },
            confirmButton = { QuietButton(onClick = onDismiss) { Text("关闭") } }
        )
        downloadedFile != null -> AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text("下载完成") },
            text = {
                Text(
                    if (AppUpdater.isWindows)
                        "新版本 ${info.version} 已下载并通过校验。点击「立即安装」后应用将退出，由安装程序接力完成更新并自动重新打开（期间可能弹一次系统授权）。"
                    else
                        "新版本 ${info.version} 已下载并通过校验。点击「立即安装」后应用将退出并自动重装。",
                    fontSize = 13.sp
                )
            },
            confirmButton = {
                Button(onClick = { AppUpdater.installAndRelaunch(downloadedFile!!) }) { Text("立即安装") }
            },
            dismissButton = { QuietButton(onClick = onDismiss) { Text("稍后") } }
        )
        downloading -> AlertDialog(
            onDismissRequest = { },
            title = { Text("正在下载更新") },
            text = { Text(progressText, fontSize = 13.sp) },
            confirmButton = { }
        )
        else -> AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text("发现新版本 ${info.version}") },
            text = {
                Column {
                    if (info.notes.isNotBlank()) {
                        Column(
                            Modifier.heightIn(max = 240.dp).verticalScroll(rememberScrollState())
                        ) { Text(info.notes, fontSize = 13.sp) }
                        Spacer(Modifier.height(8.dp))
                    }
                    Text(
                        "更新过程中应用将退出并自动重装。",
                        fontSize = 12.sp,
                        color = TextSecondary
                    )
                }
            },
            confirmButton = {
                Button(onClick = {
                    downloading = true
                    progressText = "正在连接…"
                    AppUpdater.download(
                        url = info.url,
                        sha256 = info.sha256,
                        progressCb = { done, total ->
                            val mb = done / 1024.0 / 1024.0
                            progressText = if (total > 0) {
                                "已下载 %.1f MB / %.1f MB".format(mb, total / 1024.0 / 1024.0)
                            } else {
                                "已下载 %.1f MB".format(mb)
                            }
                        },
                        doneCb = { f -> downloading = false; downloadedFile = f },
                        errCb = { msg -> downloading = false; error = msg }
                    )
                }) { Text("立即更新") }
            },
            dismissButton = { QuietButton(onClick = onDismiss) { Text("稍后") } }
        )
    }
}

/** ADR-DEVICE-ENROLLMENT-001：已配对设备「添加设备」代发——用本机设备凭证向账本申请
 *  新配对会话（限自己 realm 的 client 码），展示二维码 + 短码 + 深链与有效期倒计时。
 *  短码一次性，过期/用毕自动失效；凭证绝不入二维码。 */
@Composable
private fun AddDeviceDelegate(state: AppState) {
    var issuing by remember { mutableStateOf(false) }
    var session by remember { mutableStateOf<PairingEnrollment.IssuedSession?>(null) }
    var remaining by remember { mutableStateOf(0) }
    var delegateError by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    androidx.compose.runtime.LaunchedEffect(session?.sessionId) {
        val current = session ?: return@LaunchedEffect
        remaining = current.ttlSeconds
        while (remaining > 0 && session?.sessionId == current.sessionId) {
            kotlinx.coroutines.delay(1_000)
            remaining--
        }
    }

    Row(verticalAlignment = Alignment.CenterVertically) {
        Text("添加设备", fontWeight = FontWeight.SemiBold, fontSize = 13.sp, color = TextPrimary, modifier = Modifier.weight(1f))
        QuietButton(enabled = !issuing, onClick = {
            delegateError = null
            issuing = true
            scope.launch {
                try {
                    val issued = kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
                        PairingEnrollment.createSession(
                            ledgerBase = PairingEnrollment.delegateLedgerBase(),
                            bearer = PairingEnrollment.delegateBearer(),
                            realmId = PairingEnrollment.delegateRealmId(),
                            targetRole = "client"
                        )
                    }
                    session = issued
                } catch (e: Exception) {
                    AppLog.error("ENROLL", "代发配对码失败", e)
                    delegateError = e.message ?: e.javaClass.simpleName
                } finally {
                    issuing = false
                }
            }
        }) { Text(if (issuing) "生成中…" else "生成配对码") }
    }
    Text(
        "为新设备生成一次性配对短码（本机 realm，client 角色）。把短码或链接发给新设备粘贴即可。",
        fontSize = 11.sp, color = TextTertiary, modifier = Modifier.padding(top = 2.dp)
    )
    delegateError?.let {
        Text(it, fontSize = 12.sp, color = StatusDanger, modifier = Modifier.padding(top = 4.dp))
    }

    session?.let { current ->
        Spacer(Modifier.height(8.dp))
        Row {
            if (remaining > 0) {
                QrCodeImage(current.qrPayload, size = 150.dp)
            } else {
                Text(
                    "已过期，请重新生成",
                    fontSize = 12.sp, color = StatusWarning,
                    modifier = Modifier.width(150.dp).padding(top = 8.dp)
                )
            }
            Spacer(Modifier.width(14.dp))
            Column(Modifier.weight(1f)) {
                Text(
                    if (remaining > 0) "有效期 %d:%02d".format(remaining / 60, remaining % 60) else "已过期",
                    fontSize = 13.sp, color = if (remaining > 0) StatusWarning else StatusDanger
                )
                Spacer(Modifier.height(4.dp))
                Text("短码", fontSize = 11.sp, color = TextTertiary)
                Text(current.pairingCode, fontSize = 15.sp, fontWeight = FontWeight.SemiBold, color = TextPrimary)
                Spacer(Modifier.height(4.dp))
                Text("深链", fontSize = 11.sp, color = TextTertiary)
                Text(
                    current.deepLink,
                    fontSize = 11.sp, color = TextSecondary,
                    maxLines = 2, overflow = TextOverflow.Ellipsis
                )
                Spacer(Modifier.height(6.dp))
                Row {
                    QuietButton(onClick = {
                        val cb = java.awt.Toolkit.getDefaultToolkit().systemClipboard
                        cb.setContents(java.awt.datatransfer.StringSelection(current.pairingCode), null)
                    }) { Text("复制短码", fontSize = 12.sp) }
                    Spacer(Modifier.width(8.dp))
                    QuietButton(onClick = {
                        val cb = java.awt.Toolkit.getDefaultToolkit().systemClipboard
                        cb.setContents(java.awt.datatransfer.StringSelection(current.deepLink), null)
                    }) { Text("复制深链", fontSize = 12.sp) }
                    Spacer(Modifier.width(8.dp))
                    QuietButton(enabled = !issuing, onClick = {
                        session = null
                        delegateError = null
                    }) { Text("收起", fontSize = 12.sp) }
                }
            }
        }
    }
}
