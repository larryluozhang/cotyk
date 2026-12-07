package com.kimi.mobile

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.hardware.Camera
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.MultiFormatReader
import com.google.zxing.NotFoundException
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.common.HybridBinarizer
import java.util.concurrent.Executors

/**
 * 配对设备页：相机扫码（SurfaceView + ZXing）+ 手动粘贴短码双通道。
 * 首次启动（未配对）时由 GateActivity 引导至此；设置页也可进入。
 */
@Suppress("DEPRECATION")
class PairingActivity : CotykActivity(), SurfaceHolder.Callback {

    private lateinit var surfaceView: SurfaceView
    private lateinit var etShortCode: EditText
    private lateinit var btnRedeem: Button
    private lateinit var btnScan: Button
    private lateinit var progressBar: ProgressBar
    private lateinit var tvStatus: TextView

    private var camera: Camera? = null
    private var isScanning = false
    private var isRedeeming = false
    private val cameraExecutor = Executors.newSingleThreadExecutor()
    private val handler = Handler(Looper.getMainLooper())

    companion object {
        private const val REQUEST_CAMERA = 1001
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_pairing)

        surfaceView = findViewById(R.id.previewView)
        etShortCode = findViewById(R.id.etShortCode)
        btnRedeem = findViewById(R.id.btnRedeem)
        btnScan = findViewById(R.id.btnScan)
        progressBar = findViewById(R.id.pairingProgress)
        tvStatus = findViewById(R.id.tvPairingStatus)

        findViewById<Button>(R.id.btnBack).setOnClickListener { finish() }

        surfaceView.holder.addCallback(this)
        // 扫码按钮是开关：再点一次停预览并释放相机（2026-12-05 实证：
        // 此前只能开不能关，扫码界面无法退出）
        btnScan.setOnClickListener {
            if (isScanning || camera != null) stopCamera() else startCameraPreview()
        }
        btnRedeem.setOnClickListener { redeemWithShortCode() }

