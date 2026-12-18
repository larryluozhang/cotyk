import SwiftUI
import PhotosUI
import MarkdownUI

/// 聊天页：消息气泡 + WS 流式渲染 + 语音输入。
struct ChatView: View {
    @StateObject private var vm: ChatViewModel
    @StateObject private var speech = SpeechInput()

    @State private var input = ""
    @State private var showSpeechDeniedAlert = false
    /// 视口是否停在底部附近（末条气泡可见即视为在底部）；轮询/流式刷新只在底部时才跟随滚动，不在底部不打断阅读
    @State private var isAtBottom = true
    /// 进会话后是否已完成首次滚底：历史首批到达时无条件滚到底（不依赖 isAtBottom 巧合为真），
    /// 之后恢复 isAtBottom 跟随逻辑
    @State private var hasInitiallyScrolled = false
    /// PhotosPicker 选中项（onChange 里取 Data 上传，上传成功暂存 vm.pendingImage）
    @State private var selectedPhoto: PhotosPickerItem?
    /// 方案审批 sheet 的展示项（ExitPlanMode / kind=plan_review 的审批卡片点「查看方案」弹出）
    @State private var planReviewItem: ApprovalItem?
    @FocusState private var inputFocused: Bool
    @Environment(\.dismiss) private var dismiss

    private let store: ProfileStore
    private let sessionId: String
    private let voiceEnabled: Bool

    /// 语音录制中
    private var anyRecording: Bool { speech.isRecording }

    init(store: ProfileStore, sessionId: String, sessionTitle: String) {
        self.store = store
        self.sessionId = sessionId
        self.voiceEnabled = store.voiceEnabled
        // 恢复该会话的输入草稿（返回列表后重进不丢草稿）
        _input = State(initialValue: SessionDraftStore.load(sessionId: sessionId))
        _vm = StateObject(wrappedValue: ChatViewModel(store: store,
                                                      sessionId: sessionId,
                                                      sessionTitle: sessionTitle))
    }

