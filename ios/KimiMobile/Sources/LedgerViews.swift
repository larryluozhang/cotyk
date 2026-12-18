import SwiftUI

// MARK: - 共用小组件

/// 严重度着色（high 红 / medium 黄 / low 灰）
func ledgerSeverityColor(_ severity: String) -> Color {
    switch severity {
    case "high", "critical": return .red
    case "medium": return .orange
    default: return DesignTokens.textTertiary
    }
}

func ledgerSeverityLabel(_ severity: String) -> String {
    switch severity {
    case "critical": return "严重"
    case "high": return "高"
    case "medium": return "中"
    case "low": return "低"
    default: return severity.isEmpty ? "-" : severity
    }
}

func ledgerKindLabel(_ kind: String) -> String {
    switch kind {
    case "merge_approval": return "合并审批"
    case "g15_approval": return "G1.5 二次批准"
    case "plan_approval": return "计划审批"
    case "batch_merge": return "整批合并"
    case "auto_merge": return "自动合并"
    case "plan_item": return "计划任务"
    case "blocked_task": return "已阻塞"
    case "lost_attempt": return "执行失联"
    case "lease_expired": return "租约超时"
    case "session_blocks": return "会话阻塞"
    case "contract_suggestions": return "合同建议"
    case "ideas_triage": return "创意分诊"
    default: return kind.isEmpty ? "未知" : kind
    }
}

/// 账本卡容器：磨砂卡片样式（对齐 COTYK 设计令牌第三层表面）
struct LedgerCard<Content: View>: View {
    let content: Content
    init(@ViewBuilder content: () -> Content) { self.content = content() }
    var body: some View {
        VStack(alignment: .leading, spacing: 8) { content }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 12)
                    .fill(DesignTokens.cardBackground)
                    .overlay(
                        RoundedRectangle(cornerRadius: 12)
                            .stroke(DesignTokens.glassStroke, lineWidth: 1)
                    )
            )
    }
}

// MARK: - 待处理收件箱（对齐 Android InboxActivity：分组 Tab + 动作卡 + 证据页/计划详情/创意箱跳转）

/// 分组 Tab 定义：全部 + 四组；kind → 组映射（未知 kind 只出现在「全部」）
enum InboxTab: String, CaseIterable {
    case all = "全部"
    case approvals = "待批准"
    case decisions = "待决策"
    case answers = "待回答"
    case abnormal = "异常"

    var kinds: Set<String> {
        switch self {
        case .all: return []
        case .approvals: return ["merge_approval", "plan_approval", "batch_merge", "auto_merge", "g15_approval"]
        case .decisions: return ["blocked_task", "plan_item"]
        case .answers: return ["contract_suggestions", "ideas_triage"]
        case .abnormal: return ["lost_attempt", "lease_expired", "session_blocks"]
        }
    }
}

struct InboxView: View {
    @EnvironmentObject private var store: ProfileStore
    @State private var items: [InboxItem] = []
    @State private var counts = InboxCounts()
    @State private var loading = false
    @State private var errorMessage: String?
    @State private var activeTab: InboxTab = .all
    @State private var toast: String?
    @State private var evidenceItem: InboxItem?
    @State private var detailPlan: PlanItem?
    @State private var showIdeas = false

    private var filtered: [InboxItem] {
        let kinds = activeTab.kinds
        guard !kinds.isEmpty else { return items }
        return items.filter { kinds.contains($0.kind) }
    }

