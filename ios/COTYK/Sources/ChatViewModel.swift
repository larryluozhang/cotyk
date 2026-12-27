import Foundation
import Combine
import UIKit

/// 聊天页状态机：历史消息 + WS 流式渲染（逻辑与 Android/macOS 版一致）。
@MainActor
final class ChatViewModel: ObservableObject {
    @Published var messages: [ChatMessage] = []
    @Published var statusText: String?
    @Published var busy = false
    @Published var toast: String?
    /// 会话 agent 配置（模式栏回显）；nil = 尚未加载
    @Published var agentConfig: AgentConfig?
    /// 模式栏正在保存（禁用控件防连点）
    @Published var profileSaving = false
    /// 上下文使用量（token）。数据源优先级：① WS transcript.reset 快照 →
    /// ② transcript.ops meta.merge（两路同为 WS 事件，后到的自然覆盖）→
    /// ③ GET /sessions/{id} usage 兜底（实测可能全 0）
    @Published var contextUsed: Int?
    @Published var contextLimit: Int?
    /// 服务端模型列表（GET /api/v1/models，进会话拉取）；
    /// 拉取失败/为空保持空数组，模型选择 UI 回退 Constants.availableModels 预设
    @Published var serverModels: [ModelItem] = []
    /// 后端类型（GET /api/v1/meta 的 data.server：kimi 原生 / claude / codex 桥接）；
    /// 拉取失败/字段缺失保持 "kimi"，仅影响权限模式文案，不阻塞会话加载
    @Published var serverType = "kimi"

    let sessionId: String
    /// 会话标题（/rename 成功后本地刷新，故为 @Published）
    @Published var sessionTitle: String

    private let store: ProfileStore
    private var ws: WSService?
    /// 当前 turn 的 assistant 文本帧（保持插入顺序）
    private var frameOrder: [String] = []
    private var frameTexts: [String: String] = [:]
    private var turnActive = false
    /// 周期历史轮询任务（含队列调和）：busy 时 15s 一轮、空闲时按设置档位一轮兜底
    /// （默认 60s，0=关闭）；视图消失时取消，onAppear 重启；幂等防叠加
    private var busyPollTask: Task<Void, Never>?
    @Published var compactOperationId: String? = nil
    @Published var compactInProgress: Bool = false
    private var compactPollTask: Task<Void, Never>?
    private var recentFinishedCompactIds: [String] = []
    /// 待确认的本地乐观回显（queued 的用户消息在轮到执行前不进服务端历史；
    /// 历史刷新时以服务端历史 + GET /prompts?status=queued 队列调和，见 applyHistory）
    private var pendingLocal: [ChatMessage] = []

    // MARK: - 历史分页（加载更早消息）

    /// 「加载更早消息」请求进行中（按钮防连点 + 顶部「加载中…」提示）
    @Published var loadingEarlier = false
    /// 更早历史已翻到头（上一页原始 items 数 < page_size 时置真，顶部显示「没有更多了」）
    @Published var earlierExhausted = false
    /// 已翻页加载的更早历史（applyHistory 与最新一页合并渲染，轮询刷新不丢）
    private var earlierHistory: [ChatMessage] = []
    /// before_id 游标：已加载全部页中最旧「原始」消息的 id/时间（取各页最小值，单调向旧）
    private var historyCursorId: String?
    private var historyCursorDate: Date?
    /// 无变化不刷新：上次调和结果的内容指纹；nil = 尚未应用过（首次加载必须应用）
    private var lastFingerprint: String?
    /// 最近一次调和输入缓存：loadEarlier 合并 earlierHistory 后需重跑调和渲染
    private var lastHistory: [ChatMessage] = []
    private var lastActive: APIClient.QueuedPrompt?
    private var lastQueued: [APIClient.QueuedPrompt] = []
    /// 前插后滚动锚点（前插前首条消息 id；ChatView 消费后清零，避免 onChange(count) 跳到底部）
    @Published var scrollAnchorAfterPrepend: String?

    /// 待审批项（GET /approvals?status=pending 轮询结果，UI 卡片展示）
    @Published var pendingApprovals: [ApprovalItem] = []
    /// 待答问卷（GET /questions?status=pending 轮询结果，UI 卡片展示）
    @Published var pendingQuestions: [QuestionItem] = []
    /// 正在提交中的审批/回答（禁用按钮防连点）
    @Published var approvalsResponding = false
    @Published var questionsSubmitting = false
    @Published var aborting = false

    // MARK: - 图片附件（待发送）

    /// 已上传待发送的图片（PhotosPicker 选中后立即上传，发送时随 text 一起走）
    struct PendingImage {
        let fileId: String
        let thumbnail: UIImage
    }
    /// 待发送图片（nil = 无附件）
    @Published var pendingImage: PendingImage?
    /// 图片上传中（防连点 + 输入区进度提示）
    @Published var uploadingImage = false

    // MARK: - / 命令结果（ChatView 配合动作）

    /// /archive 成功：返回会话列表
    @Published var requestExitToList = false
    /// /fork 成功：切到新会话（ChatView navigationDestination 推出）
    @Published var forkTarget: SessionItem?
    /// /help：显示命令列表弹窗
    @Published var showSlashHelp = false
    /// /new：返回列表并新建会话（MainView 监听通知）
    @Published var requestNewSession = false

    /// /help 弹窗内容
    static let slashHelpText = """
    /compact　压缩当前会话上下文
    /archive　归档会话并返回列表
    /fork　分叉当前会话并切换到新会话（同工具栏「分叉」按钮）
    /rename 新名字（或 /title）　修改会话标题
    /abort（或 /stop）　中断当前执行
    /new　新建会话
    /help　显示本列表
    其他 / 开头的输入当作普通消息发送
    """

    /// 上下文上限兜底：模型映射与 WS maxContextTokens 都缺失/≤0 时按 1M 计算（保证任何情况都带百分比）
    private static let defaultContextLimit = 1_048_576

    /// 当前会话生效模型：模式栏设置优先；否则仅官方 kimi 主机回落全局偏好——
    /// 桥主机（claude/codex）返回空串，发送时省略模型让 CLI 走自身默认路由
    var currentModel: String {
        let sessionModel = agentConfig?.model ?? ""
        if !sessionModel.isEmpty { return sessionModel }
        return serverType == "kimi" ? store.model : ""
    }

