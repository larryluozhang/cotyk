package com.kimi.desktop

/**
 * FIX-AUTH-1D：账本 API 统一 Bearer 注入（CP-AUTH-01 写操作鉴权）。
 *
 * 桌面端所有账本调用（Owner Inbox / 创意箱 / 计划区，目标均为 prefs_inbox_url）
 * 都经 MiniHttp 发出，这里即唯一拦截点：MiniHttp 每次请求按 (方法, URL) 实时调用
 * [headersFor]，命中账本地址时统一合并 Authorization: Bearer <prefs_registry_token>，
 * 逐调用点零改动。
 *
 * - token 逐请求读取 [tokenProvider]（设置页改动下一次请求即生效，热生效）
 * - 读方法（GET/HEAD）token 为空时不带头，行为与旧版一致
 * - 写方法（POST/PUT/PATCH/DELETE）token 为空时请求不发出，直接抛引导错误，
 *   不裸透传服务端 401
 */
object LedgerAuth {
    const val MISSING_TOKEN_MESSAGE = "账本写操作需要 registry token（设置页填写）"

    private val writeMethods = setOf("POST", "PUT", "PATCH", "DELETE")

    /** 账本基地址（运行时求值）；测试可覆写指向本地 LedgerTestServer */
    @Volatile
    var ledgerBaseProvider: () -> String = { Prefs.inboxUrl() }

    /** registry token（运行时求值）；测试可覆写 */
    @Volatile
    var tokenProvider: () -> String = { Prefs.registryToken() }

    /** FIX-AUTH-2：用户显式配置的 inbox_token（prefs_inbox_token）；测试可覆写隔离真实用户配置 */
    @Volatile
    var explicitTokenProvider: () -> String = { Prefs.ledgerToken() }

    /** MiniHttp 统一拦截入口：返回需合并进请求头的鉴权头；空表 = 不注入 */
    internal fun headersFor(method: String, url: String): Map<String, String> {
        val base = ledgerBaseProvider().trim().trimEnd('/')
        // 调用方拼 URL 均以 base 为前缀（含端口）；前缀必须带路径斜杠，防 http://h:9300.evil 之类绕过
        if (base.isEmpty() || !url.startsWith("$base/")) return emptyMap()
        val token = Prefs.sanitizeToken(tokenProvider())
        if (token.isEmpty()) {
            if (method.uppercase() in writeMethods) throw ApiException(401, MISSING_TOKEN_MESSAGE)
            return emptyMap()
        }
        return mapOf("Authorization" to "Bearer $token")
    }
}
