import Foundation

/// 账本（task-ledger）端错误：HTTP 非 200 或服务端 detail 消息
struct LedgerError: LocalizedError {
    let httpCode: Int
    let message: String
    var errorDescription: String? { message }
}

// MARK: - 数据模型（对齐 Android Api.kt）

/// G1.5 风险命中明细（risk_report.hits 前 3 条）
struct RiskHit {
    let check: String
    let severity: String
    let detail: String
}

/// 待处理收件箱条目（GET /api/v1/inbox，无鉴权，Tailscale 内网）
struct InboxItem: Identifiable {
    let kind: String
    let severity: String
    let attemptId: String
    let taskId: String
    let taskTitle: String
    let status: String
    let hostId: String
    let sessionId: String
    let headSha: String
    let targetBranch: String
    let mrPrefix: String
    let sessionKey: String
    let approvalToken: String
    let approvalExpiresAt: String
    let riskTier: String
    let riskHits: [RiskHit]
    let g15Token: String
    let g15ExpiresAt: String
    let planId: String
    let objective: String
    let runMode: String
    let runAt: String
    let assignedRoute: String
    let reason: String
    let stageCount: Int
    let count: Int
    let blocked: Bool
    let raw: [String: Any]

    /// 账本条目无全局唯一 id 字段：kind+task_id+attempt_id 组合区分（sheet(item:) 需要）
    var id: String { "\(kind)|\(taskId)|\(attemptId)" }
}

struct InboxCounts {
    var mergeApprovals = 0
    var g15Approvals = 0
    var blockedTasks = 0
    var lostAttempts = 0
    var leaseExpiredAttempts = 0
}

struct InboxResponse {
    let counts: InboxCounts
    let items: [InboxItem]
}

/// 创意箱条目（GET /api/v1/ideas）：原文留档，不改写
struct IdeaItem {
    let id: String
    let content: String
    let source: String
    let createdAt: String
    let status: String
}

/// 计划节点（GET /api/v1/plans 的 nodes 数组项）
struct PlanNode {
    let nodeId: String
    let stageKey: String
    let title: String
    let status: String
    let host: String
    let backend: String
    let assignedRoute: String
}

/// 计划卡条目：GET /api/v1/plans 列表项；端点缺席时由 /inbox 计划卡降级合成
struct PlanItem: Identifiable {
    let planId: String
    let objective: String
    let status: String
    let runMode: String
    let runAt: String
    let assignedRoute: String
    let stageCount: Int
    let blocked: Bool
    let reason: String
    let approvalToken: String
    let nodes: [PlanNode]
    let gateOverall: String

    var id: String { planId }
}

/// 启动计划结果：409 缺项解析为 missing 列表弹给用户
struct PlanStartResult {
    let ok: Bool
    let message: String
    let missing: [String]
}

// MARK: - API

enum LedgerAPI {
    /// 解析 G1.5 过期时间（ISO8601，可能带时区偏移）
    static func isG15Expired(_ item: InboxItem, now: Date = Date()) -> Bool {
        guard !item.g15ExpiresAt.isEmpty else { return false }
        let formats = ["yyyy-MM-dd'T'HH:mm:ssZZZZZ", "yyyy-MM-dd'T'HH:mm:ss.SSSZZZZZ"]
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        for f in formats {
            df.dateFormat = f
            if let d = df.date(from: item.g15ExpiresAt) { return d < now }
        }
        return false
    }