    var body: some View {
        VStack(spacing: 0) {
            tabRow
            countsLine
            if loading && items.isEmpty {
                Spacer(); ProgressView("加载中…"); Spacer()
            } else if let errorMessage {
                Spacer()
                VStack(spacing: 8) {
                    Image(systemName: "tray").font(.system(size: 40)).foregroundColor(DesignTokens.textTertiary)
                    Text(errorMessage).font(.callout).foregroundColor(DesignTokens.textSecondary)
                        .multilineTextAlignment(.center).padding(.horizontal, 24)
                }
                Spacer()
            } else if filtered.isEmpty {
                Spacer()
                Text("暂无待处理事项").font(.callout).foregroundColor(DesignTokens.textTertiary)
                Spacer()
            } else {
                List(filtered, id: \.taskId) { item in
                    InboxCard(item: item,
                              onPrimary: { handlePrimary(item) },
                              onSecondary: { handleSecondary(item) },
                              onTap: { handleTap(item) })
                        .listRowBackground(Color.clear)
                        .listRowSeparator(.hidden)
                        .listRowInsets(EdgeInsets(top: 4, leading: 12, bottom: 4, trailing: 12))
                }
                .listStyle(.plain)
                .scrollContentBackground(.hidden)
                .background(DesignTokens.pageBackground.ignoresSafeArea())
                .refreshable { await load() }
            }
        }
        .background(DesignTokens.pageBackground.ignoresSafeArea())
        .navigationTitle("待处理")
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .alert("提示", isPresented: Binding(get: { toast != nil }, set: { if !$0 { toast = nil } })) {
            Button("好", role: .cancel) { toast = nil }
        } message: { Text(toast ?? "") }
        .alert(item: $confirmBox) { box in
            Alert(title: Text(box.title), message: Text(box.message),
                  primaryButton: .default(Text(box.action)) { box.op() },
                  secondaryButton: .cancel(Text("取消")))
        }
        .sheet(item: $evidenceItem) { item in
            EvidenceView(item: item, onDone: { toast = $0; Task { await load() } })
                .environmentObject(store)
        }
        .sheet(item: $detailPlan) { plan in
            NavigationStack { PlanDetailView(plan: plan) { toast = $0; Task { await load() } } }
                .environmentObject(store)
        }
        .sheet(isPresented: $showIdeas) {
            NavigationStack { IdeasView() }.environmentObject(store)
        }
    }