    var body: some View {
        VStack(spacing: 0) {
            statusBar
            contextUsageBar
            ModeBarView(vm: vm)
            Rectangle()
                .fill(DesignTokens.hairlineDivider)
                .frame(height: 1)
            // 待审批 / 待答问卷卡片（轮询 /approvals 与 /questions?status=pending，服务端无 pending 时整块不渲染）
            if !vm.pendingApprovals.isEmpty {
                approvalsBar
                Rectangle()
                    .fill(DesignTokens.hairlineDivider)
                    .frame(height: 1)
            }
            if !vm.pendingQuestions.isEmpty {
                questionsBar
                Rectangle()
                    .fill(DesignTokens.hairlineDivider)
                    .frame(height: 1)
            }
            messageList
            Rectangle()
                .fill(DesignTokens.hairlineDivider)
                .frame(height: 1)
            inputBar
        }
        .navigationTitle(vm.sessionTitle)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            // 顶栏溢出菜单：会话级操作收拢（分叉/归档），与列表页溢出交互一致
            ToolbarItem(placement: .navigationBarTrailing) {
                Menu {
                    Button {
                        vm.fork()
                    } label: { Label("分叉当前会话", systemImage: "arrow.triangle.branch") }
                } label: {
                    Image(systemName: "ellipsis.circle")
                }
                .accessibilityLabel("更多操作")
            }
        }
        .background(DesignTokens.pageBackground.ignoresSafeArea())
        .onAppear { vm.onAppear() }
        .onDisappear { vm.onDisappear() }
        // KPI 渲染点：消息列表变化即对未渲染记录打 rendered_at（按事件类型依次匹配）
        .onChange(of: vm.messages.count) { _, _ in
            KpiRecorder.markRendered(path: "bridge", event: "frame.upsert")
            KpiRecorder.markRendered(path: "bridge", event: "frame.append")
        }
        .alert("提示", isPresented: Binding(
            get: { vm.toast != nil },
            set: { if !$0 { vm.toast = nil } }
        )) {
            Button("好", role: .cancel) { vm.toast = nil }
        } message: {
            Text(vm.toast ?? "")
        }
        .alert("需要麦克风和语音识别权限", isPresented: $showSpeechDeniedAlert) {
            Button("去设置") {
                if let url = URL(string: UIApplication.openSettingsURLString) {
                    UIApplication.shared.open(url)
                }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("请在系统设置中允许 COTYK 使用麦克风和语音识别。")
        }
        // / 命令结果接线：/fork 切新会话、/archive 返回列表、/new 返回列表并新建、/help 弹窗
        .navigationDestination(item: $vm.forkTarget) { s in
            ChatView(store: store, sessionId: s.id, sessionTitle: s.title)
        }
        // 方案审批 sheet（同 $selectionText 的 Identifiable-wrapper 模式）
        .sheet(item: $planReviewItem) { item in
            PlanReviewSheet(item: item, submitting: vm.approvalsResponding,
                onApprove: { selectedLabel in
                    planReviewItem = nil
                    vm.respondApproval(item, decision: "approved", selectedLabel: selectedLabel)
                },
                onReject: { feedback in
                    planReviewItem = nil
                    vm.respondApproval(item, decision: "rejected", feedback: feedback)
                })
        }
        .alert("可用命令", isPresented: $vm.showSlashHelp) {
            Button("好", role: .cancel) {}
        } message: {
            Text(ChatViewModel.slashHelpText)
        }
        .onChange(of: vm.requestExitToList) { exit in
            if exit { dismiss() }
        }
        .onChange(of: vm.requestNewSession) { new in
            if new {
                NotificationCenter.default.post(name: .kimiNewSessionRequest, object: nil)
                dismiss()
            }
        }
        .onChange(of: selectedPhoto) { item in
            guard let item = item else { return }
            selectedPhoto = nil
            loadAndAttachPhoto(item)
        }
        // 输入草稿按会话持久化（onChange 比 onDisappear 更稳，崩溃/杀进程也尽量留住）
        .onChange(of: input) { draft in
            SessionDraftStore.save(sessionId: sessionId, draft: draft)
        }
        .onChange(of: speech.partialText) { text in
            guard speech.isRecording || !text.isEmpty else { return }
            input = text
        }
    }

    // MARK: - 状态条

    @ViewBuilder
    private var statusBar: some View {
        if let status = vm.statusText {
            HStack(spacing: 8) {
                ProgressView().scaleEffect(0.7)
                Text(status).font(.footnote)
                Spacer()
            }
            .padding(.horizontal)
            .padding(.vertical, 6)
            .foregroundColor(Theme.statusText)
            .background(Theme.statusBackground)
        }
    }

    // MARK: - 上下文用量条

    /// 上下文使用量（数据源：WS reset 快照 / meta.merge，REST usage 兜底）；无数据时不渲染
    @ViewBuilder
    private var contextUsageBar: some View {
        if let usage = vm.contextUsageText {
            HStack(spacing: 6) {
                Image(systemName: "gauge")
                    .font(.caption2)
                Text(usage)
                    .font(.caption2)
                Spacer()
            }
            .padding(.horizontal)
            .padding(.vertical, 4)
            .foregroundColor(DesignTokens.textSecondary)
            .background(Theme.statusBackground)
        }
    }

    // MARK: - 审批卡片

