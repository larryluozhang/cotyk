import Foundation
import Combine

/// 主机档案存储：列表/选中项/杂项偏好存 UserDefaults，token 存 Keychain。
/// 首次运行播种两条预置档案（token 留空，由用户在设置页填写）。
@MainActor
final class ProfileStore: ObservableObject {
    @Published private(set) var profiles: [HostProfile] = []
    @Published var activeProfileId: String? {
        didSet { defaults.set(activeProfileId, forKey: Keys.active) }
    }
    /// 档案内容（名称/URL/token）变化时 +1，供 GateView 重新探测
    @Published private(set) var revision = 0

    @Published var voiceEnabled: Bool {
        didSet { defaults.set(voiceEnabled, forKey: Keys.voice) }
    }
    @Published var model: String {
        didSet { defaults.set(model, forKey: Keys.model) }
    }
    /// 空闲自动刷新间隔（秒）：0=关闭，30/60（默认）/300；
    /// 驱动空闲历史调和轮询与会话列表定时刷新（busy 轮询固定 15s、审批/问答轮询不受影响）
    @Published var refreshIntervalSec: Int {
        didSet { defaults.set(refreshIntervalSec, forKey: Keys.refreshInterval) }
    }
    /// 搜索范围：false=仅标题（默认，快），true=标题+消息内容（慢，逐会话拉消息）
    @Published var searchContent: Bool {
        didSet { defaults.set(searchContent, forKey: Keys.searchContent) }
    }
    /// 账本（task-ledger）地址覆写：空=跟随当前主机（同 host 换 :9300 端口，对齐 Android Prefs.inboxUrl）
    @Published var inboxUrlOverride: String {
        didSet { defaults.set(inboxUrlOverride, forKey: Keys.inboxUrl) }
    }
    var lastWorkspaceId: String? {
        get { defaults.string(forKey: Keys.workspace) }
        set { defaults.set(newValue, forKey: Keys.workspace) }
    }
    /// 上次自动检查更新的时间（启动时 24h 节流用）
    var lastUpdateCheck: Date? {
        get { defaults.object(forKey: Keys.updateCheck) as? Date }
        set { defaults.set(newValue, forKey: Keys.updateCheck) }
    }

    private let defaults = UserDefaults.standard

    private enum Keys {
        static let profiles = "host_profiles"
        static let active = "active_profile_id"
        static let voice = "voice_enabled"
        static let model = "model"
        static let refreshInterval = "refresh_interval_sec"
        static let searchContent = "search_content"
        static let workspace = "last_workspace_id"
        static let updateCheck = "last_update_check"
        static let inboxUrl = "inbox_url"
        static let seeded = "seeded_v3"
    }

    static let presets: [HostProfile] = [
        HostProfile(id: "preset-server", name: "我的服务器", url: "http://127.0.0.1:58627"),
        HostProfile(id: "preset-mac", name: "我的 Mac", url: "http://127.0.0.1:58627"),
        HostProfile(id: "preset-backup", name: "备用主机", url: "http://127.0.0.1:58627")
    ]

    init() {
        let defaults = UserDefaults.standard
        if !defaults.bool(forKey: Keys.seeded) {
            defaults.set(true, forKey: Keys.seeded)
            // 合并播种：只补充缺失的预置档案，保留用户已有/改过的档案
            var existing: [HostProfile] = []
            if let data = defaults.data(forKey: Keys.profiles),
               let list = try? JSONDecoder().decode([HostProfile].self, from: data) {
                existing = list
            }
            let missing = Self.presets.filter { p in !existing.contains { $0.id == p.id } }
            if let data = try? JSONEncoder().encode(existing + missing) {
                defaults.set(data, forKey: Keys.profiles)
            }
        }
        var loaded: [HostProfile] = []
        if let data = defaults.data(forKey: Keys.profiles),
           let list = try? JSONDecoder().decode([HostProfile].self, from: data) {
            loaded = list
        }
        profiles = loaded
        activeProfileId = defaults.string(forKey: Keys.active) ?? loaded.first?.id
        voiceEnabled = defaults.object(forKey: Keys.voice) as? Bool ?? true
        let m = defaults.string(forKey: Keys.model) ?? ""
        model = m.trimmingCharacters(in: .whitespaces).isEmpty ? Constants.defaultModel : m
        // 非法/缺失值回退默认 60s
        let r = defaults.object(forKey: Keys.refreshInterval) as? Int ?? 60
        refreshIntervalSec = [0, 30, 60, 300].contains(r) ? r : 60
        searchContent = defaults.object(forKey: Keys.searchContent) as? Bool ?? false
        inboxUrlOverride = defaults.string(forKey: Keys.inboxUrl) ?? ""
    }

