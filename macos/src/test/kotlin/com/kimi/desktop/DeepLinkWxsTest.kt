package com.kimi.desktop

import java.io.File
import kotlin.test.Test
import kotlin.test.assertTrue

/**
 * cotyk:// 协议注册 WiX 片段静态断言（2026-11-30 X1 实证：MSI 装后 HKCR\cotyk 只有
 * 'URL Protocol' 空壳、缺 shell\open\command，深链完全无法唤起）。
 * 本机无法装 MSI，这里对 packaging/windows/cotyk-deeplink.wxs 与 build.gradle.kts
 * 挂接做静态检查；X1 实机验证步骤见交付报告/docs。
 */
class DeepLinkWxsTest {

    private val wxs: File by lazy {
        // 测试工作目录为项目根（Gradle Test 默认）
        File("packaging/windows/cotyk-deeplink.wxs")
    }
    private val wxsText: String by lazy { wxs.readText() }

    @Test
    fun `wxs fragment exists`() {
        assertTrue(wxs.isFile, "缺少 WiX 片段 packaging/windows/cotyk-deeplink.wxs")
    }

    @Test
    fun `registers URL Protocol progid under HKCU Software Classes`() {
        assertTrue(wxsText.contains("Key=\"Software\\Classes\\cotyk\""), "缺 ProgId 键 Software\\Classes\\cotyk")
        assertTrue(wxsText.contains("Name=\"URL Protocol\""), "缺 'URL Protocol' 空值项")
    }

    @Test
    fun `registers shell open command pointing at COTYK exe with url argument`() {
        assertTrue(
            wxsText.contains("Key=\"Software\\Classes\\cotyk\\shell\\open\\command\""),
            "缺 shell\\open\\command 键（X1 实证缺失导致深链无法唤起）"
        )
        assertTrue(
            wxsText.contains("[INSTALLDIR]COTYK.exe"),
            "command 默认值必须指向 jpackage 安装目录的 COTYK.exe"
        )
        assertTrue(wxsText.contains("%1"), "command 必须以 %1 透传深链 URL")
    }

    @Test
    fun `registry keys removed on uninstall`() {
        val occurrences = "Action=\"createAndRemoveOnUninstall\"".let { needle ->
            wxsText.split(needle).size - 1
        }
        assertTrue(occurrences >= 2, "ProgId 与 shell\\open\\command 两处注册项都须随卸载移除")
    }

    @Test
    fun `gradle wires wxs into jpackage resource dir`() {
        val gradle = File("build.gradle.kts").readText()
        assertTrue(
            gradle.contains("appResourcesRootDir") && gradle.contains("packaging/windows"),
            "build.gradle.kts 必须把 packaging/windows 挂为 appResourcesRootDir（jpackage --resource-dir，WiX 自动拾取 .wxs）"
        )
    }

    @Test
    fun `runtime HKCU fallback untouched`() {
        val deeplink = File("src/main/kotlin/com/kimi/desktop/PairingDeepLink.kt").readText()
        assertTrue(
            deeplink.contains("HKCU\\Software\\Classes\\"),
            "应用内 registerWindows() HKCU 兜底必须保留（安装期注册之外的双保险）"
        )
        assertTrue(deeplink.contains("shell\\open\\command"), "运行时兜底同样写 shell\\open\\command")
    }
}