    @ViewBuilder
    private var approvalsBar: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(vm.pendingApprovals) { item in
                ApprovalCard(item: item, submitting: vm.approvalsResponding,
                           onApprove: { vm.respondApproval(item, decision: "approved") },
                           onReject: { vm.respondApproval(item, decision: "rejected") },
                           onShowPlan: item.isPlanReview ? { planReviewItem = item } : nil)
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 6)
    }

    // MARK: - 问答卡片

    @ViewBuilder
    private var questionsBar: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(vm.pendingQuestions) { item in
                QuestionCard(item: item, submitting: vm.questionsSubmitting,
                            onSubmit: { answers in vm.answerQuestion(item, answers: answers) },
                            onSkip: { vm.skipQuestion(item) })
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 6)
    }

    // MARK: - 消息列表

    private var messageList: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(spacing: 12) {
                    // 历史分页：顶部「加载更早消息」（before_id 上一页前插）
                    if !vm.messages.isEmpty {
                        if vm.loadingEarlier {
                            Text("加载中…")
                                .font(.footnote)
                                .foregroundColor(DesignTokens.textSecondary)
                                .frame(maxWidth: .infinity)
                        } else if vm.earlierExhausted {
                            Text("没有更多了")
                                .font(.footnote)
                                .foregroundColor(DesignTokens.textSecondary)
                                .frame(maxWidth: .infinity)
                        } else {
                            Button("加载更早消息") { vm.loadEarlier() }
                                .font(.footnote)
                        }
                    }
                    ForEach(vm.messages) { msg in
                        MessageBubble(message: msg,
                                      imageServer: store.serverURL, imageToken: store.token,
                                      onForkFrom: { vm.forkFrom($0) },
                                      onSteerQueued: { vm.steerQueued($0) })
                            .id(msg.id)
                            // LazyVStack 可见性跟踪：末条气泡进出视口时更新 isAtBottom
                            .onAppear { if msg.id == vm.messages.last?.id { isAtBottom = true } }
                            .onDisappear { if msg.id == vm.messages.last?.id { isAtBottom = false } }
                    }
                }
                .padding()
            }
            .onChange(of: vm.messages.count) { _ in
                // 前插加载更早消息时滚回锚点（原首条），与底部跟随互斥，优先级最高
                if let anchor = vm.scrollAnchorAfterPrepend {
                    vm.scrollAnchorAfterPrepend = nil
                    proxy.scrollTo(anchor, anchor: .top)
                } else if !hasInitiallyScrolled {
                    // 首次内容到达：无条件滚到底（打开历史会话即见最新消息）。
                    // 延后一个 runloop：onChange 触发时 LazyVStack 新行可能尚未布局，
                    // 此时 scrollTo 目标 id 未注册会静默空转
                    hasInitiallyScrolled = true
                    isAtBottom = true
                    DispatchQueue.main.async { scrollToBottom(proxy) }
                } else if isAtBottom {
                    // 仅当用户在底部时才跟随新内容；阅读历史时不拽回底部
                    scrollToBottom(proxy)
                }
            }
            .onChange(of: vm.messages.last?.text) { _ in
                if isAtBottom { scrollToBottom(proxy) }
            }
            .onTapGesture { inputFocused = false }
        }
    }

    private func scrollToBottom(_ proxy: ScrollViewProxy) {
        guard let last = vm.messages.last else { return }
        withAnimation(.easeOut(duration: 0.15)) {
            proxy.scrollTo(last.id, anchor: .bottom)
        }
    }

    // MARK: - 输入栏

    private var inputBar: some View {
        VStack(spacing: 0) {
            // / 命令补全：输入以 / 开头且不含空格时按前缀过滤展示（点选填入 "/cmd "）
            if !slashCompletions.isEmpty {
                slashCompletionPanel
            }
            // 待发送图片：小预览 + 移除按钮（发送图文一起走，见 vm.send）
            if let pending = vm.pendingImage {
                HStack {
                    ZStack(alignment: .topTrailing) {
                        Image(uiImage: pending.thumbnail)
                            .resizable()
                            .scaledToFill()
                            .frame(width: 64, height: 64)
                            .clipped()
                            .cornerRadius(8)
                        Button(action: vm.removePendingImage) {
                            Image(systemName: "xmark.circle.fill")
                                .foregroundColor(.white)
                                .shadow(radius: 2)
                        }
                        .offset(x: 6, y: -6)
                    }
                    Spacer()
                }
                .padding(.horizontal)
                .padding(.top, 8)
            } else if vm.uploadingImage {
                HStack(spacing: 6) {
                    ProgressView().scaleEffect(0.7)
                    Text("图片上传中…")
                        .font(.caption)
                        .foregroundColor(DesignTokens.textSecondary)
                    Spacer()
                }
                .padding(.horizontal)
                .padding(.top, 8)
            }
            HStack(alignment: .bottom, spacing: 10) {
            // 图片附件：PhotosPicker 选图 → 立即上传（POST /api/v1/files）→ 暂存待发
            PhotosPicker(selection: $selectedPhoto, matching: .images, photoLibrary: .shared()) {
                Image(systemName: "photo")
                    .font(.title3)
                    .foregroundColor(Theme.primary)
                    .padding(8)
            }
            .disabled(vm.uploadingImage)

            if voiceEnabled {
                Button(action: toggleVoice) {
                    Image(systemName: anyRecording ? "mic.fill" : "mic")
                        .font(.title3)
                        .foregroundColor(anyRecording ? .white : Theme.primary)
                        .padding(8)
                        .background(anyRecording ? Theme.error : Color.clear)
                        .clipShape(Circle())
                }
            }

            TextField(vm.agentConfig?.planMode == true ? "计划模式：先讨论方案…" : "输入消息…",
                      text: $input, axis: .vertical)
                .focused($inputFocused)
                .lineLimit(1...6)
                .padding(.horizontal, 14)
                .padding(.vertical, 9)
                // 输入框质感：白 6% 玻璃底 + 圆角 16；聚焦时品牌色 2px 描边
                .background(DesignTokens.inputFieldFill)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(
                    RoundedRectangle(cornerRadius: 16)
                        .strokeBorder(inputFocused ? DesignTokens.brandAccent : DesignTokens.glassStroke,
                                      lineWidth: inputFocused ? 2 : 1)
                )
                .animation(.easeInOut(duration: 0.15), value: inputFocused)

            if vm.busy {
                // 停止：busy 时显示，调 POST /sessions/{id}:abort（冒号后缀语法，服务端实测返回 {"aborted":true}）
                Button(action: vm.abort) {
                    if vm.aborting {
                        ProgressView().scaleEffect(0.8)
                    } else {
                        Image(systemName: "stop.circle.fill")
                            .font(.title2)
                            .foregroundColor(Theme.error)
                    }
                }
                .disabled(vm.aborting)

                Button("实时注入", action: steerCurrent)
                    .font(.caption)
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .tint(Theme.primary)
                    .disabled(input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                              && vm.pendingImage == nil)
            }

            Button(action: sendCurrent) {
                Image(systemName: "arrow.up.circle.fill")
                    .font(.title2)
                    .foregroundStyle(Theme.userBubbleGradient)
            }
            // 有文字或待发图即可发送（纯图也允许）
            .disabled(input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                      && vm.pendingImage == nil)
            }
            .padding(.horizontal)
            .padding(.vertical, 8)
        }
        .background(.bar)
    }

    // MARK: - / 命令补全

    /// 可补全的 / 命令（与 ChatViewModel.handleSlash 拦截的命令保持一致）
    private static let slashCommands: [(cmd: String, desc: String)] = [
        ("/compact", "压缩当前会话历史"),
        ("/archive", "归档会话"),
        ("/fork", "分叉当前会话"),
        ("/rename", "重命名会话"),
        ("/abort", "中止本轮执行"),
        ("/stop", "同 /abort"),
        ("/new", "新建会话"),
        ("/help", "命令帮助"),
    ]

    /// 补全候选：输入以 / 开头、不含空格时按前缀（忽略大小写）过滤；无匹配/含空格/非 / 开头时不显示
    private var slashCompletions: [(cmd: String, desc: String)] {
        guard input.hasPrefix("/"), !input.contains(" ") else { return [] }
        let prefix = input.lowercased()
        return Self.slashCommands.filter { $0.cmd.hasPrefix(prefix) }
    }

    /// 补全面板：输入框上方的候选列表，点选填入 "/cmd "（尾随空格，便于继续输入参数）
    private var slashCompletionPanel: some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(slashCompletions, id: \.cmd) { item in
                Button {
                    input = item.cmd + " "
                } label: {
                    HStack(spacing: 8) {
                        Text(item.cmd)
                            .font(.system(.subheadline, design: .monospaced))
                            .foregroundColor(Theme.primary)
                        Text(item.desc)
                            .font(.caption)
                            .foregroundColor(DesignTokens.textSecondary)
                        Spacer()
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }
        }
        .background(DesignTokens.glassFill)
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .strokeBorder(DesignTokens.glassStroke, lineWidth: 1)
        )
        .clipShape(RoundedRectangle(cornerRadius: 12))
        .shadow(color: .black.opacity(0.15), radius: 8, y: 3)
        .padding(.horizontal)
        .padding(.top, 8)
    }

    // MARK: - 动作

    private func sendCurrent() {
        let text = input
        input = ""
        if speech.isRecording { speech.stop() }
        // 自己发消息视为回到底部的明确意图（随后 count onChange 会跟随滚动）
        isAtBottom = true
        vm.send(text)
    }

    private func steerCurrent() {
        let text = input
        input = ""
        if speech.isRecording { speech.stop() }
        isAtBottom = true
        vm.steer(text)
    }

    /// PhotosPicker 选中后：取 Data（HEIC 等统一转 JPEG，保证服务端与预览兼容）→ 上传
    private func loadAndAttachPhoto(_ item: PhotosPickerItem) {
        Task {
            do {
                guard let raw = try await item.loadTransferable(type: Data.self) else {
                    vm.toast = "无法读取所选图片"
                    return
                }
                if let ui = UIImage(data: raw),
                   let jpeg = ui.jpegData(compressionQuality: 0.85) {
                    vm.attachImage(data: jpeg, fileName: "photo.jpg", mimeType: "image/jpeg")
                } else {
                    vm.toast = "无法识别该图片"
                }
            } catch {
                vm.toast = "读取图片失败：\(error.localizedDescription)"
            }
        }
    }

    private func toggleVoice() {
        if speech.isRecording { speech.stop(); return }
        Task {
            let ok = await speech.requestPermissions()
            if ok {
                speech.start()
            } else {
                showSpeechDeniedAlert = true
            }
        }
    }
}