    private var tabRow: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(InboxTab.allCases, id: \.self) { tab in
                    let active = tab == activeTab
                    Text(tab.rawValue)
                        .font(.system(size: 13))
                        .padding(.horizontal, 14).padding(.vertical, 6)
                        .foregroundColor(active ? .white : DesignTokens.textSecondary)
                        .background(
                            Capsule().fill(active ? AnyShapeStyle(DesignTokens.brandAxis) : AnyShapeStyle(DesignTokens.chipBackground))
                        )
                        .onTapGesture { activeTab = tab }
                }
            }
            .padding(.horizontal, 12).padding(.vertical, 8)
        }
    }

    private var countsLine: some View {
        Group {
            if counts.mergeApprovals > 0 || counts.g15Approvals > 0 || counts.blockedTasks > 0
                || counts.lostAttempts > 0 || counts.leaseExpiredAttempts > 0 {
                Text("合并 \(counts.mergeApprovals) · G1.5 \(counts.g15Approvals) · 阻塞 \(counts.blockedTasks) · 失联 \(counts.lostAttempts) · 超时 \(counts.leaseExpiredAttempts)")
                    .font(.caption).foregroundColor(DesignTokens.textSecondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 16).padding(.bottom, 6)
            }
        }
    }

    private func load() async {
        loading = true
        errorMessage = nil
        do {
            let resp = try await LedgerAPI.fetchInbox(baseUrl: store.inboxURL)
            counts = resp.counts
            items = resp.items
        } catch {
            items = []
            errorMessage = "账本不可达：\(error.localizedDescription)"
        }
        loading = false
    }

    private func run(_ name: String, _ op: @escaping () async throws -> Void) {
        Task {
            do { try await op(); toast = "\(name)成功" ; await load() }
            catch { toast = "\(name)失败：\(error.localizedDescription)" }
        }
    }

    // kind 相关主操作（对齐 Android bindActions）
    private func handlePrimary(_ item: InboxItem) {
        switch item.kind {
        case "merge_approval":
            guard !item.approvalToken.isEmpty else { toast = "缺少批准凭证"; return }
            confirm("批准合并", "确认批准 \(item.mrPrefix.isEmpty ? item.taskId : item.mrPrefix)（\(item.taskTitle.isEmpty ? "无标题任务" : item.taskTitle)）？", "批准") {
                run("批准") { try await LedgerAPI.approveInbox(mrPrefix: item.mrPrefix.isEmpty ? item.taskId : item.mrPrefix, token: item.approvalToken, baseUrl: store.inboxURL) }
            }
        case "plan_approval":
            confirm("批准计划", "确认批准「\(item.objective.isEmpty ? item.taskTitle : item.objective)」？", "批准") {
                run("批准") { try await LedgerAPI.planAction(prefix: item.planId.isEmpty ? item.taskId : item.planId, action: "approve", token: item.approvalToken, reason: nil, baseUrl: store.inboxURL) }
            }
        case "batch_merge":
            confirm("批准整批", "确认批准整批合并（\(item.count) 项）？", "批准") {
                run("批准整批") { try await LedgerAPI.mergeBatch(prefix: item.planId.isEmpty ? item.taskId : item.planId, token: item.approvalToken, baseUrl: store.inboxURL) }
            }
        case "plan_item":
            Task {
                do {
                    let r = try await LedgerAPI.startPlan(prefix: item.planId.isEmpty ? item.taskId : item.planId, baseUrl: store.inboxURL)
                    if r.ok { toast = "计划已启动"; await load() }
                    else {
                        let miss = r.missing.isEmpty ? "" : "\n缺项：\(r.missing.joined(separator: "、"))"
                        toast = "\(r.message)\(miss)"
                    }
                } catch { toast = "启动失败：\(error.localizedDescription)" }
            }
        case "blocked_task":
            confirm("重派任务", "确认重派「\(item.taskTitle.isEmpty ? item.taskId : item.taskTitle)」？", "重派") {
                run("重派") { try await LedgerAPI.taskAction(taskPrefix: item.taskId, action: "redispatch", baseUrl: store.inboxURL) }
            }
        case "lost_attempt", "lease_expired":
            confirm("接管任务", "确认接管「\(item.taskTitle.isEmpty ? item.taskId : item.taskTitle)」？", "接管") {
                run("接管") { try await LedgerAPI.taskAction(taskPrefix: item.taskId, action: "takeover", baseUrl: store.inboxURL) }
            }
        case "g15_approval":
            if LedgerAPI.isG15Expired(item) || item.g15Token.isEmpty {
                toast = "G1.5 二次批准已过期，等待重新出卡"
            } else {
                confirm("G1.5 二次批准", "确认批准 \(item.mrPrefix.isEmpty ? item.taskId : item.mrPrefix)？", "批准") {
                    run("批准") { try await LedgerAPI.approveG15(mrPrefix: item.mrPrefix.isEmpty ? item.taskId : item.mrPrefix, token: item.g15Token, baseUrl: store.inboxURL) }
                }
            }
        case "ideas_triage":
            showIdeas = true
        default:
            break
        }
    }

    private func handleSecondary(_ item: InboxItem) {
        switch item.kind {
        case "plan_approval":
            confirm("驳回计划", "确认驳回「\(item.objective.isEmpty ? item.taskTitle : item.objective)」？", "驳回") {
                run("驳回") { try await LedgerAPI.planAction(prefix: item.planId.isEmpty ? item.taskId : item.planId, action: "reject", token: item.approvalToken, reason: nil, baseUrl: store.inboxURL) }
            }
        case "blocked_task":
            confirm("取消任务", "确认取消「\(item.taskTitle.isEmpty ? item.taskId : item.taskTitle)」？", "取消") {
                run("取消") { try await LedgerAPI.taskAction(taskPrefix: item.taskId, action: "cancel", baseUrl: store.inboxURL) }
            }
        default: break
        }
    }

    // merge_approval 点击进证据页；计划卡进详情；创意分诊进创意箱
    private func handleTap(_ item: InboxItem) {
        switch item.kind {
        case "merge_approval": evidenceItem = item
        case "ideas_triage": showIdeas = true
        case "plan_approval", "plan_item", "batch_merge":
            detailPlan = PlanItem(planId: item.planId.isEmpty ? item.taskId : item.planId,
                                  objective: item.objective.isEmpty ? item.taskTitle : item.objective,
                                  status: item.kind == "plan_item" ? "materialized" : "awaiting_approval",
                                  runMode: item.runMode, runAt: item.runAt,
                                  assignedRoute: item.assignedRoute, stageCount: item.stageCount,
                                  blocked: item.blocked, reason: item.reason,
                                  approvalToken: item.approvalToken, nodes: [], gateOverall: "")
        default: break
        }
    }

    @State private var confirmBox: ConfirmBox?
    private func confirm(_ title: String, _ message: String, _ action: String, _ op: @escaping () -> Void) {
        confirmBox = ConfirmBox(title: title, message: message, action: action, op: op)
    }
    struct ConfirmBox: Identifiable {
        let id = UUID()
        let title: String
        let message: String
        let action: String
        let op: () -> Void
    }
}

/// 收件箱单卡（通用卡兜底：未知 kind 只读展示 raw 摘要）
struct InboxCard: View {
    let item: InboxItem
    let onPrimary: () -> Void
    let onSecondary: () -> Void
    let onTap: () -> Void

