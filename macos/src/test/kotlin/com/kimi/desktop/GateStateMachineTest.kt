package com.kimi.desktop

import kotlinx.coroutines.runBlocking
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * 门控状态机迁移回归（任务2）：fake prober 驱动 runGateLoop。
 * 迁移契约：connecting → ok | failed(reason)；
 * - 连续 N 次 Unreachable 进 failed（阈值 GATE_MAX_FAILURES，生产 6 次≈30s）；
 * - BadConfig（URL 解析/fail-fast）一次即 failed；
 * - failed 为终态：不再自动探测，人工重试信号开新一轮。
 */
class GateStateMachineTest {

    /** fake prober：按脚本依次出结果，耗尽后重复最后一项 */
    private class FakeProber(script: List<GateProbe>) {
        private val script = script.toMutableList()
        var calls = 0; private set
        suspend fun probe(): GateProbe {
            calls++
            return if (script.size > 1) script.removeAt(0) else script.first()
        }
    }

    private fun run(
        prober: FakeProber,
        maxFailures: Int = 3,
        onState: (GateState) -> Unit = {}
    ): GateState = runBlocking {
        runGateLoop(
            probe = { prober.probe() },
            maxFailures = maxFailures,
            retryDelayMs = 1, // 测试不等真实 5s
            onState = onState,
            shouldRetry = { false }
        )
    }

    @Test
    fun `first success transitions connecting to ok`() {
        val prober = FakeProber(listOf(GateProbe.Ok))
        val states = mutableListOf<GateState>()
        val terminal = run(prober, onState = { states.add(it) })
        assertEquals(GateState.Ok, terminal)
        assertEquals(listOf<GateState>(GateState.Connecting, GateState.Ok), states)
        assertEquals(1, prober.calls)
    }

    @Test
    fun `success after transient failures still reaches ok`() {
        val prober = FakeProber(listOf(GateProbe.Unreachable("refused"), GateProbe.Unreachable("timeout"), GateProbe.Ok))
        val terminal = run(prober, maxFailures = 3)
        assertEquals(GateState.Ok, terminal)
        assertEquals(3, prober.calls)
    }

    @Test
    fun `reaching failure threshold enters failed terminal with reason`() {
        val prober = FakeProber(listOf(GateProbe.Unreachable("Connection refused")))
        val states = mutableListOf<GateState>()
        val terminal = run(prober, maxFailures = 3, onState = { states.add(it) })
        assertEquals(GateState.Failed("Connection refused"), terminal)
        assertEquals(3, prober.calls, "第 N 次失败即终态，不再多探测")
        // 状态序列：connecting → failed（每次失败间回到 connecting 重试）
        assertEquals(GateState.Failed("Connection refused"), states.last())
        assertTrue(states.dropLast(1).all { it == GateState.Connecting })
    }

    @Test
    fun `bad config fails immediately without retry`() {
        val prober = FakeProber(listOf(GateProbe.BadConfig("档案 '我的服务器' 缺少 url（direct 模式）")))
        val terminal = run(prober, maxFailures = 6)
        assertEquals(GateState.Failed("档案 '我的服务器' 缺少 url（direct 模式）"), terminal)
        assertEquals(1, prober.calls, "配置异常直接 failed，不做无谓重试")
    }

    @Test
    fun `failed is terminal - no further probing after threshold`() {
        // 阈值后即便 prober 后续会成功，状态机也已停（人工重试才开新一轮，由 GateScreen nonce 驱动）
        val prober = FakeProber(listOf(GateProbe.Unreachable("x"), GateProbe.Unreachable("x"), GateProbe.Ok))
        val terminal = run(prober, maxFailures = 2)
        assertEquals(GateState.Failed("x"), terminal)
        assertEquals(2, prober.calls)
    }

    @Test
    fun `production threshold is 6 failures about 30 seconds`() {
        assertEquals(6, GATE_MAX_FAILURES)
        assertEquals(5_000L, GATE_RETRY_DELAY_MS)
    }
}
