package com.kimi.desktop

import androidx.compose.runtime.snapshots.Snapshot
import java.io.File
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertFalse
import kotlin.test.assertTrue

/**
 * 快照线程纪律回归（2026-12-27 崩窗实证）。
 *
 * 事故：`loadSidebar` 整段包在 `withContext(Dispatchers.IO)` 里，多台主机并发在 IO 线程上
 * 写 `AppState` 的 SnapshotStateList/SnapshotStateMap 再排序，`reconcileSessions` 还在后台线程
 * `Snapshot.withMutableSnapshot` 提交；与 EDT 重组抢同一份快照，日志依次出现
 * `ConcurrentModificationException` / `SnapshotApplyConflictException` /
 * `IllegalStateException: Reading a state that was created after the snapshot was taken`，
 * Compose 弹窗后应用退出。
 *
 * 这里不加行为断言（并发竞态无法稳定复现），改为锁住纪律本身：
 *  - `AppState` 里不允许再出现后台可变快照提交；
 *  - `AppUpdater` 的后台回调必须投 EDT（`SwingUtilities.invokeLater`）；
 *  - 侧栏发布链路（loadSidebar/fetchProfileSidebar/publishSidebar）只允许在 `Dispatchers.Main` 上写状态。
 */
class SnapshotThreadingTest {

    private val sourceRoot = File("src/main/kotlin/com/kimi/desktop")
    private val config = File(System.getProperty("user.home"), ".cotyk/config.properties")

    @BeforeTest
    fun setUp() {
        config.delete()
    }

    @AfterTest
    fun tearDown() {
        config.delete()
    }

    private fun source(name: String): String = File(sourceRoot, name).readText()

    private fun lineOf(text: String, needle: String): Int {
        val idx = text.indexOf(needle)
        assertTrue(idx >= 0, "源码里找不到锚点：$needle")
        return text.take(idx).count { it == '\n' } + 1
    }

    @Test
    fun `主源码不再使用后台可变快照提交`() {
        val offenders = sourceRoot.listFiles { f -> f.isFile && f.name.endsWith(".kt") }
            .orEmpty()
            .filter { file ->
                file.readLines().any { line ->
                    // 注释里可以提（讲清事故原因），代码里不行
                    !line.trim().startsWith("//") &&
                        !line.trim().startsWith("*") &&
                        line.contains("withMutableSnapshot")
                }
            }
            .map { it.name }
        assertTrue(
            offenders.isEmpty(),
            "后台线程可变快照提交会与 EDT 重组抢快照（2026-12-27 崩窗根因）：$offenders 应改为投 EDT"
        )
    }

    @Test
    fun `更新器后台回调投递到 EDT`() {
        val updater = source("AppUpdater.kt")
        assertTrue(
            updater.contains("private fun dispatch(block: () -> Unit) = SwingUtilities.invokeLater(block)"),
            "AppUpdater 的后台回调必须投 EDT：后台直接写 Compose 状态会抛 snapshot 未应用异常"
        )
        assertFalse(
            updater.contains("import androidx.compose.runtime.snapshots.Snapshot"),
            "AppUpdater 不应再依赖 Snapshot 后台提交"
        )
    }

    @Test
    fun `侧栏发布链路的状态写入都在 UI 线程`() {
        val main = source("MainScreen.kt")
        // loadSidebar：抓取在 IO，但四个状态写入段落必须各自包在 Dispatchers.Main 里
        val loadStart = lineOf(main, "private suspend fun loadSidebar(")
        val loadEnd = lineOf(main, "private suspend fun fetchProfileSidebar(")
        val loadSidebar = main.lines().subList(loadStart - 1, loadEnd - 1).joinToString("\n")
        val mainHops = Regex("withContext\\(([^)]*Dispatchers\\.Main[^)]*)\\)").findAll(loadSidebar).count()
        assertTrue(
            mainHops >= 3,
            "loadSidebar 的三处状态写入（退避判定/单机结果/轮末清理）都必须在 Dispatchers.Main 上执行，实测只有 $mainHops 处"
        )
        assertTrue(
            loadSidebar.contains("async(Dispatchers.IO"),
            "抓取本身应留在 IO，不要把网络搬回 UI 线程"
        )

        // fetchProfileSidebar：纯 IO 函数，不得再碰 AppState
        val fetchStart = lineOf(main, "private suspend fun fetchProfileSidebar(")
        val fetchEnd = lineOf(main, "internal data class HostFetchGates(")
        val fetch = main.lines().subList(fetchStart - 1, fetchEnd - 1).joinToString("\n")
        assertFalse(fetch.contains("state."), "fetchProfileSidebar 必须保持纯 IO：不能读写 Compose 状态")

        // reconcileSessions：状态列表写操作直接做，不再包快照
        val appState = source("AppState.kt")
        val recStart = lineOf(appState, "fun reconcileSessions(")
        val recBody = appState.lines().subList(recStart - 1, recStart + 12).joinToString("\n")
        assertFalse(recBody.contains("withMutableSnapshot"), "reconcileSessions 不得再包后台快照")
    }

    @Test
    fun `活动档案地址解析不写状态`() {
        val appState = source("AppState.kt")
        val start = lineOf(appState, "fun server(): String")
        val body = appState.lines().subList(start - 1, start + 6).joinToString("\n")
        assertFalse(
            body.contains("serverUrlError ="),
            "server() 常在 withContext(Dispatchers.IO) 里被调用，不能顺手写状态；诊断改走 serverUrlDiagnostic()"
        )
        assertTrue(appState.contains("fun serverUrlDiagnostic()"), "缺少 UI 线程可用的地址解析诊断入口")
    }

    @Test
    fun `在已提交快照里读后创建的状态会抛同一个异常`() {
        // 复现异常语义（不依赖 AWT）：在快照之外创建状态 → 进入快照读取即抛
        val snapshot = Snapshot.takeSnapshot()
        try {
            val created = androidx.compose.runtime.mutableStateOf(0)
            val error = runCatching {
                Snapshot.withMutableSnapshot { } // 强制 apply 一次，让快照版本前移
                snapshot.enter { created.value }
            }.exceptionOrNull()
            assertTrue(
                error is IllegalStateException && error.message.orEmpty().contains("Reading a state"),
                "预期快照版本不匹配异常，实际：$error"
            )
        } finally {
            snapshot.dispose()
        }
    }
}
