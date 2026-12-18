package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

/**
 * FIX-SIDEBAR-ISOLATION（2026-12-17）：多主机侧栏失败主机退避 + 旧快照保留 + 失败类型分层。
 * 纯函数测试（HostSidebar.kt）：合并、失败保留、自定义排序、失效标注、错误文案、退避参数。
 */
class SidebarSnapshotMergeTest {

    private fun session(id: String, profileId: String, updatedAt: String = "2026-12-16T10:00:00Z", busy: Boolean = false, pending: String = "none") =
        SessionItem(id = id, title = id, updatedAt = updatedAt, busy = busy, workspaceId = "w1", profileId = profileId, pendingInteraction = pending)

    private fun snap(profileId: String, sessions: List<SessionItem>, stale: Boolean = false, fetchedAt: Long = 1000L, err: String? = null, blocked: Boolean = false) =
        HostSidebarSnapshot(profileId, sessions, emptyList(), "kimi", emptyList(), fetchedAt, stale, err, blocked)

    @Test
    fun `合并各主机快照按更新时间排序`() {
        val a = snap("A", listOf(session("s1", "A", "2026-12-16T09:00:00Z")))
        val b = snap("B", listOf(session("s2", "B", "2026-12-16T11:00:00Z"), session("s3", "B", "2026-12-16T08:00:00Z")))
        val merged = mergeSidebarSnapshots(mapOf("A" to a, "B" to b))
        assertEquals(listOf("s2", "s1", "s3"), merged.map { it.id })
    }

    @Test
    fun `失败主机保留旧快照且标 stale，另一台 unaffected`() {
        val prevB = snap("B", listOf(session("b1", "B")), fetchedAt = 5000L)
        // B 本轮超时：保留旧快照 + isStale
        val failed = applyHostFetchResult("B", prevB, 9000L, Result.failure(java.io.IOException("timeout after 8000ms")))
        assertTrue(failed.isStale)
        assertFalse(failed.authBlocked)
        assertEquals(listOf("b1"), failed.sessions.map { it.id })
        assertEquals(5000L, failed.fetchedAtMs, "失败时 fetchedAt 不变（数据截至时间仍是上次成功）")
        assertTrue(failed.lastError!!.contains("timeout"))

        // A 本轮成功
        val okA = applyHostFetchResult("A", null, 9000L,
            Result.success(FetchedHostData(listOf(session("a1", "A")), emptyList(), "kimi")))
        assertFalse(okA.isStale)

        val merged = mergeSidebarSnapshots(mapOf("A" to okA, "B" to failed))
        assertEquals(setOf("a1", "b1"), merged.map { it.id }.toSet(), "失败主机 B 的旧会话不消失")
        assertEquals(setOf("B"), staleProfileIds(mapOf("A" to okA, "B" to failed)))
    }

    @Test
    fun `主机被移除后其会话从合并结果消失`() {
        val a = snap("A", listOf(session("a1", "A")))
        val b = snap("B", listOf(session("b1", "B")))
        val merged = mergeSidebarSnapshots(mapOf("A" to a)) // B 已从 map 移除
        assertEquals(listOf("a1"), merged.map { it.id })
        assertFalse(merged.any { it.profileId == "B" })
    }

    @Test
    fun `历史成功后失败保留最后成功数据`() {
        val ok = applyHostFetchResult("B", null, 1000L,
            Result.success(FetchedHostData(listOf(session("b1", "B")), emptyList(), "kimi")))
        val fail1 = applyHostFetchResult("B", ok, 2000L, Result.failure(java.io.IOException("connect refused")))
        val ok2 = applyHostFetchResult("B", fail1, 3000L,
            Result.success(FetchedHostData(listOf(session("b2", "B")), emptyList(), "kimi")))
        assertFalse(ok2.isStale)
        assertEquals(listOf("b2"), ok2.sessions.map { it.id })
        val fail2 = applyHostFetchResult("B", ok2, 4000L, Result.failure(java.io.IOException("timeout")))
        assertTrue(fail2.isStale)
        assertEquals(listOf("b2"), fail2.sessions.map { it.id })
    }