        // 默认显示扫码预览（有相机权限时）
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            startCameraPreview()
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        stopCamera()
        cameraExecutor.shutdown()
    }

    // ---- 扫码 ----

    private fun startCameraPreview() {
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.CAMERA), REQUEST_CAMERA)
            return
        }
        isScanning = true
        btnScan.text = "扫码中…"
        surfaceView.visibility = View.VISIBLE
        if (surfaceView.holder.surface.isValid) {
            openCamera()
        }
    }

    private var lastDecodeAt = 0L

    private fun openCamera() {
        if (camera != null) return
        try {
            camera = Camera.open(Camera.CameraInfo.CAMERA_FACING_BACK).apply {
                setDisplayOrientation(90)
                setPreviewDisplay(surfaceView.holder)
                setPreviewCallback { data, cam ->
                    if (!isScanning || isRedeeming) return@setPreviewCallback
                    // 限速：每帧全解码会持续分配十几 MB（NV21→JPEG→Bitmap→
                    // IntArray→YUV），几帧即 OOM 闪退（2026-12-05 实证：
                    // decodeQr:150 连续 OutOfMemoryError）。相机预览 30fps，
                    // 二维码识别 250ms 一次足够；单线程串行天然丢弃积压帧。
                    val now = System.currentTimeMillis()
                    if (now - lastDecodeAt < 250) return@setPreviewCallback
                    lastDecodeAt = now
                    cameraExecutor.execute {
                        val result = try {
                            decodeQr(data, cam)
                        } catch (e: OutOfMemoryError) {
                            null
                        }
                        if (result != null) {
                            isScanning = false
                            handler.post { onQrScanned(result) }
                        }
                    }
                }
                startPreview()
            }
        } catch (e: Exception) {
            showError("相机启动失败：${e.message}")
        }
    }

    private fun stopCamera() {
        isScanning = false
        btnScan.text = "扫码配对"
        surfaceView.visibility = View.GONE
        camera?.let {
            it.setPreviewCallback(null)
            try {
                it.stopPreview()
            } catch (_: Exception) {
            }
            it.release()
        }
        camera = null
    }

    /** NV21 → 二维码。直接取亮度平面（Y 分量）喂 ZXing，不再经
     *  JPEG/Bitmap/IntArray 中转——那条链路每帧分配十几 MB 且无释放，
     * 是 OOM 闪退的直接原因（2026-12-05 实证）。 */
    private fun decodeQr(data: ByteArray, camera: Camera): String? {
        val params = camera.parameters
        val width = params.previewSize.width
        val height = params.previewSize.height
        if (width <= 0 || height <= 0 || data.size < width * height) return null
        // 降采样：每 step 个像素取一个，长边控制到 ~800，识别率足够且内存大降
        val step = maxOf(1, maxOf(width, height) / 800)
        val w = width / step
        val h = height / step
        if (w < 32 || h < 32) return null
        val luminance = ByteArray(w * h)
        var src = 0
        for (y in 0 until h) {
            val rowBase = y * step * width
            for (x in 0 until w) {
                luminance[y * w + x] = data[rowBase + x * step]
            }
            src += step
        }
        val source = PlanarYUVLuminanceSource(luminance, w, h, 0, 0, w, h, false)
        val binaryBitmap = BinaryBitmap(HybridBinarizer(source))
        return try {
            val reader = MultiFormatReader()
            reader.setHints(mapOf(DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE)))
            reader.decode(binaryBitmap).text
        } catch (e: NotFoundException) {
            null
        } catch (e: Exception) {
            null
        }
    }

    override fun surfaceCreated(holder: SurfaceHolder) {
        if (isScanning) openCamera()
    }

    override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {}

    override fun surfaceDestroyed(holder: SurfaceHolder) {
        stopCamera()
    }

    override fun onRequestPermissionsResult(
        requestCode: Int, permissions: Array<out String>, grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQUEST_CAMERA &&
            grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED
        ) {
            startCameraPreview()
        } else {
            Toast.makeText(this, "需要相机权限才能扫码", Toast.LENGTH_LONG).show()
        }
    }

    private fun onQrScanned(payload: String) {
        stopCamera()
        val (server, secret) = parseQrPayload(payload)
        if (!secret.isNullOrEmpty() && (server.isNullOrEmpty() || server == Api.DEFAULT_INBOX_URL)) {
            showServerInputDialog(secret)
            return
        }
        if (server.isNullOrEmpty() || secret.isNullOrEmpty()) {
            showError("无法识别二维码内容，请确认是有效的配对二维码")
            return
        }
        performRedeem(server, qrPayload = null, shortCode = secret)
    }

    private fun parseQrPayload(payload: String): Pair<String?, String?> {
        if (payload.startsWith("{")) {
            // 服务端真契约：{"v":1,"type":"cotyk_pair","server":{"base_url":...},
            // "pairing":{"code":"COTYK-PAIR-…"}}；base_url 可能为空 → 回落账本地址
            return try {
                val o = org.json.JSONObject(payload)
                val code = o.optJSONObject("pairing")?.optString("code")
                val base = o.optJSONObject("server")?.optString("base_url")
                    ?.takeIf { it.isNotBlank() } ?: ledgerBase()
                Pair(base.ifEmpty { null }, code)
            } catch (e: Exception) { Pair(null, null) }
        }
        if (payload.startsWith("cotyk://pair") || payload.startsWith("kimi-mobile://pair")) {
            return try {
                val uri = android.net.Uri.parse(payload)
                Pair(uri.getQueryParameter("server")?.takeIf { it.isNotBlank() } ?: ledgerBase(),
                    uri.getQueryParameter("code") ?: uri.getQueryParameter("secret"))
            } catch (e: Exception) { Pair(null, null) }
        }
        return Pair(null, payload)
    }

    // ---- 短码 ----

    private fun redeemWithShortCode() {
        val code = etShortCode.text.toString().trim()
        if (code.isEmpty()) {
            Toast.makeText(this, "请输入短码", Toast.LENGTH_SHORT).show()
            return
        }
        // 配对打【账本服务】（/api/v1/pairing/*），不是主机档案的桥地址——
        // 1.1.18 误用 serverUrl（桥）→ 404"配对无效"（owner 实证）
        val server = ledgerBase()
        if (server.isEmpty() || server == Api.DEFAULT_INBOX_URL) {
            showServerInputDialog(code)
            return
        }
        performRedeem(server, qrPayload = null, shortCode = code)
    }

    private fun showServerInputDialog(shortCode: String) {
        val et = EditText(this).apply {
            hint = "账本服务地址（如 http://100.x.x.x:9300）"
            setText(Prefs.inboxUrl(this@PairingActivity))
        }
        AlertDialog.Builder(this)
            .setTitle("输入账本服务地址")
            .setView(et)
            .setPositiveButton("确定") { _, _ ->
                val server = et.text.toString().trim().trimEnd('/')
                if (server.isEmpty()) {
                    Toast.makeText(this, "服务器地址不能为空", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                Prefs.setInboxUrl(this, server) // 记住账本地址（manifest/审批共用）
                performRedeem(server, qrPayload = null, shortCode = shortCode)
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /** 配对端点所在：账本服务地址（Prefs.inboxUrl，配对下发/手填） */
    private fun ledgerBase(): String =
        Prefs.inboxUrl(this).trim().trimEnd('/')

    // ---- 配对 ----

    private fun performRedeem(server: String, qrPayload: String?, shortCode: String?) {
        if (isRedeeming) return
        isRedeeming = true
        showLoading("正在配对…")

        Thread {
            val result = PairingManager.redeem(server, qrPayload, shortCode)
            handler.post {
                isRedeeming = false
                result.onSuccess { cred ->
                    PairingManager.saveCredentials(
                        this,
                        PairingManager.DeviceCredentials(
                            cred.deviceId, cred.deviceToken, cred.realmId,
                            System.currentTimeMillis()
                        )
                    )
                    fetchManifestAndApply(server, cred.deviceToken, cred.realmId, shortCode ?: "")
                }.onFailure { e ->
                    val msg = when (e) {
                        is PairingManager.PairingException ->
                            PairingManager.errorMessage(e.error)
                        else -> "配对失败：${e.message}"
                    }
                    showError(msg)
                }
            }
        }.start()
    }

    private fun fetchManifestAndApply(server: String, deviceToken: String, realmId: String, code: String) {
        showLoading("正在获取配置…")
        Thread {
            val result = PairingManager.fetchManifest(server, deviceToken, code)
            handler.post {
                result.onSuccess { manifest ->
                    PairingManager.applyManifest(this, manifest)
                    Thread {
                        try { RealmConvergence.converge(this) } catch (_: Exception) {}
                    }.start()
                    Toast.makeText(this, "配对成功！", Toast.LENGTH_SHORT).show()
                    handler.postDelayed({
                        startActivity(Intent(this, SessionsActivity::class.java))
                        finish()
                    }, 300)
                }.onFailure { e ->
                    val msg = when (e) {
                        is PairingManager.PairingException ->
                            PairingManager.errorMessage(e.error)
                        else -> "获取配置失败：${e.message}"
                    }
                    Toast.makeText(this, "配对成功（配置获取失败：$msg）", Toast.LENGTH_LONG).show()
                    handler.postDelayed({
                        startActivity(Intent(this, SessionsActivity::class.java))
                        finish()
                    }, 500)
                }
            }
        }.start()
    }

    // ---- UI 辅助 ----

    private fun showLoading(msg: String) {
        progressBar.visibility = View.VISIBLE
        tvStatus.text = msg
        tvStatus.visibility = View.VISIBLE
        btnRedeem.isEnabled = false
        btnScan.isEnabled = false
    }

    private fun showError(msg: String) {
        progressBar.visibility = View.GONE
        tvStatus.text = msg
        tvStatus.visibility = View.VISIBLE
        tvStatus.setTextColor(getColor(R.color.error))
        btnRedeem.isEnabled = true
        btnScan.isEnabled = true
        isScanning = false
        btnScan.text = "扫码配对"
    }
}