// MARK: - 气泡

/// 「选择文本」sheet 的 item（.sheet(item:) 需要 Identifiable）
struct SelectableTextItem: Identifiable {
    let id = UUID()
    let text: String
}

struct MessageBubble: View {
    let message: ChatMessage
    /// 附件图片拉取用的服务器与 token（GET /api/v1/files/{id} 需 Authorization）
    var imageServer: String = ""
    var imageToken: String = ""
    /// user 气泡长按「从这里分叉」回调（fork 全量克隆 + 新会话 undo 分叉点之后的消息）
    var onForkFrom: ((ChatMessage) -> Void)? = nil
    /// 排队用户气泡长按「立即注入当前轮」回调
    var onSteerQueued: ((ChatMessage) -> Void)? = nil

    /// 「选择文本」sheet 内容：非 nil 时弹出可选中复制的原文视图
    @State private var selectionText: SelectableTextItem?

    private var isUser: Bool { message.role == "user" }
    private var isTool: Bool { message.role == "tool" }

    var body: some View {
        if isTool {
            // 工具活动条目：左对齐小字灰条，running 转圈 / done 标 ✓
            HStack(spacing: 6) {
                if message.toolDone {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundColor(.green)
                } else {
                    ProgressView().scaleEffect(0.6)
                }
                Text("🔧 \(message.text)")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                    .lineLimit(2)
                Spacer(minLength: 32)
            }
            .padding(.leading, 8)
        } else {
            HStack(alignment: .top) {
                if isUser { Spacer(minLength: 48) }
                bubble
                if !isUser { Spacer(minLength: 32) }
            }
        }
    }

