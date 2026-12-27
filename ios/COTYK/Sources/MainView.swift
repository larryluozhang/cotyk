import SwiftUI

extension Notification.Name {
    /// 会话内输入 /new：ChatView dismiss 回列表，MainView 监听此通知新建会话
    static let kimiNewSessionRequest = Notification.Name("kimiNewSessionRequest")
    /// 会话内 /rename 成功：MainView 监听此通知静默刷新会话列表标题
    static let kimiSessionRenamed = Notification.Name("kimiSessionRenamed")
}

private struct HostSessionItem: Identifiable {
    let profile: HostProfile
    var session: SessionItem
    let workspaceName: String?

    var id: String { "\(profile.id):\(session.id)" }
}

/// 已归档入口对话框条目：主机 + 会话 + 是否已删除（deleted=true 来自 deleted_only 列表，仅桥主机）
private struct ArchivedEntry: Identifiable {
    let profile: HostProfile
    let session: SessionItem
    let deleted: Bool

    var id: String { "\(profile.id):\(deleted ? "deleted" : "archived"):\(session.id)" }
}

private enum SessionStatusFilter: String, CaseIterable, Identifiable {
    case all
    case pending
    case running
    case idle

    var id: String { rawValue }

    var title: String {
        switch self {
        case .all: return "全部"
        case .pending: return "等待处理"
        case .running: return "运行中"
        case .idle: return "空闲"
        }
    }
}

/// 调度工作区特殊 id：各主机同名工作区的会话汇总为跨主机虚拟入口「🤖 调度任务」
private let agentDispatchWorkspaceId = "__agent_dispatch__"
private let agentDispatchWorkspaceName = "🤖 调度任务"

/// 工作区筛选条件：主机档案 id + 工作区 id，跨主机唯一标识一个工作区；
/// 调度虚拟区 profileId 为空串，匹配任意主机上的调度工作区会话
private struct WorkspaceFilter: Equatable {
    let profileId: String
    let workspaceId: String

    static let dispatch = WorkspaceFilter(profileId: "", workspaceId: agentDispatchWorkspaceId)

    var isDispatch: Bool { workspaceId == agentDispatchWorkspaceId && profileId.isEmpty }
}

/// 主界面：全部主机的会话列表 + 状态/主机/工作区筛选 + 跨主机搜索 + 新建会话（显式目标）。
struct MainView: View {
    @EnvironmentObject private var store: ProfileStore

    @State private var sessionsByProfile: [String: [SessionItem]] = [:]
    @State private var workspacesByProfile: [String: [WorkspaceItem]] = [:]
    @State private var sessions: [HostSessionItem] = []
    /// 列表筛选：选中的工作区（跨主机），只影响列表展示，不影响新建目标
    @State private var workspaceFilter: WorkspaceFilter?
    /// 显式的新建会话目标：nil 表示从未手动选择过，回退默认目标
    @State private var newTargetHostId: String?
    @State private var newTargetWorkspaceId: String?
    @State private var showTargetPicker = false
    @State private var loading = false
    @State private var errorMessage: String?
    @State private var creating = false
    @State private var searchText = ""
    @State private var searchResults: [HostSessionItem] = []
    @State private var searching = false
    @State private var searchTask: Task<Void, Never>?
    @State private var statusFilter: SessionStatusFilter = .all
    @State private var selectedHostId: String?
    @State private var loadGeneration = 0
    /// 程序导航目标（全局横幅点击 / 通知点击）：非 nil 时推入对应会话的 ChatView
    @State private var pushedSession: HostSessionItem?
    /// 各主机后端类型（GET /meta 的 server 字段，"kimi"/"claude"/"codex" 桥），拉取失败按 "kimi" 兜底
    @State private var serverTypeByProfile: [String: String] = [:]
    /// 长按删除的待确认会话（非 nil 时弹删除确认）
    @State private var sessionPendingDelete: HostSessionItem?
    /// 已归档入口：对话框状态与聚合条目
    @State private var showArchiveBrowser = false
    @State private var showInbox = false
    @State private var showPlans = false
    @State private var showIdeas = false
    @State private var showSettings = false
    @State private var archiveEntries: [ArchivedEntry] = []
    @State private var archiveLoading = false
    @State private var archiveError: String?

    private struct ProfileLoadResult {
        let profile: HostProfile
        let sessions: [SessionItem]?
        let workspaces: [WorkspaceItem]?
        let errorMessage: String?
        let isAuthError: Bool
        let serverType: String
    }

    /// 全部主机的全部普通工作区（主机档案顺序，排除调度工作区），供工作区筛选与新建目标选择
    private var allWorkspaceOptions: [(profile: HostProfile, workspace: WorkspaceItem)] {
        store.profiles.flatMap { profile in
            (workspacesByProfile[profile.id] ?? []).filter { $0.id != agentDispatchWorkspaceId }
                .map { (profile, $0) }
        }
    }

    /// 当前主机范围内（全部或指定主机）是否存在调度工作区会话来源
    private var hasDispatchWorkspace: Bool {
        let profiles: [HostProfile]
        if let hostId = selectedHostId {
            profiles = store.profiles.filter { $0.id == hostId }
        } else {
            profiles = store.profiles
        }
        return profiles.contains { profile in
            workspacesByProfile[profile.id]?.contains(where: { $0.id == agentDispatchWorkspaceId }) == true
        }
    }

    /// 新建会话的实际落点：显式选过就用；否则当前主机 + 上次用的工作区，
    /// 再否则 mobile 默认工作区（/tmp/kimi-workspace），再否则第一个
    private var resolvedNewTarget: (profile: HostProfile, workspace: WorkspaceItem)? {
        guard let profile = store.profiles.first(where: { $0.id == newTargetHostId }) ?? store.activeProfile
        else { return nil }
        let list = (workspacesByProfile[profile.id] ?? []).filter { $0.id != agentDispatchWorkspaceId }
        if let wid = newTargetWorkspaceId, let w = list.first(where: { $0.id == wid }) {
            return (profile, w)
        }
        if let lastId = store.lastWorkspaceId, let w = list.first(where: { $0.id == lastId }) {
            return (profile, w)
        }
        if let w = list.first(where: { $0.root == Constants.defaultWorkspaceRoot }) {
            return (profile, w)
        }
        guard let w = list.first else { return nil }
        return (profile, w)
    }