    /// 解析 InboxItem（兼容未知 kind：raw 保留原始 JSON）
    static func parseInboxItem(_ e: [String: Any]) -> InboxItem {
        let hits = (e["risk_report"] as? [String: Any])?["hits"] as? [[String: Any]] ?? []
        return InboxItem(
            kind: e["kind"] as? String ?? "",
            severity: e["severity"] as? String ?? "",
            attemptId: e["attempt_id"] as? String ?? "",
            taskId: e["task_id"] as? String ?? "",
            taskTitle: e["task_title"] as? String ?? "",
            status: e["status"] as? String ?? "",
            hostId: e["host_id"] as? String ?? "",
            sessionId: e["session_id"] as? String ?? "",
            headSha: e["head_sha"] as? String ?? "",
            targetBranch: e["target_branch"] as? String ?? "",
            mrPrefix: e["mr_prefix"] as? String ?? "",
            sessionKey: e["session_key"] as? String ?? "",
            approvalToken: e["approval_token"] as? String ?? "",
            approvalExpiresAt: e["approval_expires_at"] as? String ?? "",
            riskTier: (e["risk_report"] as? [String: Any])?["tier"] as? String ?? "",
            riskHits: hits.prefix(3).map {
                RiskHit(check: $0["check"] as? String ?? "",
                        severity: $0["severity"] as? String ?? "",
                        detail: $0["detail"] as? String ?? "")
            },
            g15Token: e["g15_token"] as? String ?? "",
            g15ExpiresAt: e["g15_expires_at"] as? String ?? "",
            planId: e["plan_id"] as? String ?? "",
            objective: e["objective"] as? String ?? "",
            runMode: e["run_mode"] as? String ?? "",
            runAt: e["run_at"] as? String ?? "",
            assignedRoute: e["assigned_route"] as? String ?? "",
            reason: e["reason"] as? String ?? "",
            stageCount: (e["stage_count"] as? NSNumber)?.intValue ?? 0,
            count: (e["count"] as? NSNumber)?.intValue ?? 0,
            blocked: e["blocked"] as? Bool ?? false,
            raw: e
        )
    }

    /// 拉取待处理收件箱：GET {base}/api/v1/inbox（无鉴权），响应顶层为 {counts, items}（非 {code,data} 信封）
    static func fetchInbox(baseUrl: String) async throws -> InboxResponse {
        let obj = try await rawGet(baseUrl, "/api/v1/inbox")
        let c = obj["counts"] as? [String: Any] ?? [:]
        let counts = InboxCounts(
            mergeApprovals: (c["merge_approvals"] as? NSNumber)?.intValue ?? 0,
            g15Approvals: (c["g15_approvals"] as? NSNumber)?.intValue ?? 0,
            blockedTasks: (c["blocked_tasks"] as? NSNumber)?.intValue ?? 0,
            lostAttempts: (c["lost_attempts"] as? NSNumber)?.intValue ?? 0,
            leaseExpiredAttempts: (c["lease_expired_attempts"] as? NSNumber)?.intValue ?? 0)
        let items = (obj["items"] as? [[String: Any]] ?? []).map(parseInboxItem)
        return InboxResponse(counts: counts, items: items)
    }

    /// 批准合并：POST /api/v1/approve {mr_prefix, token}（inbox 下发的一次性凭证）
    static func approveInbox(mrPrefix: String, token: String, baseUrl: String) async throws {
        try await rawPost(baseUrl, "/api/v1/approve",
                          ["mr_prefix": mrPrefix, "token": token])
    }

    /// G1.5 二次批准（FIX-27a 对齐）：POST /api/v1/approve {mr_prefix, token, kind:"g15_approval"}
    static func approveG15(mrPrefix: String, token: String, baseUrl: String) async throws {
        try await rawPost(baseUrl, "/api/v1/approve",
                          ["mr_prefix": mrPrefix, "token": token, "kind": "g15_approval"])
    }

    /// 任务动作：POST /api/v1/tasks/{prefix}/action {"action":...}（redispatch/cancel/takeover）
    static func taskAction(taskPrefix: String, action: String, baseUrl: String) async throws {
        try await rawPost(baseUrl, "/api/v1/tasks/\(taskPrefix)/action", ["action": action])
    }

