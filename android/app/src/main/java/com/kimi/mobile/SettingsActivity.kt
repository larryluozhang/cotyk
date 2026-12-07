package com.kimi.mobile

import android.content.Context
import android.content.Intent
import android.graphics.Typeface
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import android.app.NotificationManager
import android.os.Bundle
import android.os.SystemClock
import android.view.Gravity
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import java.util.UUID

class SettingsActivity : CotykActivity() {

    private lateinit var profileList: LinearLayout
    private lateinit var rgRefreshInterval: RadioGroup
    private lateinit var spinnerDefaultPermission: android.widget.Spinner
    private lateinit var spinnerDefaultModel: android.widget.Spinner
    /** 默认值模型下拉的完整 model id（与 spinnerDefaultModel 位置一一对应） */
    private var defaultModelChoices: List<String> = emptyList()
    private lateinit var etLedgerToken: EditText
    private lateinit var btnAddProfile: Button
    private lateinit var btnPairing: Button
    private lateinit var btnAddDevice: Button
    private lateinit var tvHostGateHint: TextView
    private lateinit var tvUpdateDownload: TextView
    private lateinit var tvServerVersion: TextView

    /** 版本号连点计数（7 次出现实时性调试入口）；间隔超 2s 重新计数 */
    private var versionTapCount = 0
    private var lastVersionTapAt = 0L

