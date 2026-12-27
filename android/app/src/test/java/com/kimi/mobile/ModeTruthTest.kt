package com.kimi.mobile

import org.junit.Assert.*
import org.junit.Test

/** bridge-mode-truth 客户端纯逻辑回归：服务端值优先/回落默认/漂移判定/确认文案。 */
class ModeTruthTest {

    // ---- resolve：服务端值优先，空（未知）回落本机档案默认值 ----

    @Test
    fun resolve_serverValuesWin() {
        val eff = ModeTruth.resolve("yolo", "claude-sonnet-4-5", "manual", "kimi-code/k3")
        assertEquals("yolo", eff.permissionMode)
        assertEquals("claude-sonnet-4-5", eff.model)
        assertFalse(eff.permissionFromDefault)
        assertFalse(eff.modelFromDefault)
    }

    @Test
    fun resolve_emptyServerFallsBackToLocalDefaults() {
        val eff = ModeTruth.resolve("", "", "yolo", "kimi-code/k3")
        assertEquals("yolo", eff.permissionMode)
        assertEquals("kimi-code/k3", eff.model)
        assertTrue(eff.permissionFromDefault)
        assertTrue(eff.modelFromDefault)
    }

    @Test
    fun resolve_mixedFieldsFallBackIndependently() {
        // 服务端只记录了权限、未记录模型：权限用服务端值，模型回落本地且标默认
        val eff = ModeTruth.resolve("auto", "", "manual", "kimi-code/k3")
        assertEquals("auto", eff.permissionMode)
        assertFalse(eff.permissionFromDefault)
        assertEquals("kimi-code/k3", eff.model)
        assertTrue(eff.modelFromDefault)
    }

    // ---- 漂移判定：服务端值非空且与当前值不同才成立；未知不弹 ----

    @Test
    fun drift_onlyWhenServerKnownAndDiffers() {
        assertTrue(ModeTruth.permissionDrift("yolo", "manual"))
        assertFalse(ModeTruth.permissionDrift("manual", "manual"))
        assertFalse("服务端未知（旧桥）不弹漂移确认", ModeTruth.permissionDrift("yolo", ""))
        assertFalse(ModeTruth.permissionDrift("", "manual"))

        assertTrue(ModeTruth.modelDrift("claude-opus-4-1", "claude-sonnet-4-5"))
        assertFalse(ModeTruth.modelDrift("claude-sonnet-4-5", "claude-sonnet-4-5"))
        assertFalse(ModeTruth.modelDrift("kimi-code/k3", ""))
        // 当前值为空（跟随 CLI 默认/未选择）：实际运行方式未知，不拦发送
        assertFalse(ModeTruth.modelDrift("claude-sonnet-4-5", ""))
        assertFalse(ModeTruth.modelDrift("", "claude-sonnet-4-5"))
        assertFalse(ModeTruth.modelDrift("", ""))
    }

    // ---- 确认文案：权限/模型漂移合并进同一弹窗 ----

    @Test
    fun driftMessage_mergesPermissionAndModel() {
        val msg = ModeTruth.driftMessage("manual", "yolo", "claude-sonnet-4-5", "claude-opus-4-1")
        assertTrue(msg.contains("此对话上次以 每步确认 运行，本次将以 常规自动 发送"))
        assertTrue(msg.contains("此对话上次以模型 claude-sonnet-4-5 运行，本次将以模型 claude-opus-4-1 发送"))
        assertEquals(2, msg.lines().size)
    }

    @Test
    fun driftMessage_singleDriftSingleLine() {
        val msg = ModeTruth.driftMessage("manual", "yolo", "", "")
        assertEquals("此对话上次以 每步确认 运行，本次将以 常规自动 发送", msg)
    }

    @Test
    fun driftMessage_emptyWhenNoDrift() {
        assertEquals("", ModeTruth.driftMessage("yolo", "yolo", "m", "m"))
        assertEquals("", ModeTruth.driftMessage("", "yolo", "", "m"))
    }

    @Test
    fun labels_readable() {
        assertEquals("每步确认", ModeTruth.permissionLabel("manual"))
        assertEquals("完全放权", ModeTruth.permissionLabel("auto"))
        assertEquals("常规自动", ModeTruth.permissionLabel("yolo"))
        assertEquals("未知", ModeTruth.permissionLabel(""))
        assertEquals("k3", ModeTruth.modelLabel("kimi-code/k3"))
        assertEquals("默认（CLI 自动路由）", ModeTruth.modelLabel(""))
    }

    // ---- 模型 label：通用取末段，不按 provider 写死前缀（红线 owner 2026-12-26） ----

    @Test
    fun modelLabel_takesLastSegmentRegardlessOfProvider() {
        // 同一个 harness 池里并存的两种写法都要显示成同一个可读名
        assertEquals("kimi-for-coding", ModeTruth.modelLabel("kimi-code/kimi-for-coding"))
        assertEquals("kimi-for-coding", ModeTruth.modelLabel("unwalled/kimi-for-coding"))
        assertEquals("kimi-for-coding", ModeTruth.modelLabel("kimi-for-coding"))
        // 网关路由别名原样保留（无 provider 段可去）
        assertEquals("auto:kimi", ModeTruth.modelLabel("auto:kimi"))
        // 无路径段的值不被误截
        assertEquals("claude-sonnet-4-5", ModeTruth.modelLabel("claude-sonnet-4-5"))
        assertEquals("默认模型", ModeTruth.modelLabel("", cliDefaultLabel = "默认模型"))
    }

    @Test
    fun modelLabel_neverMutatesTheIdItWasGiven() {
        // 回归：label 是展示层产物，原值必须保持完整——请求参数一律用原始 id
        val id = "kimi-code/kimi-for-coding"
        ModeTruth.modelLabel(id)
        assertEquals("kimi-code/kimi-for-coding", id)
        assertNotEquals(id, ModeTruth.modelLabel(id))
    }

    // ---- 概要条「默认」弱化标注 ----

    @Test
    fun summary_marksFallbackAsDefault() {
        assertEquals("权限·每步确认（默认）", ModeTruth.summaryWithDefault("权限·每步确认", true))
        assertEquals("权限·常规自动", ModeTruth.summaryWithDefault("权限·常规自动", false))
    }
}