    private var bubble: some View {
        Group {
            if isUser {
                VStack(alignment: .trailing, spacing: 4) {
                    // 附件图片（本地回显与历史都可能有；带 Authorization 拉取，见 AuthedImage）
                    if let fid = message.imageFileId {
                        AuthedImage(server: imageServer, token: imageToken, fileId: fid)
                    }
                    if !message.text.isEmpty {
                        Text(message.text)
                            .font(.system(size: 17.5))
                            .lineSpacing(2)
                            .foregroundColor(.white)
                            .padding(.horizontal, 16)
                            .padding(.vertical, 12)
                            .background(Theme.userBubbleGradient)
                            .clipShape(RoundedRectangle(cornerRadius: 16))
                            .shadow(color: .black.opacity(0.2), radius: 10, y: 3)
                    }
                    if message.deliveryFailed {
                        // 服务端已丢弃（上游 #3127 兜底）：红色警示，不再显示"排队中"
                        Text("未送达（服务端已丢弃）")
                            .font(.caption2)
                            .foregroundColor(Theme.error)
                    } else if message.isExecuting {
                        // 与服务端 data.active 匹配：当前正在执行，不是排队
                        HStack(spacing: 4) {
                            ProgressView().scaleEffect(0.6)
                            Text("执行中")
                                .font(.caption2)
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                    } else if message.isQueued {
                        HStack(spacing: 4) {
                            ProgressView().scaleEffect(0.6)
                            Text("排队中")
                                .font(.caption2)
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                    }
                }
            } else if message.isError {
                Text(message.text)
                    .foregroundColor(.white)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 12)
                    .background(Theme.error)
                    .clipShape(RoundedRectangle(cornerRadius: 16))
            } else {
                VStack(alignment: .leading, spacing: 4) {
                    // 附件图片（assistant 消息也可能带 image 块）
                    if let fid = message.imageFileId {
                        AuthedImage(server: imageServer, token: imageToken, fileId: fid)
                    }
                    if !message.text.isEmpty {
                        Markdown(message.text)
                    }
                    if message.isStreaming {
                        HStack(spacing: 4) {
                            ProgressView().scaleEffect(0.6)
                            Text("输出中…")
                                .font(.caption2)
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
                // 助手气泡：玻璃卡片语言（白 10% 底 + 白 18% 描边）+ 柔和 elevation
                .background(DesignTokens.glassFill)
                .overlay(
                    RoundedRectangle(cornerRadius: 16)
                        .strokeBorder(DesignTokens.glassStroke, lineWidth: 1)
                )
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .shadow(color: .black.opacity(0.2), radius: 10, y: 3)
            }
        }
        .contextMenu {
            Button {
                UIPasteboard.general.string = message.text
            } label: {
                Label("复制", systemImage: "doc.on.doc")
            }
            // 气泡自身不加 .textSelection（与长按菜单/滚动手势冲突），改为弹 sheet 局部选择
            Button {
                selectionText = SelectableTextItem(text: message.text)
            } label: {
                Label("选择文本", systemImage: "selection.pin.in.out")
            }
            if isUser, message.isQueued, let onSteerQueued = onSteerQueued {
                Button {
                    onSteerQueued(message)
                } label: {
                    Label("立即注入当前轮", systemImage: "bolt.fill")
                }
            }
            // 仅 user 气泡可分叉：fork 全量克隆后在新会话 undo 该消息之后的 n 条 user 消息
            if isUser, let onForkFrom = onForkFrom {
                Button {
                    onForkFrom(message)
                } label: {
                    Label("从这里分叉", systemImage: "arrow.triangle.branch")
                }
            }
        }
        .sheet(item: $selectionText) { item in
            NavigationStack {
                ScrollView {
                    // 展示原始 markdown 源码，系统选择器长按圈选局部复制
                    Text(item.text)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding()
                }
                .navigationTitle("选择文本")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .navigationBarTrailing) {
                        Button("关闭") { selectionText = nil }
                    }
                }
            }
        }
    }
}

// MARK: - 审批卡片

/// 审批卡片：tool_name · action + summary，批准/拒绝（POST /sessions/{id}/approvals/{approval_id}）；
/// 方案审批（ExitPlanMode / kind=plan_review）额外提供「查看方案」按钮，弹 sheet 看完整方案再批
struct ApprovalCard: View {
    let item: ApprovalItem
    let submitting: Bool
    let onApprove: () -> Void
    let onReject: () -> Void
    /// 方案审批专用：非 nil 时显示「查看方案」按钮
    var onShowPlan: (() -> Void)? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: "hand.raised.fill")
                    .foregroundColor(.orange)
                Text("需要审批：\(item.toolName)" + (item.action.isEmpty ? "" : " · \(item.action)"))
                    .font(.subheadline).bold()
            }
            if !item.summary.isEmpty {
                Text(item.summary)
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                    .lineLimit(3)
            }
            HStack(spacing: 10) {
                if let onShowPlan = onShowPlan {
                    Button("查看方案") { onShowPlan() }
                        .buttonStyle(.bordered)
                        .tint(Theme.primary)
                }
                Button("批准") { onApprove() }
                    .buttonStyle(.borderedProminent)
                    .tint(.green)
                Button("拒绝") { onReject() }
                    .buttonStyle(.bordered)
                    .tint(.red)
                Spacer()
            }
            .disabled(submitting)
        }
        .padding(14)
        .background(Color.orange.opacity(0.10))
        .clipShape(RoundedRectangle(cornerRadius: 16))
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.orange.opacity(0.45), lineWidth: 1))
        .shadow(color: .black.opacity(0.2), radius: 12, y: 4)
    }
}

