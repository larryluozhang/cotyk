package com.kimi.mobile

/**
 * bridge-mode-truth 客户端侧纯逻辑：服务端会话值（GET /sessions 列表/详情下发的
 * permission_mode/model，空串=未知）优先于本机档案；服务端值缺席（旧桥无字段）时
 * 整体回落本地档案行为，不弹漂移确认。
 * 全部纯函数，无 Android 依赖，Robolectric/单测可直接锁定行为。
 */
object ModeTruth {

    /** 会话级权限/模型展示真值：服务端非空值优先，空（未知）回落本机档案默认值 */
    data class Effective(
        val permissionMode: String,
        val model: String,
        /** 权限模式是否回落本地默认值（服务端值缺席） */
        val permissionFromDefault: Boolean,
        /** 模型是否回落本地默认值（服务端值缺席） */
        val modelFromDefault: Boolean
    )

    fun resolve(
        serverPermission: String, serverModel: String,
        localPermission: String, localModel: String
    ): Effective {
        val permFromDefault = serverPermission.isEmpty()
        val modelFromDefault = serverModel.isEmpty()
        return Effective(
            permissionMode = if (permFromDefault) localPermission else serverPermission,
            model = if (modelFromDefault) localModel else serverModel,
            permissionFromDefault = permFromDefault,
            modelFromDefault = modelFromDefault
        )
    }

    /** 漂移判定：选择器当前值 ≠ 服务端记录值且服务端值非空；任一侧空（未知）不判漂移——
     *  当前值为空（跟随 CLI 默认/未选择）时无从得知实际运行方式，不拦发送 */
    fun permissionDrift(current: String, server: String): Boolean =
        server.isNotEmpty() && current.isNotEmpty() && current != server

    fun modelDrift(current: String, server: String): Boolean =
        server.isNotEmpty() && current.isNotEmpty() && current != server

    /** 权限模式展示名（漂移确认弹窗用；未知值原样透出） */
    fun permissionLabel(mode: String): String = when (mode) {
        "manual" -> "每步确认"
        "auto" -> "完全放权"
        "yolo" -> "常规自动"
        else -> mode.ifEmpty { "未知" }
    }

    /** 模型展示名：主机下发的完整 id 只取最后一段作 label（去掉 provider 段，如
     *  `unwalled/kimi-for-coding` → `kimi-for-coding`）。
     *
     *  仅供展示：返回值绝不回流为请求参数——请求一律发主机 /models 下发的原始 `model` 值
     *  （见 [Api.resolveRequestedModel]）。段数用通用规则，不按 provider 写死前缀
     *  （红线 owner 2026-12-26）；空（跟随 CLI 默认路由）如实标注。 */
    fun modelLabel(model: String, cliDefaultLabel: String = "默认（CLI 自动路由）"): String {
        if (model.isEmpty()) return cliDefaultLabel
        val last = model.substringAfterLast('/').trim()
        return last.ifEmpty { model.trim() }.ifEmpty { cliDefaultLabel }
    }

    /** 漂移确认弹窗文案：权限/模型漂移合并进同一弹窗，按规格逐行列出上次/本次 */
    fun driftMessage(
        serverPermission: String, currentPermission: String,
        serverModel: String, currentModel: String
    ): String {
        val lines = ArrayList<String>()
        if (permissionDrift(currentPermission, serverPermission)) {
            lines.add("此对话上次以 ${permissionLabel(serverPermission)} 运行，本次将以 ${permissionLabel(currentPermission)} 发送")
        }
        if (modelDrift(currentModel, serverModel)) {
            lines.add("此对话上次以模型 ${modelLabel(serverModel)} 运行，本次将以模型 ${modelLabel(currentModel)} 发送")
        }
        return lines.joinToString("\n")
    }

    /** 概要条弱化标注：回落本机默认值的字段加「默认」副标（如「权限·每步确认（默认）」） */
    fun summaryWithDefault(base: String, fromDefault: Boolean): String =
        if (fromDefault) "$base（默认）" else base
}
