import Foundation

/// AND-RT-06 对齐：实时性 KPI 四时间戳埋点（server_event_at / client_received_at /
/// client_applied_at / client_rendered_at），环形缓冲最近 200 条，设置页调试卡查看/导出。
/// 覆盖两条路径：bridge（WS 帧）与 poll（轮询对账）。
enum KpiRecorder {
    static let capacity = 200

    struct KpiRecord {
        let id: Int
        let path: String        // "bridge" | "poll"
        let event: String       // "frame"/"turn.state"/"history" 等
        let serverEventAt: Date
        let clientReceivedAt: Date
        var clientAppliedAt: Date
        var clientRenderedAt: Date?
    }

    private static let lock = NSLock()
    private static var buffer: [KpiRecord] = []
    private static var pendingRender: [KpiRecord] = []
    private static var nextId = 1

    /// 事件到达（WS 帧解出或轮询返回），默认 applied=received；渲染点显式 markRendered
    static func begin(path: String, event: String, serverEventAt: Date? = nil) -> KpiRecord {
        let now = Date()
        var rec = KpiRecord(id: 0, path: path, event: event,
                            serverEventAt: serverEventAt ?? now,
                            clientReceivedAt: now, clientAppliedAt: now, clientRenderedAt: nil)
        lock.lock()
        let id = nextId
        nextId += 1
        rec = KpiRecord(id: id, path: rec.path, event: rec.event,
                        serverEventAt: rec.serverEventAt, clientReceivedAt: rec.clientReceivedAt,
                        clientAppliedAt: rec.clientAppliedAt, clientRenderedAt: nil)
        buffer.append(rec)
        if buffer.count > capacity { buffer.removeFirst(buffer.count - capacity) }
        pendingRender.append(rec)
        lock.unlock()
        return rec
    }

    /// 按 path+event 匹配最早一条未渲染记录打 rendered_at（ChatView 渲染点调用）
    static func markRendered(path: String, event: String) {
        let now = Date()
        lock.lock()
        if let idx = pendingRender.firstIndex(where: { $0.path == path && $0.event == event }) {
            pendingRender.remove(at: idx)
            if let b = buffer.firstIndex(where: { $0.path == path && $0.event == event && $0.clientRenderedAt == nil }) {
                buffer[b].clientRenderedAt = now
            }
        }
        lock.unlock()
    }

    static func snapshot() -> [KpiRecord] {
        lock.lock(); defer { lock.unlock() }
        return buffer
    }

    /// 导出文本（展示时间统一北京时间，查看方处理）
    static func exportText() -> String {
        let df = DateFormatter()
        df.dateFormat = "MM-dd HH:mm:ss.SSS"
        df.timeZone = TimeZone(identifier: "Asia/Shanghai")
        func f(_ t: Date?) -> String { t.map { df.string(from: $0) } ?? "-" }
        var lines = ["KPI 四时间戳（最近 \(snapshot().count) 条，北京时间）",
                     "path\tevent\tserver_event_at\tclient_received_at\tclient_applied_at\tclient_rendered_at"]
        for r in snapshot() {
            lines.append("\(r.path)\t\(r.event)\t\(f(r.serverEventAt))\t\(f(r.clientReceivedAt))\t\(f(r.clientAppliedAt))\t\(f(r.clientRenderedAt))")
        }
        return lines.joined(separator: "\n")
    }
}
