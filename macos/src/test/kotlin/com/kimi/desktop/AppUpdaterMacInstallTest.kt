package com.kimi.desktop

import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class AppUpdaterMacInstallTest {

    private val dmg = File("""/var/folders/ab/cd/T/kimi-update-123 "a".dmg""")

    private fun script(): String = AppUpdater.buildMacInstallScript(dmg, 4242)

    @Test
    fun `script never hardcodes legacy Kimi Mobile name for target or open`() {
        val text = script()
        assertFalse(text.contains("/Applications/Kimi Mobile.app\n"), "目标路径不得写死旧名")
        assertFalse(text.contains("open -a"), "不得用 open -a 按旧名启动")
        assertTrue(text.contains("""TARGET_APP="/Applications/${'$'}APP_NAME""""), "目标必须取自 DMG 内实际包名")
        assertTrue(text.contains("""open "${'$'}TARGET_APP""""), "必须按完整路径拉起新包")
    }

    @Test
    fun `script stages clean copy and swaps via mv instead of merging into live bundle`() {
        val text = script()
        val stageCp = text.indexOf("""cp -R "${'$'}SRC_APP" "${'$'}NEW_APP"""")
        val mvOld = text.indexOf("""mv "${'$'}TARGET_APP" "${'$'}BACKUP_APP"""")
        val mvNew = text.indexOf("""mv "${'$'}NEW_APP" "${'$'}TARGET_APP"""")
        assertTrue(stageCp > 0, "必须先拷到独立暂存目录 NEW_APP")
        assertTrue(mvOld > stageCp, "确认拷成功后才把旧包移到备份")
        assertTrue(mvNew > mvOld, "备份后再把新包 mv 到目标路径")
        assertFalse(text.contains("""cp -R "${'$'}MNT"/*.app /Applications/"""), "不得直接往已存在的 .app 里合并 cp（会残留旧 jar）")
        assertTrue(text.contains("""if ! mv "${'$'}NEW_APP" "${'$'}TARGET_APP"; then"""), "替换失败必须有回滚分支")
        assertTrue(text.contains("""rm -rf "${'$'}STAGE_DIR""""), "成功后必须清理暂存目录")
    }

    @Test
    fun `script cleans legacy bundle only when different from target`() {
        val text = script()
        assertTrue(text.contains("""if [ "${'$'}LEGACY_APP" != "${'$'}TARGET_APP" ] && [ -d "${'$'}LEGACY_APP" ]; then"""))
        assertTrue(text.contains("""rm -rf "${'$'}LEGACY_APP""""))
    }

    @Test
    fun `dmg path with quotes and spaces is single-quote escaped`() {
        assertEquals("'/a/'\\''b c.dmg'", AppUpdater.shQuote("/a/'b c.dmg"))
        val text = script()
        assertTrue(text.contains("hdiutil attach -nobrowse -mountpoint \"${'$'}MNT\" ${AppUpdater.shQuote(dmg.absolutePath)}"))
        assertTrue(text.contains("rm -f ${AppUpdater.shQuote(dmg.absolutePath)}"))
    }

    @Test
    fun `script passes bash syntax check`() {
        val tmp = File.createTempFile("kimi-mac-install-test-", ".sh")
        try {
            tmp.writeText(script())
            val p = ProcessBuilder("/bin/bash", "-n", tmp.absolutePath).redirectErrorStream(true).start()
            val out = p.inputStream.bufferedReader().readText()
            assertEquals(0, p.waitFor(), "bash -n 语法检查失败：$out")
        } finally {
            tmp.delete()
        }
    }
}
