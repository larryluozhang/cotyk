package com.kimi.desktop

import java.util.Properties

/** 应用版本号；唯一来源是 build.gradle.kts 的 version，经 generateVersionProperties 写入资源 */
object AppVersion {
    /** 用户可见品牌展示串；与 build.gradle.kts 的 packageName / .app 包名一致 */
    const val BRAND = "COTYK"
    const val SLOGAN = "One Human. Many Agents."
    const val SUBTITLE = "人类主控的 AI Agent 协作工作台"

    val CURRENT: String by lazy {
        runCatching {
            val p = Properties()
            AppVersion::class.java.getResourceAsStream("/version.properties")?.use { p.load(it) }
            p.getProperty("version")
        }.getOrNull() ?: "unknown"
    }
}