    /// 拉取创意列表：GET /api/v1/ideas?status=inbox|triaged|planned|rejected
    static func fetchIdeas(status: String?, baseUrl: String) async throws -> [IdeaItem] {
        var path = "/api/v1/ideas"
        if let status, !status.isEmpty { path += "?status=\(status)" }
        let obj = try await rawGet(baseUrl, path)
        let items = obj["items"] as? [[String: Any]] ?? []
        return items.map {
            IdeaItem(id: $0["id"] as? String ?? "",
                     content: $0["content"] as? String ?? "",
                     source: $0["source"] as? String ?? "",
                     createdAt: $0["created_at"] as? String ?? "",
                     status: $0["status"] as? String ?? "inbox")
        }
    }

    /// 新增创意：POST /api/v1/ideas {content, source}，原文不改写
    static func createIdea(content: String, source: String, baseUrl: String) async throws {
        try await rawPost(baseUrl, "/api/v1/ideas", ["content": content, "source": source])
    }

    /// 批量分诊：POST /api/v1/ideas/triage {ids, action: keep|merge|plan|reject, task_title?}
    static func triageIdeas(ids: [String], action: String, taskTitle: String?, baseUrl: String) async throws {
        var body: [String: Any] = ["ids": ids, "action": action]
        if let taskTitle, !taskTitle.trimmingCharacters(in: .whitespaces).isEmpty {
            body["task_title"] = taskTitle.trimmingCharacters(in: .whitespaces)
        }
        try await rawPost(baseUrl, "/api/v1/ideas/triage", body)
    }

    /// 计划列表：GET /api/v1/plans；端点未部署（404）抛 LedgerError(404)，调用方降级到 /inbox 计划卡
    static func fetchPlans(baseUrl: String) async throws -> [PlanItem] {
        let obj = try await rawGet(baseUrl, "/api/v1/plans")
        return (obj["items"] as? [[String: Any]] ?? []).map(parsePlanItem)
    }

    static func parsePlanItem(_ e: [String: Any]) -> PlanItem {
        let nodes = (e["nodes"] as? [[String: Any]] ?? []).map {
            PlanNode(nodeId: $0["node_id"] as? String ?? "",
                     stageKey: $0["stage_key"] as? String ?? "",
                     title: $0["title"] as? String ?? "",
                     status: $0["status"] as? String ?? "",
                     host: $0["host"] as? String ?? "",
                     backend: $0["backend"] as? String ?? "",
                     assignedRoute: $0["assigned_route"] as? String ?? "")
        }
        return PlanItem(
            planId: e["plan_id"] as? String ?? e["id"] as? String ?? "",
            objective: e["objective"] as? String ?? "",
            status: e["status"] as? String ?? "",
            runMode: e["run_mode"] as? String ?? "",
            runAt: e["run_at"] as? String ?? "",
            assignedRoute: e["assigned_route"] as? String ?? "",
            stageCount: (e["stage_count"] as? NSNumber)?.intValue ?? nodes.count,
            blocked: e["blocked"] as? Bool ?? false,
            reason: e["reason"] as? String ?? "",
            approvalToken: e["approval_token"] as? String ?? "",
            nodes: nodes,
            gateOverall: e["gate_overall"] as? String ?? "")
    }

    /// 从 /inbox 响应合成计划列表（GET /api/v1/plans 404 时的降级数据源）
    static func plansFromInbox(_ resp: InboxResponse) -> [PlanItem] {
        let order = ["awaiting_approval": 0, "materialized": 1]
        return resp.items
            .filter { ["plan_approval", "plan_item", "batch_merge"].contains($0.kind) }
            .map { e in
                PlanItem(
                    planId: e.planId,
                    objective: e.objective.isEmpty ? e.taskTitle : e.objective,
                    status: (e.kind == "plan_approval" || e.kind == "batch_merge") ? "awaiting_approval" : "materialized",
                    runMode: e.runMode,
                    runAt: e.runAt,
                    assignedRoute: e.assignedRoute,
                    stageCount: e.stageCount,
                    blocked: e.blocked,
                    reason: e.reason,
                    approvalToken: e.approvalToken,
                    nodes: [],
                    gateOverall: "")
            }
            .sorted { (order[$0.status] ?? 2) < (order[$1.status] ?? 2) }
    }

