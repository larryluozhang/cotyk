package com.kimi.mobile

import android.graphics.Bitmap
import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.View
import android.widget.Button
import android.widget.ImageView
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import com.google.zxing.BarcodeFormat
import com.google.zxing.qrcode.QRCodeWriter

/**
 * 添加设备页：已配对设备生成二维码 + 短码，供新设备扫码/输入完成配对。
 * scope 限自己 realm（服务端通过 device_token 鉴权，只能为自己 realm 生成配对会话）。
 */
class AddDeviceActivity : CotykActivity() {

    private lateinit var ivQrCode: ImageView
    private lateinit var tvShortCode: TextView
    private lateinit var tvExpires: TextView
    private lateinit var tvStatus: TextView
    private lateinit var progressBar: ProgressBar
    private lateinit var btnRefresh: Button

    private val handler = Handler(Looper.getMainLooper())
    private var isLoading = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_add_device)

        ivQrCode = findViewById(R.id.ivQrCode)
        tvShortCode = findViewById(R.id.tvShortCode)
        tvExpires = findViewById(R.id.tvExpires)
        tvStatus = findViewById(R.id.tvAddDeviceStatus)
        progressBar = findViewById(R.id.addDeviceProgress)
        btnRefresh = findViewById(R.id.btnRefreshSession)

        findViewById<Button>(R.id.btnBack).setOnClickListener { finish() }
        btnRefresh.setOnClickListener { generateSession() }

        generateSession()
    }

    private fun generateSession() {
        if (isLoading) return
        val cred = PairingManager.loadCredentials(this)
        if (cred == null) {
            showError("尚未配对设备，无法添加新设备")
            return
        }
        isLoading = true
        showLoading()

        val server = Prefs.serverUrl(this)
        Thread {
            val result = PairingManager.createSession(server, cred.deviceToken, cred.realmId)
            handler.post {
                isLoading = false
                result.onSuccess { session ->
                    renderSession(session)
                }.onFailure { e ->
                    val msg = when (e) {
                        is PairingManager.PairingException ->
                            PairingManager.errorMessage(e.error)
                        else -> "生成配对码失败：${e.message}"
                    }
                    showError(msg)
                }
            }
        }.start()
    }

    private fun renderSession(session: PairingManager.SessionResult) {
        progressBar.visibility = View.GONE
        tvStatus.visibility = View.GONE
        ivQrCode.visibility = View.VISIBLE
        tvShortCode.visibility = View.VISIBLE
        tvExpires.visibility = View.VISIBLE
        btnRefresh.visibility = View.VISIBLE

        // 生成二维码
        val qrBitmap = generateQrCode(session.qrPayload, 512)
        if (qrBitmap != null) {
            ivQrCode.setImageBitmap(qrBitmap)
        } else {
            ivQrCode.visibility = View.GONE
        }

        tvShortCode.text = session.shortCode
        tvExpires.text = "有效期 ${session.expiresIn / 60} 分钟"
    }

    private fun generateQrCode(content: String, size: Int): Bitmap? {
        return try {
            val writer = QRCodeWriter()
            val bitMatrix = writer.encode(content, BarcodeFormat.QR_CODE, size, size)
            val bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.RGB_565)
            for (x in 0 until size) {
                for (y in 0 until size) {
                    bitmap.setPixel(x, y, if (bitMatrix.get(x, y)) Color.BLACK else Color.WHITE)
                }
            }
            bitmap
        } catch (e: Exception) {
            null
        }
    }

    private fun showLoading() {
        progressBar.visibility = View.VISIBLE
        tvStatus.text = "正在生成配对码…"
        tvStatus.visibility = View.VISIBLE
        ivQrCode.visibility = View.GONE
        tvShortCode.visibility = View.GONE
        tvExpires.visibility = View.GONE
        btnRefresh.visibility = View.GONE
    }

    private fun showError(msg: String) {
        progressBar.visibility = View.GONE
        tvStatus.text = msg
        tvStatus.visibility = View.VISIBLE
        tvStatus.setTextColor(getColor(R.color.error))
        ivQrCode.visibility = View.GONE
        tvShortCode.visibility = View.GONE
        tvExpires.visibility = View.GONE
        btnRefresh.visibility = View.VISIBLE
        btnRefresh.text = "重试"
    }
}