    private var newTargetLabel: String {
        guard let target = resolvedNewTarget else { return "新建到：未选择工作区" }
        return "新建到：\(target.profile.name) / \(target.workspace.name)"
    }

    private func isCurrentNewTarget(_ profileId: String, _ workspaceId: String) -> Bool {
        if let target = resolvedNewTarget {
            return target.profile.id == profileId && target.workspace.id == workspaceId
        }
        return false
    }

    private var filteredSessions: [HostSessionItem] {
        let source = isSearchActive ? searchResults : sessions
        return source.filter { item in
            guard selectedHostId == nil || item.profile.id == selectedHostId else { return false }
            // 默认隔离：未选工作区时不显示调度会话；选中调度虚拟区时只显示调度会话（跨主机）
            if let filter = workspaceFilter {
                if filter.isDispatch {
                    if item.session.workspaceId != agentDispatchWorkspaceId { return false }
                } else if !(item.profile.id == filter.profileId && item.session.workspaceId == filter.workspaceId) {
                    return false
                }
            } else if item.session.workspaceId == agentDispatchWorkspaceId {
                return false
            }
            switch statusFilter {
            case .all: return true
            case .pending: return item.session.hasPending
            case .running: return !item.session.hasPending && item.session.busy
            case .idle: return !item.session.hasPending && !item.session.busy
            }
        }
    }