    /// 计划详情原始 JSON：GET /api/v1/plans/{prefix}；端点未部署返回 nil（详情页只读展示列表卡字段）
    static func fetchPlanDetail(prefix: String, baseUrl: String) async throws -> [String: Any]? {
        do {
            let obj = try await rawGet(baseUrl, "/api/v1/plans/\(prefix)")
            return (obj["plan"] as? [String: Any]) ?? (obj["data"] as? [String: Any]) ?? obj
        } catch let e as LedgerError where e.httpCode == 404 {
            return nil
        }
    }

    /// 计划审批：POST /api/v1/plans/{prefix}/action {action: approve|reject|revise, token, reason?}
    static func planAction(prefix: String, action: String, token: String, reason: String?, baseUrl: String) async throws {
        var body: [String: Any] = ["action": action, "token": token]
        let r = reason?.trimmingCharacters(in: .whitespaces) ?? ""
        if !r.isEmpty { body["reason"] = r }
        try await rawPost(baseUrl, "/api/v1/plans/\(prefix)/action", body)
    }

    /// 整批批准：POST /api/v1/plans/{prefix}/merge-batch {action: approve, token}
    static func mergeBatch(prefix: String, token: String, baseUrl: String) async throws {
        try await rawPost(baseUrl, "/api/v1/plans/\(prefix)/merge-batch",
                          ["action": "approve", "token": token])
    }

    /// 启动计划：POST /api/v1/plans/{prefix}/start；409 缺项解析为 missing 列表
    static func startPlan(prefix: String, baseUrl: String) async throws -> PlanStartResult {
        do {
            try await rawPost(baseUrl, "/api/v1/plans/\(prefix)/start", [:])
            return PlanStartResult(ok: true, message: "", missing: [])
        } catch let e as LedgerError where e.httpCode == 409 {
            // detail 可能是 {message, missing[]} 或纯字符串
            var message = "启动被拦"
            var missing: [String] = []
            if let data = e.message.data(using: .utf8),
               let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
               let detail = obj["detail"] {
                if let d = detail as? [String: Any] {
                    message = d["message"] as? String ?? message
                    missing = (d["missing"] as? [Any])?.map { "\($0)" } ?? []
                } else if let s = detail as? String {
                    message = s
                }
            } else {
                message = e.message
            }
            return PlanStartResult(ok: false, message: message, missing: missing)
        }
    }

    // MARK: - 内部（账本端点无鉴权、非 {code,data} 信封）

    private static func url(_ base: String, _ path: String) throws -> URL {
        var b = base.trimmingCharacters(in: .whitespaces)
        while b.hasSuffix("/") { b.removeLast() }
        guard let u = URL(string: b + path) else {
            throw LedgerError(httpCode: 0, message: "账本地址无效：\(base)")
        }
        return u
    }

    /// 账本端点的服务端错误消息：优先 {"detail": ...}，否则 body 摘要
    private static func serverMessage(_ code: Int, _ body: String) -> String {
        if let data = body.data(using: .utf8),
           let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
            if let d = obj["detail"] as? String { return d }
            if let d = obj["detail"] { return "\(d)" }
            if let m = obj["msg"] as? String { return m }
        }
        return "HTTP \(code): \(body.prefix(200))"
    }

    private static func rawGet(_ base: String, _ path: String) async throws -> [String: Any] {
        var req = URLRequest(url: try url(base, path), timeoutInterval: 15)
        req.httpMethod = "GET"
        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? -1
        let text = String(data: data, encoding: .utf8) ?? ""
        guard code == 200 else {
            throw LedgerError(httpCode: code, message: serverMessage(code, text))
        }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    private static func rawPost(_ base: String, _ path: String, _ body: [String: Any]) async throws {
        var req = URLRequest(url: try url(base, path), timeoutInterval: 15)
        req.httpMethod = "POST"
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? -1
        let text = String(data: data, encoding: .utf8) ?? ""
        guard code == 200 || code == 204 else {
            throw LedgerError(httpCode: code, message: serverMessage(code, text))
        }
    }
}
