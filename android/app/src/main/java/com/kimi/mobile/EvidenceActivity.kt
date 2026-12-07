package com.kimi.mobile

import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import java.util.concurrent.Executors

/** 合并审批证据页：head_sha + 目标分支摘要 + worktree 变更文件清单（增删行数着色） */
class EvidenceActivity : CotykActivity() {

    companion object {
        const val EXTRA_SESSION_ID = "session_id"
        const val EXTRA_HEAD_SHA = "head_sha"
        const val EXTRA_TARGET_BRANCH = "target_branch"
        const val EXTRA_MR_PREFIX = "mr_prefix"
        const val EXTRA_SESSION_KEY = "session_key"
        const val EXTRA_APPROVAL_TOKEN = "approval_token"
    }

    private class FileVH(v: View) : RecyclerView.ViewHolder(v) {
        val tvPath: TextView = v.findViewById(R.id.tvFilePath)
        val tvAdd: TextView = v.findViewById(R.id.tvAddCount)
        val tvDel: TextView = v.findViewById(R.id.tvDelCount)
    }

    private inner class ChangedFileAdapter : RecyclerView.Adapter<FileVH>() {
        private val files = ArrayList<Api.ChangedFile>()

        fun replace(items: List<Api.ChangedFile>) {
            files.clear()
            files.addAll(items)
            notifyDataSetChanged()
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): FileVH {
            val v = LayoutInflater.from(parent.context).inflate(R.layout.item_changed_file, parent, false)
            return FileVH(v)
        }

        override fun onBindViewHolder(holder: FileVH, position: Int) {
            val f = files[position]
            holder.tvPath.text = f.path
            CotykTypography.code(holder.tvPath)
            holder.tvAdd.text = "+${f.add}"
            CotykTypography.numeric(holder.tvAdd)
            holder.tvAdd.setTextColor(holder.itemView.context.getColor(R.color.status_success))
            holder.tvAdd.visibility = if (f.add > 0) View.VISIBLE else View.GONE
            holder.tvDel.text = "-${f.del}"
            CotykTypography.numeric(holder.tvDel)
            holder.tvDel.setTextColor(holder.itemView.context.getColor(R.color.error))
            holder.tvDel.visibility = if (f.del > 0) View.VISIBLE else View.GONE
        }

        override fun getItemCount() = files.size
    }

    private val executor = Executors.newSingleThreadExecutor()
    private val handler = android.os.Handler(android.os.Looper.getMainLooper())
    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var adapter: ChangedFileAdapter
    private lateinit var tvHeader: TextView
    private lateinit var tvFallback: TextView
    private lateinit var tvError: TextView
    private var sessionId = ""
    private var headSha = ""
    private var targetBranch = ""
    private var mrPrefix = ""
    private var sessionKey = ""
    private var approvalToken = ""
    private var headerStats = ""
    private lateinit var btnApprove: android.widget.Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_evidence)

        sessionId = intent.getStringExtra(EXTRA_SESSION_ID) ?: ""
        headSha = intent.getStringExtra(EXTRA_HEAD_SHA) ?: ""
        targetBranch = intent.getStringExtra(EXTRA_TARGET_BRANCH) ?: ""
        mrPrefix = intent.getStringExtra(EXTRA_MR_PREFIX) ?: ""
        sessionKey = intent.getStringExtra(EXTRA_SESSION_KEY) ?: ""
        approvalToken = intent.getStringExtra(EXTRA_APPROVAL_TOKEN) ?: ""

        val btnApprove0 = findViewById<android.widget.Button>(R.id.btnApprove)
        btnApprove = btnApprove0
        if (approvalToken.isNotEmpty() && mrPrefix.isNotEmpty()) {
            btnApprove.visibility = View.VISIBLE
            btnApprove.setOnClickListener {
                btnApprove.isEnabled = false
                approve()
            }
        }

        tvHeader = findViewById(R.id.tvEvidenceHeader)
        CotykTypography.code(tvHeader)
        tvFallback = findViewById(R.id.tvEvidenceFallback)
        tvError = findViewById(R.id.tvEvidenceError)
        swipeRefresh = findViewById(R.id.swipeEvidence)
        val recycler = findViewById<RecyclerView>(R.id.recyclerChangedFiles)
        recycler.layoutManager = LinearLayoutManager(this)
        recycler.cotykRowDividers()
        adapter = ChangedFileAdapter()
        recycler.adapter = adapter

        renderHeader()

        swipeRefresh.setOnRefreshListener { loadSummary() }
        swipeRefresh.setColorSchemeResources(R.color.primary)

        if (sessionId.isEmpty()) {
            // v1 兜底：inbox 响应未带 session_id 时无法拉取证据
            tvFallback.visibility = View.VISIBLE
            swipeRefresh.visibility = View.GONE
        } else {
            loadSummary()
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        executor.shutdownNow()
    }

    private fun renderHeader() {
        val sb = StringBuilder("head_sha: ")
        sb.append(if (headSha.length >= 12) headSha.take(12) else headSha.ifEmpty { "未知" })
        if (targetBranch.isNotEmpty()) sb.append("\n目标分支: ").append(targetBranch)
        if (sessionKey.isNotEmpty()) sb.append("\n会话: ").append(sessionKey)
        if (headerStats.isNotEmpty()) sb.append("\n").append(headerStats)
        tvHeader.text = sb.toString()
    }

    /** 批准合并：POST /api/v1/approve {mr_prefix, token}；成功 Toast 后返回（Inbox onResume 自动刷新） */
    private fun approve() {
        executor.submit {
            val outcome = try {
                Api.approveInbox(mrPrefix, approvalToken)
                "已批准"
            } catch (e: Exception) {
                "批准失败：${e.message ?: e.javaClass.simpleName}"
            }
            handler.post {
                Toast.makeText(this, outcome, Toast.LENGTH_LONG).show()
                if (outcome == "已批准") finish() else btnApprove.isEnabled = true
            }
        }
    }

    private fun loadSummary() {
        executor.submit {
            try {
                val summary = Api.fetchWorktreeSummary(Prefs.serverUrl(this), Prefs.token(this), sessionId)
                handler.post {
                    swipeRefresh.isRefreshing = false
                    tvError.visibility = View.GONE
                    adapter.replace(summary.changedFiles)
                    headerStats = "共 ${summary.changedFiles.size} 个文件  +${summary.totalAdd} / -${summary.totalDel}"
                    renderHeader()
                }
            } catch (e: Exception) {
                handler.post {
                    swipeRefresh.isRefreshing = false
                    adapter.replace(emptyList())
                    tvError.text = "证据加载失败：${e.message ?: e.javaClass.simpleName}"
                    tvError.visibility = View.VISIBLE
                    Toast.makeText(this, "证据加载失败", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }
}
