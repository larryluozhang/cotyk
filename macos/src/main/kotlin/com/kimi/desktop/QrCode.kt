package com.kimi.desktop

import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.toComposeImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.MultiFormatWriter
import com.google.zxing.common.BitMatrix
import com.google.zxing.qrcode.decoder.ErrorCorrectionLevel
import org.jetbrains.skia.Image
import java.nio.ByteBuffer

/** 标准 QR（UTF-8 + 纠错 M）；quiet zone 是真实白色模块，不靠裁切模拟。 */
object QrCode {
    fun matrix(payload: String, modulePixels: Int = 4): BitMatrix {
        require(payload.isNotEmpty()) { "QR 内容为空" }
        return MultiFormatWriter().encode(
            payload,
            BarcodeFormat.QR_CODE,
            0,
            0,
            mapOf(
                EncodeHintType.CHARACTER_SET to "UTF-8",
                EncodeHintType.ERROR_CORRECTION to ErrorCorrectionLevel.M,
                EncodeHintType.MARGIN to 4
            )
        ).let { source ->
            BitMatrix(source.width * modulePixels, source.height * modulePixels).also { scaled ->
                for (y in 0 until scaled.height) {
                    for (x in 0 until scaled.width) {
                        if (source.get(x / modulePixels, y / modulePixels)) scaled.set(x, y)
                    }
                }
            }
        }
    }

    fun bitmap(payload: String, modulePixels: Int = 4): ImageBitmap {
        val matrix = matrix(payload, modulePixels)
        val pixels = ByteBuffer.allocate(matrix.width * matrix.height * 4)
        for (y in 0 until matrix.height) {
            for (x in 0 until matrix.width) {
                val value = if (matrix.get(x, y)) 0 else 255.toByte()
                pixels.put(value).put(value).put(value).put(255.toByte())
            }
        }
        return Image.makeRaster(
            org.jetbrains.skia.ImageInfo.makeN32(matrix.width, matrix.height, org.jetbrains.skia.ColorAlphaType.OPAQUE),
            pixels.array(), matrix.width * 4
        ).toComposeImageBitmap()
    }
}

@Composable
fun QrCodeImage(payload: String, modifier: Modifier = Modifier, size: Dp = 240.dp) {
    val image = remember(payload) { QrCode.bitmap(payload) }
    Box(modifier.size(size).background(Color.White).semantics {
        contentDescription = "设备配对二维码，内容与服务端 qr_payload 一致"
    }) {
        Image(image, contentDescription = null, modifier = Modifier.fillMaxSize(), contentScale = ContentScale.FillBounds)
    }
}