    private var expired: Bool {
        item.kind == "g15_approval" && (LedgerAPI.isG15Expired(item) || item.g15Token.isEmpty)
    }
    private var title: String {
        switch item.kind {
        case "merge_approval": return "\(item.taskTitle.isEmpty ? "无标题任务" : item.taskTitle) → \(item.targetBranch.isEmpty ? "?" : item.targetBranch)"
        case "g15_approval": return item.taskTitle.isEmpty ? item.taskId : item.taskTitle
        default: return item.taskTitle.isEmpty ? (item.objective.isEmpty ? item.taskId : item.objective) : item.taskTitle
        }
    }
    private var subtitle: String {
        var parts: [String] = []
        if !item.hostId.isEmpty { parts.append(item.hostId) }
        switch item.kind {
        case "merge_approval":
            if !item.headSha.isEmpty { parts.append("head " + String(item.headSha.prefix(12))) }
        case "g15_approval":
            parts.append("风险 \(item.riskTier.isEmpty ? "-" : item.riskTier)")
            for h in item.riskHits { parts.append("\(h.check): \(h.detail)") }
        case "plan_item", "plan_approval", "batch_merge":
            if !item.runMode.isEmpty { parts.append("模式 \(item.runMode)") }
            if !item.runAt.isEmpty { parts.append("定时 \(item.runAt)") }
            if item.stageCount > 0 { parts.append("\(item.stageCount) 阶段") }
        default:
            if !item.status.isEmpty { parts.append(item.status) }
        }
        return parts.joined(separator: " · ")
    }

    var body: some View {
        LedgerCard {
            HStack {
                Text(ledgerKindLabel(item.kind)).font(.footnote.weight(.semibold))
                    .foregroundColor(ledgerSeverityColor(item.severity))
                Spacer()
                Text(ledgerSeverityLabel(item.severity)).font(.caption)
                    .foregroundColor(ledgerSeverityColor(item.severity))
            }
            Text(title).font(.subheadline.weight(.medium)).foregroundColor(DesignTokens.textPrimary)
            if !subtitle.isEmpty {
                Text(subtitle).font(.caption).foregroundColor(DesignTokens.textSecondary)
                    .lineLimit(3)
            }
            if !item.reason.isEmpty {
                Text(item.reason).font(.caption).foregroundColor(DesignTokens.textTertiary).lineLimit(3)
            }
            actionRow
        }
        .opacity(expired ? 0.5 : 1)
        .contentShape(Rectangle())
        .onTapGesture { if !expired { onTap() } }
    }

    @ViewBuilder private var actionRow: some View {
        switch item.kind {
        case "merge_approval":
            HStack { cardButton("批准", primary: true, action: onPrimary) }
        case "plan_approval":
            HStack { cardButton("批准", primary: true, action: onPrimary); cardButton("驳回", primary: false, action: onSecondary) }
        case "batch_merge":
            HStack { cardButton("批准整批", primary: true, action: onPrimary) }
        case "plan_item":
            HStack { cardButton("启动", primary: true, action: onPrimary) }
        case "blocked_task":
            HStack { cardButton("重派", primary: true, action: onPrimary); cardButton("取消", primary: false, action: onSecondary) }
        case "lost_attempt", "lease_expired":
            HStack { cardButton("接管", primary: true, action: onPrimary) }
        case "g15_approval":
            HStack { cardButton(expired ? "已过期" : "批准", primary: true, disabled: expired, action: onPrimary) }
        case "ideas_triage":
            HStack { cardButton("去分诊", primary: true, action: onPrimary) }
        default:
            EmptyView()
        }
    }

    private func cardButton(_ label: String, primary: Bool, disabled: Bool = false, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(label)
                .font(.footnote.weight(.medium))
                .padding(.horizontal, 14).padding(.vertical, 6)
                .foregroundColor(primary ? .white : DesignTokens.textPrimary)
                .background(
                    Capsule().fill(primary ? AnyShapeStyle(DesignTokens.brandAxis) : AnyShapeStyle(DesignTokens.chipBackground))
                )
        }
        .disabled(disabled)
    }
}

// MARK: - 证据页（merge_approval：head_sha + worktree 变更清单 + 批准）

struct EvidenceView: View {
    @EnvironmentObject private var store: ProfileStore
    @Environment(\.dismiss) private var dismiss
    let item: InboxItem
    var onDone: ((String) -> Void)? = nil

    struct ChangedFile: Identifiable {
        let id = UUID()
        let path: String
        let add: Int
        let del: Int
    }
    @State private var files: [ChangedFile] = []
    @State private var totalAdd = 0
    @State private var totalDel = 0
    @State private var loading = false
    @State private var loadError: String?
    @State private var approving = false
    @State private var toast: String?

