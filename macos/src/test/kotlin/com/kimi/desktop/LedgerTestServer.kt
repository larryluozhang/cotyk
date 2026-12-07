package com.kimi.desktop

import com.sun.net.httpserver.HttpServer
import org.json.JSONObject
import java.net.InetSocketAddress
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors

internal data class LedgerTestRequest(val method: String, val path: String, val body: String, val authorization: String? = null) {
    fun json(): JSONObject = JSONObject(body)
}

internal data class LedgerTestResponse(val body: String, val code: Int = 200)

internal class LedgerTestServer(private val respond: (LedgerTestRequest) -> LedgerTestResponse) : AutoCloseable {
    val requests = CopyOnWriteArrayList<LedgerTestRequest>()
    private val executor = Executors.newCachedThreadPool { runnable -> Thread(runnable, "ledger-test-server").apply { isDaemon = true } }
    private val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0).apply {
        this.executor = this@LedgerTestServer.executor
        createContext("/") { exchange ->
            val request = LedgerTestRequest(
                exchange.requestMethod, exchange.requestURI.path,
                exchange.requestBody.use { String(it.readBytes(), Charsets.UTF_8) },
                exchange.requestHeaders.getFirst("Authorization")
            )
            requests.add(request)
            val response = respond(request)
            val bytes = response.body.toByteArray(Charsets.UTF_8)
            exchange.responseHeaders.set("Content-Type", "application/json; charset=utf-8")
            exchange.responseHeaders.set("Connection", "close")
            exchange.sendResponseHeaders(response.code, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }
        start()
    }
    val url: String get() = "http://127.0.0.1:${server.address.port}"
    override fun close() {
        server.stop(0)
        executor.shutdownNow()
    }
}
