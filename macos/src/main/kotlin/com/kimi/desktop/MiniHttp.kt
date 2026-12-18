package com.kimi.desktop

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.InetSocketAddress
import java.net.URI
import java.nio.ByteBuffer
import java.nio.channels.SocketChannel
import java.nio.charset.StandardCharsets
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * 极简阻塞式 HTTP/1.1 客户端（基于 NIO SocketChannel）。
 *
 * 注意：本机（2014 Mac，OCLP 运行 macOS 15.6）上 JDK 的 java.net.Socket、
 * java.net.http.HttpClient、OkHttp 的读路径全部失灵（TCP 连接成功但永远读不到数据），
 * 唯有 NIO SocketChannel 工作正常（已用 T4/T7/T10/T12 系列探针验证），因此手写。
 * 请求固定带 Connection: close，不做 keep-alive。
 */
object MiniHttp {
    private val watchdog = Executors.newSingleThreadScheduledExecutor()

    data class Response(val code: Int, val headers: Map<String, String>, val body: String)

    /** 二进制响应体版本（如下载图片字节流，不能按 UTF-8 解码） */
    data class BytesResponse(val code: Int, val headers: Map<String, String>, val body: ByteArray)

    fun get(url: String, headers: Map<String, String> = emptyMap(), timeoutMs: Long = 30_000): Response =
        request("GET", url, headers, null, timeoutMs)

    fun post(url: String, headers: Map<String, String>, body: String, timeoutMs: Long = 30_000): Response =
        request("POST", url, headers, body, timeoutMs)

    fun patch(url: String, headers: Map<String, String>, body: String, timeoutMs: Long = 30_000): Response =
        request("PATCH", url, headers, body, timeoutMs)

    /** 下载二进制（图片等）；无请求体 */
    fun getBytes(url: String, headers: Map<String, String> = emptyMap(), timeoutMs: Long = 30_000): BytesResponse =
        raw("GET", url, headers, null, null, timeoutMs)

    /** 发送自定义 Content-Type 的二进制请求体（multipart 等）；响应仍按 UTF-8 解码 */
    fun postBytes(url: String, headers: Map<String, String>, contentType: String, body: ByteArray, timeoutMs: Long = 30_000): Response {
        val r = raw("POST", url, headers, body, contentType, timeoutMs)
        return Response(r.code, r.headers, String(r.body, StandardCharsets.UTF_8))
    }

    fun request(method: String, url: String, headers: Map<String, String>, body: String?, timeoutMs: Long): Response {
        val r = raw(method, url, headers, body?.toByteArray(StandardCharsets.UTF_8),
            if (body != null) "application/json; charset=utf-8" else null, timeoutMs)
        return Response(r.code, r.headers, String(r.body, StandardCharsets.UTF_8))
    }

    private fun raw(method: String, url: String, headers: Map<String, String>, bodyBytes: ByteArray?, contentType: String?, timeoutMs: Long): BytesResponse {
        val uri = URI(url)
        val host = uri.host
        val port = if (uri.port > 0) uri.port else 80
        val path = if (uri.rawQuery != null) "${uri.rawPath ?: "/"}?${uri.rawQuery}" else (uri.rawPath ?: "/")
        AppLog.log("HTTP", "-> $method $url")

        // FIX-AUTH-1D 统一拦截层：账本地址（prefs_inbox_url）由 LedgerAuth 实时注入 Bearer；
        // 调用方显式传入的同名头优先（如会话端点自带的 Authorization 不被覆盖）
        val effectiveHeaders = LedgerAuth.headersFor(method, url) + headers

        val ch = SocketChannel.open()
        val killer = watchdog.schedule({ runCatching { ch.close() } }, timeoutMs, TimeUnit.MILLISECONDS)
        try {
            ch.connect(InetSocketAddress(host, port))
            val sb = StringBuilder()
            sb.append("$method $path HTTP/1.1\r\nHost: $host:$port\r\nConnection: close\r\n")
            for ((k, v) in effectiveHeaders) sb.append("$k: $v\r\n")
            if (bodyBytes != null) {
                sb.append("Content-Type: $contentType\r\n")
                sb.append("Content-Length: ${bodyBytes.size}\r\n")
            }
            sb.append("\r\n")
            writeAll(ch, sb.toString().toByteArray(StandardCharsets.US_ASCII))
            if (bodyBytes != null) writeAll(ch, bodyBytes)

            val headBytes = readUntil(ch, "\r\n\r\n".toByteArray(StandardCharsets.US_ASCII))
            val head = String(headBytes, StandardCharsets.ISO_8859_1)
            val lines = head.split("\r\n")
            val code = lines[0].split(" ").getOrNull(1)?.toIntOrNull()
                ?: throw IOException("bad status line: ${lines[0]}")
            val hmap = HashMap<String, String>()
            for (i in 1 until lines.size) {
                val idx = lines[i].indexOf(':')
                if (idx > 0) hmap[lines[i].substring(0, idx).trim().lowercase()] = lines[i].substring(idx + 1).trim()
            }
            val bodyBytes2 = when {
                hmap["transfer-encoding"]?.contains("chunked") == true ->
                    readChunked(ch)
                hmap["content-length"] != null ->
                    readN(ch, hmap.getValue("content-length").toInt())
                else -> readToEof(ch)
            }
            AppLog.log("HTTP", "<- $method $url code=$code body=${bodyBytes2.size}B")
            return BytesResponse(code, hmap, bodyBytes2)
        } catch (e: Exception) {
            AppLog.error("HTTP", "!! $method $url", e)
            throw if (killer.isDone) IOException("timeout after ${timeoutMs}ms on $url") else e
        } finally {
            killer.cancel(false)
            runCatching { ch.close() }
        }
    }

