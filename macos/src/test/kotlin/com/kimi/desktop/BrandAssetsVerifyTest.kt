package com.kimi.desktop

import java.io.File
import kotlin.io.path.createTempDirectory
import kotlin.io.path.writeBytes
import org.junit.Assume.assumeTrue
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

/**
 * 品牌资产单源校验（资源层 icon.png 与打包层 icns/ico/iconset 必须与 brand/ 同源）：
 * 真跑 scripts/generate-brand-assets.py verify——仓内现状须绿；把旧图标塞进生成物须红并点名文件。
 */
class BrandAssetsVerifyTest {

    private val script = File("scripts/generate-brand-assets.py")

    private fun run(vararg args: String): Pair<Int, String> = runCatching {
        val proc = ProcessBuilder("python3", script.absolutePath, *args).redirectErrorStream(true).start()
        val out = proc.inputStream.bufferedReader().readText()
        proc.waitFor() to out
    }.getOrElse { -1 to it.toString() }

    /** 无 Pillow 的机器上跳过而非误红（脚本缺依赖退出码 2） */
    private fun requirePillow(out: String) = assumeTrue(out, !out.contains("PIL (Pillow) is required", ignoreCase = true))

    private fun copyRepoTo(dst: File) {
        for (dir in listOf("brand", "packaging", "src")) {
            File(dir).copyRecursively(File(dst, dir))
        }
        dst.resolve("scripts").mkdirs()
        script.copyTo(File(dst, "scripts/generate-brand-assets.py"))
    }

    @Test
    fun `committed brand assets match the single source`() {
        val (rc, out) = run("verify")
        requirePillow(out)
        assertEquals(0, rc, out)
        assertTrue(out.contains("verifyBrandAssets OK"), out)
    }

    @Test
    fun `stale runtime icon in resources is rejected by name`() {
        val tmp = createTempDirectory("brand-verify-").toFile()
        try {
            copyRepoTo(tmp)
            // 资源层漏换：把旧 K 气泡（base1024）塞回 src/main/resources/icon.png
            File(tmp, "src/main/resources/icon.png").writeBytes(File("brand/icon/base1024.png").readBytes())
            val (rc, out) = run("verify", "--root", tmp.absolutePath)
            requirePillow(out)
            assertEquals(1, rc, out)
            assertTrue(out.contains("STALE   src/main/resources/icon.png"), out)
            assertFalse(out.contains("packaging/icon.ico"), "打包层未动不应被点名：$out")
        } finally {
            tmp.deleteRecursively()
        }
    }

    @Test
    fun `stale packaging icon is rejected too`() {
        val tmp = createTempDirectory("brand-verify-").toFile()
        try {
            copyRepoTo(tmp)
            // 打包层漏换：ico 换成旧 K 气泡
            File(tmp, "packaging/icon.ico").writeBytes(File("brand/icon/base1024.png").readBytes())
            val (rc, out) = run("verify", "--root", tmp.absolutePath)
            requirePillow(out)
            assertEquals(1, rc, out)
            assertTrue(out.contains("STALE   packaging/icon.ico"), out)
        } finally {
            tmp.deleteRecursively()
        }
    }

    @Test
    fun `missing generated file is reported as missing`() {
        val tmp = createTempDirectory("brand-verify-").toFile()
        try {
            copyRepoTo(tmp)
            assertTrue(File(tmp, "packaging/win_256.png").delete())
            val (rc, out) = run("verify", "--root", tmp.absolutePath)
            requirePillow(out)
            assertEquals(1, rc, out)
            assertTrue(out.contains("MISSING packaging/win_256.png"), out)
        } finally {
            tmp.deleteRecursively()
        }
    }
}