    private var isSearchActive: Bool {
        !searchText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var visibleSessions: [HostSessionItem] { filteredSessions }

    private var hasSecondaryFilters: Bool {
        selectedHostId != nil || workspaceFilter != nil
    }

    /// 全局横幅统计全部主机，不受当前列表筛选条件影响
    private var pendingSessions: [HostSessionItem] {
        sessions.filter { $0.session.hasPending }
    }

    /// 全局横幅文案：两种都有写"待审批/待回答"，只有一种写对应文案
    private var pendingBannerText: String {
        let approvals = pendingSessions.filter { $0.session.pendingInteraction == "approval" }.count
        let questions = pendingSessions.count - approvals
        if approvals > 0 && questions > 0 {
            return "\(pendingSessions.count) 个会话待审批/待回答"
        }
        return approvals > 0 ? "\(approvals) 个会话待审批" : "\(questions) 个会话待回答"
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    TextField(store.searchContent ? "搜索全部主机（标题+内容）" : "搜索会话标题（开启下方可搜内容）", text: $searchText)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .submitLabel(.search)
                    // 搜索范围开关：默认仅标题；开启后标题+消息内容一起搜（切换即重搜，见 onChange）
                    Button {
                        store.searchContent.toggle()
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: store.searchContent ? "checkmark.circle.fill" : "circle")
                                .foregroundColor(store.searchContent ? Theme.primary : DesignTokens.textSecondary)
                            Text("同时搜索消息内容")
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                        .font(.caption)
                    }
                    .buttonStyle(.plain)
                    if searching {
                        HStack(spacing: 8) {
                            ProgressView()
                                .scaleEffect(0.8)
                            Text("搜索中…")
                                .font(.caption)
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                    }
                    statusFilters
                    secondaryFilters
                    archiveEntryLink
                }
                if let err = errorMessage {
                    Section {
                        Text(err)
                            .foregroundColor(Theme.error)
                            .font(.callout)
                    }
                }
                // 全局待审批/待回答横幅：仅由全主机列表数据驱动，0 个时整块不渲染
                if !isSearchActive && !pendingSessions.isEmpty {
                    Section {
                        Button(action: openMostRecentPending) {
                            HStack {
                                Text("🔔 \(pendingBannerText)")
                                    .foregroundColor(.orange)
                                Spacer()
                                Image(systemName: "chevron.right")
                                    .font(.caption)
                                    .foregroundColor(DesignTokens.textTertiary)
                            }
                        }
                    }
                }
                Section {
                    ForEach(visibleSessions) { item in
                        Button {
                            openSession(item)
                        } label: {
                            sessionRow(item)
                        }
                        .buttonStyle(.plain)
                        .contextMenu {
                            Button {
                                archiveSession(item)
                            } label: {
                                Label("归档", systemImage: "archivebox")
                            }
                            // 删除仅桥主机支持（官方 kimi 服务端无 delete/restore 端点）
                            if serverType(for: item.profile) != "kimi" {
                                Button(role: .destructive) {
                                    sessionPendingDelete = item
                                } label: {
                                    Label("删除", systemImage: "trash")
                                }
                            }
                        }
                    }
                } header: {
                    Text(isSearchActive ? "共 \(visibleSessions.count) 个结果" : "共 \(visibleSessions.count) 个会话")
                }
            }
            .listStyle(.insetGrouped)
            // 侧栏分区（三层表面·第二层）：#071022 玻璃底 + 白 10% 磨砂 + 右侧 1px 白 16% 描边，
            // 与内容区边界一眼可辨；分组间距加大（28pt）
            .listSectionSpacing(.custom(28))
            .scrollContentBackground(.hidden)
            .background(
                ZStack {
                    DesignTokens.sidebarBackground
                    DesignTokens.sidebarFrostTint
                }
                .ignoresSafeArea()
            )
            .overlay(alignment: .trailing) {
                Rectangle()
                    .fill(DesignTokens.sidebarEdgeStroke)
                    .frame(width: 1)
                    .ignoresSafeArea()
            }
            .refreshable { await loadAll() }
            .navigationTitle("COTYK")
            .toolbar {
                ToolbarItem(placement: .navigationBarLeading) {
                    HStack(spacing: 8) {
                        brandLogoBadge
                        newTargetButton
                    }
                }
                ToolbarItem(placement: .navigationBarTrailing) {
                    HStack(spacing: 16) {
                        Button(action: createSession) {
                            if creating {
                                ProgressView()
                            } else {
                                Image(systemName: "square.and.pencil")
                            }
                        }
                        .disabled(creating || resolvedNewTarget == nil)
                        // 顶栏溢出菜单：账本三入口 + 已归档 + 设置（对齐 Android/桌面顶栏溢出）
                        Menu {
                            Button { showInbox = true } label: { Label("待处理", systemImage: "tray.full") }
                            Button { showPlans = true } label: { Label("计划区", systemImage: "list.bullet.rectangle") }
                            Button { showIdeas = true } label: { Label("创意箱", systemImage: "lightbulb") }
                            Divider()
                            Button { showArchiveBrowser = true } label: { Label("已归档", systemImage: "archivebox") }
                            Button { showSettings = true } label: { Label("设置", systemImage: "gearshape") }
                        } label: {
                            Image(systemName: "ellipsis.circle")
                        }
                    }
                }
            }
            .overlay {
                if loading && sessions.isEmpty && !isSearchActive {
                    ProgressView("加载中…")
                } else if !loading && !searching && visibleSessions.isEmpty && errorMessage == nil {
                    VStack(spacing: 12) {
                        Image(systemName: isSearchActive ? "magnifyingglass" : "bubble.left.and.bubble.right")
                            .font(.system(size: 44))
                            .foregroundColor(DesignTokens.textTertiary)
                        Text(emptyStateTitle)
                            .font(.system(size: 18, weight: .semibold))
                            .foregroundColor(DesignTokens.textPrimary)
                        if !isSearchActive && statusFilter == .all && !hasSecondaryFilters {
                            Text("点右上角 ✎ 新建会话")
                                .font(.subheadline)
                                .foregroundColor(DesignTokens.textSecondary)
                        }
                    }
                }
            }
            // 程序导航与列表行共用同一 ChatView 目的地；打开前已切换到该会话所属主机
            .navigationDestination(item: $pushedSession) { item in
                ChatView(store: store, sessionId: item.session.id, sessionTitle: item.session.title)
            }
            // 新建会话目标选择：先选主机，再选该主机的工作区
            .sheet(isPresented: $showTargetPicker) {
                targetPickerSheet
            }
            // 长按删除（仅桥主机）：二次确认，删除后可在「已归档」入口恢复
            .alert(item: $sessionPendingDelete) { item in
                Alert(
                    title: Text("删除会话"),
                    message: Text("确定删除「\(item.session.title)」吗？删除后将不再出现在会话列表，但可在「已归档」入口的已删除列表中恢复。"),
                    primaryButton: .destructive(Text("删除")) { deleteSession(item) },
                    secondaryButton: .cancel(Text("取消"))
                )
            }
            // 已归档入口：聚合已归档（全部主机）与已删除（仅桥主机）列表，桥主机会话可恢复
            .sheet(isPresented: $showArchiveBrowser) {
                archiveBrowserSheet
            }
            // 账本三入口：待处理收件箱 / 计划区 / 创意箱（task-ledger，无鉴权内网端点）
            .sheet(isPresented: $showInbox) {
                NavigationStack { InboxView() }.environmentObject(store)
            }
            .sheet(isPresented: $showPlans) {
                NavigationStack { PlansView() }.environmentObject(store)
            }
            .sheet(isPresented: $showIdeas) {
                NavigationStack { IdeasView() }.environmentObject(store)
            }
            .sheet(isPresented: $showSettings) {
                NavigationStack { SettingsView() }.environmentObject(store)
            }
        }
        .task {
            await loadAll()
            // busy 徽标仅靠进入/手动刷新会变陈旧：按设置档位静默刷新会话列表
            // （默认 60s；0=关闭，仍每 60s 醒来复查设置，改动无需重启生效），
            // 视图消失时 .task 自动取消，循环随之停止
            while !Task.isCancelled {
                let sec = store.refreshIntervalSec
                try? await Task.sleep(nanoseconds: UInt64(sec > 0 ? sec : 60) * 1_000_000_000)
                guard !Task.isCancelled else { break }
                if sec > 0 { await refreshSessions() }
            }
        }
        .onChange(of: searchText) { _, query in
            updateSearch(query)
        }
        // 搜索范围切换：有关键词时按新模式立即重搜
        .onChange(of: store.searchContent) { _, _ in
            updateSearch(searchText)
        }
        // 会话内输入 /new：ChatView 发通知并 dismiss 回列表，这里新建会话
        .onReceive(NotificationCenter.default.publisher(for: .kimiNewSessionRequest)) { _ in
            createSession()
        }
        // 会话内 /rename 成功：静默刷新列表标题
        .onReceive(NotificationCenter.default.publisher(for: .kimiSessionRenamed)) { _ in
            Task { await refreshSessions() }
        }
        // 点击系统通知（待审批/待回答）：按通知携带的主机进入对应会话并刷新列表
        .onReceive(NotificationCenter.default.publisher(for: .kimiOpenSession)) { note in
            openSessionFromNotification(note)
        }
    }

    private var emptyStateTitle: String {
        if isSearchActive { return "未找到相关对话" }
        if statusFilter != .all || hasSecondaryFilters { return "没有符合筛选条件的会话" }
        return "暂无会话"
    }

    // MARK: - 筛选与列表行

    private var statusFilters: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 10) {
                ForEach(SessionStatusFilter.allCases) { filter in
                    Button {
                        statusFilter = filter
                    } label: {
                        Text(filter.title)
                            .font(.caption.weight(statusFilter == filter ? .semibold : .regular))
                            .foregroundColor(statusFilter == filter ? .white : DesignTokens.textSecondary)
                            .padding(.horizontal, 14)
                            .padding(.vertical, 8)
                            .background {
                                if statusFilter == filter {
                                    // 选中态：纯色品牌点缀（渐变仅保留给主按钮/左条/调度描边/Logo 徽标）
                                    Capsule().fill(DesignTokens.brandAccent)
                                } else {
                                    Capsule().fill(DesignTokens.glassFill)
                                }
                            }
                            .overlay(Capsule().strokeBorder(DesignTokens.glassStroke, lineWidth: 1))
                            .clipShape(Capsule())
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    @ViewBuilder
    private var secondaryFilters: some View {
        if store.profiles.count > 1 || !allWorkspaceOptions.isEmpty {
            HStack(spacing: 12) {
                if store.profiles.count > 1 {
                    Menu {
                        Button("全部主机") { selectedHostId = nil }
                        ForEach(store.profiles) { profile in
                            Button(profile.name) {
                                selectedHostId = profile.id
                                // 级联：原工作区筛选若属于别的主机（会产生"主机A+工作区B"空结果冲突）则重置
                                if workspaceFilter != nil && workspaceFilter?.profileId != profile.id {
                                    workspaceFilter = nil
                                }
                            }
                        }
                    } label: {
                        filterMenuLabel(
                            icon: "server.rack",
                            title: store.profiles.first(where: { $0.id == selectedHostId })?.name ?? "全部主机")
                    }
                }
                if !allWorkspaceOptions.isEmpty {
                    Menu {
                        Button("全部工作区") { workspaceFilter = nil }
                        // 调度虚拟区固定第一位：跨主机汇总，不带主机前缀
                        if hasDispatchWorkspace {
                            Button(agentDispatchWorkspaceName) {
                                workspaceFilter = .dispatch
                            }
                        }
                        ForEach(Array(workspaceOptions.enumerated()), id: \.offset) { _, option in
                            Button(selectedHostId == nil ? "\(option.profile.name) / \(option.workspace.name)" : option.workspace.name) {
                                workspaceFilter = WorkspaceFilter(profileId: option.profile.id,
                                                                  workspaceId: option.workspace.id)
                            }
                        }
                    } label: {
                        filterMenuLabel(
                            icon: "folder",
                            title: workspaceFilterTitle,
                            // 调度常驻区：选中调度虚拟区时玻璃卡片+品牌渐变描边
                            highlighted: workspaceFilter?.isDispatch == true)
                    }
                }
                Spacer()
            }
        }
    }

    /// 工作区筛选选项：级联主机选择——指定主机时只列该主机工作区，全部主机时跨主机列（带主机前缀）
    private var workspaceOptions: [(profile: HostProfile, workspace: WorkspaceItem)] {
        guard let hostId = selectedHostId else { return allWorkspaceOptions }
        return allWorkspaceOptions.filter { $0.profile.id == hostId }
    }

    private var workspaceFilterTitle: String {
        guard let filter = workspaceFilter else { return "全部工作区" }
        if filter.isDispatch { return agentDispatchWorkspaceName }
        guard let option = allWorkspaceOptions.first(where: {
                  $0.profile.id == filter.profileId && $0.workspace.id == filter.workspaceId
              })
        else { return "全部工作区" }
        return "\(option.profile.name) / \(option.workspace.name)"
    }

    private func filterMenuLabel(icon: String, title: String, highlighted: Bool = false) -> some View {
        HStack(spacing: 4) {
            Image(systemName: icon)
            Text(title)
                .lineLimit(1)
            Image(systemName: "chevron.down")
                .font(.caption2)
        }
        .font(.caption)
        .foregroundColor(highlighted ? DesignTokens.textPrimary : DesignTokens.textSecondary)
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        // 调度虚拟区选中：玻璃卡片 + 品牌渐变描边高亮；普通筛选保持原样不加底
        .modifier(FilterChrome(highlighted: highlighted))
    }

    /// 筛选菜单外观：高亮时玻璃卡片+渐变描边，普通时无底（维持原布局）
    private struct FilterChrome: ViewModifier {
        let highlighted: Bool

        func body(content: Content) -> some View {
            if highlighted {
                content.cotykGradientStroke(cornerRadius: 12)
            } else {
                content
            }
        }
    }

    /// 「已归档」入口：点开 sheet 查看各主机的已归档/已删除会话并可恢复（恢复仅桥主机）
    private var archiveEntryLink: some View {
        Button {
            showArchiveBrowser = true
        } label: {
            HStack {
                Image(systemName: "archivebox")
                Text("已归档")
                Spacer()
                Image(systemName: "chevron.right")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textTertiary)
            }
            .font(.caption)
            .foregroundColor(DesignTokens.textSecondary)
        }
        .buttonStyle(.plain)
    }

    /// 已归档 sheet：已归档（全部主机）与已删除（仅桥主机）两个区块，桥主机条目带「恢复」按钮
    private var archiveBrowserSheet: some View {
        NavigationStack {
            List {
                if archiveLoading {
                    HStack(spacing: 8) {
                        ProgressView()
                            .scaleEffect(0.8)
                        Text("加载中…")
                            .font(.caption)
                            .foregroundColor(DesignTokens.textSecondary)
                    }
                }
                if let e = archiveError {
                    Text(e)
                        .foregroundColor(Theme.error)
                        .font(.callout)
                }
                if !archiveLoading {
                    let archived = archiveEntries.filter { !$0.deleted }
                    Section("已归档") {
                        if archived.isEmpty {
                            Text("无已归档会话")
                                .font(.caption)
                                .foregroundColor(DesignTokens.textSecondary)
                        } else {
                            ForEach(archived) { entry in
                                archiveBrowserRow(entry)
                            }
                        }
                    }
                    // 已删除区块仅对桥主机显示（官方 kimi 服务端无删除能力）
                    if hasBridgeHost {
                        Section("已删除") {
                            let deleted = archiveEntries.filter { $0.deleted }
                            if deleted.isEmpty {
                                Text("无已删除会话")
                                    .font(.caption)
                                    .foregroundColor(DesignTokens.textSecondary)
                            } else {
                                ForEach(deleted) { entry in
                                    archiveBrowserRow(entry)
                                }
                            }
                        }
                    }
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("已归档")
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button("完成") { showArchiveBrowser = false }
                }
            }
        }
        .task { await loadArchiveEntries() }
    }

    private func archiveBrowserRow(_ entry: ArchivedEntry) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 4) {
                Text(entry.session.title)
                    .font(.system(size: 17, weight: .semibold))
                    .lineLimit(1)
                Text("\(entry.profile.name) · \(entry.deleted ? "已删除" : "已归档")")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                    .lineLimit(1)
            }
            Spacer()
            if serverType(for: entry.profile) != "kimi" {
                Button("恢复") {
                    Task { await restoreArchived(entry) }
                }
                .font(.caption)
            } else {
                Text("官方服务端暂不支持恢复")
                    .font(.caption2)
                    .foregroundColor(DesignTokens.textTertiary)
            }
        }
    }

    private func sessionRow(_ item: HostSessionItem) -> some View {
        HStack {
            // 选中/高亮态渐变左边条：待处理橙色系用系统色，运行中用品牌渐变轴
            RoundedRectangle(cornerRadius: 2)
                .fill(leftBarFill(item))
                .frame(width: 3)
                .padding(.vertical, 2)
            VStack(alignment: .leading, spacing: 6) {
                Text(item.session.title)
                    .font(.system(size: 18, weight: .semibold))
                    .lineLimit(1)
                    .foregroundColor(DesignTokens.textPrimary)
                Text(hostAndWorkspace(item))
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                    .lineLimit(1)
                if let lastPrompt = item.session.lastPrompt, !lastPrompt.isEmpty {
                    Text(lastPrompt)
                        .font(.caption)
                        .foregroundColor(DesignTokens.textSecondary)
                        .lineLimit(2)
                }
                if let d = APIClient.parseISO(item.session.updatedAt) {
                    Text(d, style: .relative)
                        .font(.caption)
                        .foregroundColor(DesignTokens.textTertiary)
                }
            }
            Spacer()
            statusBadge(item)
        }
        // 磨砂玻璃卡片行：布局不动，只换底；行高与内边距加大（+8pt 级）
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .cotykGlassCard(cornerRadius: 16)
    }

    /// 行首渐变左边条：运行中用品牌渐变轴，待处理用橙色
    private func leftBarFill(_ item: HostSessionItem) -> AnyShapeStyle {
        if item.session.hasPending {
            return AnyShapeStyle(Color.orange)
        }
        if item.session.busy {
            return AnyShapeStyle(DesignTokens.brandAxisHorizontal)
        }
        return AnyShapeStyle(Color.clear)
    }

    private func hostAndWorkspace(_ item: HostSessionItem) -> String {
        guard let workspace = item.workspaceName, !workspace.isEmpty else { return item.profile.name }
        return "\(item.profile.name) · \(workspace)"
    }

    private func statusBadge(_ item: HostSessionItem) -> some View {
        let filter: SessionStatusFilter
        let color: Color
        if item.session.hasPending {
            filter = .pending
            color = .orange
        } else if item.session.busy {
            filter = .running
            // 进行中圆点/徽标：品牌渐变轴蓝
            color = DesignTokens.axisBlue
        } else {
            filter = .idle
            color = .secondary
        }
        return Text(filter.title)
            .font(.caption2)
            .foregroundColor(filter == .idle ? DesignTokens.textTertiary : .white)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(color.opacity(filter == .idle ? 0.12 : 1))
            .cornerRadius(4)
    }

    // MARK: - 打开会话

    private func openSession(_ item: HostSessionItem) {
        store.setActiveForSession(item.profile)
        // 记住目标：下次新建会话默认落到刚打开的会话所在主机/工作区（指标准确展示落点）；
        // 调度虚拟区的会话不作为新建落点
        if item.session.workspaceId != agentDispatchWorkspaceId,
           workspacesByProfile[item.profile.id]?.contains(where: { $0.id == item.session.workspaceId }) == true {
            newTargetHostId = item.profile.id
            newTargetWorkspaceId = item.session.workspaceId
        }
        pushedSession = item
    }

    private func openSessionFromNotification(_ note: Notification) {
        guard let sid = note.userInfo?["sessionId"] as? String, !sid.isEmpty else { return }
        let title = note.userInfo?["title"] as? String ?? ""
        let profileId = note.userInfo?["profileId"] as? String
        let profile = store.profiles.first(where: { $0.id == profileId }) ?? store.activeProfile
        if let target = sessions.first(where: {
            $0.session.id == sid && $0.profile.id == profile?.id
        }) {
            openSession(target)
        } else if let profile = profile {
            let session = SessionItem(id: sid, title: title.isEmpty ? "会话" : title,
                                      updatedAt: "", busy: false, workspaceId: "",
                                      pendingInteraction: "none")
            openSession(HostSessionItem(profile: profile, session: session,
                                        workspaceName: nil))
        }
        Task { await refreshSessions() }
    }

    /// 全局横幅点击：进入全部主机中最近更新的 pending 会话（updatedAt 缺失按最旧处理）
    private func openMostRecentPending() {
        let target = pendingSessions.max {
            (APIClient.parseISO($0.session.updatedAt) ?? .distantPast)
                < (APIClient.parseISO($1.session.updatedAt) ?? .distantPast)
        }
        if let target = target { openSession(target) }
    }

    /// 列表级系统通知：发现新的 pending 会话发本地通知（id 前缀 "list:" 与聊天轮询区分），
    /// 消失的从去重集合移除，再次出现重新通知；id 含主机档案，避免跨主机同 session id 冲突
    private func notifyPendingFromList(_ list: [HostSessionItem]) {
        var active: Set<String> = []
        for item in list where item.session.hasPending {
            let key = "list:\(item.profile.id):\(item.session.id):\(item.session.pendingInteraction)"
            active.insert(key)
            PendingNotificationCenter.shared.notifyNewPending(
                id: key, kind: item.session.pendingInteraction, sessionId: item.session.id,
                sessionTitle: item.session.title, body: "点击进入会话处理",
                profileId: item.profile.id)
        }
        PendingNotificationCenter.shared.reconcile(prefix: "list:", activeIds: active)
    }

    // MARK: - 新建会话目标

    /// 品牌权威位（全 app 唯一大面积渐变点缀之一）：渐变 Logo 徽标，柔和品牌投影
    private var brandLogoBadge: some View {
        Image(systemName: "sparkle")
            .font(.system(size: 14, weight: .bold))
            .foregroundColor(.white)
            .frame(width: 28, height: 28)
            .background(DesignTokens.brandAxis)
            .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            .shadow(color: DesignTokens.axisBlue.opacity(0.4), radius: 6, y: 3)
    }

    /// 顶栏目标指示器：始终准确显示下一个新会话会落到哪个主机的哪个工作区
    private var newTargetButton: some View {
        Button {
            showTargetPicker = true
        } label: {
            HStack(spacing: 4) {
                Image(systemName: "folder")
                Text(newTargetLabel)
                    .lineLimit(1)
                Image(systemName: "chevron.down")
                    .font(.caption2)
            }
            .font(.subheadline)
        }
    }

    /// 目标选择弹层：列出全部主机档案及其工作区，点选即设为显式新建目标
    private var targetPickerSheet: some View {
        NavigationStack {
            List {
                ForEach(store.profiles) { profile in
                    let list = (workspacesByProfile[profile.id] ?? []).filter { $0.id != agentDispatchWorkspaceId }
                    if !list.isEmpty {
                        Section(header: Text(profile.name)) {
                            ForEach(list) { w in
                                let isCurrent = isCurrentNewTarget(profile.id, w.id)
                                Button {
                                    newTargetHostId = profile.id
                                    newTargetWorkspaceId = w.id
                                    store.lastWorkspaceId = w.id
                                    showTargetPicker = false
                                } label: {
                                    HStack {
                                        Text(w.name)
                                            .foregroundColor(isCurrent
                                                             ? DesignTokens.textPrimary
                                                             : DesignTokens.textSecondary)
                                        Spacer()
                                        if isCurrent {
                                            Image(systemName: "checkmark")
                                                .foregroundColor(Theme.primary)
                                        }
                                    }
                                }
                                // 选中态：白 8% 高亮底（列表选中统一语言）
                                .listRowBackground(isCurrent ? DesignTokens.selectionHighlight : Color.clear)
                            }
                        }
                    }
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("新建到")
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button("完成") { showTargetPicker = false }
                }
            }
        }
    }

    // MARK: - 搜索

    private func updateSearch(_ rawQuery: String) {
        searchTask?.cancel()
        let query = rawQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        searchResults = []
        guard !query.isEmpty else {
            searching = false
            searchTask = nil
            return
        }
        searching = true
        searchTask = Task {
            try? await Task.sleep(nanoseconds: 600_000_000)
            guard !Task.isCancelled else { return }
            await performSearch(query)
        }
    }

    private func performSearch(_ query: String) async {
        let profiles = store.profiles
        var remoteResults: [(Int, [HostSessionItem])] = []
        await withTaskGroup(of: (Int, [HostSessionItem]).self) { group in
            var nextIndex = 0
            for _ in 0..<min(3, profiles.count) {
                let index = nextIndex
                nextIndex += 1
                group.addTask {
                    (index, await self.searchProfile(profiles[index], query: query))
                }
            }
            while let result = await group.next() {
                remoteResults.append(result)
                if Task.isCancelled {
                    group.cancelAll()
                    break
                }
                if nextIndex < profiles.count {
                    let index = nextIndex
                    nextIndex += 1
                    group.addTask {
                        (index, await self.searchProfile(profiles[index], query: query))
                    }
                }
            }
        }
        guard !Task.isCancelled else { return }
        let searchContent = store.searchContent
        var remote = deduplicated(remoteResults.sorted { $0.0 < $1.0 }.flatMap { $0.1 })
        // 仅标题模式：官方 kimi 服务端不识别 scope，内容命中在此过滤掉（bridge 已服务端过滤，幂等兜底）
        if !searchContent {
            remote = remote.filter {
                $0.session.title.range(of: query, options: .caseInsensitive) != nil
            }
        }
        if !remote.isEmpty {
            searchResults = remote
            searching = false
            return
        }

        let latest = sessions.sorted {
            (APIClient.parseISO($0.session.updatedAt) ?? .distantPast)
                > (APIClient.parseISO($1.session.updatedAt) ?? .distantPast)
        }.prefix(25)
        let titleMatches = latest.filter {
            $0.session.title.range(of: query, options: .caseInsensitive) != nil
        }.map { withSnippet($0, snippet: $0.session.title) }
        let candidates = latest.filter {
            $0.session.title.range(of: query, options: .caseInsensitive) == nil
        }
        var contentMatches: [HostSessionItem] = []
        if searchContent && query.count >= 2 {
            contentMatches = await searchMessageContent(in: Array(candidates), query: query)
        }
        guard !Task.isCancelled else { return }
        searchResults = deduplicated(titleMatches + contentMatches)
        searching = false
    }

    private func searchProfile(_ profile: HostProfile, query: String) async -> [HostSessionItem] {
        guard !Task.isCancelled else { return [] }
        do {
            // scope 仅对桥主机下发（官方 kimi 服务端可能不识别该字段）；结果过滤在 performSearch 统一做
            let st = serverType(for: profile)
            let scope = (!store.searchContent && st != "kimi") ? "title" : ""
            let results = try await APIClient.searchSessions(server: serverURL(for: profile),
                                                             token: token(for: profile), query: query, scope: scope)
            guard !Task.isCancelled else { return [] }
            return results.map { makeHostSession($0, profile: profile) }
        } catch {
            return []
        }
    }

    private func searchMessageContent(in candidates: [HostSessionItem], query: String) async -> [HostSessionItem] {
        await withTaskGroup(of: (Int, HostSessionItem?).self, returning: [HostSessionItem].self) { group in
            var nextIndex = 0
            for _ in 0..<min(3, candidates.count) {
                let index = nextIndex
                nextIndex += 1
                group.addTask {
                    (index, await self.contentMatch(for: candidates[index], query: query))
                }
            }
            var matches: [Int: HostSessionItem] = [:]
            while let (index, match) = await group.next() {
                if let match = match { matches[index] = match }
                if Task.isCancelled {
                    group.cancelAll()
                    break
                }
                if nextIndex < candidates.count {
                    let index = nextIndex
                    nextIndex += 1
                    group.addTask {
                        (index, await self.contentMatch(for: candidates[index], query: query))
                    }
                }
            }
            return matches.sorted { $0.key < $1.key }.map { $0.value }
        }
    }

    private func contentMatch(for item: HostSessionItem, query: String) async -> HostSessionItem? {
        guard !Task.isCancelled else { return nil }
        do {
            let page = try await APIClient.getMessages(server: serverURL(for: item.profile),
                                                       token: token(for: item.profile),
                                                       sessionId: item.session.id)
            guard !Task.isCancelled else { return nil }
            for message in page.messages {
                if let range = message.text.range(of: query, options: .caseInsensitive) {
                    return withSnippet(item, snippet: snippet(in: message.text, around: range))
                }
            }
        } catch {}
        return nil
    }

    private func snippet(in text: String, around match: Range<String.Index>) -> String {
        let matchLength = text.distance(from: match.lowerBound, to: match.upperBound)
        let context = max(0, (120 - matchLength) / 2)
        let lower = text.index(match.lowerBound, offsetBy: -context,
                               limitedBy: text.startIndex) ?? text.startIndex
        let upper = text.index(match.upperBound, offsetBy: context,
                               limitedBy: text.endIndex) ?? text.endIndex
        let body = String(text[lower..<upper])
            .replacingOccurrences(of: "\n", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (lower > text.startIndex ? "…" : "") + body + (upper < text.endIndex ? "…" : "")
    }

    private func withSnippet(_ item: HostSessionItem, snippet: String) -> HostSessionItem {
        var copy = item
        let session = item.session
        copy.session = SessionItem(id: session.id, title: session.title, updatedAt: session.updatedAt,
                                   busy: session.busy, workspaceId: session.workspaceId,
                                   pendingInteraction: session.pendingInteraction,
                                   lastPrompt: snippet.isEmpty ? session.title : snippet)
        return copy
    }

    private func deduplicated(_ results: [HostSessionItem]) -> [HostSessionItem] {
        var ids: Set<String> = []
        return results.filter { ids.insert($0.id).0 }
    }

    // MARK: - 数据加载

    private func loadAll() async {
        await loadSessions(showLoading: true)
    }

    /// 定时静默刷新会话列表（不动 loading/错误条，避免闪烁）
    private func refreshSessions() async {
        await loadSessions(showLoading: false)
    }

    private func loadSessions(showLoading: Bool) async {
        loadGeneration += 1
        let generation = loadGeneration
        if showLoading {
            loading = true
            errorMessage = nil
        }
        let profiles = store.profiles
        var failures: [ProfileLoadResult] = []
        await withTaskGroup(of: ProfileLoadResult.self) { group in
            var nextIndex = 0
            for _ in 0..<min(3, profiles.count) {
                let profile = profiles[nextIndex]
                nextIndex += 1
                group.addTask {
                    await self.loadProfile(profile)
                }
            }
            while let result = await group.next() {
                guard generation == self.loadGeneration, !Task.isCancelled else {
                    group.cancelAll()
                    break
                }
                self.applyProfileLoad(result)
                if result.errorMessage != nil { failures.append(result) }
                if nextIndex < profiles.count {
                    let profile = profiles[nextIndex]
                    nextIndex += 1
                    group.addTask {
                        await self.loadProfile(profile)
                    }
                }
            }
        }
        guard generation == loadGeneration, !Task.isCancelled else { return }
        if showLoading {
            errorMessage = loadErrorMessage(failures: failures, profileCount: profiles.count)
        }
        if showLoading || loading { loading = false }
        notifyPendingFromList(sessions)
    }

    private func loadProfile(_ profile: HostProfile) async -> ProfileLoadResult {
        let server = serverURL(for: profile)
        let token = token(for: profile)
        async let sessionsRequest = APIClient.listSessions(server: server, token: token)
        async let workspacesRequest = APIClient.listWorkspaces(server: server, token: token)
        async let metaRequest = APIClient.getMeta(server: server, token: token)

        var sessionItems: [SessionItem]?
        var workspaceItems: [WorkspaceItem]?
        var errorMessage: String?
        var isAuthError = false
        do {
            sessionItems = try await sessionsRequest
        } catch let e as APIError {
            errorMessage = e.message
            isAuthError = e.isAuthError
        } catch {
            errorMessage = "加载失败：\(error.localizedDescription)"
        }
        workspaceItems = try? await workspacesRequest
        // 后端类型：桥端点可能无 /meta 接口，失败/缺失按 "kimi" 兜底（同 ChatViewModel）
        var serverType = "kimi"
        if let type = try? await metaRequest, !type.isEmpty {
            serverType = type
        }
        return ProfileLoadResult(profile: profile, sessions: sessionItems,
                                 workspaces: workspaceItems,
                                 errorMessage: errorMessage, isAuthError: isAuthError,
                                 serverType: serverType)
    }

    private func applyProfileLoad(_ result: ProfileLoadResult) {
        let profileId = result.profile.id
        if let workspaces = result.workspaces { workspacesByProfile[profileId] = workspaces }
        if let sessions = result.sessions { sessionsByProfile[profileId] = sessions }
        serverTypeByProfile[profileId] = result.serverType
        rebuildSessions()
    }

    private func rebuildSessions() {
        let items = sessionsByProfile.flatMap { profileId, profileSessions -> [HostSessionItem] in
            guard let profile = store.profiles.first(where: { $0.id == profileId }) else { return [] }
            return profileSessions.map { makeHostSession($0, profile: profile) }
        }
        sessions = items.sorted {
            if $0.session.hasPending != $1.session.hasPending {
                return $0.session.hasPending
            }
            return (APIClient.parseISO($0.session.updatedAt) ?? .distantPast)
                > (APIClient.parseISO($1.session.updatedAt) ?? .distantPast)
        }
    }

    private func makeHostSession(_ session: SessionItem, profile: HostProfile) -> HostSessionItem {
        let workspace = workspacesByProfile[profile.id]?.first(where: { $0.id == session.workspaceId })
        return HostSessionItem(profile: profile, session: session, workspaceName: workspace?.name)
    }

    private func loadErrorMessage(failures: [ProfileLoadResult], profileCount: Int) -> String? {
        guard !failures.isEmpty else { return nil }
        let names = failures.map { $0.profile.name }.sorted().joined(separator: "、")
        if failures.count == 1 && profileCount == 1, let failure = failures.first {
            return failure.isAuthError ? "Token 无效或已过期，请到设置页重新填写" : failure.errorMessage
        }
        return failures.count == profileCount ? "加载失败：\(names)" : "部分主机加载失败：\(names)"
    }

    private func serverURL(for profile: HostProfile) -> String {
        var url = profile.url.trimmingCharacters(in: .whitespaces)
        while url.hasSuffix("/") { url.removeLast() }
        return url
    }

    private func token(for profile: HostProfile) -> String {
        store.token(for: profile).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// 新建会话永远落到指示器显示的显式目标：显式选过就用；
    /// 从未选过则 resolvedNewTarget 回退为 当前主机 + 上次用的工作区 → 默认工作区 → 第一个
    private func createSession() {
        guard let target = resolvedNewTarget else { return }
        let profile = target.profile
        let w = target.workspace
        creating = true
        errorMessage = nil
        Task {
            do {
                let s = try await APIClient.createSession(server: serverURL(for: profile),
                                                          token: token(for: profile),
                                                          workspace: w)
                sessionsByProfile[profile.id, default: []].insert(s, at: 0)
                rebuildSessions()
            } catch let e as APIError {
                errorMessage = e.message
            } catch {
                errorMessage = "新建会话失败：\(error.localizedDescription)"
            }
            creating = false
        }
    }

    // MARK: - 归档 / 删除 / 已归档列表

    /// 后端类型：以列表加载时缓存的 meta.server 为准，缺失按 "kimi"（官方服务端）兜底
    private func serverType(for profile: HostProfile) -> String {
        serverTypeByProfile[profile.id] ?? "kimi"
    }

    /// 是否配置了桥主机（决定「删除」入口与已删除区块是否展示）
    private var hasBridgeHost: Bool {
        store.profiles.contains { serverType(for: $0) != "kimi" }
    }

    /// 长按归档：成功后从主列表移除（会话进入服务端归档列表，可在「已归档」入口查看）
    private func archiveSession(_ item: HostSessionItem) {
        Task {
            do {
                try await APIClient.archiveSession(server: serverURL(for: item.profile),
                                                   token: token(for: item.profile),
                                                   sessionId: item.session.id)
                sessionsByProfile[item.profile.id]?.removeAll { $0.id == item.session.id }
                rebuildSessions()
            } catch let e as APIError {
                errorMessage = e.message
            } catch {
                errorMessage = "归档失败：\(error.localizedDescription)"
            }
        }
    }

    /// 长按删除（仅桥主机，已过确认弹窗）：成功后从主列表移除
    private func deleteSession(_ item: HostSessionItem) {
        Task {
            do {
                try await APIClient.deleteSession(server: serverURL(for: item.profile),
                                                  token: token(for: item.profile),
                                                  sessionId: item.session.id)
                sessionsByProfile[item.profile.id]?.removeAll { $0.id == item.session.id }
                rebuildSessions()
            } catch let e as APIError {
                errorMessage = e.message
            } catch {
                errorMessage = "删除失败：\(error.localizedDescription)"
            }
        }
    }

    /// 逐主机串行拉取已归档（全部主机）与已删除（仅桥主机）列表（量小，简单串行即可）
    private func loadArchiveEntries() async {
        archiveLoading = true
        archiveError = nil
        var entries: [ArchivedEntry] = []
        var failedHosts = 0
        for profile in store.profiles {
            let server = serverURL(for: profile)
            let tok = token(for: profile)
            do {
                let list = try await APIClient.listArchivedSessions(server: server, token: tok)
                entries += list.map { ArchivedEntry(profile: profile, session: $0, deleted: false) }
            } catch {
                failedHosts += 1
            }
            if serverType(for: profile) != "kimi" {
                do {
                    let list = try await APIClient.listDeletedSessions(server: server, token: tok)
                    entries += list.map { ArchivedEntry(profile: profile, session: $0, deleted: true) }
                } catch {
                    failedHosts += 1
                }
            }
        }
        archiveEntries = entries
        archiveLoading = false
        if failedHosts > 0 && entries.isEmpty && !store.profiles.isEmpty {
            archiveError = "加载失败，请稍后重试"
        }
    }

    /// 恢复会话（仅桥主机）：成功后从当前列表移除并刷新主列表
    private func restoreArchived(_ entry: ArchivedEntry) async {
        do {
            try await APIClient.restoreSession(server: serverURL(for: entry.profile),
                                               token: token(for: entry.profile),
                                               sessionId: entry.session.id)
            archiveEntries.removeAll { $0.id == entry.id }
            await refreshSessions()
        } catch let e as APIError {
            archiveError = e.message
        } catch {
            archiveError = "恢复失败：\(error.localizedDescription)"
        }
    }
}