    var body: some View {
        NavigationStack {
            List {
                Section("合并信息") {
                    row("MR", item.mrPrefix.isEmpty ? item.taskId : item.mrPrefix)
                    if !item.headSha.isEmpty { row("head_sha", String(item.headSha.prefix(12))) }
                    if !item.targetBranch.isEmpty { row("目标分支", item.targetBranch) }
                    if !item.sessionId.isEmpty { row("会话", item.sessionId) }
                    if !item.hostId.isEmpty { row("主机", item.hostId) }
                }
                Section("变更文件（+\(totalAdd)/-\(totalDel)）") {
                    if loading {
                        HStack { ProgressView(); Text("加载中…").font(.callout) }
                    } else if let loadError {
                        Text(loadError).font(.callout).foregroundColor(.red)
                    } else if files.isEmpty {
                        Text("无变更文件信息").font(.callout).foregroundColor(DesignTokens.textTertiary)
                    } else {
                        ForEach(files) { f in
                            HStack {
                                Text(f.path).font(.system(.caption, design: .monospaced))
                                    .lineLimit(2)
                                Spacer()
                                Text("+\(f.add)").font(.caption).foregroundColor(.green)
                                Text("-\(f.del)").font(.caption).foregroundColor(.red)
                            }
                        }
                    }
                }
                Section {
                    Button {
                        approve()
                    } label: {
                        HStack {
                            if approving { ProgressView().tint(.white) }
                            Text(approving ? "批准中…" : "批准")
                        }
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(approving || item.approvalToken.isEmpty)
                    if item.approvalToken.isEmpty {
                        Text("缺少批准凭证").font(.caption).foregroundColor(.red)
                    }
                }
            }
            .navigationTitle("合并证据")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("关闭") { dismiss() } }
            }
            .task { await load() }
            .alert("提示", isPresented: Binding(get: { toast != nil }, set: { if !$0 { toast = nil } })) {
                Button("好", role: .cancel) { toast = nil }
            } message: { Text(toast ?? "") }
        }
    }

    private func row(_ label: String, _ value: String) -> some View {
        HStack {
            Text(label).foregroundColor(DesignTokens.textSecondary)
            Spacer()
            Text(value).font(.system(.caption, design: .monospaced)).lineLimit(1)
                .truncationMode(.middle)
        }
    }

    private func load() async {
        loading = true
        loadError = nil
        defer { loading = false }
        guard !item.sessionId.isEmpty else {
            loadError = "无关联会话，无法拉取变更清单（可按 MR 信息人工核对）"
            return
        }
        do {
            let s = try await APIClient.worktreeSummary(server: store.serverURL, token: store.token, sessionId: item.sessionId)
            files = s.files.map { ChangedFile(path: $0.path, add: $0.add, del: $0.del) }
            totalAdd = s.totalAdd
            totalDel = s.totalDel
        } catch {
            loadError = "变更清单拉取失败：\(error.localizedDescription)"
        }
    }

    private func approve() {
        approving = true
        Task {
            defer { approving = false }
            do {
                try await LedgerAPI.approveInbox(mrPrefix: item.mrPrefix.isEmpty ? item.taskId : item.mrPrefix,
                                                 token: item.approvalToken, baseUrl: store.inboxURL)
                dismiss()
                onDone?("已批准合并")
            } catch {
                toast = "批准失败：\(error.localizedDescription)"
            }
        }
    }
}

// MARK: - 计划区（列表 + 详情；对齐 Android PlansActivity/PlanDetailActivity）

struct PlansView: View {
    @EnvironmentObject private var store: ProfileStore
    @State private var plans: [PlanItem] = []
    @State private var loading = false
    @State private var degraded = false
    @State private var errorMessage: String?
    @State private var selected: PlanItem?
    @State private var toast: String?

    var body: some View {
        Group {
            if loading && plans.isEmpty {
                Spacer(); ProgressView("加载中…"); Spacer()
            } else if let errorMessage {
                Spacer()
                VStack(spacing: 8) {
                    Image(systemName: "list.bullet.rectangle").font(.system(size: 40)).foregroundColor(DesignTokens.textTertiary)
                    Text(errorMessage).font(.callout).foregroundColor(DesignTokens.textSecondary)
                        .multilineTextAlignment(.center).padding(.horizontal, 24)
                }
                Spacer()
            } else if plans.isEmpty {
                Spacer(); Text("暂无计划").font(.callout).foregroundColor(DesignTokens.textTertiary); Spacer()
            } else {
                List(plans, id: \.planId) { plan in
                    LedgerCard {
                        HStack {
                            Text(planStatusLabel(plan.status)).font(.footnote.weight(.semibold))
                                .foregroundColor(plan.status == "awaiting_approval" ? .orange : DesignTokens.textSecondary)
                            Spacer()
                            if plan.blocked { Text("已阻塞").font(.caption).foregroundColor(.red) }
                        }
                        Text(plan.objective.isEmpty ? plan.planId : plan.objective)
                            .font(.subheadline.weight(.medium)).foregroundColor(DesignTokens.textPrimary)
                            .lineLimit(3)
                        Text(metaLine(plan)).font(.caption).foregroundColor(DesignTokens.textSecondary)
                    }
                    .contentShape(Rectangle())
                    .onTapGesture { selected = plan }
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
                    .listRowInsets(EdgeInsets(top: 4, leading: 12, bottom: 4, trailing: 12))
                }
                .listStyle(.plain)
                .scrollContentBackground(.hidden)
                .background(DesignTokens.pageBackground.ignoresSafeArea())
                .refreshable { await load() }
            }
        }
        .background(DesignTokens.pageBackground.ignoresSafeArea())
        .navigationTitle("计划区")
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .sheet(item: $selected) { plan in
            NavigationStack { PlanDetailView(plan: plan) { toast = $0; Task { await load() } } }
                .environmentObject(store)
        }
        .alert("提示", isPresented: Binding(get: { toast != nil }, set: { if !$0 { toast = nil } })) {
            Button("好", role: .cancel) { toast = nil }
        } message: { Text(toast ?? "") }
    }