    /// 运行时账本基址：覆写优先；默认跟随当前主机 URL，端口换成账本服务端口 :9300
    var inboxURL: String {
        let override = inboxUrlOverride.trimmingCharacters(in: .whitespaces)
        if !override.isEmpty {
            var o = override
            while o.hasSuffix("/") { o.removeLast() }
            return o
        }
        var u = serverURL
        // 去掉 "http://" 前缀里唯一可能的其他冒号位置：端口段
        if let schemeEnd = u.range(of: "://") {
            let hostPart = u[schemeEnd.upperBound...]
            if let colon = hostPart.lastIndex(of: ":"),
               let _ = Int(hostPart[u.index(after: colon)...]) {
                u = String(u[..<colon]) // hostPart 的 colon 与 u 下标同源（Substring）
            }
        }
        if !u.hasSuffix(":9300") { u += ":9300" }
        return u
    }

    var activeProfile: HostProfile? {
        profiles.first { $0.id == activeProfileId } ?? profiles.first
    }

    var serverURL: String {
        var u = (activeProfile?.url ?? "").trimmingCharacters(in: .whitespaces)
        while u.hasSuffix("/") { u.removeLast() }
        return u
    }

    /// Token 清洗：去掉所有空白字符（含 \n \r \t 空格）。
    /// trimmingCharacters 只去首尾，从卡片/终端复制常把换行带进 token 中段，
    /// 会导致 Authorization 请求头非法（Unexpected char 0x0a）。
    static func sanitizeToken(_ s: String) -> String {
        String(s.unicodeScalars.filter { !CharacterSet.whitespacesAndNewlines.contains($0) })
    }

    var token: String {
        guard let id = activeProfile?.id else { return "" }
        return Self.sanitizeToken(KeychainStore.token(for: id))
    }

    func token(for profile: HostProfile) -> String {
        Self.sanitizeToken(KeychainStore.token(for: profile.id))
    }

    func upsert(_ profile: HostProfile, token: String) {
        var list = profiles
        if let idx = list.firstIndex(where: { $0.id == profile.id }) {
            list[idx] = profile
        } else {
            list.append(profile)
        }
        saveProfiles(list)
        profiles = list
        KeychainStore.setToken(Self.sanitizeToken(token), for: profile.id)
        if activeProfileId == nil { activeProfileId = profile.id }
        revision += 1
    }

    /// 导入服务器建档：同 URL 已有档案则更新名称/token（不新建），否则新建 import-<时间戳> 档案；均设为当前主机
    @discardableResult
    func importServer(name: String, url: String, token: String) -> HostProfile {
        let profile: HostProfile
        if let existing = profiles.first(where: { $0.url == url }) {
            profile = HostProfile(id: existing.id, name: name, url: url)
        } else {
            profile = HostProfile(id: "import-\(Int(Date().timeIntervalSince1970))", name: name, url: url)
        }
        upsert(profile, token: token)
        setActive(profile)
        return profile
    }

    func delete(_ profile: HostProfile) {
        let list = profiles.filter { $0.id != profile.id }
        saveProfiles(list)
        profiles = list
        KeychainStore.deleteToken(for: profile.id)
        if activeProfileId == profile.id {
            activeProfileId = list.first?.id
        }
        revision += 1
    }

    func setActive(_ profile: HostProfile) {
        activeProfileId = profile.id
        revision += 1
    }

    /// 统一会话列表打开跨主机会话：只切换凭据上下文，不 bump revision 重建 MainView。
    /// 设置页手动切主机仍走 setActive，保留重新门控行为。
    func setActiveForSession(_ profile: HostProfile) {
        activeProfileId = profile.id
    }

    // MARK: - 持久化

    private func saveProfiles(_ list: [HostProfile]) {
        if let data = try? JSONEncoder().encode(list) {
            defaults.set(data, forKey: Keys.profiles)
        }
    }
}
