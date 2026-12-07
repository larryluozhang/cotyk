package com.kimi.mobile

import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.View
import android.widget.Button
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast

/**
 * 启动门控：探测 Tailscale 内网服务器 /api/v1/healthz（3s 超时）。
 * 不通则展示引导并每 5s 重试；通了进入会话列表（无 token 先跳设置页）。
 */
class GateActivity : CotykActivity() {

    private val handler = Handler(Looper.getMainLooper())
    private var checking = false

    private lateinit var tvStatus: TextView
    private lateinit var tvHint: TextView
    private lateinit var btnOpenTailscale: Button
    private lateinit var btnGateSettings: Button
    private lateinit var btnPairing: Button
    private lateinit var progress: ProgressBar

    private val retryRunnable = object : Runnable {
        override fun run() {
            checkServer()
            handler.postDelayed(this, 5000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_gate)
        tvStatus = findViewById(R.id.gateStatus)
        tvHint = findViewById(R.id.gateHint)
        btnOpenTailscale = findViewById(R.id.btnOpenTailscale)
        btnGateSettings = findViewById(R.id.btnGateSettings)
        btnPairing = findViewById(R.id.btnGatePairing)
        progress = findViewById(R.id.gateProgress)

        // 门控页常驻"服务器设置"入口：连不上时也能改主机/token
        btnGateSettings.setOnClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
        }

        // 首次启动/未配对时引导到配对页
        btnPairing.setOnClickListener {
            startActivity(Intent(this, PairingActivity::class.java))
        }

        btnOpenTailscale.setOnClickListener {
            val intent = packageManager.getLaunchIntentForPackage("com.tailscale.ipn")
            if (intent != null) {
                startActivity(intent)
            } else {
                // 找不到 Tailscale（或未安装）：退而打开系统 VPN 设置页
                Toast.makeText(this, "未检测到 Tailscale，已打开 VPN 设置", Toast.LENGTH_LONG).show()
                try {
                    startActivity(android.content.Intent("android.settings.VPN_SETTINGS"))
                } catch (_: Exception) {
                }
            }
        }

        maybeAutoCheckUpdate()
    }

    /** 启动时自动检查更新：每 24h 至多一次，失败静默；有新版弹更新对话框 */
    private fun maybeAutoCheckUpdate() {
        val now = System.currentTimeMillis()
        if (now - Prefs.lastUpdateCheck(this) < 24L * 60 * 60 * 1000) return
        Prefs.setLastUpdateCheck(this, now)
        AppUpdater.checkLatest(this) { result ->
            if (result is AppUpdater.CheckResult.Available && !isFinishing && !isDestroyed) {
                AppUpdater.showUpdateDialog(this, result.info)
            }
        }
    }

    override fun onResume() {
        super.onResume()
        handler.removeCallbacks(retryRunnable)
        handler.post(retryRunnable)
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(retryRunnable)
    }

    private fun checkServer() {
        if (checking) return
        checking = true
        val server = Prefs.serverUrl(this)
        // proxy 档案：healthz 改探账本（bridge-proxy 由账本代理，账本可达即 proxy
        // 可用）——直连 proxy 占位地址（bridge-proxy.internal）不可达，曾致 proxy
        // 设备门控永远"无法连接服务器"卡死（2026-12-06 mi-9 family 配对实证）。
        // 注意账本健康端点是 /api/v1/health（无 z），桥是 /api/v1/healthz（带 z）。
        val isProxy = LedgerProxy.isProxyTarget(server)
        val target = if (isProxy) Api.inboxBaseUrl else server
        val healthPath = if (isProxy) "/api/v1/health" else "/api/v1/healthz"
        Thread {
            val code = Api.healthz(target, healthPath)
            handler.post {
                checking = false
                if (code == 200) {
                    handler.removeCallbacks(retryRunnable)
                    proceed()
                } else {
                    tvStatus.text = "无法连接服务器\n$server"
                    tvHint.visibility = View.VISIBLE
                    btnOpenTailscale.visibility = View.VISIBLE
                    progress.visibility = View.VISIBLE
                }
            }
        }.start()
    }

    private fun proceed() {
        // 未配对设备：优先引导配对（扫码/短码），配对成功自动写入主机档案
        if (!PairingManager.isPaired(this)) {
            Toast.makeText(this, "首次使用请先配对设备", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, PairingActivity::class.java))
            finish()
            return
        }
        // proxy 档案的 token 字段本就为空（M4：桥凭证不出服务端，经 clientToken
        // 访问）——改用配对 device_token 判定，否则 proxy 设备被误判"未填 Token"
        // 永进设置页（2026-12-06 mi-9 配对后卡设置页实证）。
        val profile = Prefs.activeProfile(this)
        val hasToken = if (profile?.proxy == true) {
            PairingManager.loadCredentials(this)?.deviceToken?.isNotBlank() == true
        } else {
            Prefs.token(this).isNotEmpty()
        }
        if (!hasToken) {
            Toast.makeText(this, "首次使用请先在设置中填写 API Token", Toast.LENGTH_LONG).show()
            startActivity(Intent(this, SettingsActivity::class.java))
        } else {
            startActivity(Intent(this, SessionsActivity::class.java))
        }
        finish()
    }
}