    private func planStatusLabel(_ s: String) -> String {
        switch s {
        case "awaiting_approval": return "待审批"
        case "materialized": return "已排期"
        case "running": return "进行中"
        case "done": return "已完成"
        default: return s.isEmpty ? "-" : s
        }
    }

    private func metaLine(_ p: PlanItem) -> String {
        var parts: [String] = []
        if !p.runMode.isEmpty { parts.append("模式 \(p.runMode)") }
        if !p.runAt.isEmpty { parts.append("定时 \(p.runAt)") }
        if !p.assignedRoute.isEmpty { parts.append(p.assignedRoute) }
        if p.stageCount > 0 { parts.append("\(p.stageCount) 阶段") }
        if !p.gateOverall.isEmpty { parts.append("gate \(p.gateOverall)") }
        return parts.joined(separator: " · ")
    }

    private func load() async {
        loading = true
        errorMessage = nil
        defer { loading = false }
        do {
            plans = try await LedgerAPI.fetchPlans(baseUrl: store.inboxURL)
            degraded = false
        } catch let e as LedgerError where e.httpCode == 404 {
            // 端点未部署：降级用 /inbox 计划卡合成（对齐 Android plansFromInbox）
            degraded = true
            do {
                plans = LedgerAPI.plansFromInbox(try await LedgerAPI.fetchInbox(baseUrl: store.inboxURL))
            } catch {
                plans = []
                errorMessage = "账本不可达：\(error.localizedDescription)"
            }
        } catch {
            plans = []
            errorMessage = "账本不可达：\(error.localizedDescription)"
        }
    }
}

/// 计划详情：详情 JSON 可得则展示节点/stage，否则只读展示列表卡字段（降级）
struct PlanDetailView: View {
    @EnvironmentObject private var store: ProfileStore
    @Environment(\.dismiss) private var dismiss
    let plan: PlanItem
    var onDone: ((String) -> Void)? = nil

    @State private var detail: [String: Any]?
    @State private var loading = false
    @State private var toast: String?
    @State private var busy = false
    @State private var reason = ""

