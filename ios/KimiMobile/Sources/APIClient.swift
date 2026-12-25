import Foundation

/// REST 错误。服务端可能把业务错误包在 HTTP 200 里（{"code":4xxxx,"msg":...}），统一在这里解析。
struct APIError: LocalizedError {
    let httpCode: Int
    let message: String
    /// 信封业务错误码（HTTP 200 且 code != 0 时为该 code，如 40910/40990/40991；HTTP 错误时为 nil）
    var code: Int? = nil
    /// 信封 data（如 40990 携带的 operationId/state），无则为空字典
    var data: [String: Any]? = nil

    var isAuthError: Bool { httpCode == 401 || httpCode == 403 }

    var errorDescription: String? { message }
}

enum APIClient {
    /// healthz 探测（Gate 用），3 秒超时；返回是否 200
    static func healthz(server: String) async -> Bool {
        guard let url = URL(string: server + "/api/v1/healthz") else { return false }
        var req = URLRequest(url: url, timeoutInterval: 3)
        req.httpMethod = "GET"
        do {
            let (_, resp) = try await URLSession.shared.data(for: req)
            return (resp as? HTTPURLResponse)?.statusCode == 200
        } catch {
            return false
        }
    }

    // MARK: - 内部

    private static func request(server: String, token: String, path: String,
                                method: String = "GET", body: [String: Any]? = nil) throws -> URLRequest {
        guard let url = URL(string: server + path) else {
            throw APIError(httpCode: 0, message: "服务器地址无效：\(server)")
        }
        var req = URLRequest(url: url, timeoutInterval: 30)
        req.httpMethod = method
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        if let body = body {
            req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        return req
    }

    /// 解包 {"code":0,"data":...} 信封；code 非 0 视为业务错误
    private static func unwrap(_ data: Data, _ resp: URLResponse) throws -> [String: Any] {
        let code = (resp as? HTTPURLResponse)?.statusCode ?? -1
        let text = String(data: data, encoding: .utf8) ?? ""
        if code == 401 || code == 403 {
            throw APIError(httpCode: code, message: "Token 无效或已过期（HTTP \(code)）")
        }
        guard code == 200 else {
            throw APIError(httpCode: code, message: "HTTP \(code): \(text.prefix(200))")
        }
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        if let code0 = obj["code"] as? Int, code0 != 0 {
            let msg = obj["msg"] as? String ?? "服务器返回错误 code=\(code0)"
            throw APIError(httpCode: 200, message: msg, code: code0,
                           data: obj["data"] as? [String: Any])
        }
        return obj["data"] as? [String: Any] ?? [:]
    }

    // MARK: - 业务接口

    /// 会话 worktree 变更摘要（GET /api/v1/sessions/{id}/worktree?files_only=true，合并证据页用）
    struct WorktreeFile {
        let path: String
        let add: Int
        let del: Int
    }
    struct WorktreeSummary {
        let files: [WorktreeFile]
        let totalAdd: Int
        let totalDel: Int
    }
    static func worktreeSummary(server: String, token: String, sessionId: String) async throws -> WorktreeSummary {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/worktree?files_only=true")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let summary = d["summary"] as? [String: Any] ?? [:]
        let files = (summary["changed_files"] as? [[String: Any]] ?? []).map {
            WorktreeFile(path: $0["path"] as? String ?? "",
                         add: ($0["additions"] as? NSNumber)?.intValue ?? ($0["add"] as? NSNumber)?.intValue ?? 0,
                         del: ($0["deletions"] as? NSNumber)?.intValue ?? ($0["del"] as? NSNumber)?.intValue ?? 0)
        }
        return WorktreeSummary(files: files,
                               totalAdd: (summary["total_additions"] as? NSNumber)?.intValue ?? 0,
                               totalDel: (summary["total_deletions"] as? NSNumber)?.intValue ?? 0)
    }

    /// 服务器元信息（GET /api/v1/meta）→ data.server（"kimi"/"claude"/"codex" 桥接等）。
    /// 桥接端点可能无该接口/字段，调用方需容错（失败/缺失按 "kimi" 处理）
    static func getMeta(server: String, token: String) async throws -> String {
        let req = try request(server: server, token: token, path: "/api/v1/meta")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return d["server"] as? String ?? "kimi"
    }

    /// 拉服务端可用模型列表（GET /api/v1/models）→ data.items[]（provider/model/display_name/max_context_size）
    static func listModels(server: String, token: String) async throws -> [ModelItem] {
        let req = try request(server: server, token: token, path: "/api/v1/models")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let items = d["items"] as? [[String: Any]] ?? []
        return items.map { m in
            ModelItem(provider: m["provider"] as? String ?? "",
                      model: m["model"] as? String ?? "",
                      displayName: m["display_name"] as? String ?? "",
                      maxContextSize: (m["max_context_size"] as? NSNumber)?.intValue ?? 0)
        }.filter { !$0.model.isEmpty }
    }

    static func listWorkspaces(server: String, token: String) async throws -> [WorkspaceItem] {
        let req = try request(server: server, token: token, path: "/api/v1/workspaces")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let items = d["items"] as? [[String: Any]] ?? []
        return items.map { w in
            let root = w["root"] as? String ?? ""
            let name = (w["name"] as? String ?? "")
            return WorkspaceItem(id: w["id"] as? String ?? "",
                                 name: name.isEmpty ? root : name,
                                 root: root)
        }
    }

    static func listSessions(server: String, token: String) async throws -> [SessionItem] {
        // 三个布尔查询参数必填（服务端要求）。
        // 注意：不能带 busy=false，否则正在运行/卡审批的会话会被过滤掉（用户视角"会话丢失"）
        let path = "/api/v1/sessions?page_size=50&include_archive=false&exclude_empty=false&archived_only=false"
        let req = try request(server: server, token: token, path: path)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return parseSessionItems(d["items"] as? [[String: Any]] ?? [])
    }

    /// 解析会话列表 items[]（listSessions / listArchivedSessions / listDeletedSessions 共用）
    private static func parseSessionItems(_ items: [[String: Any]]) -> [SessionItem] {
        return items.map { s in
            var title = s["title"] as? String ?? ""
            if title.isEmpty { title = s["last_prompt"] as? String ?? "" }
            if title.isEmpty { title = "（未命名会话）" }
            return SessionItem(id: s["id"] as? String ?? "",
                               title: title,
                               updatedAt: s["updated_at"] as? String ?? "",
                               busy: s["busy"] as? Bool ?? false,
                               workspaceId: s["workspace_id"] as? String ?? "",
                               pendingInteraction: s["pending_interaction"] as? String ?? "none")
        }
    }

    /// 已归档会话列表（GET /api/v1/sessions?archived_only=true，官方 kimi 服务端与桥均支持）
    static func listArchivedSessions(server: String, token: String) async throws -> [SessionItem] {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions?page_size=50&archived_only=true")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return parseSessionItems(d["items"] as? [[String: Any]] ?? [])
    }

    /// 已删除会话列表（GET /api/v1/sessions?deleted_only=true，仅桥端点支持，可 :restore 恢复）
    static func listDeletedSessions(server: String, token: String) async throws -> [SessionItem] {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions?page_size=50&deleted_only=true")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return parseSessionItems(d["items"] as? [[String: Any]] ?? [])
    }

    /// scope 非空时随请求下发（bridge 支持 "title"=仅标题；官方 kimi 服务端不传该字段，由调用方过滤结果）
    static func searchSessions(server: String, token: String, query: String, scope: String = "") async throws -> [SessionItem] {
        var body: [String: Any] = ["query": query, "page_size": 20]
        if !scope.isEmpty { body["scope"] = scope }
        let req = try request(server: server, token: token, path: "/api/v1/search",
                              method: "POST", body: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let items = d["items"] as? [[String: Any]] ?? []
        return items.compactMap { item in
            let session = item["session"] as? [String: Any] ?? item
            let id = session["id"] as? String ?? item["session_id"] as? String ?? ""
            guard !id.isEmpty else { return nil }
            var title = session["title"] as? String ?? item["session_title"] as? String ?? ""
            if title.isEmpty { title = session["last_prompt"] as? String ?? "" }
            if title.isEmpty { title = "（未命名会话）" }
            let snippet = item["snippet"] as? String ?? ""
            return SessionItem(id: id,
                               title: title,
                               updatedAt: session["updated_at"] as? String ?? "",
                               busy: session["busy"] as? Bool ?? false,
                               workspaceId: session["workspace_id"] as? String ?? "",
                               pendingInteraction: session["pending_interaction"] as? String ?? "none",
                               lastPrompt: snippet.isEmpty ? title : snippet)
        }
    }

    static func createSession(server: String, token: String, workspace: WorkspaceItem) async throws -> SessionItem {
        let body: [String: Any] = [
            "metadata": ["cwd": workspace.root],
            "workspace_id": workspace.id
        ]
        let req = try request(server: server, token: token, path: "/api/v1/sessions",
                              method: "POST", body: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return SessionItem(id: d["id"] as? String ?? "",
                           title: (d["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "（新会话）",
                           updatedAt: d["updated_at"] as? String ?? "",
                           busy: false,
                           workspaceId: d["workspace_id"] as? String ?? workspace.id,
                           pendingInteraction: "none")
    }

    /// 一页历史消息：messages 为过滤后可见消息；oldestId/oldestDate 为本页最旧「原始」消息
    /// （含被过滤的 tool 等，before_id 游标必须基于原始消息，否则整页被过滤时游标丢失）；
    /// hasMore 粗判：本页原始 items 数达到 page_size
    struct MessagesPage {
        let messages: [ChatMessage]
        let oldestId: String?
        let oldestDate: Date?
        let hasMore: Bool
    }

    /// 拉历史消息（不含 beforeId 时回最近一页）；beforeId 为上一页 oldestId（服务端实测有效）
    static func getMessages(server: String, token: String, sessionId: String, beforeId: String? = nil) async throws -> MessagesPage {
        var path = "/api/v1/sessions/\(sessionId)/messages?page_size=100"
        if let beforeId = beforeId {
            path += "&before_id=\(beforeId)"
        }
        let req = try request(server: server, token: token, path: path)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let items = d["items"] as? [[String: Any]] ?? []
        // 游标：本页最旧原始消息（created_at 最小；全缺时间戳时退化为首条）
        var oldestId: String? = items.first?["id"] as? String
        var oldestDate: Date? = nil
        for m in items {
            guard let date = parseISO(m["created_at"] as? String ?? "") else { continue }
            if oldestDate == nil || date < oldestDate! {
                oldestDate = date
                oldestId = m["id"] as? String
            }
        }
        var out: [ChatMessage] = []
        for m in items {
            let role = m["role"] as? String ?? ""
            guard role == "user" || role == "assistant" else { continue }
            guard let content = m["content"] as? [[String: Any]] else { continue }
            var parts: [String] = []
            var imageFileId: String? = nil
            for block in content {
                let type = block["type"] as? String ?? ""
                if type == "image" {
                    // 图片块：source.kind=="file" 时提取 file_id（显示需带 Authorization 拉二进制）
                    if let source = block["source"] as? [String: Any],
                       let fid = source["file_id"] as? String, !fid.isEmpty {
                        imageFileId = imageFileId ?? fid
                    }
                    continue
                }
                // 只渲染 text 块；thinking 等其余块不进入正文
                guard type == "text" else { continue }
                let text = block["text"] as? String ?? ""
                // 隐藏系统注入的用户消息块（<system-reminder>/<cron-fire>），与官方 web UI 一致
                if role == "user" && isSystemInjected(text) { continue }
                if !text.isEmpty { parts.append(text) }
            }
            // 所有块都被过滤且无图片的消息整条不显示（纯图消息仍显示）
            guard !parts.isEmpty || imageFileId != nil else { continue }
            out.append(ChatMessage(id: m["id"] as? String ?? UUID().uuidString,
                                   role: role,
                                   text: parts.joined(separator: "\n"),
                                   createdAt: parseISO(m["created_at"] as? String ?? ""),
                                   imageFileId: imageFileId))
        }
        return MessagesPage(messages: out, oldestId: oldestId, oldestDate: oldestDate,
                            hasMore: items.count >= 100)
    }

    /// prompt 队列条目：prompt_id + text + created_at（服务端时间戳，调和后按时间排序用）
    struct QueuedPrompt {
        let id: String
        let text: String
        let createdAt: Date?

        init(id: String = "", text: String, createdAt: Date?) {
            self.id = id
            self.text = text
            self.createdAt = createdAt
        }
    }

    /// 拉服务端 prompt 队列（GET /sessions/{id}/prompts?status=queued）：
    /// 会话 busy 时 POST /prompts 返回 queued，排队消息在轮到执行前不进 GET /messages 历史，
    /// 以此接口为排队消息的真相来源（重进会话/重启 app 后仍能恢复显示）。
    /// v0.37.2 实测：data.active 是当前正在执行的 prompt（不在 queued[] 里），
    /// 故返回 (active, queued 列表)；文本均为 text 块拼接，系统注入块过滤（同 getMessages）。
    static func listQueuedPrompts(server: String, token: String, sessionId: String) async throws -> (active: QueuedPrompt?, queued: [QueuedPrompt]) {
        let path = "/api/v1/sessions/\(sessionId)/prompts?status=queued"
        let req = try request(server: server, token: token, path: path)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        var active: QueuedPrompt? = nil
        if let a = d["active"] as? [String: Any] {
            let text = promptText(a)
            if !text.isEmpty {
                active = QueuedPrompt(id: (a["prompt_id"] as? String) ?? (a["id"] as? String) ?? "",
                                      text: text, createdAt: parseISO(a["created_at"] as? String ?? ""))
            }
        }
        let items = d["queued"] as? [[String: Any]] ?? []
        let queued = items.compactMap { p -> QueuedPrompt? in
            let text = promptText(p)
            let id = (p["prompt_id"] as? String) ?? (p["id"] as? String) ?? ""
            return text.isEmpty ? nil : QueuedPrompt(id: id, text: text,
                                                     createdAt: parseISO(p["created_at"] as? String ?? ""))
        }
        return (active, queued)
    }

    /// 将排队 prompt 注入当前 turn（POST /sessions/{id}/prompts:steer）。
    static func steerPrompt(server: String, token: String, sessionId: String, promptId: String) async throws -> Bool {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/prompts:steer",
                              method: "POST", body: ["prompt_ids": [promptId]])
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return d["steered"] as? Bool ?? false
    }

    /// 从 prompt 对象提取文本：text 块拼接，系统注入块过滤（与 getMessages 一致）
    private static func promptText(_ p: [String: Any]) -> String {
        guard let content = p["content"] as? [[String: Any]] else { return "" }
        var parts: [String] = []
        for block in content {
            guard block["type"] as? String == "text" else { continue }
            let text = block["text"] as? String ?? ""
            if isSystemInjected(text) { continue }
            if !text.isEmpty { parts.append(text) }
        }
        return parts.joined(separator: "\n")
    }

    /// 发送 prompt；返回 data.status（"running" | "queued"）。
    /// 会话 busy 时服务端排队（status="queued"），该消息在轮到执行前不会出现在 GET /messages 历史里，
    /// 调用方需保留本地乐观回显直到历史刷新确认。
    /// imageFileId 非空时 content 为图文混排：image 块（source.kind=file）在前、text 块在后；
    /// text 为空时只发 image 块。
    static func sendPrompt(server: String, token: String, sessionId: String,
                           text: String, model: String,
                           imageFileId: String? = nil,
                           modeFields: [String: Any] = [:]) async throws -> String {
        // body 顶层必须带 model 字段；模式字段（plan_mode/swarm_mode/permission_mode/
        // thinking/goal_objective）顶层随带以驱动 turn 行为（官方 web UI 同款机制）
        var content: [[String: Any]] = []
        if let imageFileId = imageFileId, !imageFileId.isEmpty {
            content.append(["type": "image",
                            "source": ["kind": "file", "file_id": imageFileId]])
        }
        if !text.isEmpty {
            content.append(["type": "text", "text": text])
        }
        var body: [String: Any] = [
            "content": content,
            "model": model
        ]
        for (k, v) in modeFields { body[k] = v }
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/prompts",
                              method: "POST", body: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return d["status"] as? String ?? "running"
    }

    // MARK: - 文件（图片附件）

    /// 上传文件（POST /api/v1/files，multipart 字段 file）→ data.id。
    /// 手写 multipart body（单字段，无需第三方库）。
    static func uploadFile(server: String, token: String,
                           data: Data, fileName: String, mimeType: String) async throws -> String {
        guard let url = URL(string: server + "/api/v1/files") else {
            throw APIError(httpCode: 0, message: "服务器地址无效：\(server)")
        }
        let boundary = "KimiMobile-\(UUID().uuidString)"
        var req = URLRequest(url: url, timeoutInterval: 60)
        req.httpMethod = "POST"
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        var body = Data()
        body.appendUTF8("--\(boundary)\r\n")
        body.appendUTF8("Content-Disposition: form-data; name=\"file\"; filename=\"\(fileName)\"\r\n")
        body.appendUTF8("Content-Type: \(mimeType)\r\n\r\n")
        body.append(data)
        body.appendUTF8("\r\n--\(boundary)--\r\n")
        req.httpBody = body
        let (respData, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(respData, resp)
        guard let id = d["id"] as? String, !id.isEmpty else {
            throw APIError(httpCode: 200, message: "上传成功但响应缺少文件 id")
        }
        return id
    }

    /// 拉文件二进制（GET /api/v1/files/{file_id}，带 Authorization Bearer）→ 原始 Data。
    /// AsyncImage 无法带请求头，气泡图片统一走这里 + 内存缓存（见 RemoteImage.swift）。
    static func fetchFile(server: String, token: String, fileId: String) async throws -> Data {
        let req = try request(server: server, token: token, path: "/api/v1/files/\(fileId)")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? -1
        if code == 401 || code == 403 {
            throw APIError(httpCode: code, message: "Token 无效或已过期（HTTP \(code)）")
        }
        guard code == 200 else {
            throw APIError(httpCode: code, message: "HTTP \(code)：拉取文件失败")
        }
        return data
    }

    // MARK: - 审批 / 问答 / 中断

    /// 轮询待审批项（GET /sessions/{id}/approvals?status=pending）
    /// → data.items[]（approval_id/tool_name/action/tool_input_display.{summary,kind,plan,options}）
    static func listPendingApprovals(server: String, token: String, sessionId: String) async throws -> [ApprovalItem] {
        let path = "/api/v1/sessions/\(sessionId)/approvals?status=pending"
        let req = try request(server: server, token: token, path: path)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let items = d["items"] as? [[String: Any]] ?? []
        return items.map { a in
            let display = a["tool_input_display"] as? [String: Any] ?? [:]
            let os = display["options"] as? [[String: Any]] ?? []
            let options = os.map { o in
                QuestionOption(id: o["id"] as? String ?? "",
                             label: o["label"] as? String ?? "",
                             description: o["description"] as? String ?? "")
            }
            return ApprovalItem(id: a["approval_id"] as? String ?? "",
                              toolName: a["tool_name"] as? String ?? "",
                              action: a["action"] as? String ?? "",
                              summary: display["summary"] as? String ?? "",
                              displayKind: display["kind"] as? String ?? "",
                              plan: display["plan"] as? String ?? "",
                              options: options)
        }.filter { !$0.id.isEmpty }
    }

    /// 响应审批：decision 为 approved / rejected；
    /// 方案审批可随带 selected_label（批准时选中的选项 label）或 feedback（驳回附言），空则不带
    static func respondApproval(server: String, token: String, sessionId: String, approvalId: String,
                                decision: String, feedback: String? = nil, selectedLabel: String? = nil) async throws {
        var body: [String: Any] = ["decision": decision]
        if let feedback = feedback, !feedback.isEmpty { body["feedback"] = feedback }
        if let selectedLabel = selectedLabel, !selectedLabel.isEmpty { body["selected_label"] = selectedLabel }
        let req = try request(server: server, token: token,
                          path: "/api/v1/sessions/\(sessionId)/approvals/\(approvalId)",
                          method: "POST", body: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        _ = try unwrap(data, resp)
    }

    /// 轮询待答问卷（GET /sessions/{id}/questions?status=pending）
    /// → data.items[] 含 question_id、questions[]（每题 id/question/header/options/allow_other）
    static func listPendingQuestions(server: String, token: String, sessionId: String) async throws -> [QuestionItem] {
        let path = "/api/v1/sessions/\(sessionId)/questions?status=pending"
        let req = try request(server: server, token: token, path: path)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let items = d["items"] as? [[String: Any]] ?? []
        return items.map { item -> QuestionItem in
            let qs = item["questions"] as? [[String: Any]] ?? []
            let questions = qs.map { q -> Question in
                let os = q["options"] as? [[String: Any]] ?? []
                let options = os.map { o in
                    QuestionOption(id: o["id"] as? String ?? "",
                                 label: o["label"] as? String ?? "",
                                 description: o["description"] as? String ?? "")
                }
                return Question(id: q["id"] as? String ?? "",
                              question: q["question"] as? String ?? "",
                              header: q["header"] as? String ?? "",
                              options: options,
                              allowOther: q["allow_other"] as? Bool ?? false)
            }
            return QuestionItem(id: item["question_id"] as? String ?? "",
                              questions: questions)
        }.filter { !$0.id.isEmpty }
    }

    /// 回答问卷。answers 是 answers 记录：{"<问题id>":{"kind":"single","option_id":"..."} 或 {"kind":"other","text":"..."}
    static func answerQuestion(server: String, token: String, sessionId: String, questionId: String,
                              answers: [String: Any]) async throws {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/questions/\(questionId)",
                              method: "POST", body: ["answers": answers])
        let (data, resp) = try await URLSession.shared.data(for: req)
        _ = try unwrap(data, resp)
    }

    /// 通用会话动作（POST /sessions/{id}:{action}，冒号后缀语法，同 :abort）；
    /// 返回解包后的 data（如 :fork 的新会话信息）；body 可空（如 :undo 需要 {"count":N}）
    static func sessionAction(server: String, token: String, sessionId: String, action: String,
                              body: [String: Any]? = nil) async throws -> [String: Any] {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId):\(action)",
                              method: "POST", body: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        return try unwrap(data, resp)
    }

    /// 查询会话 Operation 状态（GET /api/v1/sessions/{sid}/operations/{opId}）；
    /// 路径在账本代理 /api/v1/sessions 白名单内，返回解包后的 data
    static func getSessionOperation(server: String, token: String, sessionId: String,
                                    operationId: String) async throws -> [String: Any] {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/operations/\(operationId)",
                              method: "GET", body: nil)
        let (data, resp) = try await URLSession.shared.data(for: req)
        return try unwrap(data, resp)
    }

    /// 归档会话（POST /sessions/{id}:archive，官方 kimi 服务端与桥均支持）
    static func archiveSession(server: String, token: String, sessionId: String) async throws {
        _ = try await sessionAction(server: server, token: token, sessionId: sessionId,
                                    action: "archive", body: [:])
    }

    /// 删除会话（POST /sessions/{id}:delete，仅桥端点支持）；可从 deleted_only 列表 :restore 恢复
    static func deleteSession(server: String, token: String, sessionId: String) async throws {
        _ = try await sessionAction(server: server, token: token, sessionId: sessionId,
                                    action: "delete", body: [:])
    }

    /// 恢复会话（POST /sessions/{id}:restore，仅桥端点支持，回到主列表）
    static func restoreSession(server: String, token: String, sessionId: String) async throws {
        _ = try await sessionAction(server: server, token: token, sessionId: sessionId,
                                    action: "restore", body: [:])
    }

    /// 撤销会话末尾 count 条 user 消息（POST /sessions/{id}:undo，body {"count":N}，已实测有效）；
    /// 用于「从这里分叉」：fork 全量克隆后在新会话撤掉分叉点之后的消息
    static func undoSession(server: String, token: String, sessionId: String, count: Int) async throws {
        _ = try await sessionAction(server: server, token: token, sessionId: sessionId,
                                    action: "undo", body: ["count": count])
    }

    /// 改会话标题（POST /sessions/{id}/profile，body 顶层 {"title":"..."}，已实测）
    static func renameSession(server: String, token: String, sessionId: String, title: String) async throws {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/profile",
                              method: "POST", body: ["title": title])
        let (data, resp) = try await URLSession.shared.data(for: req)
        _ = try unwrap(data, resp)
    }

    /// GET /sessions/{id} 的 usage（context_tokens/context_limit）。
    /// 注意：实测可能全 0，仅作 WS 上下文用量缺失时的兜底数据源。
    static func getSessionUsage(server: String, token: String, sessionId: String) async throws -> (used: Int, limit: Int) {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        let usage = d["usage"] as? [String: Any] ?? [:]
        return ((usage["context_tokens"] as? NSNumber)?.intValue ?? 0,
                (usage["context_limit"] as? NSNumber)?.intValue ?? 0)
    }

    /// 中断当前 turn（POST /sessions/{id}:abort，冒号后缀语法，实测返回 {"aborted":true}）
    static func abortSession(server: String, token: String, sessionId: String) async throws {
        _ = try await sessionAction(server: server, token: token, sessionId: sessionId, action: "abort")
    }

    // MARK: - 会话 profile（模式栏）

    /// 读会话 profile。注意：v0.35.0 服务端 toWireSession 硬编码 agent_config:{model:""}，
    /// 不回传真实模式状态 —— 仅作本地无记录时的兜底，结果以调用方判断为准。
    static func getProfile(server: String, token: String, sessionId: String) async throws -> AgentConfig {
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/profile")
        let (data, resp) = try await URLSession.shared.data(for: req)
        let d = try unwrap(data, resp)
        return AgentConfig.from(json: d["agent_config"] as? [String: Any] ?? [:])
    }

    /// 增量更新 agent_config；fields 只带要改的键（服务端合并）。
    /// goal_control 仅作为控制命令（pause/resume/cancel），不回显。
    static func updateProfile(server: String, token: String, sessionId: String,
                              fields: [String: Any]) async throws {
        let body: [String: Any] = ["agent_config": fields]
        let req = try request(server: server, token: token,
                              path: "/api/v1/sessions/\(sessionId)/profile",
                              method: "POST", body: body)
        let (data, resp) = try await URLSession.shared.data(for: req)
        _ = try unwrap(data, resp)
    }

    // MARK: - 工具

    /// 系统注入内容特征：以 <system-reminder>、<cron-fire 或 <notification 开头（允许前导空白）
    static func isSystemInjected(_ text: String) -> Bool {
        let t = String(text.drop(while: { $0 == " " || $0 == "\t" || $0 == "\n" }))
        return t.hasPrefix("<system-reminder>") || t.hasPrefix("<cron-fire") || t.hasPrefix("<notification")
    }

    static func parseISO(_ s: String) -> Date? {
        guard !s.isEmpty else { return nil }
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f.date(from: s) { return d }
        f.formatOptions = [.withInternetDateTime]
        return f.date(from: s)
    }
}

private extension Data {
    mutating func appendUTF8(_ s: String) {
        append(s.data(using: .utf8) ?? Data())
    }
}