    /// 生效上下文上限。优先级：当前模型映射的 max_context_size（serverModels）>
    /// WS maxContextTokens（contextLimit）> 兜底 1048576。模型切换后随 agentConfig 变化自动更新。
    var effectiveContextLimit: Int {
        if let item = serverModels.first(where: { $0.id == currentModel }),
           item.maxContextSize > 0 {
            return item.maxContextSize
        }
        return (contextLimit ?? 0) > 0 ? contextLimit! : Self.defaultContextLimit
    }

    /// 上下文用量显示文本，固定「用量/上限 (百分比)」，如「上下文 23.5k/1000k (2%)」；
    /// limit 取 effectiveContextLimit（模型映射 > WS > 兜底）；used 未就绪时为 nil
    var contextUsageText: String? {
        guard let used = contextUsed else { return nil }
        let limit = effectiveContextLimit
        let pct = Int((Double(used) / Double(limit) * 100).rounded())
        return "上下文 \(Self.formatTokens(used))/\(Self.formatTokens(limit)) (\(pct)%)"
    }

    /// token 数缩写：≥1000 用 k（保留一位小数，整数去 .0，如 1000k / 23.5k）。
    /// 先格式化再裁 ".0" 后缀，避免四舍五入到整数时漏出 "1000.0k" 这类小数
    private static func formatTokens(_ n: Int) -> String {
        guard n >= 1000 else { return "\(n)" }
        let s = String(format: "%.1f", Double(n) / 1000)
        return (s.hasSuffix(".0") ? String(s.dropLast(2)) : s) + "k"
    }

    init(store: ProfileStore, sessionId: String, sessionTitle: String) {
        self.store = store
        self.sessionId = sessionId
        self.sessionTitle = sessionTitle
    }

    // MARK: - 生命周期

    func onAppear() {
        let w = WSService(serverHTTP: store.serverURL, token: store.token, sessionId: sessionId)
        w.onEvent = { [weak self] e in
            Task { @MainActor [weak self] in self?.handle(e) }
        }
        ws = w
        w.start()
        loadHistory()
        loadProfile()
        loadModels()
        loadPending() // 首次进会话即拉一次审批/问答，不等待第一轮轮询
        startBusyPolling() // 周期调和：busy 15s / 空闲按设置档位（默认 60s），空闲会话徽标不冻结
    }

    func onDisappear() {
        busyPollTask?.cancel()
        busyPollTask = nil
        compactPollTask?.cancel()
        compactPollTask = nil
        ws?.stop()
        ws = nil
    }

    // MARK: - 历史

