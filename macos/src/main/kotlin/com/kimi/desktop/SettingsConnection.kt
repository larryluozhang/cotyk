package com.kimi.desktop

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/** 主机档案「测试连接」：GET {url}/api/v1/sessions（带 token，5s 超时），成功返回会话数 */
object SettingsConnection {
    sealed class Result {
        data class Ok(val sessionCount: Int) : Result()
        data class Fail(val message: String) : Result()
    }

    suspend fun test(profile: HostProfile): Result = withContext(Dispatchers.IO) {
        // direct 档案缺 url 的 fail-fast：测试连接直接给可读诊断，不抛到设置页
        val url = try {
            Prefs.serverUrl(profile)
        } catch (e: IllegalStateException) {
            return@withContext Result.Fail(e.message ?: "档案 url 配置缺失")
        }
        try {
            val resp = MiniHttp.get(
                "$url/api/v1/sessions",
                headers = mapOf("Authorization" to "Bearer ${Prefs.token(profile)}"),
                timeoutMs = 5_000
            )
            if (resp.code !in 200..299) {
                Result.Fail("HTTP ${resp.code}${resp.body.take(120)}")
            } else {
                Result.Ok(parseSessionCount(resp.body))
            }
        } catch (e: Exception) {
            Result.Fail("${e.javaClass.simpleName}: ${e.message ?: "连接失败"}")
        }
    }

    /** 兼容 {code,data:[...]} 包裹与直接数组两种响应形态 */
    private fun parseSessionCount(body: String): Int {
        return try {
            val json = org.json.JSONObject(body)
            val data = json.opt("data")
            when (data) {
                is org.json.JSONArray -> data.length()
                is org.json.JSONObject -> data.optJSONArray("items")?.length()
                    ?: data.optJSONArray("sessions")?.length() ?: 0
                else -> 0
            }
        } catch (e: Exception) {
            try {
                org.json.JSONArray(body).length()
            } catch (e2: Exception) {
                0
            }
        }
    }
}
