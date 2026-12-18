import SwiftUI

/// 会话模式栏：折叠时显示当前生效模式的 chips，展开后可修改。
/// 修改即 POST /sessions/{id}/profile 生效；失败由 ChatViewModel toast 提示并回滚。
struct ModeBarView: View {
    @ObservedObject var vm: ChatViewModel
    @State private var expanded = false
    @State private var goalInput = ""
    /// 切到「完全放权」前的二次确认弹窗（每次切换都弹，不记住选择）
    @State private var showAutoConfirm = false
    /// 计划模式下开启完全放权时，追加确认是否同时关闭计划模式
    @State private var showPlanAutoConfirm = false

    private var cfg: AgentConfig { vm.agentConfig ?? AgentConfig() }

    var body: some View {
        VStack(spacing: 0) {
            collapsedRow
            if expanded {
                Rectangle()
                    .fill(DesignTokens.hairlineDivider)
                    .frame(height: 1)
                expandedPanel
            }
        }
        // 计划模式开启时的明显视觉提示：整条模式栏染品牌紫纯色（渐变已收敛，不再大面积铺底）
        .background(cfg.planMode ? AnyView(DesignTokens.axisPurple.opacity(0.14)) : AnyView(Color.clear))
        // 模式栏底：纯色 #071022 带，与聊天内容区明度分区
        .background(DesignTokens.sidebarBackground)
        // 切到「完全放权」的二次确认：仅在确认后才 updateProfile；取消则 Picker 回显原模式
        .confirmationDialog("⚠️ 完全放权", isPresented: $showAutoConfirm, titleVisibility: .visible) {
            Button("确定开启", role: .destructive) {
                if cfg.planMode {
                    showPlanAutoConfirm = true
                } else {
                    enableAuto()
                }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("agent 可直接修改、删除文件并执行任意命令，不再逐条征求你的同意。确定开启？")
        }
        .confirmationDialog("计划模式与完全放权", isPresented: $showPlanAutoConfirm, titleVisibility: .visible) {
            Button("同时关闭并放权", role: .destructive) {
                vm.updateProfile(fields: ["plan_mode": false, "permission_mode": "auto"]) {
                    $0.planMode = false
                    $0.permissionMode = "auto"
                }
            }
            Button("仅开启放权（保持计划模式）") { enableAuto() }
            Button("取消", role: .cancel) {}
        } message: {
            Text("计划模式会盖住完全放权：Claude 每步仍需审批。是否同时关闭计划模式？")
        }
    }

    // MARK: - 折叠行

    private var collapsedRow: some View {
        Button {
            withAnimation(.easeInOut(duration: 0.2)) { expanded.toggle() }
        } label: {
            HStack(spacing: 6) {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        if cfg.planMode {
                            chip("计划模式", icon: "list.bullet.clipboard.fill", prominent: true)
                        }
                        if cfg.swarmMode {
                            chip("Swarm", icon: "point.3.connected.trianglepath.dotted", prominent: true)
                        }
                        chip(permissionLabel, icon: "hand.raised")
                        chip(shortModel, icon: "cpu")
                        if !cfg.goalObjective.isEmpty {
                            chip("目标模式", icon: "scope", prominent: true)
                        }
                        if vm.agentConfig == nil {
                            Text("配置加载中…")
                                .font(.caption2)
                                .foregroundColor(DesignTokens.textTertiary)
                        }
                    }
                }
                Image(systemName: expanded ? "chevron.up" : "chevron.down")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textTertiary)
            }
            .padding(.horizontal)
            .padding(.vertical, 6)
        }
        .buttonStyle(.plain)
    }

    private func chip(_ text: String, icon: String, prominent: Bool = false) -> some View {
        Label(text, systemImage: icon)
            .font(.caption.weight(.medium))
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .foregroundColor(prominent ? .white : Theme.primary)
            .background {
                // chip 化：选中/突出用纯色品牌点缀，普通用玻璃底（渐变仅保留给主按钮/左条/调度描边/Logo 徽标）
                if prominent {
                    Capsule().fill(DesignTokens.brandAccent)
                } else {
                    Capsule().fill(DesignTokens.glassFill)
                }
            }
            .overlay(Capsule().strokeBorder(prominent ? Color.clear : DesignTokens.glassStroke, lineWidth: 1))
            .clipShape(Capsule())
    }

    private var permissionLabel: String {
        // 计划模式会接管权限档（bridge 直接映射 plan，权限选择不生效）——标注避免误以为映射错误
        let suffix = cfg.planMode ? "（计划接管）" : ""
        switch cfg.permissionMode {
        case "manual": return "权限: 每步确认" + suffix
        case "yolo": return "权限: 常规自动" + suffix
        case "auto": return "权限: 完全放权（危险）" + suffix
        default: return "权限: \(cfg.permissionMode)" + suffix // 未知值原样展示
        }
    }

    /// 「常规自动」的后端差异说明（GET /api/v1/meta 的 server；失败/未知按 kimi 通用文案）
    private var yoloPickerLabel: String {
        switch vm.serverType {
        case "claude": return "常规自动（只自动接受编辑）"
        case "codex": return "常规自动（失败才询问）"
        default: return "常规自动（敏感仍询问）"
        }
    }

    private var shortModel: String {
        // 未选模型：桥主机 CLI 走自身默认路由，如实标注（全局默认 k3 只对官方 kimi 主机生效）
        if cfg.model.isEmpty {
            return vm.serverType == "kimi" ? "默认" : "默认（CLI 自动）"
        }
        return cfg.model.components(separatedBy: "/").last ?? cfg.model
    }

    // MARK: - 展开面板

    private var expandedPanel: some View {
        VStack(alignment: .leading, spacing: 14) {
            // 计划模式 / Swarm
            HStack(spacing: 16) {
                Toggle(isOn: planBinding) {
                    Label("计划模式", systemImage: "list.bullet.clipboard.fill")
                        .font(.subheadline.weight(cfg.planMode ? .bold : .regular))
                }
                .toggleStyle(.button)
                .tint(cfg.planMode ? Theme.primary : .secondary)

                Toggle(isOn: swarmBinding) {
                    Label("Swarm", systemImage: "point.3.connected.trianglepath.dotted")
                        .font(.subheadline)
                }
                .toggleStyle(.button)
                .tint(cfg.swarmMode ? Theme.primary : .secondary)
            }

            // 权限模式
            VStack(alignment: .leading, spacing: 6) {
                Text("权限模式")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                Picker("权限模式", selection: permissionBinding) {
                    Text("每步确认").tag("manual")
                    Text(yoloPickerLabel).tag("yolo")
                    Text("完全放权（危险）").tag("auto")
                }
                .pickerStyle(.segmented)
            }

            // 模型
            VStack(alignment: .leading, spacing: 6) {
                Text("模型")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                Picker("模型", selection: modelBinding) {
                    ForEach(modelOptions, id: \.id) { opt in
                        Text(opt.label).tag(opt.id)
                    }
                }
                .pickerStyle(.menu)
                .tint(Theme.primary)
            }

            // 目标模式
            VStack(alignment: .leading, spacing: 8) {
                Text("目标模式")
                    .font(.caption)
                    .foregroundColor(DesignTokens.textSecondary)
                if cfg.goalObjective.isEmpty {
                    HStack {
                        TextField("输入目标（Goal）…", text: $goalInput)
                            .textFieldStyle(.roundedBorder)
                            .font(.subheadline)
                        Button("设定") { setGoal() }
                            .buttonStyle(COTYKPrimaryButtonStyle())
                            .disabled(goalInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                      || vm.profileSaving)
                    }
                } else {
                    Text(cfg.goalObjective)
                        .font(.caption)
                        .foregroundColor(DesignTokens.textSecondary)
                        .lineLimit(2)
                    HStack(spacing: 10) {
                        goalControlButton("暂停", "pause.circle", "pause")
                        goalControlButton("恢复", "play.circle", "resume")
                        goalControlButton("取消", "xmark.circle", "cancel")
                    }
                }
            }

            if vm.profileSaving {
                HStack(spacing: 6) {
                    ProgressView().scaleEffect(0.7)
                    Text("保存中…").font(.caption2).foregroundColor(DesignTokens.textTertiary)
                }
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 12)
        .disabled(vm.agentConfig == nil)
    }

    // MARK: - 绑定与动作

    private var planBinding: Binding<Bool> {
        Binding(get: { cfg.planMode }, set: { on in
            vm.updateProfile(fields: ["plan_mode": on]) { $0.planMode = on }
        })
    }

    private var swarmBinding: Binding<Bool> {
        Binding(get: { cfg.swarmMode }, set: { on in
            vm.updateProfile(fields: ["swarm_mode": on]) { $0.swarmMode = on }
        })
    }

    /// 切到 auto（完全放权）不立即生效：先弹二次确认，确认后才 updateProfile；
    /// 取消则什么也不做，Picker 绑定 get 仍读 cfg.permissionMode，自然回显原模式
    private var permissionBinding: Binding<String> {
        Binding(get: { cfg.permissionMode }, set: { mode in
            guard mode != cfg.permissionMode else { return }
            if mode == "auto" {
                showAutoConfirm = true
            } else {
                vm.updateProfile(fields: ["permission_mode": mode]) { $0.permissionMode = mode }
            }
        })
    }

    private func enableAuto() {
        vm.updateProfile(fields: ["permission_mode": "auto"]) { $0.permissionMode = "auto" }
    }

    private var modelBinding: Binding<String> {
        Binding(get: {
            // 桥主机：空 model 是合法选项（跟随 CLI 默认），原样返回；
            // 官方 kimi 主机：空仍映射全局默认，行为不变
            vm.serverType == "kimi" && cfg.model.isEmpty ? Constants.defaultModel : cfg.model
        }, set: { m in
            vm.updateProfile(fields: ["model": m]) { $0.model = m }
        })
    }

    /// 模型选项：桥主机首位「跟随 CLI 默认」（空值）；服务端动态列表（display_name 优先，标注上下文上限）；
    /// 拉取失败/为空回退 Constants.availableModels 预设；
    /// 当前选中模型不在列表时补进去，避免 Picker 选中态落空
    private var modelOptions: [(id: String, label: String)] {
        var opts: [(id: String, label: String)]
        // 桥主机首位提供「跟随 CLI 默认」（空值，bridge 不下发 --model）；官方 kimi 不出现
        if vm.serverType != "kimi" {
            opts = [(id: "", label: "跟随 CLI 默认")]
        } else {
            opts = []
            if vm.serverModels.isEmpty {
                opts = Constants.availableModels.map { m in
                    (id: m, label: m.components(separatedBy: "/").last ?? m)
                }
        } else {
                opts = vm.serverModels.map { item in
                    var label = item.displayName.isEmpty
                        ? (item.id.components(separatedBy: "/").last ?? item.id)
                        : item.displayName
                    if item.maxContextSize > 0 {
                        label += "（上下文 \(item.maxContextSize / 1024)k）"
                    }
                    return (id: item.id, label: label)
                }
            }
        }
        let current = modelBinding.wrappedValue
        if !current.isEmpty && !opts.contains(where: { $0.id == current }) {
            opts.append((id: current, label: current.components(separatedBy: "/").last ?? current))
        }
        return opts
    }

    private func setGoal() {
        let goal = goalInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !goal.isEmpty else { return }
        vm.updateProfile(fields: ["goal_objective": goal]) { $0.goalObjective = goal }
        goalInput = ""
    }

    private func goalControlButton(_ title: String, _ icon: String, _ action: String) -> some View {
        Button {
            // goal_control 是控制命令，不回显；本地状态等服务端 profile 反映
            vm.updateProfile(fields: ["goal_control": action]) { cfg in
                if action == "cancel" { cfg.goalObjective = "" }
            }
        } label: {
            Label(title, systemImage: icon)
                .font(.caption.weight(.medium))
                .foregroundColor(action == "cancel" ? Theme.error : Theme.primary)
        }
        .buttonStyle(COTYKGlassButtonStyle())
        .disabled(vm.profileSaving)
    }
}