    func loadHistory() {
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                // 历史与服务端排队队列一起拉（队列拉取失败不阻塞历史，降级为空）
                async let historyReq = APIClient.getMessages(server: server, token: token, sessionId: sid)
                async let queuedReq = APIClient.listQueuedPrompts(server: server, token: token, sessionId: sid)
                let page = try await historyReq
                let (active, queued) = (try? await queuedReq) ?? (nil, [])
                // 有流式帧在渲染时不覆盖，等 turn 结束后统一刷新；
                // busy 轮询（迟到订阅者收不到 transcript.ops，无流式帧）照常调和
                if turnActive && !frameOrder.isEmpty { return }
                // 游标取各页最小值：已翻页后最新一页的 oldest 更新，不回退游标
                updateHistoryCursor(oldestId: page.oldestId, oldestDate: page.oldestDate)
                lastHistory = page.messages
                lastActive = active
                lastQueued = queued
                applyHistory(page.messages, active: active, queued: queued)
                // 上下文用量兜底：WS（reset 快照 / meta.merge）是主数据源，
                // 都还没收到时才查 REST usage（实测可能全 0，此时保持不显示）
                if contextUsed == nil || contextLimit == nil { loadContextUsageFallback() }
            } catch let e as APIError {
                handleAPIError(e)
            } catch {
                toast = "加载消息失败：\(error.localizedDescription)"
            }
        }
    }

    /// 上下文用量兜底（GET /sessions/{id} 的 usage.context_tokens/context_limit）；
    /// 全 0 视为无效（保持 nil 不显示）；WS 数据到达后自然以 WS 为准
    private func loadContextUsageFallback() {
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            if let usage = try? await APIClient.getSessionUsage(server: server, token: token, sessionId: sid),
               usage.limit > 0 {
                if contextUsed == nil { contextUsed = usage.used }
                if contextLimit == nil { contextLimit = usage.limit }
            }
        }
    }

    /// 周期轮询历史（含队列调和）：busy 时 15s 一轮（v0.37.2 起 turn 进行中才订阅的 WS
    /// 收不到该 turn 的 transcript.ops，只能靠轮询补齐"执行中"标记与历史）；
    /// 空闲时按设置 store.refreshIntervalSec 一轮兜底（0=关闭历史调和）——
    /// WS 稳定后不再有重连刷新，空闲会话的气泡状态
    /// （排队/执行中/未送达）只能靠周期调和保持新鲜；
    /// 审批/问答轮询节奏不变（busy 15s / 空闲 60s），与历史调和分开计时；
    /// 视图消失时取消（onAppear 重启）；幂等（已有任务在跑则不重置计时，防叠加）。
    private func startBusyPolling() {
        guard busyPollTask == nil else { return } // 幂等：phase 事件高频重复，不重置计时
        busyPollTask = Task { [weak self] in
            var historyElapsed: TimeInterval = 0
            var pendingElapsed: TimeInterval = 0
            while !Task.isCancelled {
                guard let self = self else { return }
                let busy = self.busy
                let idleSec = self.store.refreshIntervalSec
                // busy 固定 15s；空闲历史刷新走设置（0=关闭）；审批/问答不变（busy 15s / 空闲 60s）
                let historyEvery: TimeInterval = busy ? 15
                    : (idleSec > 0 ? TimeInterval(idleSec) : .infinity)
                let pendingEvery: TimeInterval = busy ? 15 : 60
                let tick = min(historyEvery, pendingEvery)
                try? await Task.sleep(nanoseconds: UInt64(tick * 1_000_000_000))
                guard !Task.isCancelled else { return }
                historyElapsed += tick
                pendingElapsed += tick
                if historyElapsed >= historyEvery {
                    historyElapsed = 0
                    self.loadHistory()
                }
                if pendingElapsed >= pendingEvery {
                    pendingElapsed = 0
                    self.loadPending() // 审批/问答轮询节奏不变，与历史调和分开计时
                }
            }
        }
    }

    /// 用服务端历史 + 服务端排队队列调和列表（服务端队列为排队消息真相来源）：
    /// - pendingLocal 已被历史确认（相同文本的 user 消息）→ 移除；
    /// - 与 data.active（当前正在执行的 prompt，v0.37.2 起不在 queued[] 里）同文本
    ///   → 标记"执行中"（替代"排队中"），不标"未送达"；
    /// - 未确认但在服务端队列里 → 标记"排队中"保留，并从队列清单消费（避免与回显重复渲染）；
    /// - 既不在历史/active/队列 → POST 在途（<60s）原样保留；超过 60s 判定被服务端丢弃
    ///   （上游 bug #3127 幻影 busy 吞排队 prompt）→ 标"未送达"，不再显示"排队中"；
    /// - 队列里本地没有回显的（重进会话/重启 app 后）→ 补渲染为"排队中"用户气泡；
    ///   该 queued-N 气泡每次调和重建，队列与历史都没有时自然消失；
    /// - active 本地没有回显的（重进会话/重启 app 后）→ 补渲染为"执行中"用户气泡（id=active，
    ///   每次调和重建，turn 结束进历史后自然消失）；
    /// - 调和完成后全列表按 createdAt 升序排列（无时间戳的排最后），
    ///   修复回显/排队/执行中气泡无条件堆在列表末尾导致的对话顺序错乱。
    /// force = true 时跳过「无变化不刷新」指纹比对（loadEarlier 前插必须始终应用）
    private func applyHistory(_ history: [ChatMessage], active: APIClient.QueuedPrompt?, queued: [APIClient.QueuedPrompt], force: Bool = false) {
        // 诊断日志：记录调和输入与每个回显的判定，便于排查徽标/顺序错乱
        print("[Reconcile] history=\(history.count) queued=\(queued.map { String($0.text.prefix(15)) }) "
            + "active=\(active.map { String($0.text.prefix(15)) } ?? "nil") "
            + "echoes=\(pendingLocal.map { String($0.text.prefix(15)) })")
        var remainingHistory = history
        var remainingQueued = queued
        var activeRemaining = active
        var kept: [ChatMessage] = []
        for var pending in pendingLocal {
            if let idx = remainingHistory.firstIndex(where: { $0.role == "user" && $0.text == pending.text && $0.imageFileId == pending.imageFileId }) {
                remainingHistory.remove(at: idx)
                print("[Reconcile] echo「\(pending.text.prefix(15))」→ 历史已确认，移除")
                continue // 已被服务端历史确认
            }
            if let a = activeRemaining, a.text == pending.text {
                // 正在执行：active 优先于 queued/未送达 判定
                activeRemaining = nil
                pending.isExecuting = true
                pending.isQueued = false
                pending.deliveryFailed = false
                print("[Reconcile] echo「\(pending.text.prefix(15))」→ 执行中")
            } else if let qIdx = remainingQueued.firstIndex(where: { $0.text == pending.text }) {
                let q = remainingQueued.remove(at: qIdx)
                pending.isExecuting = false
                pending.isQueued = true
                pending.queuedPromptId = q.id
                pending.deliveryFailed = false
                print("[Reconcile] echo「\(pending.text.prefix(15))」→ 排队中")
            } else if let created = pending.createdAt,
                      Date().timeIntervalSince(created) > 60 {
                // 超 60s 仍无着落：服务端已丢弃，标"未送达"（警示），不再假装"排队中"
                pending.isExecuting = false
                pending.isQueued = false
                pending.deliveryFailed = true
                print("[Reconcile] echo「\(pending.text.prefix(15))」→ 未送达（超 60s 无着落）")
            } else {
                print("[Reconcile] echo「\(pending.text.prefix(15))」→ POST 在途，原样保留")
            }
            kept.append(pending)
        }
        pendingLocal = kept
        // 服务端队列里剩余的：跳过历史里已出现的同文本 user 消息（拉取竞态），其余补渲染
        let serverQueued: [ChatMessage] = remainingQueued.enumerated().compactMap { i, q in
            let inHistory = history.contains { $0.role == "user" && $0.text == q.text }
            return inHistory ? nil : ChatMessage(id: "queued-\(i)", role: "user", text: q.text,
                                                 isQueued: true, queuedPromptId: q.id, createdAt: q.createdAt)
        }
        // active 里本地没有回显的（重进会话/重启 app 后）：跳过历史竞态，补渲染"执行中"气泡
        var activeBubble: [ChatMessage] = []
        if let a = activeRemaining,
           !history.contains(where: { $0.role == "user" && $0.text == a.text }) {
            activeBubble = [ChatMessage(id: "active", role: "user", text: a.text,
                                        isExecuting: true, createdAt: a.createdAt)]
        }
        // 按 createdAt 升序（旧→新；无时间戳的排最后），修复回显/排队/执行中气泡
        // 无条件堆在列表末尾导致的对话顺序错乱。
        // 翻页加载的更早历史（earlierHistory）在此与最新一页合并渲染：按 id 去重
        // （最新一页为准，消除翻页后新消息推移造成的边界重叠），排序后自然前插；
        // pendingLocal/queued/active 合成气泡无时间戳或时间更新，不受影响。
        // 注意：上面的回显/队列文本匹配只针对最新一页 history，不匹配 earlierHistory——
        // 避免很久以前发过同文本的旧消息把新回显误判为"已确认"。
        let freshIds = Set(history.map { $0.id })
        earlierHistory.removeAll { freshIds.contains($0.id) }
        let next = (earlierHistory + history + pendingLocal + serverQueued + activeBubble)
            .sorted { ($0.createdAt ?? .distantFuture) < ($1.createdAt ?? .distantFuture) }
        // 无变化不刷新：指纹 = 每条消息 id + 文本长度 + 文本 hash + 图片 fileId
        // + 排队/执行中/未送达标记；与上轮一致且非首次加载时跳过赋值，避免每轮轮询
        // 重建数组触发整列表 SwiftUI 重渲染。首次加载（lastFingerprint == nil）
        // 与 loadEarlier 前插（force）始终应用。
        let fingerprint = next.map {
            "\($0.id):\($0.text.count):\($0.text.hashValue):\($0.imageFileId ?? ""):\($0.queuedPromptId):"
                + "\($0.isQueued ? 1 : 0)\($0.isExecuting ? 1 : 0)\($0.deliveryFailed ? 1 : 0)"
        }.joined(separator: "|")
        if !force, fingerprint == lastFingerprint { return }
        lastFingerprint = fingerprint
        messages = next
    }

    /// 更新 before_id 游标：取已加载各页最旧原始消息的最小值（单调向旧，
    /// 翻页后周期轮询带回的最新一页 oldest 更新，不得回退游标导致重复翻页）
    private func updateHistoryCursor(oldestId: String?, oldestDate: Date?) {
        guard let id = oldestId else { return }
        if historyCursorId == nil { historyCursorId = id; historyCursorDate = oldestDate; return }
        guard let date = oldestDate else { return } // 无时间戳无法比较新旧，保持现游标
        if historyCursorDate == nil || date < historyCursorDate! {
            historyCursorId = id
            historyCursorDate = date
        }
    }

    /// 加载更早一页历史（顶部「加载更早消息」按钮）：before_id 取游标，
    /// 结果并入 earlierHistory 后用缓存的最近调和输入重跑调和（前插渲染）；
    /// 本页原始 items 数 < page_size 视为翻到头（粗判 hasMore）。
    func loadEarlier() {
        guard !loadingEarlier, !earlierExhausted, let cursor = historyCursorId else { return }
        loadingEarlier = true
        // 前插滚动锚点：记录当前首条消息，渲染后 ChatView 滚回它而不是跳到底部
        let anchor = messages.first?.id
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            defer { loadingEarlier = false }
            do {
                let page = try await APIClient.getMessages(server: server, token: token,
                                                           sessionId: sid, beforeId: cursor)
                if !page.hasMore { earlierExhausted = true }
                updateHistoryCursor(oldestId: page.oldestId, oldestDate: page.oldestDate)
                let known = Set(earlierHistory.map { $0.id })
                earlierHistory.append(contentsOf: page.messages.filter { !known.contains($0.id) })
                // 有流式帧在渲染时不覆盖（同 loadHistory）；earlierHistory 已并入，下轮调和自然前插
                if turnActive && !frameOrder.isEmpty { return }
                if !page.messages.isEmpty { scrollAnchorAfterPrepend = anchor }
                // 前插路径始终应用（跳过指纹比对），否则翻页结果与最新一页指纹一致时不渲染
                applyHistory(lastHistory, active: lastActive, queued: lastQueued, force: true)
            } catch let e as APIError {
                handleAPIError(e)
            } catch {
                toast = "加载更早消息失败：\(error.localizedDescription)"
            }
        }
    }

    /// 审批/问答轮询（随历史调和同一轮一起拉；拉取失败不清空已有卡片，避免闪动）。
    /// 新出现的 pending 发系统通知（按 approval/question id 去重，消失后移除以便再次出现重发）。
    private func loadPending() {
        let server = store.serverURL, token = store.token, sid = sessionId
        let profileId = store.activeProfile?.id
        Task {
            async let approvalsReq = APIClient.listPendingApprovals(server: server, token: token, sessionId: sid)
            async let questionsReq = APIClient.listPendingQuestions(server: server, token: token, sessionId: sid)
            if let approvals = try? await approvalsReq {
                pendingApprovals = approvals
                for a in approvals {
                    PendingNotificationCenter.shared.notifyNewPending(
                        id: "approval-\(a.id)", kind: "approval", sessionId: sid,
                        sessionTitle: sessionTitle,
                        body: a.summary.isEmpty
                            ? [a.toolName, a.action].filter { !$0.isEmpty }.joined(separator: " ")
                            : a.summary,
                        profileId: profileId)
                }
                PendingNotificationCenter.shared.reconcile(
                    prefix: "approval-", activeIds: Set(approvals.map { "approval-\($0.id)" }))
            }
            if let questions = try? await questionsReq {
                pendingQuestions = questions
                for q in questions {
                    let first = q.questions.first?.question ?? ""
                    PendingNotificationCenter.shared.notifyNewPending(
                        id: "question-\(q.id)", kind: "question", sessionId: sid,
                        sessionTitle: sessionTitle,
                        body: first.isEmpty ? "agent 提问待回答" : first,
                        profileId: profileId)
                }
                PendingNotificationCenter.shared.reconcile(
                    prefix: "question-", activeIds: Set(questions.map { "question-\($0.id)" }))
            }
        }
    }

    // MARK: - 审批 / 问答 / 中断

    /// 响应审批（approved / rejected）；提交后乐观移除卡片，等下一轮轮询确认。
    /// 方案审批可随带 selectedLabel（批准时选中的选项 label）或 feedback（驳回附言），空则不带
    func respondApproval(_ item: ApprovalItem, decision: String,
                         feedback: String? = nil, selectedLabel: String? = nil) {
        guard !approvalsResponding else { return }
        approvalsResponding = true
        pendingApprovals.removeAll { $0.id == item.id }
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                try await APIClient.respondApproval(server: server, token: token, sessionId: sid,
                                                    approvalId: item.id, decision: decision,
                                                    feedback: feedback, selectedLabel: selectedLabel)
            } catch let e as APIError {
                handleAPIError(e)
                loadPending()
            } catch {
                toast = "提交审批失败：\(error.localizedDescription)"
                loadPending()
            }
            approvalsResponding = false
        }
    }

    /// 提交问卷回答。answers 记录：{"<问题id>":{"kind":"single","option_id":"..."} / {"kind":"other","text":"..."}}
    func answerQuestion(_ item: QuestionItem, answers: [String: Any]) {
        guard !questionsSubmitting else { return }
        questionsSubmitting = true
        pendingQuestions.removeAll { $0.id == item.id }
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                try await APIClient.answerQuestion(server: server, token: token, sessionId: sid,
                                                   questionId: item.id, answers: answers)
            } catch let e as APIError {
                handleAPIError(e)
                loadPending()
            } catch {
                toast = "提交回答失败：\(error.localizedDescription)"
                loadPending()
            }
            questionsSubmitting = false
        }
    }

    /// 跳过问卷（全部题目 kind=skipped）
    func skipQuestion(_ item: QuestionItem) {
        var answers: [String: Any] = [:]
        for q in item.questions {
            answers[q.id] = ["kind": "skipped"]
        }
        answerQuestion(item, answers: answers)
    }

    /// 中断当前 turn（POST /sessions/{id}:abort）
    func abort() {
        guard !aborting else { return }
        aborting = true
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                try await APIClient.abortSession(server: server, token: token, sessionId: sid)
                statusText = "已中断"
            } catch let e as APIError {
                handleAPIError(e)
            } catch {
                toast = "中断失败：\(error.localizedDescription)"
            }
            aborting = false
        }
    }

    // MARK: - 会话模式（本地为准 + /profile 补丁）

    /// 模式状态本地持久化为准（服务端 GET /profile 是空壳）；本地无记录才 GET 兜底。
    func loadProfile() {
        loadServerMeta() // 后端类型探测：独立任务，失败不阻塞会话加载
        if let local = SessionModeStore.load(sessionId: sessionId) {
            agentConfig = local
            return
        }
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                let cfg = try await APIClient.getProfile(server: server, token: token, sessionId: sid)
                agentConfig = cfg
                SessionModeStore.save(sessionId: sid, config: cfg)
            } catch let e as APIError {
                // profile 读失败不阻塞聊天，仅提示
                toast = e.isAuthError ? "Token 无效，请到设置页重新填写" : "读取会话配置失败：\(e.message)"
            } catch {
                toast = "读取会话配置失败：\(error.localizedDescription)"
            }
        }
    }

    /// 拉服务端模型列表（GET /api/v1/models，进会话时调用）；
    /// 失败/为空保持空数组，模型选择 UI 回退 Constants.availableModels 预设；
    /// 同时驱动 effectiveContextLimit 的模型映射（当前模型命中时上限按 max_context_size 取）
    func loadModels() {
        let server = store.serverURL, token = store.token
        Task {
            if let models = try? await APIClient.listModels(server: server, token: token),
               !models.isEmpty {
                serverModels = models
            }
        }
    }

    /// 拉后端类型（GET /api/v1/meta 的 data.server，进会话时随 loadProfile 调一次）；
    /// 失败/为空保持 "kimi"（通用文案），不阻塞会话加载
    private func loadServerMeta() {
        let server = store.serverURL, token = store.token
        Task {
            if let type = try? await APIClient.getMeta(server: server, token: token),
               !type.isEmpty {
                serverType = type
            }
        }
    }

    /// 修改模式：立即写本地（每条 prompt 会随带，必然生效），
    /// 同时 POST /profile 补丁让运行中的 agent 即时生效；补丁失败仅提示，本地状态不回滚。
    /// goal_control 是控制命令（pause/resume/cancel），只走补丁、不进 prompts 字段。
    func updateProfile(fields: [String: Any], optimistic: ((inout AgentConfig) -> Void)? = nil) {
        guard !profileSaving else { return }
        profileSaving = true
        if let optimistic = optimistic, var cfg = agentConfig {
            optimistic(&cfg)
            agentConfig = cfg
            SessionModeStore.save(sessionId: sessionId, config: cfg)
        }
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                try await APIClient.updateProfile(server: server, token: token, sessionId: sid, fields: fields)
            } catch let e as APIError {
                toast = (e.isAuthError ? "Token 无效，请到设置页重新填写" : e.message)
                        + "（本地模式已保存，将随下一条消息生效）"
            } catch {
                toast = "保存会话配置失败：\(error.localizedDescription)（本地模式已保存，将随下一条消息生效）"
            }
            profileSaving = false
        }
    }

    // MARK: - 发送

    /// 选中图片后立即上传（POST /api/v1/files），成功暂存待发图（发送时随 text 一起走）
    func attachImage(data: Data, fileName: String, mimeType: String) {
        guard !uploadingImage else { return }
        guard let thumbnail = UIImage(data: data) else {
            toast = "无法识别该图片"
            return
        }
        uploadingImage = true
        let server = store.serverURL, token = store.token
        Task {
            do {
                let fileId = try await APIClient.uploadFile(server: server, token: token,
                                                            data: data, fileName: fileName,
                                                            mimeType: mimeType)
                pendingImage = PendingImage(fileId: fileId, thumbnail: thumbnail)
            } catch let e as APIError {
                handleAPIError(e)
            } catch {
                toast = "图片上传失败：\(error.localizedDescription)"
            }
            uploadingImage = false
        }
    }

    /// 移除待发送图片
    func removePendingImage() {
        pendingImage = nil
    }

    private static let steeringFailureToast = "该后端不支持实时注入，已保留排队"

    func send(_ text: String) {
        send(text, onQueued: nil)
    }

    /// 先走普通发送让 prompt 入队，再按文本找到刚入队项并尝试注入当前 turn。
    func steer(_ text: String) {
        send(text, onQueued: { [weak self] in
            self?.findAndSteerQueuedPrompt(matching: text, afterDelay: true)
        })
    }

    /// 排队气泡长按「立即注入当前轮」；本地回显尚未拿到 id 时先按文本补查队列。
    func steerQueued(_ message: ChatMessage) {
        guard message.isQueued else { return }
        if !message.queuedPromptId.isEmpty {
            Task { await steerPrompt(id: message.queuedPromptId) }
        } else {
            findAndSteerQueuedPrompt(matching: message.text)
        }
    }

    private func findAndSteerQueuedPrompt(matching text: String, afterDelay: Bool = false) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            if afterDelay {
                try? await Task.sleep(nanoseconds: 300_000_000)
            }
            do {
                let (_, queued) = try await APIClient.listQueuedPrompts(server: server, token: token, sessionId: sid)
                let prompt = queued.filter { $0.text == trimmed }.max {
                    ($0.createdAt ?? .distantPast) < ($1.createdAt ?? .distantPast)
                }
                guard let prompt = prompt, !prompt.id.isEmpty else {
                    toast = Self.steeringFailureToast
                    return
                }
                await steerPrompt(id: prompt.id)
            } catch {
                toast = Self.steeringFailureToast
            }
        }
    }

    private func steerPrompt(id: String) async {
        do {
            let steered = try await APIClient.steerPrompt(server: store.serverURL, token: store.token,
                                                          sessionId: sessionId, promptId: id)
            if steered {
                toast = "已注入当前轮"
                loadHistory()
            } else {
                toast = Self.steeringFailureToast
            }
        } catch {
            toast = Self.steeringFailureToast
        }
    }

    private func send(_ text: String, onQueued: (() -> Void)?) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        // / 开头先走命令拦截；未识别的 / 输入当普通 prompt 发送
        if trimmed.hasPrefix("/"), handleSlash(trimmed) { return }
        // 图文混排：已上传的待发图随本条 prompt 一起走（text 可空，纯图也允许）
        let image = pendingImage
        guard !trimmed.isEmpty || image != nil else { return }
        let local = ChatMessage(id: "local-\(UUID().uuidString)",
                                role: "user", text: trimmed, createdAt: Date(),
                                imageFileId: image?.fileId)
        pendingImage = nil
        messages.append(local)
        pendingLocal.append(local)
        statusText = "正在思考…"
        let server = store.serverURL, token = store.token, sid = sessionId
        // 桥主机（claude/codex）无会话级模型时不下发全局默认 k3：model 传空串，bridge 按
        // 缺省处理让 CLI 走自身默认路由（auto:cc-main / auto:codex）；官方 kimi 主机维持全局偏好
        let sessionModel = agentConfig?.model ?? ""
        let model = sessionModel.isEmpty ? (serverType == "kimi" ? store.model : "") : sessionModel
        // 模式字段顶层随带（只带非默认/已设置的），驱动 turn 行为
        let modeFields = agentConfig?.promptFields ?? [:]
        Task {
            do {
                let status = try await APIClient.sendPrompt(server: server, token: token, sessionId: sid,
                                                            text: trimmed, model: model,
                                                            imageFileId: image?.fileId,
                                                            modeFields: modeFields)
                if status == "queued" {
                    statusText = "排队中…"
                    // 本地回显标记"排队中"（列表与 pendingLocal 同步）
                    if let i = messages.firstIndex(where: { $0.id == local.id }) {
                        messages[i].isQueued = true
                    }
                    if let i = pendingLocal.firstIndex(where: { $0.id == local.id }) {
                        pendingLocal[i].isQueued = true
                    }
                    onQueued?()
                }
            } catch let e as APIError {
                removeLocalEcho(local)
                handleAPIError(e)
            } catch {
                removeLocalEcho(local)
                statusText = nil
                toast = "发送失败：\(error.localizedDescription)"
            }
        }
    }

    /// 发送失败：移除本地乐观回显（列表与 pendingLocal 同步清理）
    private func removeLocalEcho(_ local: ChatMessage) {
        pendingLocal.removeAll { $0.id == local.id }
        messages.removeAll { $0.id == local.id }
    }

    // MARK: - / 命令

    /// 拦截 / 开头的命令（对齐 macOS/Android）；返回 true 表示已处理（不再作为 prompt 发送）。
    /// 未识别的 / 输入返回 false，调用方当普通 prompt 发送。
    private func handleSlash(_ text: String) -> Bool {
        let cmd = String(text.split(separator: " ").first ?? "").lowercased()
        switch cmd {
        case "/compact":
            runCompact()
            return true
        case "/archive":
            runSessionAction("archive", successToast: "已归档") { [weak self] _ in
                self?.requestExitToList = true
            }
            return true
        case "/fork":
            fork()
            return true
        case "/rename", "/title":
            // 取首个空格后的全部剩余文本作为新标题；空则提示用法
            let arg = String(text.dropFirst(cmd.count)).trimmingCharacters(in: .whitespaces)
            guard !arg.isEmpty else {
                toast = "用法：/rename 新会话名"
                return true
            }
            renameSession(arg)
            return true
        case "/abort", "/stop":
            abort()
            return true
        case "/new":
            requestNewSession = true
            return true
        case "/help":
            showSlashHelp = true
            return true
        default:
            return false
        }
    }

    /// 分叉当前会话并切换到新会话（/fork 与工具栏「分叉」按钮同路径）
    func fork() {
        runSessionAction("fork") { [weak self] data in
            guard let self = self else { return }
            // 服务端在新会话信息里回 id（兼容 session_id 键）
            let sid = (data["id"] as? String) ?? (data["session_id"] as? String) ?? ""
            guard !sid.isEmpty else {
                self.toast = "已分叉会话，请返回列表查看"
                return
            }
            let title = (data["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "（分支会话）"
            self.forkTarget = SessionItem(id: sid, title: title, updatedAt: "",
                                          busy: false, workspaceId: "", pendingInteraction: "none")
        }
    }

    /// 从某条 user 消息分叉（气泡长按「从这里分叉」）：:fork 全量克隆当前会话后，
    /// 在新会话 :undo {"count":n} 撤掉该消息之后的 n 条 user 消息（服务端实测有效），再切到新会话。
    /// 计数只算已在服务端历史里的 user 消息：本地乐观回显（pendingLocal）与排队/执行中
    /// 合成气泡（queued-N / active）尚未进历史，不能计入，否则会多撤。
    func forkFrom(_ message: ChatMessage) {
        guard let idx = messages.firstIndex(where: { $0.id == message.id }) else { return }
        let pendingIds = Set(pendingLocal.map { $0.id })
        let n = messages[(idx + 1)...].filter {
            $0.role == "user" && !pendingIds.contains($0.id)
                && !$0.id.hasPrefix("queued-") && $0.id != "active"
        }.count
        statusText = "正在分叉…"
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                let data = try await APIClient.sessionAction(server: server, token: token,
                                                             sessionId: sid, action: "fork")
                // 服务端在新会话信息里回 id（兼容 session_id 键）
                let newSid = (data["id"] as? String) ?? (data["session_id"] as? String) ?? ""
                guard !newSid.isEmpty else {
                    statusText = nil
                    toast = "已分叉会话，请返回列表查看"
                    return
                }
                if n > 0 {
                    try await APIClient.undoSession(server: server, token: token,
                                                    sessionId: newSid, count: n)
                }
                statusText = nil
                let title = (data["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "（分支会话）"
                forkTarget = SessionItem(id: newSid, title: title, updatedAt: "",
                                         busy: false, workspaceId: "", pendingInteraction: "none")
            } catch let e as APIError {
                statusText = nil
                handleAPIError(e)
            } catch {
                statusText = nil
                toast = "分叉失败：\(error.localizedDescription)"
            }
        }
    }

    /// /rename（或 /title）：改会话标题（POST /sessions/{id}/profile，body 顶层 title）；
    /// 成功刷新导航栏标题并通知会话列表刷新
    private func renameSession(_ newTitle: String) {
        statusText = "正在改名…"
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                try await APIClient.renameSession(server: server, token: token, sessionId: sid, title: newTitle)
                statusText = nil
                sessionTitle = newTitle
                toast = "已改名为「\(newTitle)」"
                NotificationCenter.default.post(name: .kimiSessionRenamed, object: nil)
            } catch let e as APIError {
                statusText = nil
                handleAPIError(e)
            } catch {
                statusText = nil
                toast = "改名失败：\(error.localizedDescription)"
            }
        }
    }

    /// 执行 POST /sessions/{id}:{action}；成功后弹 successToast（可空）并回调 data
    private func runSessionAction(_ action: String, successToast: String? = nil,
                                  onSuccess: (([String: Any]) -> Void)? = nil) {
        statusText = "执行 /\(action)…"
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                let data = try await APIClient.sessionAction(server: server, token: token,
                                                             sessionId: sid, action: action)
                statusText = nil
                if let successToast = successToast { toast = successToast }
                onSuccess?(data)
            } catch let e as APIError {
                statusText = nil
                handleAPIError(e)
            } catch {
                statusText = nil
                toast = "执行 /\(action) 失败：\(error.localizedDescription)"
            }
        }
    }

    private static let compactTerminalStates: Set<String> = ["succeeded", "failed", "cancelled", "unknown"]

    /// /compact：body 传 {"async": true} 立即受理（兼容账本代理不透传 Prefer 头），
    /// 终态等 WS operation.updated 或轮询 GET operations/{id} 对齐，绝不凭 HTTP 受理弹成功
    private func runCompact() {
        if compactInProgress {
            toast = "压缩正在进行中…"
            return
        }
        statusText = "正在压缩会话上下文…"
        compactInProgress = true
        compactOperationId = nil
        compactPollTask?.cancel()
        compactPollTask = nil
        let server = store.serverURL, token = store.token, sid = sessionId
        Task {
            do {
                let data = try await APIClient.sessionAction(server: server, token: token,
                                                             sessionId: sid, action: "compact",
                                                             body: ["async": true])
                let opId = data["operationId"] as? String ?? ""
                // 兼容旧桥：不带 operationId 的旧同步响应直接按成功收尾并刷新历史
                guard !opId.isEmpty else {
                    finishCompact(operation: ["state": "succeeded"])
                    return
                }
                // WS 终态可能先于 HTTP 响应到达并已收尾：避免重复进入压缩中/重复弹成功
                if recentFinishedCompactIds.contains(opId) {
                    return
                }
                compactOperationId = opId
                let st = data["state"] as? String ?? "queued"
                if Self.compactTerminalStates.contains(st) {
                    finishCompact(operation: data)
                    return
                }
                statusText = "压缩中…"
                compactInProgress = true
                startCompactPolling(operationId: opId)
            } catch let e as APIError {
                handleCompactAPIError(e)
            } catch {
                compactInProgress = false
                statusText = nil
                compactOperationId = nil
                toast = "压缩失败：\(error.localizedDescription)"
            }
        }
    }

    /// 40990 为 25s 窗口超时但后台仍在执行（非失败）：取出 operationId 继续跟踪终态
    private func handleCompactAPIError(_ e: APIError) {
        compactPollTask?.cancel()
        compactPollTask = nil
        if e.code == 40990 {
            let opId = e.data?["operationId"] as? String ?? ""
            if !opId.isEmpty {
                compactOperationId = opId
                compactInProgress = true
                statusText = "压缩中…"
                startCompactPolling(operationId: opId)
                return
            }
            compactInProgress = true
            statusText = "压缩已转后台执行，请稍后刷新查看"
            return
        }
        compactInProgress = false
        compactOperationId = nil
        statusText = nil
        handleAPIError(e)
    }

    /// 断线/丢帧兜底：周期查询 Operation 状态直到终态（WS operation.updated 先到则提前停止）
    private func startCompactPolling(operationId: String) {
        compactPollTask?.cancel()
        let server = store.serverURL, token = store.token, sid = sessionId
        compactPollTask = Task { [weak self] in
            var ticks = 0
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                guard !Task.isCancelled else { return }
                guard let self = self, self.compactInProgress,
                      self.compactOperationId == operationId else { return }
                ticks += 1
                do {
                    let op = try await APIClient.getSessionOperation(server: server, token: token,
                                                                    sessionId: sid, operationId: operationId)
                    guard !Task.isCancelled, self.compactOperationId == operationId else { return }
                    let st = op["state"] as? String ?? ""
                    if Self.compactTerminalStates.contains(st) {
                        self.finishCompact(operation: op)
                        return
                    }
                } catch let e as APIError where e.isAuthError {
                    self.compactInProgress = false
                    self.compactOperationId = nil
                    self.statusText = nil
                    self.handleAPIError(e)
                    return
                } catch {
                    // 单次查询失败忽略，下轮重试
                }
                // 最长兜底 5 分钟：桥后台总超时 240s，超时后复位压缩中状态避免永久卡住
                if ticks >= 100 {
                    self.statusText = nil
                    self.compactInProgress = false
                    self.compactOperationId = nil
                    self.toast = "压缩结果暂无法确认，请稍后刷新查看"
                    return
                }
            }
        }
    }

    private func finishCompact(operation: [String: Any]) {
        let p = (operation["payload"] as? [String: Any]) ?? operation
        let st = p["state"] as? String ?? ""
        guard Self.compactTerminalStates.contains(st) else { return }
        compactPollTask?.cancel()
        compactPollTask = nil
        if let fid = p["operationId"] as? String, !fid.isEmpty {
            recentFinishedCompactIds.append(fid)
            if recentFinishedCompactIds.count > 16 {
                recentFinishedCompactIds.removeFirst(recentFinishedCompactIds.count - 16)
            }
        }
        statusText = nil
        compactInProgress = false
        compactOperationId = nil
        switch st {
        case "succeeded":
            toast = "已压缩上下文"
            // 清空旧占用以便 REST 兜底立即补拉压缩后 token（WS context.usage/meta.merge 到达后仍以 WS 为准）
            contextUsed = nil
            loadHistory()
            loadContextUsageFallback()
        case "failed":
            var msg: String?
            if let err = p["error"] as? [String: Any] {
                msg = err["message"] as? String
            } else if let s = p["error"] as? String {
                msg = s
            }
            if (msg ?? "").isEmpty { msg = "压缩失败" }
            toast = "压缩失败：\(msg ?? "压缩失败")"
            loadHistory()
            loadContextUsageFallback()
        case "cancelled":
            toast = "压缩已取消"
        case "unknown":
            toast = "压缩结果暂无法确认，请稍后刷新查看"
        default:
            break
        }
    }

    // MARK: - WS 事件

    private func handle(_ e: WSEvent) {
        // KPI 四时间戳埋点（AND-RT-06 对齐）：WS 帧到达即 begin，渲染点 markRendered
        switch e {
        case .frameUpsert: KpiRecorder.begin(path: "bridge", event: "frame.upsert")
        case .frameAppend: KpiRecorder.begin(path: "bridge", event: "frame.append")
        case .turnState: KpiRecorder.begin(path: "bridge", event: "turn.state")
        default: break
        }
        switch e {
        case .open:
            loadHistory()
            if compactInProgress, let opId = compactOperationId, !opId.isEmpty {
                startCompactPolling(operationId: opId)
            }
        case .closed:
            if !compactInProgress { statusText = "连接断开，正在重连…" }
        case .authError:
            toast = "Token 无效，请到设置页重新填写"
        case .error(let msg):
            toast = msg
        case .workChanged(let b):
            busy = b
            if b {
                turnActive = true
                if !compactInProgress, frameOrder.isEmpty { statusText = "工作中…" }
                startBusyPolling()
            } else {
                turnActive = false
                if !compactInProgress { statusText = nil }
                // 轮询任务不停：转闲后自动降为设置档位一轮兜底调和，仅视图消失时取消
                loadHistory() // busy 消失最后刷一次（迟到订阅者收不到 turn.upsert，靠这次收尾）
            }
        case .phase(let kind, let stream):
            if compactInProgress {
                if kind == "ended" || kind == "interrupted" {
                    busy = false
                }
                break
            }
            switch kind {
            case "running", "tool_call":
                statusText = (stream == "thinking") ? "正在思考…" : "工作中…"
                // 迟到订阅者可能只有 reset 快照 phase、收不到 work_changed：同样启动 busy 轮询
                busy = true
                startBusyPolling()
            case "streaming":
                statusText = (stream == "thinking") ? "正在思考…" : nil
                busy = true
                startBusyPolling()
            case "ended", "interrupted":
                statusText = nil
                if busy {
                    // work_changed 可能同样收不到，phase 收尾：转闲（轮询降为设置档位）+ 最后刷一次
                    busy = false
                    loadHistory()
                }
            default:
                break
            }
        case .frameUpsert(_, let frameId, let kind, let role, let text):
            switch kind {
            case "text":
                // 只渲染 assistant 正文：user 帧（含系统注入的 <system-reminder>/<cron-fire>）一律不进气泡
                guard role == "assistant" else { return }
                guard frameTexts[frameId] == nil else { return }
                frameOrder.append(frameId)
                frameTexts[frameId] = text
                refreshStreamingBubble()
            case "thinking":
                // thinking 帧只更新状态条，不当正文渲染
                statusText = "正在思考…"
            default:
                break
            }
        case .toolUpsert(let frameId, let name, let state, let summary):
            // 工具流水条目（"🔧 Bash: date"），done 标 ✓；turn 结束历史刷新时随列表替换消失
            let id = "tool-\(frameId)"
            let display = summary.isEmpty ? name : "\(name): \(summary)"
            if let idx = messages.firstIndex(where: { $0.id == id }) {
                messages[idx].text = display
                messages[idx].toolDone = (state == "done")
            } else {
                messages.append(ChatMessage(id: id, role: "tool", text: display,
                                            createdAt: Date(),
                                            toolName: name, toolDone: state == "done"))
            }
        case .frameAppend(let frameId, _, let text):
            guard frameTexts[frameId] != nil else { return }
            frameTexts[frameId]! += text
            refreshStreamingBubble()
        case .turnState(let state, let error):
            switch state {
            case "running":
                turnActive = true
                frameOrder.removeAll()
                frameTexts.removeAll()
            case "completed":
                turnActive = false
                frameOrder.removeAll()
                frameTexts.removeAll()
                statusText = nil
                loadHistory()
            case "failed", "cancelled":
                turnActive = false
                frameOrder.removeAll()
                frameTexts.removeAll()
                statusText = nil
                let msg = (error?.isEmpty ?? true) ? "本轮对话失败（\(state)）" : "出错了：\(error!)"
                messages.append(ChatMessage(id: "err-\(Date().timeIntervalSince1970)",
                                            role: "assistant", text: msg, isError: true,
                                            createdAt: Date()))
            default:
                break
            }
        case .transcriptReset:
            frameOrder.removeAll()
            frameTexts.removeAll()
        case .contextUsage(let used, let limit):
            // 缺失字段保留旧值（merge 增量可能只带其中一个）
            if let used = used, used > 0 { contextUsed = used }
            if let limit = limit, limit > 0 { contextLimit = limit }
        case .operationUpdated(let info):
            let p = (info["payload"] as? [String: Any]) ?? info
            if let kind = p["kind"] as? String, kind != "compact" { break }
            let incomingId = p["operationId"] as? String ?? ""
            if let currentId = compactOperationId, !currentId.isEmpty,
               !incomingId.isEmpty, currentId != incomingId {
                break
            }
            // 无本地在跑压缩时忽略陌生终态推送（如其他端刚完成的操作，重连快照），避免误弹成功
            if !compactInProgress && compactOperationId == nil {
                if let st = p["state"] as? String, !Self.compactTerminalStates.contains(st) {
                    compactOperationId = incomingId.isEmpty ? nil : incomingId
                    compactInProgress = true
                    statusText = "压缩中…"
                    if !incomingId.isEmpty { startCompactPolling(operationId: incomingId) }
                }
                break
            }
            if (compactOperationId == nil || compactOperationId?.isEmpty == true), !incomingId.isEmpty {
                compactOperationId = incomingId
            }
            let st = p["state"] as? String ?? ""
            if Self.compactTerminalStates.contains(st) {
                finishCompact(operation: info)
            } else {
                statusText = "压缩中…"
                compactInProgress = true
            }
        case .sessionStatus(let info):
            let p = (info["payload"] as? [String: Any]) ?? info
            if let busyValue = p["busy"] as? Bool {
                busy = busyValue
            }
        }
    }

    private func refreshStreamingBubble() {
        let full = frameOrder.compactMap { frameTexts[$0] }.joined()
        if let idx = messages.firstIndex(where: { $0.id == "stream" }) {
            messages[idx].text = full
        } else {
            messages.append(ChatMessage(id: "stream", role: "assistant", text: full,
                                        isStreaming: true, createdAt: Date()))
        }
    }

    private func handleAPIError(_ e: APIError) {
        if e.isAuthError {
            toast = "Token 无效，请到设置页重新填写"
        } else {
            toast = "请求失败：\(e.message)"
        }
    }
}