    var body: some View {
        Form {
            Section("计划") {
                Text(plan.objective.isEmpty ? plan.planId : plan.objective)
                row("ID", plan.planId)
                row("状态", plan.status)
                if !plan.runMode.isEmpty { row("运行模式", plan.runMode) }
                if !plan.runAt.isEmpty { row("定时", plan.runAt) }
                if !plan.assignedRoute.isEmpty { row("路由", plan.assignedRoute) }
                if plan.stageCount > 0 { row("阶段数", "\(plan.stageCount)") }
                if !plan.gateOverall.isEmpty { row("Gate", plan.gateOverall) }
                if !plan.reason.isEmpty { row("原因", plan.reason) }
            }
            if let nodes = planNodes, !nodes.isEmpty {
                Section("节点") {
                    ForEach(Array(nodes.enumerated()), id: \.offset) { _, n in
                        VStack(alignment: .leading, spacing: 2) {
                            Text(n.title.isEmpty ? n.nodeId : n.title).font(.subheadline)
                            Text("\(n.stageKey.isEmpty ? n.nodeId : n.stageKey) · \(n.status) \(n.host.isEmpty ? "" : "· " + n.host) \(n.backend.isEmpty ? "" : "· " + n.backend)")
                                .font(.caption).foregroundColor(DesignTokens.textSecondary)
                        }
                    }
                }
            }
            if plan.status == "awaiting_approval" && !plan.approvalToken.isEmpty {
                Section("审批") {
                    TextField("驳回原因（可选）", text: $reason)
                    HStack {
                        Button("批准") { act("approve", "批准") }
                            .buttonStyle(.borderedProminent)
                        Button("驳回", role: .destructive) { act("reject", "驳回") }
                            .buttonStyle(.bordered)
                        Button("要求修改") { act("revise", "要求修改") }
                            .buttonStyle(.bordered)
                    }
                }
            }
            if plan.status == "materialized" {
                Section {
                    Button("启动计划") { start() }.disabled(busy)
                }
            }
        }
        .navigationTitle("计划详情")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .cancellationAction) { Button("关闭") { dismiss() } }
        }
        .task { await load() }
        .alert("提示", isPresented: Binding(get: { toast != nil }, set: { if !$0 { toast = nil } })) {
            Button("好", role: .cancel) { toast = nil }
        } message: { Text(toast ?? "") }
    }

    private var planNodes: [PlanNode]? {
        if let d = detail, let arr = d["nodes"] as? [[String: Any]] {
            return arr.map {
                PlanNode(nodeId: $0["node_id"] as? String ?? "",
                         stageKey: $0["stage_key"] as? String ?? "",
                         title: $0["title"] as? String ?? "",
                         status: $0["status"] as? String ?? "",
                         host: $0["host"] as? String ?? "",
                         backend: $0["backend"] as? String ?? "",
                         assignedRoute: $0["assigned_route"] as? String ?? "")
            }
        }
        return plan.nodes.isEmpty ? nil : plan.nodes
    }

    private func row(_ label: String, _ value: String) -> some View {
        HStack {
            Text(label).foregroundColor(DesignTokens.textSecondary)
            Spacer()
            Text(value).lineLimit(2).font(.callout)
        }
    }

    private func load() async {
        loading = true
        defer { loading = false }
        detail = (try? await LedgerAPI.fetchPlanDetail(prefix: plan.planId, baseUrl: store.inboxURL)) ?? nil
    }

    private func act(_ action: String, _ name: String) {
        busy = true
        Task {
            defer { busy = false }
            do {
                try await LedgerAPI.planAction(prefix: plan.planId, action: action,
                                               token: plan.approvalToken, reason: reason, baseUrl: store.inboxURL)
                dismiss()
                onDone?("\(name)成功")
            } catch {
                toast = "\(name)失败：\(error.localizedDescription)"
            }
        }
    }

    private func start() {
        busy = true
        Task {
            defer { busy = false }
            do {
                let r = try await LedgerAPI.startPlan(prefix: plan.planId, baseUrl: store.inboxURL)
                if r.ok {
                    dismiss()
                    onDone?("计划已启动")
                } else {
                    let miss = r.missing.isEmpty ? "" : "\n缺项：\(r.missing.joined(separator: "、"))"
                    toast = "\(r.message)\(miss)"
                }
            } catch {
                toast = "启动失败：\(error.localizedDescription)"
            }
        }
    }
}

// MARK: - 创意箱三件套（list / add / triage 批量；对齐 Android IdeasActivity）

struct IdeasView: View {
    @EnvironmentObject private var store: ProfileStore
    @State private var ideas: [IdeaItem] = []
    @State private var loading = false
    @State private var errorMessage: String?
    @State private var statusFilter = "inbox"
    @State private var newContent = ""
    @State private var showAdd = false
    @State private var selectedIds: Set<String> = []
    @State private var triageAction: TriageAction?
    @State private var toast: String?

    enum TriageAction: String, Identifiable {
        case keep, merge, plan, reject
        var id: String { rawValue }
        var label: String {
            switch self {
            case .keep: return "保留"
            case .merge: return "合并"
            case .plan: return "转计划"
            case .reject: return "拒绝"
            }
        }
    }

    private var statusOptions: [(String, String)] {
        [("inbox", "收件箱"), ("triaged", "已分诊"), ("planned", "已转计划"), ("rejected", "已拒绝")]
    }

