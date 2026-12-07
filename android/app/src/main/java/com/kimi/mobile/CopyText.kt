package com.kimi.mobile

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.widget.Toast
import androidx.appcompat.app.AlertDialog

/** 长按复制工具：写入系统剪贴板并 Toast「已复制」（内容附在提示里便于确认） */
fun copyToClipboard(ctx: Context, text: CharSequence) {
    if (text.isEmpty()) return
    val cm = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
    cm.setPrimaryClip(ClipData.newPlainText("text", text))
    Toast.makeText(ctx, "已复制：$text", Toast.LENGTH_SHORT).show()
}

/** 标题和 ID 一起复制的组合格式：标题 | id前8位（便于粘贴到飞书/对话） */
fun titleWithId(title: String, id: String): String {
    val shortId = if (id.length > 8) id.take(8) else id
    return when {
        title.isEmpty() -> shortId
        shortId.isEmpty() -> title
        else -> "$title | $shortId"
    }
}

/** 统一长按复制菜单：标题|id前8位 / 纯单号 / 可选审批 token；返回 true 表示消费长按事件 */
fun showCopyMenu(ctx: Context, title: String, id: String, token: String? = null): Boolean {
    val options = mutableListOf("复制「${titleWithId(title, id)}」")
    if (id.isNotEmpty()) options.add("复制单号 $id")
    if (!token.isNullOrEmpty()) options.add("复制审批 token")
    AlertDialog.Builder(ctx)
        .setTitle("复制")
        .setItems(options.toTypedArray()) { _, which ->
            when (which) {
                0 -> copyToClipboard(ctx, titleWithId(title, id))
                1 -> copyToClipboard(ctx, id)
                2 -> copyToClipboard(ctx, token!!)
            }
        }
        .show()
    return true
}
