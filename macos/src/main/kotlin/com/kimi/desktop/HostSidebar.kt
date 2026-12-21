package com.kimi.desktop

import kotlin.math.min
import kotlin.random.Random

/**
 * 单台主机的侧栏快照（FIX-SIDEBAR-ISOLATION，2026-12-17）。
 *
 * 背景：旧 loadSidebar 一轮刷新拉全部主机、awaitAll 等最慢一台（beelink 离线 4×30s 超时 ≈121s，
 * 6 主机 limitedParallelism(3) 分 2 波最坏 ~240s），且失败主机的会话被 reconcileSessions 删掉。
 * 现在每台主机独立拉取、独立发布（先到先上屏），失败保留上次成功快照并标注过期。
 * 设计参考 T3 Code 的 supervisor 分层（Transient 退避 / Blocked 不重试 / 旧数据标注而非消失），
 * 但不搬其 Effect/WS 订阅架构——COTYK 是 HTTP 拉取模型。
 */
data class HostSidebarSnapshot(
    val profileId: String,
    val sessions: List<SessionItem>,
    val workspaces: List<WorkspaceItem>,
    val serverType: String?,
    val archived: List<SessionItem> = emptyList(),
    /** 该快照成功拉取的时间（epoch ms）；失败保留旧快照时不变 */
    val fetchedAtMs: Long,
    /** true=本轮拉取失败，显示的是上次成功的数据（数据可能过期） */
    val isStale: Boolean = false,
    val lastError: String? = null,
    /** 401/403 等鉴权错误：不再自动重试，等凭据变更或用户手动点刷新 */
    val authBlocked: Boolean = false,
)

/** 失败类型（照搬 T3 的 Transient/Blocked 二分） */
enum class HostFailureKind {
    /** 超时 / 5xx / 连接拒绝：瞬断，指数退避重试 */
    TRANSIENT,
    /** 401/403 / URL 缺失：重试不会自愈，停止自动轮询 */
    BLOCKED;

    companion object {
        /** 由异常判定失败类型：ApiException 401/403 → BLOCKED，其余 → TRANSIENT */
        fun classify(e: Throwable): HostFailureKind {
            val msg = e.message.orEmpty()
            if (e is ApiException && (e.httpCode == 401 || e.httpCode == 403)) return BLOCKED
            if (msg.contains("Token 无效") || msg.contains("URL 缺失") || msg.contains("缺少 url")) return BLOCKED
            return TRANSIENT
        }
    }
}

/** 单主机侧栏拉取退避参数（详见 2026-12-17 评审 cotyk/docs/20261217-t3-vs-cotyk-review.md §四） */
object SidebarBackoff {
    const val BASE_DELAY_MS = 2_000L
    const val MAX_DELAY_MS = 60_000L
    /** 单请求超时（列表端点专用；聊天发送等长接口仍 30s） */
    const val REQUEST_TIMEOUT_MS = 8_000L
    /** 单主机本轮总预算 */
    const val HOST_BUDGET_MS = 12_000L
    /** 主机级并发（6 台主机全并行；不再因 limitedParallelism(3) 分波次） */
    const val HOST_CONCURRENCY = 8

    /** 第 n 次失败（n 从 1 起）后的退避：2s→4s→8s→16s→32s→60s 封顶，乘 ±25% 抖动 */
    fun delayMs(failureCount: Int, jitter: Double = 1.0): Long {
        if (failureCount <= 0) return 0
        val exp = min(MAX_DELAY_MS, BASE_DELAY_MS shl (failureCount - 1).coerceAtMost(10))
        val j = jitter.coerceIn(0.75, 1.25)
        return (exp * j).toLong().coerceAtLeast(BASE_DELAY_MS / 2)
    }

    /** 随机抖动系数（0.75~1.25，±25% 均匀分布） */
    fun randomJitter(random: Random = Random.Default): Double = 0.75 + random.nextDouble() * 0.5
}

/**
 * 合并各主机的最新快照为侧栏会话列表（纯函数，可单测）。
 *
 * 规则：
 * - 每个 profileId 取其快照中的 sessions（失败主机保留旧快照 → 会话不消失，只是 isStale）；
 * - 主机从 snapshots 中被移除（profile 被删）→ 其会话自然从合并结果消失；
 * - 统一按 sessionOrder 排序；同 consoleKey 后者覆盖（不会发生，profileId 不同 key 必不同）。
 */
internal fun mergeSidebarSnapshots(
    snapshots: Map<String, HostSidebarSnapshot>,
    order: Comparator<SessionItem> = sessionOrder
): List<SessionItem> {
    val merged = LinkedHashMap<String, SessionItem>()
    for (snap in snapshots.values) merged.putAll(snap.sessions.associateBy { it.consoleKey })
    return merged.values.sortedWith(order)
}

/** 合并各主机的已归档会话 */
internal fun mergeArchivedSnapshots(
    snapshots: Map<String, HostSidebarSnapshot>,
    order: Comparator<SessionItem> = sessionOrder
): List<SessionItem> {
    val out = ArrayList<SessionItem>()
    for (snap in snapshots.values) out.addAll(snap.archived)
    out.sortWith(order)
    return out
}

/** 侧栏过期的 profileId 集合（供 UI 标注「离线 · 数据截至…」并变暗） */
internal fun staleProfileIds(snapshots: Map<String, HostSidebarSnapshot>): Set<String> =
    snapshots.values.filter { it.isStale }.mapTo(HashSet()) { it.profileId }

/** 侧栏错误横幅文案（按主机分组；仅无快照的成功性失败或过期主机提示，格式与旧 sidebarError 兼容） */
internal fun sidebarErrorText(snapshots: Map<String, HostSidebarSnapshot>, profileName: (String) -> String): String? {
    val parts = snapshots.values.filter { it.isStale && it.lastError != null }.map {
        val tag = if (it.authBlocked) "认证失效" else "离线"
        "${profileName(it.profileId)}：$tag（${it.lastError}）"
    }
    return parts.takeIf { it.isNotEmpty() }?.joinToString("；")
}

/** 单主机一轮拉取的结果推断：成功 → 新快照；失败 → 保留旧快照并标 stale/authBlocked */
internal fun applyHostFetchResult(
    profileId: String,
    previous: HostSidebarSnapshot?,
    nowMs: Long,
    result: Result<FetchedHostData>
): HostSidebarSnapshot {
    return result.fold(
        onSuccess = { d ->
            HostSidebarSnapshot(
                profileId = profileId,
                sessions = d.sessions,
                workspaces = d.workspaces,
                serverType = d.serverType ?: previous?.serverType,
                archived = d.archived,
                fetchedAtMs = nowMs,
                isStale = false,
                lastError = null,
                authBlocked = false
            )
        },
        onFailure = { e ->
            val kind = HostFailureKind.classify(e)
            val err = e.message ?: e.javaClass.simpleName
            if (previous != null) {
                previous.copy(isStale = true, lastError = err, authBlocked = kind == HostFailureKind.BLOCKED)
            } else {
                HostSidebarSnapshot(
                    profileId = profileId,
                    sessions = emptyList(),
                    workspaces = emptyList(),
                    serverType = null,
                    fetchedAtMs = 0L,
                    isStale = true,
                    lastError = err,
                    authBlocked = kind == HostFailureKind.BLOCKED
                )
            }
        }
    )
}

/** 单主机一轮拉取到的原始数据 */
data class FetchedHostData(
    val sessions: List<SessionItem>,
    val workspaces: List<WorkspaceItem>,
    val serverType: String?,
    val archived: List<SessionItem> = emptyList()
)