    var body: some View {
        VStack(spacing: 0) {
            Picker("状态", selection: $statusFilter) {
                ForEach(statusOptions, id: \.0) { Text($1).tag($0) }
            }
            .pickerStyle(.segmented)
            .padding(.horizontal, 12).padding(.vertical, 8)
            .onChange(of: statusFilter) { _, _ in
                selectedIds = []
                Task { await load() }
            }
            if loading && ideas.isEmpty {
                Spacer(); ProgressView("加载中…"); Spacer()
            } else if let errorMessage {
                Spacer(); Text(errorMessage).font(.callout).foregroundColor(DesignTokens.textSecondary).padding(); Spacer()
            } else if ideas.isEmpty {
                Spacer(); Text("暂无创意").font(.callout).foregroundColor(DesignTokens.textTertiary); Spacer()
            } else {
                List(ideas, id: \.id) { idea in
                    let checked = selectedIds.contains(idea.id)
                    HStack(alignment: .top, spacing: 10) {
                        Image(systemName: checked ? "checkmark.circle.fill" : "circle")
                            .foregroundColor(checked ? DesignTokens.brandAccent : DesignTokens.textTertiary)
                            .onTapGesture {
                                if checked { selectedIds.remove(idea.id) } else { selectedIds.insert(idea.id) }
                            }
                        VStack(alignment: .leading, spacing: 4) {
                            Text(idea.content).font(.subheadline).foregroundColor(DesignTokens.textPrimary)
                            Text("\(idea.source.isEmpty ? "-" : idea.source) · \(idea.createdAt.isEmpty ? "-" : idea.createdAt) · \(idea.status)")
                                .font(.caption2).foregroundColor(DesignTokens.textTertiary)
                        }
                    }
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
                }
                .listStyle(.plain)
                .scrollContentBackground(.hidden)
                .background(DesignTokens.pageBackground.ignoresSafeArea())
                .refreshable { await load() }
            }
            triageBar
        }
        .background(DesignTokens.pageBackground.ignoresSafeArea())
        .navigationTitle("创意箱")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .navigationBarTrailing) {
                Button { showAdd = true } label: { Image(systemName: "plus") }
            }
        }
        .task { await load() }
        .alert("新增创意", isPresented: $showAdd) {
            TextField("创意内容（原文留档）", text: $newContent)
            Button("保存") { add() }
            Button("取消", role: .cancel) {}
        }
        .sheet(item: $triageAction) { action in
            TriageSheet(action: action, count: selectedIds.count) { title in
                triage(action, taskTitle: title)
            }
        }
        .alert("提示", isPresented: Binding(get: { toast != nil }, set: { if !$0 { toast = nil } })) {
            Button("好", role: .cancel) { toast = nil }
        } message: { Text(toast ?? "") }
    }

    /// 底部批量分诊操作条（多选批量，对齐 Android 批量 triage）
    private var triageBar: some View {
        Group {
            if !selectedIds.isEmpty {
                HStack(spacing: 10) {
                    Text("已选 \(selectedIds.count)").font(.caption).foregroundColor(DesignTokens.textSecondary)
                    ForEach([TriageAction.keep, .merge, .plan, .reject]) { a in
                        Button(a.label) { triageAction = a }
                            .font(.footnote.weight(.medium))
                            .padding(.horizontal, 10).padding(.vertical, 5)
                            .background(Capsule().fill(DesignTokens.chipBackground))
                    }
                    Spacer()
                    Button("清空") { selectedIds = [] }.font(.caption)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
            }
        }
    }

    private func load() async {
        loading = true
        errorMessage = nil
        defer { loading = false }
        do {
            ideas = try await LedgerAPI.fetchIdeas(status: statusFilter, baseUrl: store.inboxURL)
        } catch {
            ideas = []
            errorMessage = "账本不可达：\(error.localizedDescription)"
        }
    }

    private func add() {
        let c = newContent.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !c.isEmpty else { return }
        newContent = ""
        Task {
            do {
                try await LedgerAPI.createIdea(content: c, source: "ios", baseUrl: store.inboxURL)
                toast = "已保存"
                await load()
            } catch { toast = "保存失败：\(error.localizedDescription)" }
        }
    }

    private func triage(_ action: TriageAction, taskTitle: String?) {
        let ids = Array(selectedIds)
        triageAction = nil
        Task {
            do {
                try await LedgerAPI.triageIdeas(ids: ids, action: action.rawValue, taskTitle: taskTitle, baseUrl: store.inboxURL)
                selectedIds = []
                toast = "已\(action.label) \(ids.count) 条"
                await load()
            } catch { toast = "分诊失败：\(error.localizedDescription)" }
        }
    }
}

/// 转计划时补任务标题的分诊确认弹层
struct TriageSheet: View {
    @Environment(\.dismiss) private var dismiss
    let action: IdeasView.TriageAction
    let count: Int
    var onConfirm: ((String?) -> Void)? = nil
    @State private var title = ""

    var body: some View {
        NavigationStack {
            Form {
                Text("将 \(count) 条创意「\(action.label)」？").font(.callout)
                if action == .plan {
                    TextField("任务标题（转计划用，可选）", text: $title)
                }
            }
            .navigationTitle("确认分诊")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("确认") {
                        dismiss()
                        onConfirm?(action == .plan ? title : nil)
                    }
                }
            }
        }
    }
}
