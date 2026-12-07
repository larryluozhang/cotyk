package com.kimi.desktop

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class WorkspaceFilterTest {
    private val profiles = listOf(
        HostProfile("host-a", "主机 A", "http://a", "token-a"),
        HostProfile("host-b", "主机 B", "http://b", "token-b")
    )

    private fun session(id: String, profileId: String, workspaceId: String) = SessionItem(
        id = id,
        title = id,
        updatedAt = "",
        busy = false,
        workspaceId = workspaceId,
        profileId = profileId
    )

    @Test
    fun dispatchWorkspaceIsMergedAndFirst() {
        val workspaces = mapOf(
            "host-a" to listOf(
                WorkspaceItem("normal-a", "项目 A", "/a"),
                WorkspaceItem("__agent_dispatch__", "🤖 调度任务", "/dispatch-a")
            ),
            "host-b" to listOf(
                WorkspaceItem("__agent_dispatch__", "🤖 调度任务", "/dispatch-b"),
                WorkspaceItem("normal-b", "项目 B", "/b")
            )
        )

        assertEquals(
            listOf(
                "" to "__agent_dispatch__",
                "host-a" to "normal-a",
                "host-b" to "normal-b"
            ),
            workspaceFilterEntries(profiles, workspaces)
        )
        assertEquals(
            listOf("" to "__agent_dispatch__", "host-b" to "normal-b"),
            workspaceFilterEntries(profiles, workspaces, selectedHostId = "host-b")
        )
    }

    @Test
    fun noDispatchWorkspaceDoesNotCreateEmptyVirtualEntry() {
        val workspaces = mapOf(
            "host-a" to listOf(WorkspaceItem("normal-a", "项目 A", "/a"))
        )
        assertEquals(listOf("host-a" to "normal-a"), workspaceFilterEntries(profiles, workspaces))
    }

    @Test
    fun allWorkspacesHidesDispatchSessions() {
        val human = session("human", "host-a", "normal-a")
        val dispatch = session("dispatch", "host-b", "__agent_dispatch__")

        assertTrue(matchesWorkspaceFilter(human, null))
        assertFalse(matchesWorkspaceFilter(dispatch, null))
    }

    @Test
    fun dispatchFilterMatchesEveryProfileWithoutChangingSessionIdentity() {
        val first = session("dispatch-a", "host-a", "__agent_dispatch__")
        val second = session("dispatch-b", "host-b", "__agent_dispatch__")
        val human = session("human", "host-a", "normal-a")
        val filter = "" to "__agent_dispatch__"

        assertTrue(matchesWorkspaceFilter(first, filter))
        assertTrue(matchesWorkspaceFilter(second, filter))
        assertFalse(matchesWorkspaceFilter(human, filter))
        assertEquals(listOf("host-a", "host-b"), listOf(first, second).map { it.profileId })
    }

    @Test
    fun regularWorkspaceStillMatchesOnlyItsOwnProfile() {
        val filter = "host-a" to "shared-workspace-id"
        assertTrue(matchesWorkspaceFilter(session("a", "host-a", "shared-workspace-id"), filter))
        assertFalse(matchesWorkspaceFilter(session("b", "host-b", "shared-workspace-id"), filter))
    }

    @Test
    fun dispatchSectionClickTogglesFilter() {
        // 未选中 → 选中调度过滤（跨主机只看调度会话）
        assertEquals("" to "__agent_dispatch__", dispatchFilterAfterClick(null))
        assertEquals(
            "" to "__agent_dispatch__",
            dispatchFilterAfterClick("host-a" to "normal-a")
        )
        // 已选中 → 恢复「全部工作区」
        assertEquals(null, dispatchFilterAfterClick("" to "__agent_dispatch__"))
    }

    @Test
    fun dispatchBusyCountOnlyCountsBusyDispatchSessions() {
        val sessions = listOf(
            session("busy-1", "host-a", "__agent_dispatch__").copy(busy = true),
            session("busy-2", "host-b", "__agent_dispatch__").copy(busy = true),
            session("idle", "host-a", "__agent_dispatch__"),
            session("busy-human", "host-a", "normal-a").copy(busy = true)
        )

        assertEquals(2, dispatchBusyCount(sessions))
        assertEquals(0, dispatchBusyCount(listOf(session("idle", "host-a", "__agent_dispatch__"))))
        assertEquals(0, dispatchBusyCount(emptyList()))
    }
}