    internal fun writeAll(ch: SocketChannel, bytes: ByteArray) {
        val buf = ByteBuffer.wrap(bytes)
        while (buf.hasRemaining()) ch.write(buf)
    }

    internal fun readN(ch: SocketChannel, n: Int): ByteArray {
        val out = ByteArrayOutputStream()
        val buf = ByteBuffer.allocate(16384)
        var remaining = n
        while (remaining > 0) {
            buf.clear()
            buf.limit(minOf(buf.capacity(), remaining))
            val r = ch.read(buf)
            if (r < 0) throw IOException("unexpected EOF")
            out.write(buf.array(), 0, r)
            remaining -= r
        }
        return out.toByteArray()
    }

    private fun readToEof(ch: SocketChannel): ByteArray {
        val out = ByteArrayOutputStream()
        val buf = ByteBuffer.allocate(16384)
        while (true) {
            buf.clear()
            val r = ch.read(buf)
            if (r < 0) break
            out.write(buf.array(), 0, r)
        }
        return out.toByteArray()
    }

    /** 读到 delim 为止（返回内容不含 delim）。
     *  增量扫描版：逐字节读入，环形窗口只保留最后 delim.size 个字节做匹配，
     *  不再每读一字节就 toByteArray 全量拷贝（原实现 O(n²)），仅在命中时做一次输出拷贝。
     *  仍逐字节读取（不整块预读），保证只消费到分隔符为止，剩余响应体留给调用方 readN/readToEof。 */
    internal fun readUntil(ch: SocketChannel, delim: ByteArray): ByteArray {
        if (delim.isEmpty()) return ByteArray(0)
        val out = ByteArrayOutputStream()
        val ring = ByteArray(delim.size)
        val one = ByteBuffer.allocate(1)
        while (true) {
            one.clear()
            val r = ch.read(one)
            if (r < 0) throw IOException("EOF before delimiter")
            if (r == 0) continue
            val b = one.array()[0]
            out.write(b.toInt())
            ring[(out.size() - 1) % delim.size] = b
            if (out.size() >= delim.size) {
                var match = true
                for (j in delim.indices) {
                    if (ring[(out.size() - delim.size + j) % delim.size] != delim[j]) { match = false; break }
                }
                if (match) return out.toByteArray().copyOfRange(0, out.size() - delim.size)
            }
        }
    }

    private fun readChunked(ch: SocketChannel): ByteArray {
        val out = ByteArrayOutputStream()
        while (true) {
            val sizeLine = String(readUntil(ch, "\r\n".toByteArray()), StandardCharsets.US_ASCII).trim()
            val size = sizeLine.substringBefore(';').toInt(16)
            if (size == 0) {
                readUntil(ch, "\r\n".toByteArray()) // trailer 结束行（忽略 trailer 头）
                break
            }
            out.write(readN(ch, size))
            readUntil(ch, "\r\n".toByteArray()) // 块尾 CRLF
        }
        return out.toByteArray()
    }
}