    @Test
    fun `401 与 403 判 BLOCKED，超时判 TRANSIENT，URL 缺失判 BLOCKED`() {
        assertEquals(HostFailureKind.BLOCKED, HostFailureKind.classify(ApiException(401, "Token 无效或已过期（HTTP 401）")))
        assertEquals(HostFailureKind.BLOCKED, HostFailureKind.classify(ApiException(403, "forbidden")))
        assertEquals(HostFailureKind.TRANSIENT, HostFailureKind.classify(java.io.IOException("timeout after 8000ms on http://x")))
        assertEquals(HostFailureKind.TRANSIENT, HostFailureKind.classify(ApiException(502, "bad gateway")))
        assertEquals(HostFailureKind.BLOCKED, HostFailureKind.classify(IllegalStateException("档案 'x' 缺少 url（direct 模式）")))

        val prev = snap("B", listOf(session("b1", "B")))
        val blocked = applyHostFetchResult("B", prev, 1L, Result.failure(ApiException(401, "Token 无效")))
        assertTrue(blocked.authBlocked)
        assertTrue(blocked.isStale)
        // 无旧快照的 BLOCKED 也产出占位快照（有 error 可展示）
        val noPrev = applyHostFetchResult("C", null, 1L, Result.failure(ApiException(401, "Token 无效")))
        assertTrue(noPrev.sessions.isEmpty())
        assertTrue(noPrev.authBlocked)
        assertTrue(noPrev.lastError!!.isNotBlank())
    }

    @Test
    fun `退避阶梯 2s 起指数到 60s 封顶且抖动在正负25百分比内`() {
        assertEquals(2000L, SidebarBackoff.delayMs(1))
        assertEquals(4000L, SidebarBackoff.delayMs(2))
        assertEquals(8000L, SidebarBackoff.delayMs(3))
        assertEquals(16000L, SidebarBackoff.delayMs(4))
        assertEquals(32000L, SidebarBackoff.delayMs(5))
        assertEquals(60000L, SidebarBackoff.delayMs(6))
        assertEquals(60000L, SidebarBackoff.delayMs(7), "封顶 60s")
        assertEquals(0L, SidebarBackoff.delayMs(0))
        // 抖动范围
        val d = SidebarBackoff.delayMs(3, 0.75)
        assertTrue(d in 6000L..8000L, "jitter 0.75 → 6000")
        val d2 = SidebarBackoff.delayMs(3, 1.25)
        assertTrue(d2 in 8000L..10000L, "jitter 1.25 → 10000")
        // 随机 jitter 落在 [0.75,1.25]
        repeat(100) {
            val j = SidebarBackoff.randomJitter()
            assertTrue(j >= 0.75 && j <= 1.25)
        }
    }

    @Test
    fun `错误横幅按主机拼接且仅含过期主机`() {
        val ok = snap("A", listOf(session("a1", "A")))
        val stale = snap("B", listOf(session("b1", "B")), stale = true, err = "timeout after 8000ms")
        val blocked = snap("C", emptyList(), stale = true, err = "Token 无效", blocked = true)
        val text = sidebarErrorText(mapOf("A" to ok, "B" to stale, "C" to blocked)) { "主机$it" }
        assertNotNull(text)
        assertTrue(text.contains("主机B：离线（timeout after 8000ms）"))
        assertTrue(text.contains("主机C：认证失效（Token 无效）"))
        assertFalse(text.contains("主机A"))
        // 无过期主机 → null（不显示横幅）
        assertEquals(null, sidebarErrorText(mapOf("A" to ok)) { it })
    }

    @Test
    fun `已归档合并保留各主机数据`() {
        val a = HostSidebarSnapshot("A", emptyList(), emptyList(), "kimi", archived = listOf(session("a-arch", "A")), fetchedAtMs = 1L)
        val b = HostSidebarSnapshot("B", emptyList(), emptyList(), "kimi", archived = listOf(session("b-arch", "B", "2026-12-16T11:00:00Z")), fetchedAtMs = 1L)
        val merged = mergeArchivedSnapshots(mapOf("A" to a, "B" to b))
        assertEquals(listOf("b-arch", "a-arch"), merged.map { it.id })
    }
}