// MARK: - 方案审批 sheet

/// 方案审批（ExitPlanMode / kind=plan_review）：Markdown 渲染完整方案，
/// 选项非空时单选（批准随 selected_label 上报），驳回可填附言（随 feedback 上报）
struct PlanReviewSheet: View {
    let item: ApprovalItem
    let submitting: Bool
    /// 批准回调，参数为选中选项的 label（未选/无选项为 nil）
    let onApprove: (String?) -> Void
    /// 驳回回调，参数为附言（空为 nil）
    let onReject: (String?) -> Void

    /// 已选选项 id（radio 单选，再点取消）
    @State private var selectedOptionId: String?
    @State private var feedback = ""
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if !item.plan.isEmpty {
                            Markdown(item.plan)
                        } else if !item.summary.isEmpty {
                            Text(item.summary)
                                .font(.subheadline)
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                        if !item.options.isEmpty {
                            Divider()
                            ForEach(item.options) { opt in
                                Button {
                                    selectedOptionId = (selectedOptionId == opt.id) ? nil : opt.id
                                } label: {
                                    HStack(alignment: .top, spacing: 8) {
                                        Image(systemName: selectedOptionId == opt.id
                                              ? "checkmark.circle.fill" : "circle")
                                            .foregroundColor(Theme.primary)
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(opt.label).font(.subheadline)
                                            if !opt.description.isEmpty {
                                                Text(opt.description)
                                                    .font(.caption)
                                                    .foregroundColor(DesignTokens.textSecondary)
                                            }
                                        }
                                    }
                                }
                                .buttonStyle(.plain)
                                .foregroundColor(.primary)
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding()
                }
                Divider()
                VStack(spacing: 10) {
                    TextField("驳回附言（可选）", text: $feedback)
                        .textFieldStyle(.roundedBorder)
                        .font(.subheadline)
                    HStack(spacing: 10) {
                        Button("批准") {
                            let label = item.options.first(where: { $0.id == selectedOptionId })?.label
                            onApprove(label)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(.green)
                        Button("驳回") {
                            let text = feedback.trimmingCharacters(in: .whitespacesAndNewlines)
                            onReject(text.isEmpty ? nil : text)
                        }
                        .buttonStyle(.bordered)
                        .tint(.red)
                        Spacer()
                    }
                    .disabled(submitting)
                }
                .padding()
            }
            .navigationTitle("方案审批")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button("关闭") { dismiss() }
                }
            }
        }
    }
}