    /** CP-SLIM-V2-AND 门禁状态：清单内主机可选；fellBack/清单缺失时手填保持可用 */
    private var gate = DevicePairing.GateResult(emptyList(), constrained = false, fellBack = false)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_settings)

        profileList = findViewById(R.id.profileList)
        rgRefreshInterval = findViewById(R.id.rgRefreshInterval)
        spinnerDefaultPermission = findViewById(R.id.spinnerDefaultPermission)
        spinnerDefaultModel = findViewById(R.id.spinnerDefaultModel)
        etLedgerToken = findViewById(R.id.etLedgerToken)
        btnAddProfile = findViewById(R.id.btnAddProfile)
        btnPairing = findViewById(R.id.btnPairing)
        btnAddDevice = findViewById(R.id.btnAddDevice)
        tvHostGateHint = findViewById(R.id.tvHostGateHint)
        tvUpdateDownload = findViewById(R.id.tvUpdateDownload)
        tvServerVersion = findViewById(R.id.tvServerVersion)

        findViewById<TextView>(R.id.tvVersion).text =
            "版本 ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})"

        // 服务端版本行：Realm Manifest / {账本}/api/v1/meta 两处都没有时隐藏
        renderServerVersion()
        ServerVersion.refreshAsync(this) { runOnUiThread { if (!isDestroyed) renderServerVersion() } }

        renderRealmCaps()
        findViewById<Button>(R.id.btnCheckUpdate).setOnClickListener { checkUpdate() }
        findViewById<Button>(R.id.btnBgCapability).setOnClickListener { showBgCapabilityDiagnostics() }
        findViewById<Button>(R.id.btnDebug).setOnClickListener { startActivity(Intent(this, DebugActivity::class.java)) }
        findViewById<Button>(R.id.btnConsole).setOnClickListener { openConsole() }

        findViewById<Button>(R.id.btnBack).setOnClickListener { finish() }

        // 版本号连点 7 次出现实时性调试入口（Android 开发者模式惯例）
        findViewById<TextView>(R.id.tvVersion).setOnClickListener { onVersionTapped() }

        initAdvancedSection()

        rgRefreshInterval.check(
            when (Prefs.refreshIntervalSec(this)) {
                0 -> R.id.rbRefreshOff
                30 -> R.id.rbRefresh30
                300 -> R.id.rbRefresh300
                else -> R.id.rbRefresh60
            }
        )

        // 新会话默认值（bridge-mode-truth 后本机 permission_mode/model 的唯一语义）：
        // 权限/模型合并为一行两个下拉；模型先用预置回显，当前主机模型列表拉到后替换
        initDefaultPermissionSpinner()
        refreshDefaultModelChoices(emptyList())
        loadDefaultModels()

        // FIX-AUTH-2B：账本写 token 输入（保留）；账本地址不再手填——跟随配对 Manifest 发现
        etLedgerToken.setText(Prefs.ledgerToken(this))

        btnAddProfile.setOnClickListener {
            editProfile(null)
        }

        // 配对设备入口（新设备扫码/短码配对）
        btnPairing.setOnClickListener {
            startActivity(Intent(this, PairingActivity::class.java))
        }

        // 添加设备入口（已配对设备生成二维码/短码）
        btnAddDevice.setOnClickListener {
            startActivity(Intent(this, AddDeviceActivity::class.java))
        }

        findViewById<Button>(R.id.btnSave).setOnClickListener {
            Api.inboxBaseUrl = Prefs.inboxUrl(this)
            Prefs.setLedgerToken(this, etLedgerToken.text.toString())
            Prefs.setDefaultPermissionMode(
                this,
                when (spinnerDefaultPermission.selectedItemPosition) {
                    1 -> "yolo"
                    2 -> "auto"
                    else -> "manual"
                }
            )
            defaultModelChoices.getOrNull(spinnerDefaultModel.selectedItemPosition)?.let {
                Prefs.setDefaultModel(this, it)
            }
            Prefs.setRefreshIntervalSec(
                this,
                when (rgRefreshInterval.checkedRadioButtonId) {
                    R.id.rbRefreshOff -> 0
                    R.id.rbRefresh30 -> 30
                    R.id.rbRefresh300 -> 300
                    else -> 60
                }
            )
            Toast.makeText(this, "已保存", Toast.LENGTH_SHORT).show()
            finish()
        }

        renderProfiles()
        refreshVisibleHostsGate()
    }

    /** 高级设置折叠组：展开状态持久记忆（Prefs.advancedSettingsExpanded） */
    private fun initAdvancedSection() {
        val container = findViewById<LinearLayout>(R.id.containerAdvanced)
        val toggle = findViewById<TextView>(R.id.tvAdvancedToggle)
        fun apply(expanded: Boolean) {
            container.visibility = if (expanded) View.VISIBLE else View.GONE
            toggle.text = if (expanded) "收起 ▴" else "展开 ▾"
        }
        apply(Prefs.advancedSettingsExpanded(this))
        findViewById<View>(R.id.headerAdvanced).setOnClickListener {
            val next = container.visibility != View.VISIBLE
            Prefs.setAdvancedSettingsExpanded(this, next)
            apply(next)
        }
    }

    /** 新会话默认权限模式下拉：manual/yolo/auto 顺序与保存分支一一对应 */
    private fun initDefaultPermissionSpinner() {
        ArrayAdapter.createFromResource(
            this,
            R.array.default_permission_modes,
            android.R.layout.simple_spinner_item
        ).also { adapter ->
            adapter.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
            spinnerDefaultPermission.adapter = adapter
        }
        spinnerDefaultPermission.setSelection(
            when (Prefs.defaultPermissionMode(this)) {
                "yolo" -> 1
                "auto" -> 2
                else -> 0
            }
        )
    }

    /** 连点版本号 7 次出现实时性调试入口（AND-RT-06 开发者模式惯例；入口出现一次后常驻） */
    private fun onVersionTapped() {
        val now = SystemClock.elapsedRealtime()
        versionTapCount = if (now - lastVersionTapAt > 2000) 1 else versionTapCount + 1
        lastVersionTapAt = now
        val btn = findViewById<Button>(R.id.btnDebug)
        if (btn.visibility == View.VISIBLE) return
        if (versionTapCount >= 7) {
            btn.visibility = View.VISIBLE
            Toast.makeText(this, "已开启实时性调试入口", Toast.LENGTH_SHORT).show()
        } else if (versionTapCount >= 4) {
            Toast.makeText(this, "再点 ${7 - versionTapCount} 次开启实时性调试", Toast.LENGTH_SHORT).show()
        }
    }

    /** 服务端已独立：管理台是账本的 Web 控制台（{账本}/admin），无账本地址时入口隐藏 */
    private fun openConsole() {
        val ledger = RealmStore.profile(this)
            ?.takeIf { it.verified }
            ?.let { RealmStore.ledgerUrl(this, it.realmId) }
            ?.takeIf { it.isNotEmpty() }
            ?: Prefs.inboxUrlOverride(this).takeIf { it.isNotEmpty() }
        if (ledger == null) {
            Toast.makeText(this, "尚未获取到账本地址，请先完成配对", Toast.LENGTH_LONG).show()
            return
        }
        val url = "${ledger.trimEnd('/')}/admin"
        try {
            startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
        } catch (e: Exception) {
            Toast.makeText(this, "无法打开管理台（$url）", Toast.LENGTH_LONG).show()
        }
    }

    /** 手动检查更新：结果 Toast/弹窗提示；有新版复用启动自动检查的更新对话框 */
    /** AND-RT-03：后台实时能力诊断——五项检测；厂商 ROM 无法程序化检测的项标注"需手动设置引导" */
    private fun showBgCapabilityDiagnostics() {
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        val batteryOk = Build.VERSION.SDK_INT < 23 ||
            pm.isIgnoringBatteryOptimizations(applicationContext.packageName)
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val notifOk = nm.areNotificationsEnabled()
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val caps = cm.getNetworkCapabilities(cm.activeNetwork)
        val netOk = caps?.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) == true
        val fgsDeclared = try {
            val info = packageManager.getServiceInfo(
                android.content.ComponentName(this, ConversationForegroundService::class.java), 0)
            info.isEnabled && Build.VERSION.SDK_INT >= 26
        } catch (e: Exception) { false }
        val lines = listOf(
            "① Android 版本：API ${Build.VERSION.SDK_INT}（Android ${Build.VERSION.RELEASE}）" +
                if (Build.VERSION.SDK_INT >= 34) " — 前台服务 dataSync 类型受 6h/24h 系统限额，超时自动收口" else "",
            "② 电池优化：" + if (batteryOk) "已忽略（不受限）" else "被优化 — 长任务可能被冻结",
            "③ 通知权限：" + if (notifOk) "已授予" else "未授予 — 常驻通知不可见（连接仍工作）",
            "④ 前台服务可用性：" + if (fgsDeclared) "已声明（dataSync）" else "不可用" +
                " — 厂商 ROM（自启动/后台运行）无法程序化检测，需手动设置引导",
            "⑤ 网络状态：" + if (netOk) "有可用网络" else "无可用网络"
        ).joinToString("\n")
        AlertDialog.Builder(this)
            .setTitle("后台实时能力")
            .setMessage(lines + "\n\n提示：有待审批/待回答时会发出系统通知；通知仅在 app 运行期间送达。\n部分厂商 ROM 需在系统设置中手动允许「自启动」与「后台运行」，并将本应用电池策略设为「不限制」。")
            .setPositiveButton("去设置") { _, _ -> showGoSettingsSheet() }
            .setNegativeButton("知道了", null)
            .show()
    }

    /** AND-RT-06：厂商权限引导——电池优化 / 自启动 / 通知权限三个 ACTION 直达 */
    private fun showGoSettingsSheet() {
        val items = arrayOf("电池优化（设为不限制）", "自启动 / 后台运行（厂商 ROM）", "通知权限")
        AlertDialog.Builder(this)
            .setTitle("去设置")
            .setItems(items) { _, which ->
                when (which) {
                    0 -> openSafely(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS), "电池优化设置")
                    1 -> openAutostartSettings()
                    2 -> {
                        val intent = if (Build.VERSION.SDK_INT >= 26)
                            Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
                        else
                            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName"))
                        openSafely(intent, "通知设置")
                    }
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /** 厂商自启动页直达：常见 ROM 组件逐个尝试，全失败回退应用详情页 */
    private fun openAutostartSettings() {
        val candidates = listOf(
            // MIUI
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.miui.securitycenter/com.miui.permcenter.autostart.AutoStartManagementActivity")),
            // 华为/EMUI
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.huawei.systemmanager/com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity")),
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.huawei.systemmanager/com.huawei.systemmanager.optimize.process.ProtectActivity")),
            // OPPO/ColorOS
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.coloros.safecenter/com.coloros.safecenter.permission.startup.StartupAppListActivity")),
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.oppo.safe/com.oppo.safe.permission.startup.StartupAppListActivity")),
            // vivo/FuntouchOS
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.vivo.permissionmanager/com.vivo.permissionmanager.activity.BgStartUpManagerActivity")),
            // 一加/氢氧 OS
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.oneplus.security/com.oneplus.security.chainlaunch.view.ChainLaunchAppListActivity")),
            // 三星
            Intent().setComponent(android.content.ComponentName.unflattenFromString(
                "com.samsung.android.lool/com.samsung.android.sm.battery.ui.BatteryActivity")),
            // 兜底：应用详情页（自启动开关多数在 ROM 的应用详情内）
            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName"))
        )
        for (intent in candidates) {
            try {
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                startActivity(intent)
                return
            } catch (e: Exception) { /* 该 ROM 无此组件，试下一个 */ }
        }
        Toast.makeText(this, "无法打开自启动设置", Toast.LENGTH_SHORT).show()
    }

    private fun openSafely(intent: Intent, label: String) {
        try { startActivity(intent) } catch (e: Exception) {
            Toast.makeText(this, "无法打开$label", Toast.LENGTH_SHORT).show()
        }
    }

    /** 新会话默认值模型下拉：服务端列表（display_name）优先，回退预置；当前已存值不在列表时追加保留。
     *  未显式设置（跟随 CLI 默认）时首项插入「跟随 CLI 默认」（值为空串）并默认选中。 */
    private fun refreshDefaultModelChoices(serverModels: List<ModelItem>) {
        val current = Prefs.defaultModel(this)
        val baseChoices: List<String>
        val baseLabels: List<String>
        if (serverModels.isNotEmpty()) {
            baseChoices = serverModels.map { it.model }
            baseLabels = serverModels.map { it.displayName }
        } else {
            baseChoices = Api.MODEL_PRESETS
            baseLabels = Api.MODEL_PRESETS.map { it.removePrefix("kimi-code/") }
        }
        // 未显式设置：首项为「跟随 CLI 默认」（空串），默认选中
        val (choices, labels) = if (current.isEmpty()) {
            listOf(Api.MODEL_CLI_DEFAULT) + baseChoices to
                listOf(Api.MODEL_CLI_DEFAULT_LABEL) + baseLabels
        } else {
            baseChoices to baseLabels
        }
        defaultModelChoices = if (current.isNotEmpty() && current !in choices) choices + current else choices
        val allLabels = if (current.isNotEmpty() && current !in choices) labels + current else labels
        spinnerDefaultModel.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_dropdown_item,
            allLabels
        )
        spinnerDefaultModel.setSelection(defaultModelChoices.indexOf(current).coerceAtLeast(0))
    }

    /** 拉当前主机模型列表刷新默认值下拉；失败/为空静默保持预置 */
    private fun loadDefaultModels() {
        Thread {
            try {
                val models = Api.listModels(Prefs.serverUrl(this), Prefs.token(this))
                if (models.isEmpty()) return@Thread
                runOnUiThread {
                    if (!isDestroyed) refreshDefaultModelChoices(models)
                }
            } catch (e: Exception) {
                // 旧服务端无此接口/网络抖动：静默回退预置
            }
        }.start()
    }

    private fun checkUpdate() {
        tvUpdateDownload.text = "正在检查更新…"
        AppUpdater.checkLatest(this) { result ->
            when (result) {
                is AppUpdater.CheckResult.Available -> {
                    tvUpdateDownload.text = ""
                    AppUpdater.showUpdateDialog(this, result.info)
                }
                AppUpdater.CheckResult.UpToDate -> {
                    tvUpdateDownload.text = ""
                    Toast.makeText(this, "已是最新版本", Toast.LENGTH_SHORT).show()
                }
                is AppUpdater.CheckResult.Error -> {
                    tvUpdateDownload.text = ""
                    Toast.makeText(this, result.message, Toast.LENGTH_LONG).show()
                }
            }
        }
    }

    /** CP-SLIM-V2-AND：后台拉取服务端可见主机清单并应用门禁；
     *  清单缺失（null/空）或 fellBack 时保持现有手填可用（不锁死老用户）。 */
    private fun refreshVisibleHostsGate() {
        val app = applicationContext
        Thread {
            val visible = try { DevicePairing.fetchVisibleHosts(app) } catch (e: Exception) { null }
            val result = DevicePairing.selectorGate(Prefs.profiles(app), visible)
            runOnUiThread {
                if (isDestroyed) return@runOnUiThread
                gate = result
                renderProfiles()
            }
        }.start()
    }

    private fun renderProfiles() {
        profileList.removeAllViews()
        val active = Prefs.activeProfile(this)
        val profiles = gate.profiles.ifEmpty { Prefs.profiles(this) }
        for (p in profiles) {
            profileList.addView(profileRow(p, active?.id == p.id))
        }
        // 已配对且清单收敛时：手填入口隐藏（新增/编辑/删除）；回退路径手填保持可用
        val manualAllowed = !gate.constrained
        btnAddProfile.visibility = if (manualAllowed) View.VISIBLE else View.GONE
        tvHostGateHint.visibility = View.GONE
        if (gate.constrained) {
            tvHostGateHint.text = "主机列表由服务端下发（${gate.profiles.size} 台）"
            tvHostGateHint.visibility = View.VISIBLE
        } else if (Prefs.token(this).isEmpty()) {
            // 未配对：空态引导去「配对设备」（扫码/短码配对）
            tvHostGateHint.text = "尚未配对设备：点下方「配对设备」扫码或输入短码完成配对"
            tvHostGateHint.visibility = View.VISIBLE
        } else if (gate.fellBack) {
            tvHostGateHint.text = "服务端清单与本机档案不匹配，已回退本地列表"
            tvHostGateHint.visibility = View.VISIBLE
        }
    }

    private fun profileRow(p: HostProfile, isActive: Boolean): View {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 8, 0, 8)
        }
        val radio = RadioButton(this).apply {
            isChecked = isActive
            setOnClickListener {
                Prefs.setActiveProfile(this@SettingsActivity, p.id)
                renderProfiles()
                Toast.makeText(this@SettingsActivity, "已切换到「${p.name}」", Toast.LENGTH_SHORT).show()
            }
        }
        val label = TextView(this).apply {
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            text = "${p.name}\n${p.url}${if (p.token.isEmpty()) "（未填 Token）" else ""}"
            textSize = 14f
            setTextColor(getColor(R.color.text_primary))
            // 只用系统真实字重；不对 CJK 合成伪粗体。
            typeface = Typeface.create("sans", Typeface.NORMAL)
            setOnClickListener { radio.performClick() }
        }
        // CP-SLIM-V2-AND：清单收敛时存量档案只读展示（编辑/删除隐藏，下版删数据）
        val showActions = !gate.constrained
        val btnEdit = Button(this).apply {
            text = "编辑"
            textSize = 12f
            visibility = if (showActions) View.VISIBLE else View.GONE
            setOnClickListener { editProfile(p) }
        }
        val btnDelete = Button(this).apply {
            text = "删除"
            textSize = 12f
            visibility = if (showActions) View.VISIBLE else View.GONE
            setOnClickListener { confirmDelete(p) }
        }
        row.addView(radio)
        row.addView(label)
        row.addView(btnEdit)
        row.addView(btnDelete)
        return row
    }

    private fun editProfile(existing: HostProfile?) {
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 24, 48, 0)
        }
        val etName = EditText(this).apply { hint = "名称（如：我的服务器）" }
        val etUrl = EditText(this).apply { hint = "服务器地址（http://…）" }
        val etToken = EditText(this).apply { hint = "API Token" }
        container.addView(etName)
        container.addView(etUrl)
        container.addView(etToken)

        existing?.let {
            etName.setText(it.name)
            etUrl.setText(it.url)
            etToken.setText(it.token)
        }

        AlertDialog.Builder(this)
            .setTitle(if (existing == null) "新增主机" else "编辑主机")
            .setView(container)
            .setPositiveButton("保存") { _, _ ->
                val name = etName.text.toString().trim()
                val url = etUrl.text.toString().trim().trimEnd('/')
                val token = Prefs.sanitizeToken(etToken.text.toString())
                if (name.isEmpty() || url.isEmpty()) {
                    Toast.makeText(this, "名称和地址不能为空", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                val profile = HostProfile(
                    id = existing?.id ?: UUID.randomUUID().toString(),
                    name = name,
                    url = url,
                    token = token
                )
                Prefs.upsertProfile(this, profile)
                if (existing == null && Prefs.profiles(this).size == 1) {
                    Prefs.setActiveProfile(this, profile.id)
                }
                renderProfiles()
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun confirmDelete(p: HostProfile) {
        AlertDialog.Builder(this)
            .setTitle("删除主机")
            .setMessage("确定删除「${p.name}」吗？")
            .setPositiveButton("删除") { _, _ ->
                Prefs.deleteProfile(this, p.id)
                renderProfiles()
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /** ADR-REALM-v1 D3：展示服务端下发的角色/能力（last-known-good；无则不显示，不报错）。 */
    private fun renderRealmCaps() {
        val tv = findViewById<TextView>(R.id.tvRealmCaps)
        val profile = RealmStore.profile(this)
        val caps = RealmCapabilitiesFetcher.cached(this)
        if (caps == null) {
            tv.visibility = View.GONE
            return
        }
        tv.visibility = View.VISIBLE
        tv.text = buildString {
            append("Realm ${profile?.realmId?.take(8).orEmpty()} · 角色 ${caps.role.ifEmpty { "未授权" }}")
            if (caps.capabilities.isNotEmpty()) append(" · 能力 ${caps.capabilities.joinToString()}")
        }
        RealmCapabilitiesFetcher.refreshAsync(this) { runOnUiThread { if (!isDestroyed) renderRealmCaps() } }
    }

    /** 服务端版本联动：优先 Realm Manifest，回落 {账本}/api/v1/meta；两处都没有 → 隐藏该行。 */
    private fun renderServerVersion() {
        if (isDestroyed) return
        val label = ServerVersion.cachedInfo()?.takeIf { it.serverVersion.isNotEmpty() }?.let {
            "服务端版本 ${it.serverVersion}（${if (it.source == "manifest") "Realm Manifest" else "meta"}）"
        }
        if (label == null) {
            tvServerVersion.visibility = View.GONE
            return
        }
        tvServerVersion.visibility = View.VISIBLE
        tvServerVersion.text = label
    }
}
