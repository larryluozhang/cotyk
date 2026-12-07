package com.kimi.mobile

import android.content.Intent
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/** 创意详情：状态流（inbox→discussing→planned）+ 发起讨论（可关联项目语境）+ Dossier 只读渲染 + 转 Plan */
class IdeaDetailActivity : CotykActivity() {

    companion object {
        const val EXTRA_IDEA_ID = "idea_id"
        const val EXTRA_IDEA_CONTENT = "idea_content"

        /** 七节 Dossier 的展示名（顺序与 DOSSIER_SECTIONS 一致） */
        private val DOSSIER_SECTION_LABELS = linkedMapOf(
            "original_idea" to "原始创意",
            "real_problem" to "真实问题",
            "tradeoffs" to "权衡取舍",
            "constraints_and_sources" to "约束与来源",
            "open_questions" to "待解问题",
            "acceptance_direction" to "验收方向",
            "readiness_assessment" to "就绪自评"
        )
    }

    private lateinit var container: LinearLayout
    private lateinit var ideaId: String

    private var detail: IdeaDetail? = null
    private var loadedOnce = false

    private val loadExecutor: ExecutorService = Executors.newSingleThreadExecutor()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_idea_detail)
        container = findViewById(R.id.detailContainer)
        ideaId = intent.getStringExtra(EXTRA_IDEA_ID) ?: run { finish(); return }
        loadDetail()
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun loadDetail() {
        loadExecutor.submit {
            val result = try {
                Api.fetchIdeaDetail(ideaId) to null
            } catch (e: Exception) {
                null to e
            }
            runOnUiThread {
                loadedOnce = true
                val (d, err) = result
                if (d != null) {
                    detail = d
                    render(d)
                } else {
                    renderError(err)
                }
            }
        }
    }

    // ---------------------------------------------------------------- 渲染

    private fun render(d: IdeaDetail) {
        container.removeAllViews()
        container.addView(sectionTitle("创意正文"))
        val tvContent = bodyText(d.content, 16f)
        tvContent.setOnLongClickListener { copyToClipboard(this, d.content); true }
        container.addView(tvContent)

        container.addView(sectionTitle("状态流"))
        container.addView(statusFlow(d.status))

        if (d.linkedPlanId.isNotEmpty()) {
            container.addView(infoLine("关联计划：${d.linkedPlanId}"))
        }

        // 讨论区
        container.addView(sectionTitle("语境化讨论"))
        if (d.discussionSessionId.isNotEmpty()) {
            container.addView(infoLine("讨论进行中（会话 ${shortId(d.discussionSessionId)}）"))
            container.addView(actionButton("进入讨论会话") {
                startActivity(
                    Intent(this, ChatActivity::class.java)
                        .putExtra(ChatActivity.EXTRA_SESSION_ID, d.discussionSessionId)
                        .putExtra(ChatActivity.EXTRA_SESSION_TITLE, "创意讨论")
                )
            })
        }
        if (d.status != "discussing" && d.status != "planned") {
            container.addView(actionButton("发起讨论") { discussDialog() })
        }

        // Dossier 卡
        container.addView(sectionTitle("Dossier"))
        if (d.latestDossierArtifactId.isEmpty()) {
            container.addView(infoLine("尚无定稿 Dossier；讨论中可由讨论会话定稿七节后发布"))
        } else {
            container.addView(infoLine("已定稿（${shortId(d.latestDossierArtifactId)}）"))
            renderReadiness(d.readiness)
            renderDossier(d.dossier)
            if (d.status != "planned") {
                container.addView(actionButton("转计划") { confirmToPlan() })
            }
        }
    }

    /** 状态流 chips：inbox → discussing → planned，高亮当前态 */
    private fun statusFlow(current: String): View {
        val row = LinearLayout(this)
        row.orientation = LinearLayout.HORIZONTAL
        row.gravity = Gravity.CENTER_VERTICAL
        val steps = listOf("inbox" to "收件箱", "discussing" to "讨论中", "planned" to "已计划")
        steps.forEachIndexed { i, (status, label) ->
            if (i > 0) {
                val arrow = TextView(this)
                arrow.text = " → "
                CotykTypography.numeric(arrow)
                arrow.setTextColor(getColor(R.color.text_muted))
                row.addView(arrow)
            }
            val chip = TextView(this)
            chip.text = label
            chip.setPadding(dp(12), dp(5), dp(12), dp(5))
            val active = status == current || (status == "planned" && current == "planned")
            chip.setTextColor(getColor(if (active) R.color.on_primary else R.color.text_secondary))
            chip.setBackgroundResource(if (active) R.drawable.btn_primary_gradient else R.drawable.bg_chip)
            chip.textSize = 13f
            row.addView(chip)
        }
        return row
    }

    private fun renderReadiness(r: IdeaReadiness?) {
        if (r == null) return
        val (label, color) = when (r.level) {
            "ready" -> "就绪：可转计划" to getColor(R.color.status_success)
            "blocked" -> "受阻：存在阻塞问题" to getColor(R.color.status_warning)
            else -> "部分就绪" to getColor(R.color.status_info)
        }
        container.addView(sectionTitle("就绪评估"))
        val tv = bodyText(label, 14f)
        CotykTypography.status(tv, label, color)
        container.addView(tv)
        val notes = buildList {
            add(if (r.constraintsSourced) "约束已带来源依据" else "约束缺少来源依据")
            if (r.blockingOpenQuestions) add("存在阻塞级待解问题")
        }
        container.addView(infoLine(notes.joinToString("；")))
    }

    /** 七节 Dossier 只读渲染：服务端透出 dossier 全文时逐节展示；否则提示 */
    private fun renderDossier(dossier: JSONObject?) {
        if (dossier == null) {
            container.addView(infoLine("Dossier 全文暂未透出，仅显示就绪评估；可稍后刷新"))
            return
        }
        for ((key, label) in DOSSIER_SECTION_LABELS) {
            if (!dossier.has(key)) continue
            container.addView(subTitle(label))
            container.addView(bodyText(prettyValue(dossier.opt(key)), 14f))
        }
    }

    /** Dossier 节值可能是字符串或嵌套对象，统一转可读文本（轻量 markdown：去掉标记符） */
    private fun prettyValue(v: Any?): String {
        val raw = when (v) {
            null -> return ""
            is String -> v
            else -> JSONObject.wrap(v as Any).toString()
        }
        return raw.replace(Regex("^#{1,6}\\s*", RegexOption.MULTILINE), "")
            .replace("**", "").replace("*", "")
    }

    private fun renderError(err: Exception?) {
        container.removeAllViews()
        val msg = when {
            err is ApiException && err.httpCode == 404 -> "服务端待升级：账本尚无创意详情接口（需 IDEA-CORE-01）"
            err is ApiException -> "加载失败（${err.httpCode}）：${err.message}"
            else -> "加载失败：${err?.message ?: err?.javaClass?.simpleName ?: "未知错误"}"
        }
        container.addView(infoLine(msg))
        container.addView(actionButton("重试") { loadDetail() })
    }

    // ---------------------------------------------------------------- 操作

    /** 发起讨论：可选关联项目语境（项目列表从本地会话工作区推导），不选则由服务端锚决定 */
    private fun discussDialog() {
        loadExecutor.submit {
            val projects = ArrayList<Pair<String, String>>() // id to label
            for (profile in Prefs.profiles(this)) {
                try {
                    val (tUrl, tToken) = LedgerProxy.targetFor(
                        this, Prefs.targetOf(profile), Prefs.sanitizeToken(profile.token))
                    for (ws in Api.listWorkspaces(tUrl, tToken)) {
                        projects.add(ws.id to ws.name.ifEmpty { ws.root })
                    }
                } catch (_: Exception) { /* 工作区加载失败不阻断开讨论 */ }
            }
            runOnUiThread {
                val options = ArrayList<String>()
                options.add("不关联项目（由锚决定）")
                projects.forEach { options.add("项目语境：${it.second}") }
                androidx.appcompat.app.AlertDialog.Builder(this)
                    .setTitle("发起讨论")
                    .setItems(options.toTypedArray()) { _, which ->
                        val projectId = if (which == 0) null else projects[which - 1].first
                        startDiscussion(projectId)
                    }
                    .setNegativeButton("取消", null)
                    .show()
            }
        }
    }

    private fun startDiscussion(projectId: String?) {
        toast("开讨论中…（讨论会话权限固定 plan，只读边界）")
        loadExecutor.submit {
            val result = try {
                Api.startIdeaDiscussion(ideaId, projectId) to null
            } catch (e: Exception) {
                null to e
            }
            runOnUiThread {
                val (r, err) = result
                if (r != null) {
                    toast(if (r.idempotent) "已回到进行中的讨论" else "讨论已开启")
                    loadDetail()
                } else {
                    toast(actionError(err, "开讨论失败"))
                }
            }
        }
    }

    private fun confirmToPlan() {
        androidx.appcompat.app.AlertDialog.Builder(this)
            .setTitle("转计划")
            .setMessage("Owner 确认后进入 FIX-26 计划草稿流程；批计划即执行，未批不产生任务。")
            .setPositiveButton("确认转计划") { _, _ -> doToPlan() }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun doToPlan() {
        toast("转计划中…")
        loadExecutor.submit {
            val result = try {
                Api.ideaToPlan(ideaId) to null
            } catch (e: Exception) {
                null to e
            }
            runOnUiThread {
                val (r, err) = result
                if (r != null) {
                    toast("计划草稿 ${r.planId} 已生成，批计划即执行")
                    startActivity(
                        Intent(this, PlanDetailActivity::class.java)
                            .putExtra(PlanDetailActivity.EXTRA_PLAN_PREFIX, r.planId)
                    )
                } else {
                    toast(actionError(err, "转计划失败"))
                }
            }
        }
    }

    /** 操作错误面：404（老账本）显"服务端待升级"，不闪退 */
    private fun actionError(err: Exception?, fallback: String): String = when {
        err is ApiException && err.httpCode == 404 -> "服务端待升级：账本缺少对应接口"
        err is ApiException -> "$fallback（${err.httpCode}）：${err.message}"
        else -> "$fallback：${err?.message ?: err?.javaClass?.simpleName ?: "未知错误"}"
    }

    // ---------------------------------------------------------------- 控件工厂

    private fun sectionTitle(text: String): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = 15f
        tv.setTextColor(getColor(R.color.text_secondary))
        tv.setPadding(0, dp(18), 0, dp(6))
        return tv
    }

    private fun subTitle(text: String): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = 14f
        tv.setTextColor(getColor(R.color.text_primary))
        tv.setPadding(0, dp(10), 0, dp(2))
        return tv
    }

    private fun bodyText(text: String, sizeSp: Float): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = sizeSp
        tv.setTextColor(getColor(R.color.text_primary))
        tv.background = getDrawable(R.drawable.bg_card)
        tv.setPadding(dp(12), dp(10), dp(12), dp(10))
        return tv
    }

    private fun infoLine(text: String): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = 13f
        tv.setTextColor(getColor(R.color.text_secondary))
        tv.setPadding(0, dp(4), 0, dp(4))
        return tv
    }

    private fun actionButton(label: String, onClick: () -> Unit): Button {
        val b = Button(this)
        b.text = label
        b.setOnClickListener { onClick() }
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT
        )
        lp.topMargin = dp(8)
        b.layoutParams = lp
        return b
    }

    private fun toast(msg: String) =
        Toast.makeText(this, msg, Toast.LENGTH_LONG).show()

    private fun shortId(id: String) = if (id.length > 12) id.take(12) + "…" else id
}