// MARK: - 问答卡片

/// 问答卡片：逐题单选（kind=single）；allow_other 时提供"其他"文本框（kind=other）。
/// 提交 body：{"answers":{"<问题id>":{"kind":"single","option_id":"..."} / {"kind":"other","text":"..."}}
struct QuestionCard: View {
    let item: QuestionItem
    let submitting: Bool
    let onSubmit: ([String: Any]) -> Void
    let onSkip: () -> Void

    /// 问题 id -> 已选选项 id
    @State private var selected: [String: String] = [:]
    /// 问题 id -> "其他"文本
    @State private var otherText: [String: String] = [:]

    /// 全部题目已答（选了选项或填了其他文本）才可提交
    private var allAnswered: Bool {
        item.questions.allSatisfy { q in
            selected[q.id] != nil
                || !(otherText[q.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // 题目/选项区限高可滚动：内容多时底部按钮始终可达
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
            ForEach(item.questions) { q in
                VStack(alignment: .leading, spacing: 6) {
                    if !q.header.isEmpty {
                        Text(q.header)
                            .font(.caption)
                            .foregroundColor(DesignTokens.textSecondary)
                    }
                    Text(q.question)
                        .font(.subheadline).bold()
                    ForEach(q.options) { opt in
                        Button {
                            if selected[q.id] == opt.id {
                                selected[q.id] = nil
                            } else {
                                selected[q.id] = opt.id
                                otherText[q.id] = "" // 选了选项就清空其他文本
                            }
                        } label: {
                            HStack(alignment: .top, spacing: 8) {
                                Image(systemName: selected[q.id] == opt.id
                                      ? "checkmark.circle.fill" : "circle")
                                    .foregroundColor(Theme.primary)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(opt.label).font(.subheadline)
                                    if !opt.description.isEmpty {
                                        Text(opt.description)
                                            .font(.caption)
                                            .foregroundColor(DesignTokens.textSecondary)
                                    }
                                }
                            }
                        }
                        .buttonStyle(.plain)
                        .foregroundColor(.primary)
                    }
                    if q.allowOther {
                        TextField("其他…（填写后以文本回答）", text: Binding(
                            get: { otherText[q.id] ?? "" },
                            set: {
                                otherText[q.id] = $0
                                if !$0.isEmpty { selected[q.id] = nil } // 填了其他文本就清选项
                            }))
                        .textFieldStyle(.roundedBorder)
                        .font(.subheadline)
                    }
                }
            }
                }
            }
            .frame(maxHeight: 320)
            HStack(spacing: 10) {
                Button("提交") { submit() }
                    .buttonStyle(.borderedProminent)
                    .disabled(!allAnswered || submitting)
                Button("跳过") { onSkip() }
                    .buttonStyle(.bordered)
                    .disabled(submitting)
                Spacer()
            }
        }
        .padding(14)
        .background(Theme.primary.opacity(0.10))
        .clipShape(RoundedRectangle(cornerRadius: 16))
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Theme.primary.opacity(0.35), lineWidth: 1))
        .shadow(color: .black.opacity(0.2), radius: 12, y: 4)
    }

    private func submit() {
        var answers: [String: Any] = [:]
        for q in item.questions {
            let other = (otherText[q.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !other.isEmpty {
                answers[q.id] = ["kind": "other", "text": other]
            } else if let optId = selected[q.id] {
                answers[q.id] = ["kind": "single", "option_id": optId]
            }
        }
        onSubmit(answers)
    }
}
