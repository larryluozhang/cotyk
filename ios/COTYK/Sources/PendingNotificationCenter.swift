import Foundation
import UserNotifications

extension Notification.Name {
    /// 点击系统通知（待审批/待回答）：userInfo 带 sessionId/title/profileId，MainView 监听并导航进入该会话
    static let kimiOpenSession = Notification.Name("kimiOpenSession")
}

/// 待审批/待回答系统通知中心：
/// - 数据源：会话内审批/问答轮询（ChatViewModel.loadPending，id 前缀 approval-/question-）
///   与会话列表刷新（MainView，id 前缀 list:）；
/// - 按 id 进程内去重；pending 消失时从去重集合移除（reconcile），再次出现重新通知；
/// - 首次发通知前请求一次授权；前台也弹横幅（willPresent 返回 [.banner, .sound, .list]）；
/// - 点击通知广播 .kimiOpenSession（userInfo: sessionId/title/profileId），MainView 导航进入对应会话。
/// 注意：本地通知由轮询驱动，仅 app 运行期间送达（设置页亦有说明）。
final class PendingNotificationCenter: NSObject, UNUserNotificationCenterDelegate {
    static let shared = PendingNotificationCenter()

    /// 已通知过的 pending id 去重集合（进程内；pending 消失即移除，见 reconcile）
    private var notified: Set<String> = []
    /// 授权只请求一次（首次发通知前）
    private var didRequestAuth = false

    private override init() {
        super.init()
        UNUserNotificationCenter.current().delegate = self
    }

    /// 发现新的待审批/待回答：去重后发本地通知（立即送达）。
    /// kind: "approval"（需要审批）/ "question"（待回答）；body 为工具/动作摘要
    func notifyNewPending(id: String, kind: String, sessionId: String, sessionTitle: String,
                          body: String, profileId: String? = nil) {
        guard !id.isEmpty, !notified.contains(id) else { return }
        notified.insert(id)
        if !didRequestAuth {
            didRequestAuth = true
            UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
        }
        let content = UNMutableNotificationContent()
        content.title = (kind == "approval" ? "需要审批：" : "待回答：") + sessionTitle
        content.body = body
        content.sound = .default
        content.userInfo = ["sessionId": sessionId, "title": sessionTitle]
        if let profileId = profileId { content.userInfo["profileId"] = profileId }
        // trigger = nil：立即送达；未授权时系统静默丢弃
        let req = UNNotificationRequest(identifier: id, content: content, trigger: nil)
        UNUserNotificationCenter.current().add(req)
    }

    /// 调和去重集合：prefix 区分来源（"approval-" / "question-" / "list:"），
    /// 只保留该来源当前仍 pending 的 id；已消失的移除，再次出现会重新通知
    func reconcile(prefix: String, activeIds: Set<String>) {
        notified = notified.filter { id in
            id.hasPrefix(prefix) ? activeIds.contains(id) : true
        }
    }

    // MARK: - UNUserNotificationCenterDelegate

    /// 前台也显示横幅 + 声音 + 通知中心列表
    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound, .list])
    }

    /// 点击通知：广播 .kimiOpenSession，MainView 监听并导航进入对应会话
    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let info = response.notification.request.content.userInfo
        if let sid = info["sessionId"] as? String, !sid.isEmpty {
            let title = info["title"] as? String ?? ""
            var userInfo: [String: Any] = ["sessionId": sid, "title": title]
            if let profileId = info["profileId"] as? String { userInfo["profileId"] = profileId }
            DispatchQueue.main.async {
                NotificationCenter.default.post(name: .kimiOpenSession, object: nil,
                                                userInfo: userInfo)
            }
        }
        completionHandler()
    }
}
