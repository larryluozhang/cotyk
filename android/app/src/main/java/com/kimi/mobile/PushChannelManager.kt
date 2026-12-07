package com.kimi.mobile

import android.content.Context
import android.os.Build

/**
 * AND-RT-06B：Push 通道裁决——FCM 优先，国产 ROM 走厂商通道，均不可用时退化为高频短轮询。
 *
 * 现状（客户端先行，服务端 push 端点与 FCM/vivo SDK 均未就绪）：
 * - FCM：需要 google-services.json + 服务端 device token 注册端点，二者未就绪 → [Capability.PUSH_SERVER_READY] 恒 false，
 *   即使设备有 GMS 也落降级轮询；SDK 接入后打开开关即自动切换，无需改裁决逻辑。
 * - 厂商通道：各厂商 SDK 需单独集成（vivo Push 等），[Capability.VENDOR_SDK_READY] 恒 false；
 *   厂商通道的意义在于免 GMS 息屏送达，集成后同样只动开关。
 * - 降级：DEGRADED_POLL——前台由 ChatActivity 兜底轮询（5s→15s 退避）覆盖；
 *   息屏且 turn 进行中（FGS 活着）时走 15s 固定高频短轮询（见 ChatActivity 的 bgPoll），
 *   由 KPI 电池基线验证消耗可接受后再放宽。
 *
 * 裁决顺序与理由可追溯：[lastReason] 供调试页展示当前落点。
 */
object PushChannelManager {

    enum class Channel { FCM, VENDOR, DEGRADED_POLL }

    /** 能力开关：SDK/服务端就绪一项才打开一项，裁决逻辑不变 */
    object Capability {
        /** 服务端 push 注册/下发端点就绪（当前桥无 push API） */
        const val PUSH_SERVER_READY = false
        /** FCM SDK 已集成（google-services.json 已配） */
        const val FCM_SDK_READY = false
        /** 厂商 push SDK 已集成（vivo Push 等） */
        const val VENDOR_SDK_READY = false
    }

    /** 国产 ROM 品牌（小写）：这些品牌 GMS 通常不可用/受限，优先考虑厂商通道 */
    val CN_BRANDS = setOf(
        "xiaomi", "redmi", "huawei", "honor", "oppo", "oneplus",
        "vivo", "iqoo", "meizu", "realme", "nubia", "letv", "smartisan"
    )

    @Volatile var lastReason: String = "未裁决"
        private set

    fun channel(context: Context): Channel {
        val hasGms = hasGms(context)
        val brand = Build.MANUFACTURER?.lowercase() ?: ""
        return resolve(hasGms, brand)
    }

    /** 纯裁决函数，可单测 */
    fun resolve(hasGms: Boolean, brand: String): Channel {
        if (Capability.PUSH_SERVER_READY && Capability.FCM_SDK_READY && hasGms) {
            lastReason = "FCM（GMS 可用，服务端 push 就绪）"
            return Channel.FCM
        }
        if (Capability.PUSH_SERVER_READY && Capability.VENDOR_SDK_READY && brand in CN_BRANDS) {
            lastReason = "厂商通道（$brand SDK 就绪）"
            return Channel.VENDOR
        }
        lastReason = buildString {
            append("降级短轮询（")
            if (!Capability.PUSH_SERVER_READY) append("服务端无 push 端点；")
            if (!hasGms) append("无 GMS；")
            if (brand in CN_BRANDS && !Capability.VENDOR_SDK_READY) append("$brand 厂商 SDK 未集成")
            append("）")
        }
        return Channel.DEGRADED_POLL
    }

    private fun hasGms(context: Context): Boolean = try {
        context.packageManager.getPackageInfo("com.google.android.gms", 0) != null
    } catch (e: Exception) {
        false
    }
}
