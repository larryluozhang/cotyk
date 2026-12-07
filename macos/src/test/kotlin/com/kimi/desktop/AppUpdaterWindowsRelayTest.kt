package com.kimi.desktop

import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertTrue

/**
 * Windows 接力式静默更新 bat 生成逻辑（owner 2026-11-29 定稿）：
 * 命令序列（等待进程退出 → msiexec /passive → 重开 COTYK.exe）、路径转义、
 * 失败路径（msiexec 非零不重启不删旧安装）、CRLF 行尾与日志落点。
 */
class AppUpdaterWindowsRelayTest {

    private val msi = File("""C:\Users\tester\AppData\Local\Temp\kimi-update-12345.msi""")
    private val exe = File("""C:\Program Files\COTYK\COTYK.exe""")
    private val log = File("""C:\Users\tester\.kimi-mobile\app.log""")

    private fun bat(pid: Long = 4242): String =
        AppUpdater.buildWindowsInstallBat(msi, pid, exe, log)

    private fun lines(pid: Long = 4242): List<String> = bat(pid).split("\r\n")

    // ---- 命令序列 ----

    @Test
    fun `bat command sequence waits then installs then relaunches`() {
        val ls = lines()
        val waitIdx = ls.indexOfFirst { it.contains("tasklist /FI \"PID eq 4242\"") }
        val msiIdx = ls.indexOfFirst { it.startsWith("msiexec /i ") }
        val startIdx = ls.indexOfFirst { it.startsWith("start \"\" ") }
        assertTrue(waitIdx >= 0, "缺 tasklist 进程等待行")
        assertTrue(msiIdx > waitIdx, "msiexec 必须在进程退出等待之后")
        assertTrue(startIdx > msiIdx, "重启 COTYK 必须在 msiexec 之后")
        assertTrue(ls.any { it == ":wait" }, "缺 :wait 轮询标签")
        assertTrue(ls.any { it.contains("goto :wait") }, "等待行必须回跳 :wait 形成轮询")
    }

    @Test
    fun `msiexec invoked passive norestart with quoted package path`() {
        val line = lines().first { it.startsWith("msiexec /i ") }
        assertEquals(
            "msiexec /i \"${msi.absolutePath}\" /passive /norestart",
            line
        )
    }

    @Test
    fun `relaunch starts installed exe with empty title`() {
        val line = lines().first { it.startsWith("start \"\" ") }
        assertEquals("start \"\" \"${exe.absolutePath}\"", line)
    }

    // ---- 失败路径 ----

    @Test
    fun `msiexec failure keeps old install and skips relaunch`() {
        val ls = lines()
        val rcCheck = ls.indexOfFirst { it.contains("if errorlevel 1") }
        val msiIdx = ls.indexOfFirst { it.startsWith("msiexec /i ") }
        val startIdx = ls.indexOfFirst { it.startsWith("start \"\" ") }
        assertTrue(rcCheck in (msiIdx + 1) until startIdx, "RC 检查必须位于 msiexec 与重启之间")
        // 失败分支只记日志并 goto :eof——不出现 rm/del 旧安装目录的动作（回滚交由 MSI 自身）
        val failBlock = ls.subList(rcCheck, startIdx)
        assertTrue(failBlock.any { it.trim() == "goto :eof" }, "失败分支必须直接结束")
        assertFalse(failBlock.any { it.contains("del ", ignoreCase = true) || it.contains("rmdir", ignoreCase = true) },
            "失败分支不得删除旧安装")
    }

    // ---- 日志 ----

    @Test
    fun `bat logs into kimi-mobile app log`() {
        val text = bat()
        assertTrue(text.contains("set \"LOG=\"${log.absolutePath}\""), "LOG 指向 ~/.kimi-mobile/app.log")
        assertTrue(text.contains("[update-bat]"), "日志行带 update-bat 标签可溯")
        assertTrue(text.contains(">> %LOG%"), "日志追加写")
    }

    // ---- 路径转义 ----

    @Test
    fun `paths with spaces stay quoted`() {
        val spaced = File("""C:\Users\John Doe\AppData\Local\Temp\kimi update.msi""")
        val text = AppUpdater.buildWindowsInstallBat(spaced, 7, exe, log)
        assertTrue(text.contains("msiexec /i \"${spaced.absolutePath}\" /passive"), "含空格路径必须整体加引号")
    }

    @Test
    fun `cmd metacharacters are rejected`() {
        for (bad in listOf("C:\\a%PATH%\\x.msi", "C:\\a!b\\x.msi", "C:\\a\"b\\x.msi")) {
            assertFailsWith<IllegalArgumentException>("必须拒绝 cmd 元字符：$bad") {
                AppUpdater.batQuote(bad)
            }
        }
    }

    // ---- 行尾与结构 ----

    @Test
    fun `bat uses CRLF line endings for cmd label parsing`() {
        val text = bat()
        assertFalse(text.replace("\r\n", "").contains("\n"), "存在裸 LF 行尾，cmd goto 标签解析不可靠")
        assertTrue(text.startsWith("@echo off\r\n"), "首行必须 @echo off")
    }

    @Test
    fun `pid interpolated into wait line`() {
        assertTrue(lines(9999).any { it.contains("PID eq 9999") })
    }

    // ---- cmd 代码页无关性 ----

    @Test
    fun `bat body is pure ascii so cmd codepage cannot corrupt parsing`() {
        val text = bat()
        assertTrue(text.all { it.code in 0..127 }, "cmd 按 GBK 等代码页解析批处理，UTF-8 多字节可能吞掉后续引号/括号")
    }

    @Test
    fun `non-ascii paths survive the platform codepage write`() {
        val gbk = charset("GBK")
        val chineseMsi = File("""C:\Users\张三\AppData\Local\Temp\kimi-update-9.msi""")
        val text = AppUpdater.buildWindowsInstallBat(chineseMsi, 7, exe, log)
        val decoded = text.toByteArray(gbk).toString(gbk)
        assertTrue(decoded.contains("msiexec /i \"${chineseMsi.absolutePath}\" /passive /norestart"), "中文用户名路径经 GBK 落盘回读必须原样")
    }

    @Test
    fun `bat charset falls back to utf8 off windows`() {
        if (!AppUpdater.isWindows) assertEquals(Charsets.UTF_8, AppUpdater.windowsBatCharset())
    }

    // ---- 下载扩展名 ----

    @Test
    fun `package extension per os`() {
        assertEquals(".msi", AppUpdater.packageExtension(windows = true))
        assertEquals(".dmg", AppUpdater.packageExtension(windows = false))
    }
}
