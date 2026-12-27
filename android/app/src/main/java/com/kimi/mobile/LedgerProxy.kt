package com.kimi.mobile

import android.content.Context
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.ResponseBody.Companion.toResponseBody
import org.json.JSONObject
import java.net.URLEncoder

/**
 * ADR-REALM-v1 M4（p1-ledger 消费侧）：控制面桥代理。
 *
 * 新契约 manifest 的 visible_hosts 只下发 {route, name, proxy:true}——桥地址与
 * 桥 token 不再出服务端；app 经账本 `POST /api/v1/bridge-proxy/{route}/{path}`
 * 访问桥（client token 鉴权，服务端持桥凭证转发，见 task-ledger
 * ledger/bridge_tokens_api.py）。
 *
 * 实现：代理档案的"目标 URL"是一个带 `__proxy_route` 查询参数的占位 http URL
 * （okhttp 只接受 http/https scheme），Api 业务 client 的拦截器识别该参数后把
 * 请求改写到 {账本}/api/v1/bridge-proxy/{route}/{path}（client token 鉴权、
 * 拆账本信封还原桥响应）；直连目标原样放行，54 处 call-site 零改动。
 *
 * 兼容：旧服务端 manifest 仍带 url/token 时档案非代理形态，全部走直连现状。
 */
object LedgerProxy {
    const val ROUTE_PARAM = "__proxy_route"
    private const val PLACEHOLDER_BASE = "http://bridge-proxy.internal"

    private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()

    /** 代理档案目标标记：http://bridge-proxy.internal?__proxy_route={route} */
    fun proxyTarget(route: String): String =
        "$PLACEHOLDER_BASE/?$ROUTE_PARAM=${URLEncoder.encode(route, "UTF-8")}"

    fun isProxyTarget(server: String): Boolean = server.contains("$ROUTE_PARAM=")

    /** 目标标记 → route；非代理目标返回 null */
    fun routeOf(server: String): String? {
        val idx = server.indexOf("$ROUTE_PARAM=")
        if (idx < 0) return null
        val raw = server.substring(idx + ROUTE_PARAM.length + 1)
            .substringBefore('&').substringBefore(' ')
        return java.net.URLDecoder.decode(raw, "UTF-8").takeIf { it.isNotEmpty() }
    }

    /** client token：优先配对设备凭证（pairing_store，Keystore 加密存储）；
     *  兼容旧配对流程（device_token 存作账本 token 的装机）。 */
    fun clientToken(ctx: Context): String =
        PairingManager.loadCredentials(ctx)?.deviceToken?.takeIf { it.isNotBlank() }
            ?: Prefs.ledgerToken(ctx)

    /** 桥路径 + query → bridge-proxy 端点路径（账本端按 path 白名单校验） */
    fun proxyPath(route: String, pathAndQuery: String): String {
        val path = pathAndQuery.substringBefore('?')
        val query = pathAndQuery.substringAfter('?', "")
        var p = "/api/v1/bridge-proxy/$route/" + path.trimStart('/')
        if (query.isNotEmpty()) p += "?" + query
        return p
    }

    /** 代理目标 + 桥路径 → 完整请求 URL（builder 拼路径用）：
     *  {placeholder}/{path}?__proxy_route={route}&{原 query} */
    fun bridgeUrl(server: String, path: String): String {
        val route = routeOf(server) ?: return server + path
        val p = "/" + path.trimStart('/')
        val sep = if (p.contains('?')) "&" else "?"
        return "$PLACEHOLDER_BASE$p$sep$ROUTE_PARAM=${URLEncoder.encode(route, "UTF-8")}"
    }

    /** call-site 统一入口：代理档案 → (代理目标标记, client token)；直连档案 → (url, token) */
    fun targetFor(ctx: Context, url: String, token: String): Pair<String, String> {
        val route = routeOf(url) ?: return url to token
        return proxyTarget(route) to clientToken(ctx)
    }

    /** 请求是否代理目标（URL 带 __proxy_route 参数） */
    fun isProxyRequest(request: okhttp3.Request): Boolean =
        request.url.queryParameter(ROUTE_PARAM) != null

    /**
     * 经 bridge-proxy 执行一次桥请求：URL 改写为账本端点，拆信封还原桥响应。
     * - 仅 JSON body（GET/POST，账本白名单方法）；multipart（文件上传）不在 M4
     *   白名单转发面内，代理形态明确报错（发图见 UNRESOLVED）；
     * - 响应为账本信封 {ok, bridge, status, data}：data 即桥响应体（含桥
     *   {code,data} 信封时原样保留，由调用方 checkAuth 二次解包）；
     * - 桥错误由账本映射为 502 + detail。
     */
    fun execute(ctx: Context, request: okhttp3.Request): okhttp3.Response {
        val route = request.url.queryParameter(ROUTE_PARAM)
            ?: throw IllegalArgumentException("非代理目标: ${request.url}")
        val ledger = Api.inboxBaseUrl.trimEnd('/')
        val token = Prefs.sanitizeToken(
            request.header("Authorization")?.removePrefix("Bearer ")?.takeIf { it.isNotBlank() }
                ?: clientToken(ctx))
        val body = request.body
        val jsonBody: JSONObject? = when {
            body == null -> null
            body.contentType()?.subtype?.contains("json") == true -> try {
                val buf = okio.Buffer()
                body.writeTo(buf)
                JSONObject(buf.readUtf8())
            } catch (e: Exception) { null }
            else -> throw ApiException(
                -1, "代理主机暂不支持该请求类型（${body.contentType()}）：文件上传待桥代理白名单扩展")
        }
        // 桥路径 = 占位 URL 的 path（+ 除 __proxy_route 外的原 query）
        val query = request.url.queryParameterNames
            .filter { it != ROUTE_PARAM }
            .joinToString("&") { k ->
                request.url.queryParameterValues(k).filterNotNull()
                    .joinToString("&") { v -> "$k=$v" }
            }
        val bridgePath = request.url.encodedPath + if (query.isNotEmpty()) "?$query" else ""
        // 保留原请求方法：统一 POST 会让只接受 GET 的桥端点（如 /api/v1/workspaces）
        // 被桥 405 → bridge-proxy 502（2026-12-06 mi-9 工作区"无可用工作区"实证，
        // sessions 桥接受 POST 故幸免）。GET 不带 body，POST 才带。
        val outBody = if (request.method.equals("GET", ignoreCase = true)) null
                      else (jsonBody ?: JSONObject()).toString().toRequestBody(JSON_MEDIA)
        val proxyReq = okhttp3.Request.Builder()
            .url("$ledger${proxyPath(route, bridgePath)}")
            .header("Authorization", "Bearer $token")
            .method(request.method, outBody)
            .build()
        val resp = Api.rawClient.newCall(proxyReq).execute()
        val raw = resp.body?.string() ?: ""
        val unwrapped = try {
            val o = JSONObject(raw)
            if (o.has("ok") && o.has("data")) {
                when (val inner = o.opt("data")) {
                    is JSONObject -> inner.toString()
                    is String -> inner
                    else -> raw
                }
            } else raw
        } catch (e: Exception) { raw }
        return resp.newBuilder()
            .body(unwrapped.toResponseBody("application/json; charset=utf-8".toMediaType()))
            .build()
    }

    /** 桥请求方法是否可经代理转发（账本白名单放行 GET/POST/PATCH，PATCH 仅会话重命名 title 路径） */
    fun methodAllowed(method: String): Boolean =
        method.uppercase() in listOf("GET", "POST", "PATCH")
}
